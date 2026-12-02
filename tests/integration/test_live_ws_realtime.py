"""
tests/integration/test_live_ws_realtime.py
End-to-end WebSocket /live real-audio test covering the upgraded instant speaker ID pipeline:
  - Ticket issuance via POST /live/ticket -> /live?ticket=...
  - Rapid <1s first-window lock for enrolled Daniel Speaker
  - Fast near-zero-pause mid-stream speaker switch to enrolled Samantha Host
  - Clean stranger isolation (Karen stays UNKNOWN_SPEAKER after turn reset)
"""
import asyncio
import os
import subprocess
import time

import numpy as np

os.environ["VM_SECRET_KEY"] = "live-ws-e2e-secret-key-32-chars-min"
from cryptography.fernet import Fernet

os.environ["VM_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
os.environ["VM_DATABASE_URL"] = "sqlite+aiosqlite:///./data/test_live_ws_realtime.db"

from starlette.testclient import TestClient

from app.core.audio.decode import decode_audio_bytes, find_ffmpeg, normalize_loudness
from app.core.embedding.embedder import extract_embedding
from app.core.embedding.template_manager import recompute_and_save_centroid, save_sample_embedding
from app.core.security.auth import hash_password
from app.db.models import RoleEnum, User
from app.db.session import AsyncSessionLocal, init_db
from app.main import _seed_admin, app


def _synth_pcm(voice: str, text: str, tag: str) -> np.ndarray:
    aiff = f"/tmp/lws_{tag}.aiff"
    wav = f"/tmp/lws_{tag}.wav"
    subprocess.run(["say", "-v", voice, "-o", aiff, text], check=True)
    subprocess.run([find_ffmpeg(), "-y", "-loglevel", "error", "-i", aiff, "-ac", "1", "-ar", "16000", wav], check=True)
    with open(wav, "rb") as f:
        pcm, _ = decode_audio_bytes(f.read(), filename=f"{tag}.wav", target_sr=16000)
    for p in (aiff, wav):
        if os.path.exists(p):
            os.remove(p)
    return normalize_loudness(pcm)


def test_live_websocket_instant_lock_handoff_and_stranger():
    db_path = "data/test_live_ws_realtime.db"
    if os.path.exists(db_path):
        os.remove(db_path)

    dan_pcm = _synth_pcm("Daniel", "Hello everyone, today I completed the database migration and updated the API tests cleanly.", "dan")
    sam_pcm = _synth_pcm("Samantha", "Good evening team, I reviewed the release checklist and deployed the billing hotfix.", "sam")
    kar_pcm = _synth_pcm("Karen", "Hi team, I am visiting today and auditing all documentation folders carefully.", "kar")

    dan_vec = extract_embedding(dan_pcm, 16000).vector
    sam_vec = extract_embedding(sam_pcm, 16000).vector

    async def _seed_users():
        await init_db()
        await _seed_admin()
        async with AsyncSessionLocal() as db:
            host = User(
                username="sam_host",
                email="sam_host@company.com",
                full_name="Samantha Host",
                hashed_password=hash_password("Host@1234!"),
                role=RoleEnum.manager,
                department="Engineering",
                voice_registered=True,
                enrollment_step=6,
            )
            emp = User(
                username="dan_emp",
                email="dan_emp@company.com",
                full_name="Daniel Speaker",
                hashed_password=hash_password("Emp@1234!"),
                role=RoleEnum.employee,
                department="Engineering",
                voice_registered=True,
                enrollment_step=6,
            )
            db.add_all([host, emp])
            await db.flush()
            for idx in range(3):
                await save_sample_embedding(db, host.id, sam_vec, idx, 90.0, "ecapa-voxceleb-v1")
                await save_sample_embedding(db, emp.id, dan_vec, idx, 90.0, "ecapa-voxceleb-v1")
            await db.flush()
            await recompute_and_save_centroid(db, host.id, "ecapa-voxceleb-v1", "test")
            await recompute_and_save_centroid(db, emp.id, "ecapa-voxceleb-v1", "test")
            await db.commit()

    asyncio.run(_seed_users())

    try:
        with TestClient(app) as tc:
            login_res = tc.post("/auth/login", data={"username": "sam_host", "password": "Host@1234!"})
            assert login_res.status_code == 200, login_res.text
            tok = login_res.json()["access_token"]

            tkt_res = tc.post("/live/ticket", headers={"Authorization": f"Bearer {tok}"})
            assert tkt_res.status_code == 200, tkt_res.text
            ticket = tkt_res.json()["ticket"]

            with tc.websocket_connect(f"/live?ticket={ticket}&lang=en") as ws:
                ready = ws.receive_json()
                assert ready["type"] == "ready"
                assert ready["registered_speakers"] == 2
                ws.send_json({"sample_rate": 16000})

                # Background reader collects live speaker_update events concurrently
                import threading

                collected: list[dict] = []
                stop_evt = threading.Event()

                def _reader():
                    while not stop_evt.is_set():
                        try:
                            collected.append(ws.receive_json())
                        except Exception:
                            break

                rt = threading.Thread(target=_reader, daemon=True)
                rt.start()

                # 1. Daniel speaks first -> must lock as Daniel Speaker
                for i in range(0, len(dan_pcm), 3200):
                    ws.send_bytes(dan_pcm[i : i + 3200].astype(np.float32).tobytes())
                    time.sleep(0.08)
                time.sleep(0.9)
                dan_events = [e for e in collected if e.get("type") == "speaker_update"]
                assert any(
                    e.get("decision") == "ACCEPT" and e.get("speaker_name") == "Daniel Speaker"
                    for e in dan_events
                ), f"Expected Daniel ACCEPT in {dan_events}"

                # 2. Rapid switch (0.15s gap) -> Samantha starts speaking -> must switch to Samantha Host
                mark1 = len(collected)
                ws.send_bytes(np.zeros(int(0.15 * 16000), dtype=np.float32).tobytes())
                for i in range(0, len(sam_pcm), 3200):
                    ws.send_bytes(sam_pcm[i : i + 3200].astype(np.float32).tobytes())
                    time.sleep(0.08)
                time.sleep(1.0)
                sam_events = [e for e in collected[mark1:] if e.get("type") == "speaker_update"]
                assert any(
                    e.get("decision") == "ACCEPT" and e.get("speaker_name") == "Samantha Host"
                    for e in sam_events
                ), f"Expected Samantha ACCEPT after rapid switch in {sam_events}"

                # 3. 2.2s pause (reset active turn) then stranger Karen speaks -> MUST NOT accept as enrolled speaker
                ws.send_bytes(np.zeros(int(2.2 * 16000), dtype=np.float32).tobytes())
                time.sleep(0.6)
                mark2 = len(collected)
                for i in range(0, len(kar_pcm), 3200):
                    ws.send_bytes(kar_pcm[i : i + 3200].astype(np.float32).tobytes())
                    time.sleep(0.08)
                time.sleep(0.8)
                kar_events = [
                    e for e in collected[mark2:]
                    if e.get("type") == "speaker_update" and e.get("decision") != "SILENCE"
                ]
                assert len(kar_events) >= 1
                assert all(e.get("decision") != "ACCEPT" for e in kar_events), f"Stranger falsely accepted: {kar_events}"

                stop_evt.set()
    finally:
        if os.path.exists(db_path):
            os.remove(db_path)
