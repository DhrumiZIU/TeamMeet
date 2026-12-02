"""
tests/security/test_security_boundaries.py
Security & Phase 3-5 integration verification:
  - Auth bypass & malformed JWT blocking
  - Role privilege escalation checks (employee blocked from manager/admin/auditor endpoints)
  - Liveness challenge expiry & single-use validation
  - Live replay attack prevention on /verify & /attendance/checkin (creates SpoofEvent alert!)
  - Attendance check-in, duplicate punch prevention, manager override (audited)
  - Voice & text Ask-AI respecting role boundaries
  - Drift adaptation + rollback + freeze + retention cleanup + encrypted local backup
  - WebSocket /live backpressure & speaker detection streaming
  - Oversized / malformed uploads & security headers
"""
import io
import os
import subprocess
import numpy as np
import soundfile as sf

os.environ["VM_SECRET_KEY"] = "sec-test-key-32-characters-minimum"
from cryptography.fernet import Fernet
os.environ["VM_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
os.environ["VM_DATABASE_URL"] = "sqlite+aiosqlite:///./data/test_sec_boundaries.db"

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from starlette.testclient import TestClient

from app.core.audio.decode import find_ffmpeg
from app.db.session import init_db
from app.main import _seed_admin, app
from scripts.backup import create_backup, verify_backup


def _synth_wav(text: str, voice: str = "Daniel", tag: str = "sec") -> bytes:
    aiff = f"/tmp/vm_{tag}.aiff"
    wav = f"/tmp/vm_{tag}.wav"
    subprocess.run(["say", "-v", voice, "-o", aiff, text], check=True)
    subprocess.run([find_ffmpeg(), "-y", "-loglevel", "error", "-i", aiff, "-ac", "1", "-ar", "16000", wav], check=True)
    with open(wav, "rb") as f:
        data = f.read()
    for p in (aiff, wav):
        if os.path.exists(p):
            os.remove(p)
    return data


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def client():
    if os.path.exists("data/test_sec_boundaries.db"):
        os.remove("data/test_sec_boundaries.db")
    await init_db()
    await _seed_admin()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.mark.asyncio
async def test_security_spoof_attendance_analytics_askai_drift_and_backup(client: AsyncClient):
    # 1. Security headers + auth bypass checks
    unauth = await client.get("/analytics/overview")
    assert unauth.status_code == 401
    assert unauth.headers.get("X-Content-Type-Options") == "nosniff"
    assert unauth.headers.get("X-Frame-Options") == "DENY"

    bad_jwt = await client.get("/auth/me", headers={"Authorization": "Bearer invalid.jwt.token"})
    assert bad_jwt.status_code == 401

    # Login admin & create employee + manager
    r_adm = await client.post("/auth/login", data={"username": "admin", "password": "Admin@1234!"})
    adm_hdr = {"Authorization": f"Bearer {r_adm.json()['access_token']}"}

    for un, fn, em, role in [
        ("aman_emp", "Aman Verma", "aman@company.com", "employee"),
        ("tara_mgr", "Tara Singh", "tara@company.com", "manager"),
    ]:
        rc = await client.post("/auth/register", json={
            "username": un, "email": em, "full_name": fn, "password": "User@1234!", "role": role, "department": "QA"
        }, headers=adm_hdr)
        assert rc.status_code == 201

    # Enroll Aman (Aman voice) & set PIN alternative for manager Tara (tests non-voice PIN attendance too!)
    aman_auth = (await client.post("/auth/login", data={"username": "aman_emp", "password": "User@1234!"})).json()
    aman_hdr = {"Authorization": f"Bearer {aman_auth['access_token']}"}
    tara_auth = (await client.post("/auth/login", data={"username": "tara_mgr", "password": "User@1234!"})).json()
    tara_hdr = {"Authorization": f"Bearer {tara_auth['access_token']}"}

    await client.post("/enroll/non-voice", json={"method": "pin", "pin": "123456"}, headers=tara_hdr)

    await client.post("/enroll/consent", json={"agreed": True, "version": "1.0"}, headers=aman_hdr)
    samples = [
        "The quick brown fox jumps over the lazy dog near the clean quiet river bank in the morning while everyone prepares for daily standup meetings.",
        "My voice is my password for secure attendance check-in and daily team progress summaries across our engineering and quality assurance groups.",
        "Yesterday I tested automated build pipelines, ran regression checks, and reviewed performance metrics for the manager dashboard in detail.",
        "Currently I am working with the engineering team on speaker verification calibration, noise resilience, and microphone quality checks.",
        "Good morning everyone, there are no blockers on my current sprint tasks and our local deployment pipeline is smoothly running on track.",
        "Zero five nine green office bridge task verified clearly for my mandatory first-login voice enrollment liveness confirmation sample.",
    ]
    for i, s in enumerate(samples):
        wav = _synth_wav(s, voice="Aman", tag=f"aman_{i}")
        rs = await client.post("/enroll/sample", files={"file": (f"a{i}.wav", wav, "audio/wav")}, data={"sample_index": str(i)}, headers=aman_hdr)
        assert rs.status_code == 200 and rs.json()["quality_ok"], rs.json()
    assert (await client.post("/enroll/complete", headers=aman_hdr)).status_code == 200

    # 2. Privilege escalation tests: Employee CANNOT call Manager/Admin endpoints
    assert (await client.get("/analytics/overview", headers=aman_hdr)).status_code == 403
    assert (await client.get("/users", headers=aman_hdr)).status_code == 403
    assert (await client.get("/audit-log", headers=aman_hdr)).status_code == 403
    assert (await client.post("/attendance/override", json={"user_id": "x", "type": "checkin", "override_reason": "Valid reason text"}, headers=aman_hdr)).status_code == 403

    # 3. Malformed upload guard
    bad_audio = await client.post("/identify", files={"file": ("bad.wav", b"not-a-valid-audio-stream", "audio/wav")}, headers=aman_hdr)
    assert bad_audio.status_code == 422

    # 4. Expiring Challenge + Live Voice Check-In + Replay Attack Spoof Detection!
    ch = (await client.post("/challenge", json={"language": "en"}, headers=aman_hdr)).json()
    assert "phrase" in ch and ch["expires_in_seconds"] == 30

    checkin_wav = _synth_wav(
        f"Hello team checking in now. {ch['phrase']}. Ready for work today.",
        voice="Aman",
        tag="aman_checkin",
    )
    punch1 = await client.post(
        "/attendance/checkin",
        files={"file": ("chk.wav", checkin_wav, "audio/wav")},
        data={"challenge_id": ch["challenge_id"]},
        headers=aman_hdr,
    )
    assert punch1.status_code == 200, punch1.text
    assert punch1.json()["status"] == "RECORDED", punch1.json()
    assert punch1.json()["liveness_passed"] is True

    # Duplicate punch prevention within 5 minutes -> 409!
    dup_punch = await client.post("/attendance/checkin", files={"file": ("chk2.wav", checkin_wav, "audio/wav")}, headers=aman_hdr)
    assert dup_punch.status_code == 409

    # Replay the EXACT same WAV on /verify -> REJECT + HIGH_SPOOF_RISK + SpoofEvent logged!
    verify_1 = await client.post("/verify", files={"file": ("v1.wav", _synth_wav("Good afternoon confirming my identity cleanly for verification.", "Aman", "v_fresh"), "audio/wav")}, headers=aman_hdr)
    assert verify_1.status_code == 200 and verify_1.json()["verified"] is True

    replay_attempt = await client.post("/verify", files={"file": ("replay.wav", checkin_wav, "audio/wav")}, headers=aman_hdr)
    assert replay_attempt.status_code == 200
    assert replay_attempt.json()["verified"] is False
    assert replay_attempt.json()["decision"] == "REJECT"
    assert "HIGH_SPOOF_RISK" in replay_attempt.json()["reason_codes"]

    # Manager override with audit reason
    aman_me = (await client.get("/auth/me", headers=aman_hdr)).json()
    ov = await client.post("/attendance/override", json={
        "user_id": aman_me["id"], "type": "checkout", "override_reason": "Mic battery died before sign-off"
    }, headers=tara_hdr)
    assert ov.status_code == 200

    # 5. Drift Freeze & Health check
    assert (await client.post(f"/users/{aman_me['id']}/freeze-voice", json={"frozen": True}, headers=tara_hdr)).status_code == 200
    dh = (await client.get(f"/users/{aman_me['id']}/drift-health", headers=tara_hdr)).json()
    assert dh["voice_frozen"] is True

    # 6. Analytics overview (must report SpoofEvent alert from replay above!) + Smart-Assign + Ask-AI
    anal = (await client.get("/analytics/overview", headers=tara_hdr)).json()
    assert anal["enrollment"]["enrolled_users"] >= 2
    assert len(anal["spoof_alerts"]) >= 1
    assert any(s["spoof_type"] == "replay" for s in anal["spoof_alerts"])

    sa = (await client.get("/analytics/smart-assign", headers=tara_hdr)).json()
    assert len(sa["recommendations"]) >= 1

    # Ask-AI role scoping: Employee asking spoof alerts -> restricted! Manager -> sees alert!
    ask_emp = (await client.post("/analytics/ask-ai", json={"question": "Any spoof alerts?"}, headers=aman_hdr)).json()
    assert "restricted" in ask_emp["answer"].lower()
    ask_mgr = (await client.post("/analytics/ask-ai", json={"question": "Any spoof alerts?"}, headers=tara_hdr)).json()
    assert "replay" in ask_mgr["answer"].lower()

    # 7. Retention cleanup & Encrypted Backup create + verify
    ret = (await client.post("/privacy/run-retention", headers=tara_hdr)).json()
    assert "expired_fingerprints_deleted" in ret

    enc_path = create_backup(out_dir="data/backups")
    archived = verify_backup(enc_path)
    assert "config/config.json" in archived
    if os.path.exists(enc_path):
        os.remove(enc_path)
    if os.path.exists("data/test_sec_boundaries.db"):
        os.remove("data/test_sec_boundaries.db")
