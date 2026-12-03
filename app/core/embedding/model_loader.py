"""
app/core/embedding/model_loader.py
Thread-safe lazy loaders for free local speech models:
1. SpeechBrain ECAPA-TDNN ('speechbrain/spkrec-ecapa-voxceleb') - primary speaker embedder
2. Optional second SpeechBrain model ('speechbrain/spkrec-xvect-voxceleb') for fusion (off by default)
3. Faster-Whisper ('tiny' / 'base' / 'small') - local CPU ASR + Hindi/Gujarati->English translation
4. Optional dynamic quantization / ONNX export helpers.
"""
import os
import threading
import time
from typing import Optional

from app.core.lazy import lazy_module

# Deferred so that get_model_health() -- which only reads counters -- can be
# imported by the health endpoint without loading ~250 MB of torch.
torch = lazy_module("torch")
torchaudio = lazy_module("torchaudio")

_compat_applied = False


def _ensure_torchaudio_compat() -> None:
    """
    torchaudio >= 2.9 removed list_audio_backends(), which speechbrain 1.x
    probes on import. This ran at module scope before, but hasattr() on the
    lazy proxy would defeat the deferral, so it now runs immediately before
    the first speechbrain import instead.
    """
    global _compat_applied
    if _compat_applied:
        return
    if not hasattr(torchaudio, "list_audio_backends"):
        torchaudio.list_audio_backends = lambda: ["soundfile"]
    _compat_applied = True

from app.config.settings import get_config, resolve_path

_lock = threading.Lock()
_ecapa_model = None
_xvect_model = None
_whisper_model = None
_model_load_stats = {
    "ecapa_loaded": False,
    "ecapa_load_ms": None,
    "xvect_loaded": False,
    "whisper_loaded": False,
    "whisper_load_ms": None,
}


def get_model_health() -> dict:
    """Return loaded status and load latencies for analytics/health endpoints."""
    return dict(_model_load_stats)


if os.name == "nt":
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS", "1")
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")


def _speechbrain_from_hparams_kwargs(source: str, savedir: str, *, os_name: Optional[str] = None) -> dict:
    """Build EncoderClassifier.from_hparams kwargs using file copy on Windows (no symlink privilege needed)."""
    kwargs: dict = {
        "source": source,
        "savedir": savedir,
        "run_opts": {"device": "cpu"},
    }
    if (os_name or os.name) == "nt":
        try:
            from speechbrain.utils.fetching import LocalStrategy
            kwargs["local_strategy"] = LocalStrategy.COPY
        except Exception:
            pass
    return kwargs


def get_ecapa_model():
    """Load SpeechBrain ECAPA-TDNN onto CPU (offline after initial download)."""
    global _ecapa_model
    if _ecapa_model is None:
        with _lock:
            if _ecapa_model is None:
                t0 = time.perf_counter()
                _ensure_torchaudio_compat()
                from speechbrain.inference.speaker import EncoderClassifier

                cfg = get_config()["embedding"]
                source = cfg.get("primary_model", "speechbrain/spkrec-ecapa-voxceleb")
                savedir = os.path.join(resolve_path(cfg.get("cache_dir", "data/models/speechbrain")), "ecapa")
                os.makedirs(savedir, exist_ok=True)

                clf = EncoderClassifier.from_hparams(**_speechbrain_from_hparams_kwargs(source, savedir))
                clf.eval()

                if cfg.get("use_dynamic_quantization", False):
                    try:
                        clf.mods.embedding_model = torch.quantization.quantize_dynamic(
                            clf.mods.embedding_model,
                            {torch.nn.Linear},
                            dtype=torch.qint8,
                        )
                    except Exception:
                        pass

                _ecapa_model = clf
                _model_load_stats["ecapa_loaded"] = True
                _model_load_stats["ecapa_load_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
    return _ecapa_model


def get_fusion_model():
    """Load optional second free SpeechBrain model (x-vector) when fusion is enabled."""
    global _xvect_model
    cfg = get_config()["embedding"]
    if not cfg.get("fusion_enabled", False):
        return None
    if _xvect_model is None:
        with _lock:
            if _xvect_model is None:
                _ensure_torchaudio_compat()
                from speechbrain.inference.speaker import EncoderClassifier

                source = cfg.get("fusion_model", "speechbrain/spkrec-xvect-voxceleb")
                savedir = os.path.join(resolve_path(cfg.get("cache_dir", "data/models/speechbrain")), "xvect")
                os.makedirs(savedir, exist_ok=True)
                clf = EncoderClassifier.from_hparams(**_speechbrain_from_hparams_kwargs(source, savedir))
                clf.eval()
                _xvect_model = clf
                _model_load_stats["xvect_loaded"] = True
    return _xvect_model


def get_whisper_model():
    """Load local Faster-Whisper model (no OpenAI paid API)."""
    global _whisper_model
    if _whisper_model is None:
        with _lock:
            if _whisper_model is None:
                t0 = time.perf_counter()
                from faster_whisper import WhisperModel

                cfg = get_config()["asr"]
                model_size = cfg.get("whisper_model", "base")
                device = cfg.get("whisper_device", "cpu")
                compute_type = cfg.get("whisper_compute_type", "int8")
                dl_root = resolve_path(cfg.get("cache_dir", "data/models/whisper"))
                os.makedirs(dl_root, exist_ok=True)

                _whisper_model = WhisperModel(
                    model_size,
                    device=device,
                    compute_type=compute_type,
                    download_root=dl_root,
                )
                _model_load_stats["whisper_loaded"] = True
                _model_load_stats["whisper_load_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
    return _whisper_model


def export_ecapa_to_onnx(output_path: str) -> str:
    """Optional utility to export ECAPA encoder graph to ONNX format for local inference."""
    clf = get_ecapa_model()
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    dummy_feats = torch.randn(1, 200, 80)  # (batch, frames, n_mels)
    emb_model = clf.mods.embedding_model
    emb_model.eval()
    torch.onnx.export(
        emb_model,
        dummy_feats,
        output_path,
        input_names=["features"],
        output_names=["embedding"],
        dynamic_axes={"features": {1: "frames"}},
        opset_version=14,
    )
    return output_path
