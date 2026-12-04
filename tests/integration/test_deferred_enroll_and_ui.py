"""
tests/integration/test_deferred_enroll_and_ui.py
Verifies Development-branch auth/enrollment & UI guarantees:
  1. Skipping voice on first login uses method='deferred' (no unused 6-digit PIN), keeps voice_registered=False,
     allows dashboard sign-in, and lets the user return to /enroll later to register voice (which clears deferred status).
  2. UI contracts: password eye toggles on create/reset/profile modals, no 6-digit PIN prompt in enroll.html,
     employee enroll CTA hidden once voice_registered=true, and employee Settings Privacy merged into My Profile.
"""
import asyncio
import os
from pathlib import Path
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

os.environ["VM_SECRET_KEY"] = "test-secret-deferred-enroll-32chars"
from cryptography.fernet import Fernet

os.environ["VM_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
os.environ["VM_DATABASE_URL"] = "sqlite+aiosqlite:///./data/test_deferred_enroll.db"

from app.core.audio.decode import find_ffmpeg
from app.main import _seed_admin, app
from app.db.session import engine, init_db


@pytest_asyncio.fixture
async def client():
    db_file = "data/test_deferred_enroll.db"
    if os.path.exists(db_file):
        os.remove(db_file)
    await init_db()
    await _seed_admin()
    async with engine.begin() as conn:
        for t in ("tasks", "task_audit_logs", "meeting_summaries", "voice_samples", "voice_embeddings", "users"):
            try:
                await conn.execute(text(f"DELETE FROM {t}"))
            except Exception:
                pass
    await _seed_admin()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    if os.path.exists(db_file):
        os.remove(db_file)


async def _login(client: AsyncClient, u: str, p: str):
    return await client.post("/auth/login", data={"username": u, "password": p})


def _make_voice_wav(text_phrase: str, out_wav: str):
    import subprocess
    ffmpeg = find_ffmpeg()
    aiff = out_wav + ".aiff"
    subprocess.run(["say", "-v", "Daniel", "-o", aiff, text_phrase], check=True)
    subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", aiff, "-ac", "1", "-ar", "16000", out_wav], check=True)
    with open(out_wav, "rb") as f:
        data = f.read()
    for p in (aiff, out_wav):
        if os.path.exists(p):
            os.remove(p)
    return data


async def test_deferred_voice_skip_then_enroll_later_flow(client: AsyncClient):
    adm_r = await _login(client, "admin", "Admin@1234!")
    assert adm_r.status_code == 200, adm_r.text
    adm_hdr = {"Authorization": f"Bearer {adm_r.json()['access_token']}"}

    reg = await client.post("/auth/register", headers=adm_hdr, json={
        "username": "neha_dev",
        "email": "neha_dev@company.com",
        "full_name": "Neha Verma",
        "password": "User@1234!",
        "role": "employee",
        "department": "Engineering",
    })
    assert reg.status_code in (200, 201), reg.text

    # 1st login: neither voice nor skip configured -> routed to enrollment
    l1 = await _login(client, "neha_dev", "User@1234!")
    assert l1.status_code == 200
    assert l1.json()["voice_registered"] is False
    ehdr = {"Authorization": f"Bearer {l1.json()['access_token']}"}

    # Skip without 6-digit PIN via method='deferred'
    skip = await client.post("/enroll/non-voice", headers=ehdr, json={"method": "deferred"})
    assert skip.status_code == 200, skip.text
    assert skip.json()["voice_registered"] is False

    # 2nd login: dashboard access allowed while /auth/me accurately shows voice_registered=False
    l2 = await _login(client, "neha_dev", "User@1234!")
    assert l2.status_code == 200
    assert l2.json()["voice_registered"] is True
    ehdr2 = {"Authorization": f"Bearer {l2.json()['access_token']}"}
    me_skip = await client.get("/auth/me", headers=ehdr2)
    assert me_skip.status_code == 200
    assert me_skip.json()["voice_registered"] is False
    assert me_skip.json()["non_voice_method"] == "deferred"

    # Employee later opens enrollment and completes 6 real samples
    c = await client.post("/enroll/consent", headers=ehdr2, json={"agreed": True})
    assert c.status_code == 200

    sentences = [
        "The quick brown fox jumps over the lazy dog near the river bank, and the clear morning air helps me speak every word distinctly for my voice profile.",
        "My voice is my password. I am recording this clear sample today so the employee management system can verify my identity accurately and securely.",
        "TaskMeet keeps all employee voice profiles stored locally inside our organization, protecting personal privacy while making daily work tracking effortless.",
        "Engineering standups require accurate speech recognition across noisy offices, so speaking steadily at a natural pace gives the best biometric result.",
        "Voice verification helps keep workplace reporting accurate and makes team task management smooth, fast, and transparent for managers and employees.",
        "Seven four two green morning task verified for my enrollment liveness confirmation, repeating numbers three nine five eight one zero carefully.",
    ]
    for idx, sent in enumerate(sentences):
        wav = _make_voice_wav(sent, f"/tmp/neha_s{idx}.wav")
        up = await client.post(
            "/enroll/sample",
            headers=ehdr2,
            data={"sample_index": str(idx)},
            files={"file": (f"s{idx}.wav", wav, "audio/wav")},
        )
        assert up.status_code == 200, f"Sample {idx} failed: {up.text}"
        assert up.json()["quality_ok"] is True, up.json()

    comp = await client.post("/enroll/complete", headers=ehdr2)
    assert comp.status_code == 200, comp.text
    assert comp.json()["voice_registered"] is True

    me_done = await client.get("/auth/me", headers=ehdr2)
    assert me_done.status_code == 200
    assert me_done.json()["voice_registered"] is True
    assert me_done.json()["non_voice_method"] is None


def test_ui_dev_requirements_eye_pin_enroll_and_profile_privacy():
    root = Path(".")
    adm = (root / "frontend/pages/admin.html").read_text()
    mgr = (root / "frontend/pages/manager.html").read_text()
    dash = (root / "frontend/pages/dashboard.html").read_text()
    enroll = (root / "frontend/pages/enroll.html").read_text()
    prof = (root / "frontend/js/profile_settings.js").read_text()
    shell = (root / "frontend/js/shell.js").read_text()

    # Password eye toggle on user creation & password forms
    assert adm.count("tmTogglePwEye") >= 2
    assert mgr.count("tmTogglePwEye") >= 2
    assert prof.count("tmTogglePwEye") >= 4
    assert 'id="nu-pw"' in adm and 'id="eu-pw"' in adm

    # Unused 6-digit PIN removed from enroll UI and Profile; deferred skip + revisit allowed
    assert "skipVoiceForNow" in enroll
    assert "phase-nonvoice" not in enroll and "nv-pin" not in enroll
    assert "if (currentUser.voice_registered) {" in enroll
    assert "currentUser.non_voice_method" not in enroll
    assert "Backup Security PIN" not in prof

    # Enroll Voice CTA present only while !voice_registered and hidden when enrolled
    assert "if (!user.voice_registered)" in dash
    assert "ov-enroll-voice-btn" in dash
    assert "prof-enroll-voice-btn" in prof and "voice-card-enroll-btn" in prof

    # Employees now get a Settings section: it holds the privacy controls (moved
    # off the dashboard profile view) and the permanent way back into the guide.
    assert 'id="nav-settings"' in dash
    assert 'id="section-settings"' in dash
    assert 'renderSettingsView("section-settings"' in dash
    assert "_privacyCardHtml" in prof
    assert "Privacy &amp; Your Data" in prof
    # The privacy copy is no longer rendered inside the dashboard profile view;
    # the Download My Data control still ships with it, in Settings.
    profile_view = prof.split("function renderProfileView")[1].split("function ")[0]
    assert "_privacyCardHtml" not in profile_view
    assert "vmExportPrivacyJson" in prof
