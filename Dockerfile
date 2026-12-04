# ============================================================================
# TaskMeet backend — FastAPI + voice ML (Silero VAD, ECAPA-TDNN, faster-whisper)
# ----------------------------------------------------------------------------
# This is the half of TaskMeet that cannot run on Vercel: torch alone is 635 MB
# against a 250 MB serverless function limit, /live needs a real WebSocket, and
# the standup/security schedulers need an always-on process.
# ============================================================================
FROM python:3.12-slim

# HF_HOME/TORCH_HOME point at the persistent disk rather than the container
# layer, so Silero VAD + ECAPA weights download once instead of every deploy.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/app/data/hf \
    TORCH_HOME=/app/data/torch \
    VM_DATA_DIR=/app/data

# libsndfile1 -> soundfile/librosa decoding; ffmpeg -> audio transcoding.
# curl is used by the container healthcheck.
# espeak-ng -> the phonemizer Kokoro-82M needs for its neural TTS voice.
RUN apt-get update && apt-get install -y --no-install-recommends \
        libsndfile1 \
        ffmpeg \
        curl \
        espeak-ng \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .

# Install CPU-only torch FIRST, from PyTorch's CPU wheel index. Installing it
# from PyPI instead would pull the CUDA build and ~2.5 GB of nvidia-* wheels
# that are useless without a GPU.
RUN pip install --no-cache-dir \
        --index-url https://download.pytorch.org/whl/cpu \
        "torch>=2.2.0" "torchaudio>=2.2.0"

# Remaining deps from PyPI. torch/torchaudio are already satisfied above, so
# pip leaves the CPU builds in place.
RUN grep -viE '^(torch|torchaudio|pytest|pytest-asyncio)([><=~[]|$)' requirements.txt > /tmp/req-prod.txt \
    && pip install --no-cache-dir -r /tmp/req-prod.txt

# Free local neural TTS for the AI meeting host: Kokoro-82M (Apache-2.0) for English and Piper
# (MIT) for Hindi / Gujarati. Both are CPU-only and optional — tts_service falls back to the
# browser's speechSynthesis if either fails to install, so the build never breaks over a voice.
# Piper voices themselves are downloaded at runtime; see config/config.json → tts.piper_voices.
RUN pip install --no-cache-dir "kokoro>=0.9.4" piper-tts || \
    echo "Optional neural TTS unavailable — the browser voice will be used instead."

COPY . .

# Create the unprivileged user the entrypoint will drop to.
RUN chmod +x /app/docker-entrypoint.sh \
    && useradd --create-home --shell /usr/sbin/nologin taskmeet \
    && mkdir -p /app/data/temp /app/data/backups /app/data/hf /app/data/torch /app/logs \
    && chown -R taskmeet:taskmeet /app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=180s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

# The entrypoint runs uvicorn with a single worker: the scheduler loops in
# main.py's lifespan must not run in duplicate, and the ML models are held in
# per-process memory.
ENTRYPOINT ["/app/docker-entrypoint.sh"]
