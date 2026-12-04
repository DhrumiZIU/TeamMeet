"""
app/services/whisper_service.py
Local offline Faster-Whisper speech-to-text & Hindi/Gujarati -> English translation.
No paid APIs, no cloud uploads — runs strictly on local CPU.
"""
import contextlib
import contextvars
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional

import numpy as np

from app.config.settings import get_config, resolve_path
from app.core.embedding.model_loader import get_whisper_model

logger = logging.getLogger("taskmeet.asr")

# Lightweight offline cleanup for common Hinglish / Gujlish terms that small Whisper models
# occasionally keep untranslated when speakers mix English + Hindi/Gujarati.
_MIXED_TO_EN = [
    (r"\bnamaste\b", "hello"),
    (r"\bnamaskar\b", "hello"),
    (r"\bmera naam\b", "my name is"),
    (r"\bmaru naam\b", "my name is"),
    (r"\bmaro naam\b", "my name is"),
    (r"\baaj maine\b", "today I"),
    (r"\baaj me\b", "today I"),
    (r"\baaj\b", "today"),
    (r"\baaje\b", "today"),
    (r"\bkal\b", "tomorrow"),
    (r"\bkaale\b", "tomorrow"),
    (r"\bawti kaale\b", "tomorrow"),
    (r"\bbaaki hai\b", "is still pending"),
    (r"\bbaki hai\b", "is still pending"),
    (r"\bpen?ding chhe\b", "is pending"),
    (r"\bbaaki chhe\b", "is pending"),
    (r"\bbaki chhe\b", "is pending"),
    (r"\bpura kiya\b", "completed"),
    (r"\bpoora kiya\b", "completed"),
    (r"\bcomplete kiya\b", "completed"),
    (r"\bkar chuka\b", "completed"),
    (r"\bkar liya\b", "completed"),
    (r"\bho gaya\b", "completed"),
    (r"\bho gayi\b", "completed"),
    (r"\bpooru karyu\b", "completed"),
    (r"\bthai gayu\b", "completed"),
    (r"\bkari lidhu\b", "completed"),
    (r"\bkarunga\b", "will do"),
    (r"\bkarungi\b", "will do"),
    (r"\bkarenge\b", "will do"),
    (r"\bkarish\b", "will do"),
    (r"\bkaam\b", "work"),
    (r"\bnaam\b", "name"),
    (r"\bchhe\b", ""),
    (r"\bhai\b", ""),
]


def clean_mixed_english_terms(text: str) -> str:
    """Normalize leftover Hinglish/Gujlish phrasing into clean English."""
    out = text.strip()
    for pat, repl in _MIXED_TO_EN:
        out = re.sub(pat, repl, out, flags=re.IGNORECASE)
    # Collapse extra spaces & tidy punctuation spacing
    out = re.sub(r"\s+", " ", out)
    out = re.sub(r"\s+([,.!?;:])", r"\1", out)
    return out.strip()


@dataclass
class WhisperTranscription:
    english_text: str
    detected_language: str
    language_probability: float
    duration_sec: float
    # v2 Phase 4 (additive, defaulted): which model actually ran and the vocabulary applied
    model_used: str = ""
    vocabulary_applied: int = 0
    # v2 careful listening (additive, defaulted)
    listen_confidence: float = 0.0          # 0–1 from mean segment log-probability
    second_listen: bool = False             # a slower, more thorough pass was used
    dropped_segments: int = 0               # hallucinated / non-speech segments removed


# ══════════════════════════════════════════════════════════════════════════════
# v2 "careful listening": condition the audio, retry hard segments, listen a second
# time when unsure, and drop Whisper's well-known silence hallucinations.
# ══════════════════════════════════════════════════════════════════════════════
_HALLUCINATIONS = re.compile(
    r"^(thanks? (you )?(for|so much for) (watching|listening)|please subscribe|subtitles? by|"
    r"transcribed by|amara\.org|you$|bye\.?$|\.+$|music\.?$|\[(music|applause|silence)\])",
    re.I,
)


def _careful_cfg() -> dict:
    a = get_config().get("asr", {})
    return {
        "enabled": bool(a.get("careful_listening", True)),
        "temperatures": tuple(a.get("temperature_fallback", [0.0, 0.2, 0.4, 0.6])),
        "second_listen_logprob": float(a.get("second_listen_below_logprob", -0.85)),
        "second_beam": int(a.get("second_listen_beam_size", 8)),
        "pad_seconds": float(a.get("edge_pad_seconds", 0.35)),
        "target_rms_db": float(get_config().get("audio", {}).get("target_rms_db", -20.0)),
    }


def condition_audio_for_asr(audio: np.ndarray, sr: int = 16000) -> np.ndarray:
    """DC removal, 80 Hz high-pass (desk/AC rumble), loudness normalisation with a soft limiter,
    gentle denoise only for noisy rooms, and silence padding so first/last words are not clipped."""
    cc = _careful_cfg()
    x = np.asarray(audio, dtype=np.float32)
    if x.size == 0:
        return x
    x = x - float(np.mean(x))
    try:
        from scipy.signal import butter, sosfiltfilt
        if x.size > sr // 4:
            x = sosfiltfilt(butter(2, 80.0, btype="highpass", fs=sr, output="sos"), x).astype(np.float32)
    except Exception:  # pragma: no cover - scipy is a hard dependency, but never fail ASR on it
        pass
    # Rough SNR: loud frames vs quiet frames
    frame = max(1, int(sr * 0.03))
    n = x.size // frame
    if n >= 8:
        energies = np.sort(np.mean(x[: n * frame].reshape(n, frame) ** 2, axis=1))
        noise = float(np.mean(energies[: max(1, n // 5)])) + 1e-10
        speech = float(np.mean(energies[-max(1, n // 5):])) + 1e-10
        snr_db = 10.0 * np.log10(speech / noise)
        if snr_db < 15.0:
            try:
                import noisereduce as nr
                x = nr.reduce_noise(y=x, sr=sr, stationary=True, prop_decrease=0.6).astype(np.float32)
            except Exception:  # pragma: no cover
                pass
    rms = float(np.sqrt(np.mean(x ** 2))) + 1e-9
    gain = (10 ** (cc["target_rms_db"] / 20.0)) / rms
    x = x * float(min(gain, 20.0))                       # lift quiet speakers, at most +26 dB
    x = np.tanh(x * 1.2) / np.tanh(1.2)                  # soft limiter instead of hard clipping
    pad = np.zeros(int(sr * cc["pad_seconds"]), dtype=np.float32)
    return np.concatenate([pad, x.astype(np.float32), pad])


def _collect(segs) -> tuple[str, float, int]:
    """Join segments, dropping non-speech hallucinations; return (text, mean_logprob, dropped)."""
    kept, lps, dropped = [], [], 0
    last = None
    for seg in segs:
        text = (seg.text or "").strip()
        nsp = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
        lp = float(getattr(seg, "avg_logprob", 0.0) or 0.0)
        if not text or (nsp > 0.6 and lp < -1.0) or _HALLUCINATIONS.match(text) or text == last:
            dropped += 1
            continue
        kept.append(text)
        lps.append(lp)
        last = text
    return " ".join(kept).strip(), (float(np.mean(lps)) if lps else -5.0), dropped


def _confidence(mean_logprob: float) -> float:
    return round(float(np.clip(np.exp(mean_logprob), 0.0, 1.0)), 3)


# ══════════════════════════════════════════════════════════════════════════════
# v2 Phase 4 — model selector (tiny/base/small, CPU int8, lazy + cached per model),
# per-request overrides and custom vocabulary (initial_prompt + hotwords).
# ══════════════════════════════════════════════════════════════════════════════

# Ordered worst → best accuracy. Everything here is a free, locally-run CTranslate2 conversion of
# OpenAI Whisper (MIT weights) available through faster-whisper's own model registry — no paid API.
#   base / small        fast, low accuracy (the old defaults)
#   medium              good accuracy, ~1.5 GB int8
#   distil-large-v3     large-v3 quality on ENGLISH only, ~2x faster (no Hindi/Gujarati)
#   large-v3-turbo      large-v3 encoder + 4-layer decoder: near-large accuracy, ~4x faster  ← default
#   large-v3            highest accuracy, slowest (best Hindi/Gujarati → English translation)
ASR_MODEL_CHOICES = (
    "tiny", "base", "small", "medium", "distil-large-v3", "large-v3-turbo", "large-v3",
)
# Models that can only transcribe English — never selected for a Hindi/Gujarati hint.
ASR_ENGLISH_ONLY = {"distil-large-v3", "tiny.en", "base.en", "small.en", "medium.en"}
# Models whose decoder was distilled on TRANSCRIPTION ONLY: they silently ignore task="translate"
# and return the source language instead of English. Verified against large-v3-turbo, which
# returned Devanagari for Hindi speech where base/small both returned English. Since this app must
# always produce English, the translate pass is routed to a translate-capable model instead.
ASR_NO_TRANSLATE = {
    "large-v3-turbo", "turbo",
    "distil-large-v3", "distil-large-v2", "distil-large-v3.5",
    "distil-medium.en", "distil-small.en",
}
# Accuracy rank used when a requested model is unavailable and we have to step down.
_ACCURACY_RANK = {m: i for i, m in enumerate(ASR_MODEL_CHOICES)}

_MODEL_CACHE: Dict[str, object] = {}
_MODEL_LOCK = threading.Lock()
_MODEL_LOAD_MS: Dict[str, float] = {}
_MODEL_FAILURES: Dict[str, str] = {}

# Process-wide runtime selection (set by the admin endpoint / refreshed from the DB settings table).
_RUNTIME = {"model": None, "vocabulary": None, "updated_at": 0.0}
# Per-request override (copied into worker threads by asyncio.to_thread).
_ASR_REQUEST: contextvars.ContextVar = contextvars.ContextVar("tm_asr_request", default=None)

STANDUP_PROMPT = (
    "Daily software standup update: completed teammate work, QA testing remaining, "
    "pending API integration, UI dashboard, deployment, blockers, assign task, tomorrow."
)


def default_model_size() -> str:
    return str(get_config().get("asr", {}).get("whisper_model", "base"))


def allowed_models() -> tuple:
    allowed = get_config().get("asr", {}).get("allowed_models", list(ASR_MODEL_CHOICES))
    return tuple(m for m in allowed if m in ASR_MODEL_CHOICES) or ASR_MODEL_CHOICES


def _hf_repo_for(size: str) -> str:
    """The Hugging Face repo faster-whisper downloads `size` from (registry first, Systran fallback).

    Needed because the repo owner is not uniform: large-v3-turbo lives under mobiuslabsgmbh and
    distil-large-v3 under Systran/faster-distil-whisper-*, so the old
    "Systran/faster-whisper-{size}" guess reported those as never installed.
    """
    try:
        from faster_whisper.utils import _MODELS
        repo = _MODELS.get(size)
        if repo:
            return repo
    except Exception:  # pragma: no cover - registry layout differs across versions
        pass
    return f"Systran/faster-whisper-{size}"


def model_installed(size: str) -> bool:
    """True when the CTranslate2 weights for `size` are already in the local cache (no download needed)."""
    cache_dir = resolve_path(get_config().get("asr", {}).get("cache_dir", "data/models/whisper"))
    folder = "models--" + _hf_repo_for(size).replace("/", "--")
    snap = os.path.join(cache_dir, folder, "snapshots")
    if not os.path.isdir(snap):
        return False
    for _root, _dirs, files in os.walk(snap):
        if "model.bin" in files:
            return True
    return False


def set_runtime_asr(model: Optional[str] = None, vocabulary: Optional[Iterable[str]] = None) -> None:
    """Install the admin-selected default model / vocabulary for this process (None = config default)."""
    _RUNTIME["model"] = model if model in ASR_MODEL_CHOICES else None
    _RUNTIME["vocabulary"] = [str(v) for v in vocabulary] if vocabulary is not None else None
    _RUNTIME["updated_at"] = time.time()


def runtime_asr() -> dict:
    return {"model": _RUNTIME["model"], "vocabulary": list(_RUNTIME["vocabulary"] or []),
            "updated_at": _RUNTIME["updated_at"]}


@contextlib.contextmanager
def asr_context(model_size: Optional[str] = None, vocabulary: Optional[Iterable[str]] = None):
    """Scope a model / vocabulary override to the current request (and threads started from it)."""
    token = _ASR_REQUEST.set({
        "model": model_size if model_size in ASR_MODEL_CHOICES else None,
        "vocabulary": [str(v) for v in vocabulary] if vocabulary is not None else None,
    })
    try:
        yield
    finally:
        _ASR_REQUEST.reset(token)


def effective_model_size(model_size: Optional[str] = None) -> str:
    req = _ASR_REQUEST.get() or {}
    for cand in (model_size, req.get("model"), _RUNTIME.get("model"), default_model_size()):
        if cand and cand in ASR_MODEL_CHOICES and cand in allowed_models():
            return cand
    return default_model_size()


def effective_vocabulary(vocabulary: Optional[Iterable[str]] = None) -> List[str]:
    req = _ASR_REQUEST.get() or {}
    for cand in (vocabulary, req.get("vocabulary"), _RUNTIME.get("vocabulary")):
        if cand is not None:
            return _clean_vocab(cand)
    return []


def _clean_vocab(terms: Iterable[str]) -> List[str]:
    out: List[str] = []
    seen = set()
    max_terms = int(get_config().get("asr", {}).get("vocab_max_terms", 60))
    for t in terms:
        t = re.sub(r"[^\w .&+#/-]", "", str(t or ""), flags=re.UNICODE).strip()[:48]
        if len(t) >= 2 and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
        if len(out) >= max_terms:
            break
    return out


def _same_utterance(text: str, previous: Optional[str]) -> bool:
    """Is this segment the previous one again? Compared on words, not characters.

    The old check was `text == previous`, which let "Noted." followed by "Noted" through — the exact
    shape a Whisper repetition loop takes once punctuation is predicted differently the second time.
    """
    if not previous:
        return False
    norm = lambda s: re.sub(r"[^\w\s]", "", (s or "").lower()).split()
    return norm(text) == norm(previous)


def build_vocab_prompt(vocabulary: Iterable[str], base_prompt: str = STANDUP_PROMPT, max_chars: int = 600) -> str:
    """initial_prompt = the stand-up domain prompt + 'Names and terms: A, B, C.' (bounded length)."""
    terms = _clean_vocab(vocabulary)
    if not terms:
        return base_prompt
    tail = ""
    for t in terms:
        nxt = (tail + ", " + t) if tail else t
        if len(base_prompt) + len(nxt) + 24 > max_chars:
            break
        tail = nxt
    return f"{base_prompt} Names and terms: {tail}." if tail else base_prompt


# Ordinary English words that arrive as a "name" part — "Daniel Speaker", "Samantha Host",
# "System Administrator", "Team Lead". Boosting them as if they were proper nouns only distorts
# the decode, because they also occur as plain words in the speech itself.
_GENERIC_HOTWORDS = {
    "speaker", "host", "system", "administrator", "admin", "team", "lead", "manager", "member",
    "user", "guest", "test", "tester", "demo", "employee", "staff", "auditor", "general",
    "project", "task", "tasks", "voice", "update", "meeting", "default", "unknown", "name",
}


def build_hotwords(vocabulary: Iterable[str], max_chars: int = 240) -> Optional[str]:
    """A flat, word-level DE-DUPLICATED hotword string.

    faster-whisper appends `hotwords` to the decoder prompt verbatim. The effective vocabulary holds
    a person's full name AND each of its parts ("Dhrumi Khatri", "Dhrumi", "Khatri"), so a naive
    join produced "Arjun Mehta Arjun Mehta Dhrumi Khatri Dhrumi Khatri Daniel Speaker Daniel
    Speaker ..." — a prompt built entirely of doubled bigrams. Whisper copied that repetition into
    its output: on a 36 s two-speaker meeting the final turn came back as "Noted. Noted" instead of
    "Noted. Dhrumi please prepare the release notes before Friday's sprint review", then hallucinated
    further segments past the end of the audio. Each word is therefore emitted at most once (the
    longest form that contains it wins, which is the full name), and bare generic words are skipped.
    """
    out_terms: list = []
    used: set = set()
    length = 0
    for t in _clean_vocab(vocabulary):
        words = [w for w in t.split() if w]
        if not words:
            continue
        lowers = [w.lower().strip(".,&") for w in words]
        if all(w in used for w in lowers if w):
            continue  # every word already boosted by a longer term — repeating it invites a loop
        if len(words) == 1 and lowers[0] in _GENERIC_HOTWORDS:
            continue
        add = len(t) + (2 if out_terms else 0)
        if length + add > max_chars:
            continue
        out_terms.append(t)
        used.update(w for w in lowers if w)
        length += add
    # Comma-separated, not space-separated: a comma marks each term as its own item, so two terms
    # that share a word ("QA & Release", "QA & Testing") cannot read as a repeated phrase.
    return ", ".join(out_terms) or None


def compute_type_for(size: str) -> str:
    """int8 everywhere by default, but allow a per-model override (asr.compute_type_overrides).

    The large models are the ones worth spending accuracy on: int8_float32 keeps the activations in
    fp32 while the weights stay quantised, which recovers a little accuracy on CPU for a modest
    slowdown. GPU users can set "float16" for the large sizes in config instead.
    """
    cfg = get_config().get("asr", {})
    overrides = cfg.get("compute_type_overrides", {}) or {}
    return str(overrides.get(size) or cfg.get("whisper_compute_type", "int8"))


def _load_model_size(size: str):
    """Build + cache one WhisperModel for `size`. Raises on failure (caller handles the step-down)."""
    cached = _MODEL_CACHE.get(size)
    if cached is not None:
        return cached
    cfg = get_config().get("asr", {})
    allow_download = bool(cfg.get("allow_model_download", False))
    with _MODEL_LOCK:
        cached = _MODEL_CACHE.get(size)
        if cached is not None:
            return cached
        from faster_whisper import WhisperModel
        t0 = time.perf_counter()
        dl_root = resolve_path(cfg.get("cache_dir", "data/models/whisper"))
        os.makedirs(dl_root, exist_ok=True)
        model = WhisperModel(
            size,
            device=cfg.get("whisper_device", "cpu"),
            compute_type=compute_type_for(size),
            download_root=dl_root,
            local_files_only=not allow_download,
            num_workers=int(cfg.get("num_workers", 1)),
            cpu_threads=int(cfg.get("cpu_threads", 0)),
        )
        _MODEL_CACHE[size] = model
        _MODEL_LOAD_MS[size] = round((time.perf_counter() - t0) * 1000.0, 1)
        _MODEL_FAILURES.pop(size, None)
        return model


def _fallback_ladder(size: str) -> List[str]:
    """Sizes to try after `size`, most accurate first, then the configured default as a last resort."""
    rank = _ACCURACY_RANK.get(size, 0)
    allowed = allowed_models()
    below = [m for m in ASR_MODEL_CHOICES if m in allowed and _ACCURACY_RANK[m] < rank]
    below.sort(key=lambda m: _ACCURACY_RANK[m], reverse=True)
    default = default_model_size()
    if default not in below and default != size:
        below.append(default)
    return below


def get_whisper_model_for(size: Optional[str] = None):
    """
    Lazy-load + cache one Faster-Whisper model per size (CPU, int8 by default). Never downloads
    unless asr.allow_model_download is true (offline-first).

    v3: when the wanted size is missing or fails to load we step DOWN the accuracy ladder
    (large-v3 → large-v3-turbo → medium → small → …) instead of jumping straight to the configured
    default, so a missing large model still gives the best model actually present.
    Returns (model, size_used).
    """
    size = effective_model_size(size)
    default = default_model_size()
    cfg = get_config().get("asr", {})
    allow_download = bool(cfg.get("allow_model_download", False))

    for cand in [size] + _fallback_ladder(size):
        if cand in _MODEL_CACHE:
            return _MODEL_CACHE[cand], cand
        if cand == default and not model_installed(cand) and not allow_download:
            # The shared loader owns the configured default and downloads it on first use.
            try:
                return get_whisper_model(), default
            except Exception as exc:  # pragma: no cover
                _MODEL_FAILURES[cand] = str(exc)[:200]
                continue
        if not allow_download and not model_installed(cand):
            _MODEL_FAILURES[cand] = "not installed locally (set asr.allow_model_download=true to fetch)"
            continue
        try:
            return _load_model_size(cand), cand
        except Exception as exc:  # pragma: no cover - depends on local model files
            logger.warning("Whisper model '%s' unavailable (%s); stepping down.", cand, exc)
            _MODEL_FAILURES[cand] = str(exc)[:200]

    # Everything above failed — the shared default loader is the final safety net.
    return get_whisper_model(), default


def multilingual_safe(size: str) -> str:
    """Swap an English-only model for the best multilingual one when Hindi/Gujarati is expected.

    distil-large-v3 has no multilingual decoder — asking it for Hindi returns garbled English, which
    is the single worst accuracy failure available here. So it is only ever used for English.
    """
    if size not in ASR_ENGLISH_ONLY:
        return size
    allowed = [m for m in allowed_models() if m not in ASR_ENGLISH_ONLY]
    if not allowed:
        return "small"
    return max(allowed, key=lambda m: _ACCURACY_RANK.get(m, 0))


def can_translate(size: str) -> bool:
    return size not in ASR_NO_TRANSLATE


def translate_capable(size: str) -> str:
    """The model to run the speech→English translation pass on.

    `size` itself when it can translate, otherwise the most accurate allowed model that can
    (large-v3 → medium → small → base → tiny). Config can pin one with asr.translate_model.
    """
    if can_translate(size):
        return size
    pinned = str(get_config().get("asr", {}).get("translate_model") or "")
    if pinned in ASR_MODEL_CHOICES and can_translate(pinned):
        return pinned
    candidates = [
        m for m in allowed_models()
        if can_translate(m) and m not in ASR_ENGLISH_ONLY
    ]
    installed = [m for m in candidates if model_installed(m)]
    pool = installed or candidates
    if not pool:
        return size
    return max(pool, key=lambda m: _ACCURACY_RANK.get(m, 0))


def live_model_size() -> str:
    """The model used for low-latency streaming chunks: accuracy matters, but a 0.35 s cadence on CPU
    cannot wait for large-v3. Defaults to `small`; set asr.live_model to raise or lower it."""
    cfg = get_config().get("asr", {})
    cand = str(cfg.get("live_model", "small"))
    if cand in ASR_MODEL_CHOICES and cand in allowed_models():
        return cand
    return default_model_size()


def resolve_model_choice(model_size: Optional[str] = None) -> str:
    """The model size that WOULD run for this request (after allow-list / install / fallback rules)."""
    size = effective_model_size(model_size)
    default = default_model_size()
    if size == default or size in _MODEL_CACHE:
        return size
    if not bool(get_config().get("asr", {}).get("allow_model_download", False)) and not model_installed(size):
        return default
    return size


def asr_status() -> dict:
    """Admin view: which models are installed / loaded, the active selection and last failures."""
    from app.core.embedding.model_loader import get_model_health
    health = get_model_health() or {}
    default = default_model_size()
    models = []
    for m in ASR_MODEL_CHOICES:
        loaded = m in _MODEL_CACHE or (m == default and bool(health.get("whisper_loaded")))
        models.append({
            "size": m,
            "allowed": m in allowed_models(),
            "installed": model_installed(m),
            "loaded": loaded,
            "load_ms": _MODEL_LOAD_MS.get(m) if m != default else health.get("whisper_load_ms"),
            "last_error": _MODEL_FAILURES.get(m),
            "is_config_default": m == default,
        })
    cfg = get_config().get("asr", {})
    return {
        "config_default": default,
        "runtime_model": _RUNTIME.get("model"),
        "effective_model": effective_model_size(),
        "live_model": live_model_size(),
        "device": cfg.get("whisper_device", "cpu"),
        "compute_type": cfg.get("whisper_compute_type", "int8"),
        "allow_model_download": bool(cfg.get("allow_model_download", False)),
        "models": models,
    }


def _pick_supported_language(info, supported: set) -> Optional[str]:
    """When Whisper's top language is outside EN/HI/GU, choose the most likely SUPPORTED language."""
    probs = getattr(info, "all_language_probs", None) or []
    best, best_p = None, -1.0
    for item in probs:
        try:
            code, p = item[0], float(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if code in supported and p > best_p:
            best, best_p = code, p
    return best


def _condition_live_fast_audio(audio_f32: np.ndarray, sr: int) -> np.ndarray:
    """Zero-latency DC removal, quiet-mic lift, and short edge pad for live streaming chunks."""
    if not len(audio_f32):
        return audio_f32
    y = audio_f32 - float(np.mean(audio_f32))
    rms = float(np.sqrt(np.mean(y ** 2)))
    if 1e-4 < rms < 0.08:
        gain = min(14.0, 0.09 / rms)
        y = y * gain
    peak = float(np.max(np.abs(y)))
    if peak > 0.92:
        y = y * (0.92 / peak)
    pad = np.zeros(int(sr * 0.14), dtype=np.float32)
    return np.concatenate([pad, y.astype(np.float32), pad])


@dataclass
class TimedSegment:
    """One Whisper segment with its position in the recording, for speaker attribution."""
    start: float
    end: float
    text: str


@dataclass
class MeetingTranscript:
    segments: List["TimedSegment"]
    detected_language: str
    language_probability: float
    model_used: str
    listen_confidence: float
    dropped_segments: int = 0

    @property
    def full_text(self) -> str:
        return " ".join(s.text for s in self.segments if s.text).strip()


def detect_dominant_language(
    audio: np.ndarray,
    sr: int = 16000,
    model_size: Optional[str] = None,
) -> tuple:
    """Detect the language ONCE over a long sample of the meeting.

    Per-turn auto-detection on 2-3 second clips is unreliable — short English fragments were being
    detected as Icelandic, which then routed them through a bogus translation. Deciding once from up
    to 60 s of speech and reusing that hint for the whole meeting removes that whole failure mode.
    Returns (language_code, probability).
    """
    cfg = get_config()["asr"]
    supported = set(cfg.get("supported_languages", ["en", "hi", "gu"]))
    model, _used = get_whisper_model_for(model_size)
    sample = np.asarray(audio, dtype=np.float32)[: int(sr * 60)]
    if sample.size < int(sr * 1.0):
        return "en", 0.0
    try:
        _segs, info = model.transcribe(sample, task="transcribe", vad_filter=False,
                                       beam_size=1, best_of=1, temperature=0.0, without_timestamps=True)
        # faster-whisper is lazy: language is only populated once the generator is consumed.
        for _ in _segs:
            break
        lang = (getattr(info, "language", None) or "en").lower()
        prob = float(getattr(info, "language_probability", 0.0) or 0.0)
    except Exception:  # pragma: no cover
        return "en", 0.0
    if lang in ("ur",) and "hi" in supported:
        lang = "hi"
    if lang not in supported:
        picked = _pick_supported_language(info, supported)
        lang = picked or "en"
    return lang, round(prob, 4)


def transcribe_meeting_timed(
    audio: np.ndarray,
    sr: int = 16000,
    language_hint: Optional[str] = None,
    model_size: Optional[str] = None,
    vocabulary: Optional[Iterable[str]] = None,
) -> MeetingTranscript:
    """ONE English transcription pass over a whole meeting, with per-segment timestamps.

    This replaces transcribing each diarized turn separately, which was both the slowest part of the
    meeting analysis (one model invocation per turn, on overlapping sliding windows, so the same
    words were decoded two or three times) and the least accurate (two-second clips give Whisper no
    context and no reliable language). Here the model sees the whole conversation once, and the
    timestamps are used afterwards to attribute each segment to a speaker.
    """
    cfg = get_config()["asr"]
    audio_f32 = np.asarray(audio, dtype=np.float32)
    if audio_f32.size < int(sr * 0.5):
        return MeetingTranscript([], language_hint or "en", 0.0, "", 0.0)

    supported = set(cfg.get("supported_languages", ["en", "hi", "gu"]))
    hint = language_hint if language_hint in supported else None
    vocab_terms = effective_vocabulary(vocabulary)
    prompt = build_vocab_prompt(vocab_terms) if vocab_terms else STANDUP_PROMPT
    hotwords = build_hotwords(vocab_terms) if vocab_terms else None

    wanted = model_size
    if hint in ("hi", "gu"):
        wanted = translate_capable(multilingual_safe(effective_model_size(wanted)))
    model, model_used = get_whisper_model_for(wanted)

    translating = bool(cfg.get("translate_non_english_to_english", True) and hint not in (None, "en"))
    if translating and not can_translate(model_used):
        model, model_used = get_whisper_model_for(translate_capable(model_used))

    common = dict(
        language=hint,
        task="translate" if translating else "transcribe",
        vad_filter=False,
        beam_size=int(cfg.get("meeting_beam_size", 5)),
        best_of=int(cfg.get("meeting_beam_size", 5)),
        temperature=tuple(cfg.get("temperature_fallback", [0.0, 0.2, 0.4, 0.6])),
        condition_on_previous_text=True,
        repetition_penalty=1.12,
        no_repeat_ngram_size=3,
        initial_prompt=prompt,
        compression_ratio_threshold=2.2,
        log_prob_threshold=-1.0,
        no_speech_threshold=0.60,
    )
    if hotwords:
        common["hotwords"] = hotwords

    segs_iter, info = _run_meeting_transcribe(model, audio_f32, common)

    # The audio's real length is the hard boundary for every validation below: a decoder that has
    # lost the thread keeps emitting segments past the end of the file, and those are pure
    # invention — there is no audio there to have transcribed.
    duration = len(audio_f32) / float(sr)
    timed: List[TimedSegment] = []
    lps: List[float] = []
    dropped = 0
    last = None
    for seg in segs_iter:
        text = (seg.text or "").strip()
        nsp = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
        lp = float(getattr(seg, "avg_logprob", 0.0) or 0.0)
        start = float(getattr(seg, "start", 0.0) or 0.0)
        end = float(getattr(seg, "end", 0.0) or 0.0)
        if not text or (nsp > 0.6 and lp < -1.0) or _HALLUCINATIONS.match(text):
            dropped += 1
            continue
        if _same_utterance(text, last):
            dropped += 1  # a repeated line is the decoder looping, not the speaker repeating
            continue
        if start >= duration + 0.5:
            dropped += 1  # beyond the audio entirely
            continue
        end = min(end, duration) if end > start else min(start + 0.5, duration)
        timed.append(TimedSegment(start=min(start, duration), end=end,
                                  text=clean_mixed_english_terms(text)))
        lps.append(lp)
        last = text

    det = (hint or getattr(info, "language", None) or "en").lower()
    if det not in supported:
        det = _pick_supported_language(info, supported) or "en"
    return MeetingTranscript(
        segments=timed,
        detected_language=det,
        language_probability=round(float(getattr(info, "language_probability", 0.0) or 0.0), 4),
        model_used=model_used,
        listen_confidence=_confidence(float(np.mean(lps)) if lps else -5.0),
        dropped_segments=dropped,
    )


def _run_meeting_transcribe(model, audio_f32, common: dict):
    """Use faster-whisper's batched pipeline when available — it decodes independent chunks in
    parallel and is several times faster on CPU for long audio. Falls back to the plain path."""
    batch_size = int(get_config().get("asr", {}).get("meeting_batch_size", 8))
    if batch_size > 1:
        try:
            from faster_whisper import BatchedInferencePipeline
            pipe = BatchedInferencePipeline(model=model)
            # The batched pipeline needs its own VAD to cut the chunks it parallelises over.
            kw = dict(common)
            kw["vad_filter"] = True
            return pipe.transcribe(audio_f32, batch_size=batch_size, **kw)
        except Exception as exc:  # pragma: no cover - depends on faster-whisper build
            logger.info("Batched meeting transcription unavailable (%s); using the single-pass path.", exc)
    return model.transcribe(audio_f32, **common)


def transcribe_to_english(
    audio: np.ndarray,
    sr: int = 16000,
    language_hint: Optional[str] = None,
    model_size: Optional[str] = None,
    vocabulary: Optional[Iterable[str]] = None,
    live_fast: bool = False,
) -> WhisperTranscription:
    """
    Transcribe English, Hindi, or Gujarati speech locally via Faster-Whisper
    and ALWAYS return clean English text (translating Hindi/Gujarati into English).

    v2: `model_size` (tiny|base|small) and `vocabulary` (team names, project keys, admin terms) are
    optional per-request overrides; `asr_context(...)` sets them for nested callers (e.g. diarization)
    and the admin's runtime selection applies otherwise. With no override the behaviour is unchanged.
    Set `live_fast=True` for low-latency streaming chunks (single greedy pass, no retry/noisereduce).
    """
    if len(audio) < int(sr * 0.3):
        return WhisperTranscription("", "en", 0.0, 0.0)

    cfg = get_config()["asr"]
    supported = set(cfg.get("supported_languages", ["en", "hi", "gu"]))
    hint = language_hint if language_hint in supported else None

    # Pick the model: an explicit override wins; streaming chunks fall back to the lighter live model
    # so the 0.35 s cadence keeps up; anything expecting Hindi/Gujarati avoids English-only models.
    wanted = model_size
    if wanted is None and live_fast and (_ASR_REQUEST.get() or {}).get("model") is None:
        wanted = live_model_size()
    if hint in ("hi", "gu"):
        # Hindi/Gujarati always end in a translate pass, so pick a model that can do both and skip
        # loading a second one: multilingual AND translate-capable.
        wanted = translate_capable(multilingual_safe(effective_model_size(wanted)))
    elif hint is None and len(supported) > 1:
        # Auto-detect: the language is unknown yet, so keep the accurate default for the transcribe
        # pass; if it turns out to be hi/gu, the translate pass below swaps in a capable model.
        wanted = multilingual_safe(effective_model_size(wanted))

    model, model_used = get_whisper_model_for(wanted)
    vocab_terms = effective_vocabulary(vocabulary)
    audio_f32 = np.asarray(audio, dtype=np.float32)
    duration_sec = round(len(audio_f32) / float(sr), 2)

    standup_prompt = build_vocab_prompt(vocab_terms) if vocab_terms else STANDUP_PROMPT
    hotwords = build_hotwords(vocab_terms) if vocab_terms else None

    if live_fast:
        audio_f32 = _condition_live_fast_audio(audio_f32, sr)
        direct_translate = bool(cfg.get("translate_non_english_to_english", True) and hint in ("hi", "gu"))
        if direct_translate and not can_translate(model_used):
            # turbo/distil ignore task="translate" and would stream back Devanagari.
            model, model_used = get_whisper_model_for(translate_capable(model_used))
        segs, info = model.transcribe(
            audio_f32,
            language=hint,
            task="translate" if direct_translate else "transcribe",
            vad_filter=False,
            beam_size=1,
            best_of=1,
            temperature=0.0,
            condition_on_previous_text=False,
            repetition_penalty=1.10,
            no_repeat_ngram_size=3,
            initial_prompt=standup_prompt if hint in (None, "en") else None,
            compression_ratio_threshold=2.2,
            log_prob_threshold=-1.05,
            no_speech_threshold=0.58,
            **({"hotwords": hotwords} if hotwords else {}),
        )
        first_pass_text, mean_lp, dropped = _collect(segs)
        second_listen = False
        det_lang = (hint or getattr(info, "language", None) or "en").lower()
        prob = float(getattr(info, "language_probability", 1.0) or 1.0)
        if det_lang in ("ur",) and "hi" in supported:
            det_lang = "hi"
        if not hint and det_lang not in supported:
            picked = _pick_supported_language(info, supported)
            if picked:
                det_lang = picked
        english_text = first_pass_text
        if not direct_translate and cfg.get("translate_non_english_to_english", True) and det_lang != "en" and first_pass_text:
            tr_model = model if can_translate(model_used) else \
                get_whisper_model_for(translate_capable(model_used))[0]
            tr_segs, _ = tr_model.transcribe(
                audio_f32,
                language=det_lang,
                task="translate",
                vad_filter=False,
                beam_size=1,
                best_of=1,
                temperature=0.0,
                condition_on_previous_text=False,
                repetition_penalty=1.10,
                no_repeat_ngram_size=3,
                initial_prompt=standup_prompt,
                log_prob_threshold=-1.05,
                no_speech_threshold=0.58,
                **({"hotwords": hotwords} if hotwords else {}),
            )
            translated, _tr_lp, _tr_dropped = _collect(tr_segs)
            if translated:
                english_text = translated
        english_text = clean_mixed_english_terms(english_text)
        return WhisperTranscription(
            english_text=english_text,
            detected_language=det_lang,
            language_probability=round(prob, 4),
            duration_sec=duration_sec,
            model_used=model_used,
            vocabulary_applied=len(vocab_terms),
            listen_confidence=_confidence(mean_lp),
            second_listen=second_listen,
            dropped_segments=dropped,
        )

    cc = _careful_cfg()
    careful = cc["enabled"]
    if careful:
        audio_f32 = condition_audio_for_asr(audio_f32, sr)
    temps = cc["temperatures"] if careful else 0.0

    # First pass detects language cleanly with beam search, temperature fallback for hard
    # segments ("listen again") and anti-hallucination guards
    segs, info = model.transcribe(
        audio_f32,
        language=hint,
        task="transcribe",
        vad_filter=False,
        beam_size=5,
        best_of=5,
        temperature=temps,
        condition_on_previous_text=True,
        repetition_penalty=1.12,
        no_repeat_ngram_size=3,
        initial_prompt=standup_prompt if hint in (None, "en") else None,
        compression_ratio_threshold=2.2,
        log_prob_threshold=-1.0,
        no_speech_threshold=0.60,
        **({"hotwords": hotwords} if hotwords else {}),
    )
    first_pass_text, mean_lp, dropped = _collect(segs)
    second_listen = False
    if careful and (mean_lp < cc["second_listen_logprob"] or not first_pass_text) and duration_sec >= 1.0:
        # Unsure → listen again more thoroughly (wider beam, more patience) and keep the surer result
        segs2, info2 = model.transcribe(
            audio_f32, language=hint, task="transcribe", vad_filter=False,
            beam_size=cc["second_beam"], best_of=cc["second_beam"], patience=1.5, temperature=temps,
            condition_on_previous_text=False, repetition_penalty=1.12, no_repeat_ngram_size=3,
            initial_prompt=standup_prompt, compression_ratio_threshold=2.2, log_prob_threshold=-1.0,
            no_speech_threshold=0.60, **({"hotwords": hotwords} if hotwords else {}),
        )
        text2, lp2, dropped2 = _collect(segs2)
        if text2 and (lp2 > mean_lp or not first_pass_text):
            first_pass_text, mean_lp, dropped, info = text2, lp2, dropped2, info2
            second_listen = True
    det_lang = (hint or info.language or "en").lower()
    prob = float(getattr(info, "language_probability", 1.0) or 1.0)

    # Map Urdu/Marathi phonetic confusion on short Hindi clips cleanly when Hindi/Gujarati are expected
    if det_lang in ("ur",) and "hi" in supported:
        det_lang = "hi"
    # v2: automatic detection is restricted to the supported set (EN/HI/GU) — e.g. Marathi/Punjabi
    # guesses on code-mixed speech map to the most likely supported language instead.
    if not hint and det_lang not in supported:
        picked = _pick_supported_language(info, supported)
        if picked:
            det_lang = picked

    english_text = first_pass_text
    if cfg.get("translate_non_english_to_english", True) and det_lang != "en":
        # Re-run with Whisper's built-in speech-to-English translation. The default model may be
        # transcription-only (large-v3-turbo), in which case the translate pass is handed to the
        # best translate-capable model so the result is always English.
        tr_model, tr_used = (model, model_used) if can_translate(model_used) else \
            get_whisper_model_for(translate_capable(model_used))
        if tr_used != model_used:
            model_used = f"{model_used}+{tr_used}"
        tr_segs, _ = tr_model.transcribe(
            audio_f32,
            language=det_lang,
            task="translate",
            vad_filter=False,
            beam_size=5,
            best_of=5,
            temperature=temps,
            condition_on_previous_text=True,
            repetition_penalty=1.12,
            no_repeat_ngram_size=3,
            initial_prompt=standup_prompt,
            log_prob_threshold=-1.0,
            no_speech_threshold=0.60,
            **({"hotwords": hotwords} if hotwords else {}),
        )
        translated, _tr_lp, _tr_dropped = _collect(tr_segs)
        if translated:
            english_text = translated

    english_text = clean_mixed_english_terms(english_text)

    return WhisperTranscription(
        english_text=english_text,
        detected_language=det_lang,
        language_probability=round(prob, 4),
        duration_sec=duration_sec,
        model_used=model_used,
        vocabulary_applied=len(vocab_terms),
        listen_confidence=_confidence(mean_lp),
        second_listen=second_listen,
        dropped_segments=dropped,
    )
