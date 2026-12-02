"""
scripts/build_cohort.py
Build the AS-Norm / S-Norm impostor cohort matrix from enrolled users in the DB
plus optional local clean speech WAV folders (no internet / paid data).
Usage: python scripts/build_cohort.py [--audio-dir data/cohort/wavs] [--output data/cohort/cohort.npz]
"""
import argparse
import asyncio
import glob
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))


async def build(audio_dir: str | None, output_path: str):
    from app.config.settings import get_config, resolve_path
    from app.core.audio.preprocess import process_audio_bytes
    from app.core.embedding.embedder import extract_embedding, l2_normalize
    from app.core.embedding.template_manager import load_enrolled_templates
    from app.db.session import AsyncSessionLocal, init_db

    cfg = get_config()
    out = resolve_path(output_path or cfg["matching"]["asnorm_cohort_file"])
    os.makedirs(os.path.dirname(out), exist_ok=True)

    vectors: list[np.ndarray] = []

    await init_db()
    async with AsyncSessionLocal() as db:
        templates = await load_enrolled_templates(db)
        for tpl in templates:
            vectors.append(l2_normalize(tpl.centroid))

    if audio_dir and os.path.isdir(audio_dir):
        wavs = glob.glob(os.path.join(audio_dir, "**", "*.wav"), recursive=True)
        for p in wavs:
            with open(p, "rb") as f:
                data = f.read()
            try:
                prep = process_audio_bytes(data, filename=os.path.basename(p), min_speech_seconds=2.0)
                if len(prep.speech_audio) >= 16000:
                    emb = extract_embedding(prep.speech_audio, sr=prep.sample_rate)
                    vectors.append(emb.vector)
            except Exception as exc:
                print(f"Skipping {p}: {exc}")

    if not vectors:
        print("No cohort embeddings found. Enroll users or supply --audio-dir with .wav files.")
        return

    mat = np.stack(vectors, axis=0).astype(np.float32)
    np.savez_compressed(out, embeddings=mat)
    print(f"Saved AS-norm cohort ({mat.shape[0]} embeddings, dim={mat.shape[1]}) -> {out}")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--audio-dir", default=None, help="Optional folder containing .wav files for extra impostor cohort")
    p.add_argument("--output", default=None, help="Output .npz file path")
    args = p.parse_args()
    asyncio.run(build(args.audio_dir, args.output))
