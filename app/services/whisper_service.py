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

ASR_MODEL_CHOICES = ("tiny", "base", "small")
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


def model_installed(size: str) -> bool:
    """True when the CTranslate2 weights for `size` are already in the local cache (no download needed)."""
    cache_dir = resolve_path(get_config().get("asr", {}).get("cache_dir", "data/models/whisper"))
    snap = os.path.join(cache_dir, f"models--Systran--faster-whisper-{size}", "snapshots")
    if not os.path.isdir(snap):
        return False
    for root, _dirs, files in os.walk(snap):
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


def build_hotwords(vocabulary: Iterable[str], max_chars: int = 240) -> Optional[str]:
    terms = _clean_vocab(vocabulary)
    out = ""
    for t in terms:
        nxt = (out + " " + t) if out else t
        if len(nxt) > max_chars:
            break
        out = nxt
    return out or None


def get_whisper_model_for(size: Optional[str] = None):
    """
    Lazy-load + cache one Faster-Whisper model per size (CPU, int8 by default). The configured default
    size reuses the shared loader in model_loader. Never downloads unless asr.allow_model_download is
    true (offline-first): a size that is not installed falls back to the configured default.
    Returns (model, size_used).
    """
    size = effective_model_size(size)
    default = default_model_size()
    if size == default:
        return get_whisper_model(), default
    cached = _MODEL_CACHE.get(size)
    if cached is not None:
        return cached, size
    cfg = get_config().get("asr", {})
    allow_download = bool(cfg.get("allow_model_download", False))
    if not allow_download and not model_installed(size):
        _MODEL_FAILURES[size] = "not installed locally"
        return get_whisper_model(), default
    with _MODEL_LOCK:
        cached = _MODEL_CACHE.get(size)
        if cached is not None:
            return cached, size
        try:
            from faster_whisper import WhisperModel
            t0 = time.perf_counter()
            dl_root = resolve_path(cfg.get("cache_dir", "data/models/whisper"))
            os.makedirs(dl_root, exist_ok=True)
            model = WhisperModel(
                size,
                device=cfg.get("whisper_device", "cpu"),
                compute_type=cfg.get("whisper_compute_type", "int8"),
                download_root=dl_root,
                local_files_only=not allow_download,
            )
            _MODEL_CACHE[size] = model
            _MODEL_LOAD_MS[size] = round((time.perf_counter() - t0) * 1000.0, 1)
            _MODEL_FAILURES.pop(size, None)
            return model, size
        except Exception as exc:  # pragma: no cover - depends on local model files
            logger.warning("Whisper model '%s' unavailable (%s); falling back to '%s'.", size, exc, default)
            _MODEL_FAILURES[size] = str(exc)[:200]
            return get_whisper_model(), default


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

    model, model_used = get_whisper_model_for(model_size)
    vocab_terms = effective_vocabulary(vocabulary)
    audio_f32 = np.asarray(audio, dtype=np.float32)
    duration_sec = round(len(audio_f32) / float(sr), 2)

    standup_prompt = build_vocab_prompt(vocab_terms) if vocab_terms else STANDUP_PROMPT
    hotwords = build_hotwords(vocab_terms) if vocab_terms else None

    if live_fast:
        audio_f32 = _condition_live_fast_audio(audio_f32, sr)
        direct_translate = bool(cfg.get("translate_non_english_to_english", True) and hint in ("hi", "gu"))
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
            tr_segs, _ = model.transcribe(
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
        # Re-run with Whisper's built-in speech-to-English translation
        tr_segs, _ = model.transcribe(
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
