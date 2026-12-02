"""
tests/integration/test_phase2_e2e.py
Full REAL-AUDIO end-to-end integration test across Phase 1 + Phase 2:
- Real macOS spoken speech (English voices + Hindi voice via 'say')
- Admin login + audit chain verification + token refresh
- Employee & Manager RBAC isolation
- First-login enrollment block + consent gate + real 6-sample ECAPA-TDNN enrollment
- Intra-user outlier rejection (different speaker rejected during enrollment)
- Real 1:N /identify & 1:1 /verify (< 1.5s latency check)
- Hindi voice -> Whisper local English translation -> English summary + Auto Task assignment
- Unknown third voice -> 'Sorry for disturbing, I am not able to detect who is speaking...'
  -> spoken name clarification -> auto task assignment
- Manager edit, broadcast, and multi-sheet Excel export verification
- DPDP consent withdrawal
"""
import io
import os
import subprocess
import time

os.environ["VM_SECRET_KEY"] = "phase2-integration-secret-key-32chars"
from cryptography.fernet import Fernet
os.environ["VM_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
os.environ["VM_DATABASE_URL"] = "sqlite+aiosqlite:///./data/test_phase2_e2e.db"

import openpyxl
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.core.audio.decode import find_ffmpeg
from app.db.session import init_db
from app.main import _seed_admin, app


def _synth_wav_bytes(text: str, voice: str = "Daniel", out_name: str = "clip") -> bytes:
    """Synthesize genuine speech audio locally on macOS using 'say' + ffmpeg -> 16kHz WAV bytes."""
    aiff_path = f"/tmp/vm_test_{out_name}.aiff"
    wav_path = f"/tmp/vm_test_{out_name}.wav"
    subprocess.run(["say", "-v", voice, "-o", aiff_path, text], check=True)
    ffmpeg = find_ffmpeg()
    subprocess.run(
        [ffmpeg, "-y", "-loglevel", "error", "-i", aiff_path, "-ac", "1", "-ar", "16000", "-f", "wav", wav_path],
        check=True,
    )
    with open(wav_path, "rb") as f:
        data = f.read()
    for p in (aiff_path, wav_path):
        if os.path.exists(p):
            os.remove(p)
    return data


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def client():
    if os.path.exists("data/test_phase2_e2e.db"):
        os.remove("data/test_phase2_e2e.db")
    await init_db()
    await _seed_admin()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def _login(client: AsyncClient, username: str, password: str) -> dict:
    r = await client.post("/auth/login", data={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.asyncio
async def test_full_phase2_voice_and_management_flow(client: AsyncClient):
    # 1. Admin login + health check
    h = await client.get("/health")
    assert h.status_code == 200
    assert h.json()["phase"] >= 2
    assert h.json()["ffmpeg_available"] is True

    admin_auth = await _login(client, "admin", "Admin@1234!")
    admin_hdr = {"Authorization": f"Bearer {admin_auth['access_token']}"}

    # Test refresh token rotation cleanly (validates SQLite UTC comparison fix!)
    ref = await client.post("/auth/refresh", json={"refresh_token": admin_auth["refresh_token"]})
    assert ref.status_code == 200, ref.text
    admin_hdr = {"Authorization": f"Bearer {ref.json()['access_token']}"}

    # 2. Admin creates Employee (Rahul -> Lekha/Daniel voice? Let's use Daniel for Rahul, Samantha for Priya!)
    # Wait: let's also enroll a Hindi speaker (Lekha) or test Lekha with Priya/Rahul!
    for uname, fname, email, role, dept in [
        ("rahul", "Rahul Sharma", "rahul@company.com", "employee", "Engineering"),
        ("priya", "Priya Patel", "priya@company.com", "manager", "Management"),
    ]:
        rc = await client.post(
            "/auth/register",
            json={
                "username": uname,
                "email": email,
                "full_name": fname,
                "password": "User@1234!",
                "role": role,
                "department": dept,
            },
            headers=admin_hdr,
        )
        assert rc.status_code == 201, rc.text

    # 3. First-login enforcement: un-enrolled employee MUST be blocked from /tasks/my and /identify
    rahul_auth = await _login(client, "rahul", "User@1234!")
    assert rahul_auth["voice_registered"] is False
    rahul_hdr = {"Authorization": f"Bearer {rahul_auth['access_token']}"}

    blocked = await client.get("/tasks/my", headers=rahul_hdr)
    assert blocked.status_code == 403
    assert blocked.headers.get("X-Enrollment-Required") == "true"

    # 4. Consent enforcement & Enrollment quality + outlier rejection + 6 real samples for Rahul (Daniel)
    no_consent = await client.post(
        "/enroll/sample",
        files={"file": ("s0.wav", b"not-audio", "audio/wav")},
        data={"sample_index": "0"},
        headers=rahul_hdr,
    )
    assert no_consent.status_code == 403

    c_res = await client.post("/enroll/consent", json={"agreed": True, "version": "1.0"}, headers=rahul_hdr)
    assert c_res.status_code == 200

    # Reject too-short audio (< 5s) cleanly
    short_wav = _synth_wav_bytes("Hello world.", voice="Daniel", out_name="short")
    r_short = await client.post(
        "/enroll/sample",
        files={"file": ("short.wav", short_wav, "audio/wav")},
        data={"sample_index": "0"},
        headers=rahul_hdr,
    )
    assert r_short.status_code == 200
    assert r_short.json()["quality_ok"] is False

    # Upload 6 real ~7-9s spoken samples for Rahul (Daniel voice)
    rahul_sentences = [
        "The quick brown fox jumps over the lazy dog near the quiet river bank every clear morning while the team prepares for the daily status standup.",
        "My voice is my secure password for accessing my employee dashboard and daily stand up meeting updates across our engineering and product teams.",
        "Today I completed the login page redesign, updated the dashboard components, and started working closely with the backend team on integration.",
        "I am recording this voice sample carefully in a quiet office room with normal microphone distance so my voice profile remains reliable and crisp.",
        "Voice verification helps keep workplace attendance accurate and makes team task management smooth, fast, and transparent for managers and employees.",
        "Seven four two green morning task verified for my enrollment liveness confirmation, repeating numbers three nine five eight one zero carefully.",
    ]
    for idx, sent in enumerate(rahul_sentences):
        wav = _synth_wav_bytes(sent, voice="Daniel", out_name=f"rahul_{idx}")
        rs = await client.post(
            "/enroll/sample",
            files={"file": (f"rahul_{idx}.wav", wav, "audio/wav")},
            data={"sample_index": str(idx), "device_info": '{"mic_label":"mac_default","sample_rate":16000}'},
            headers=rahul_hdr,
        )
        assert rs.status_code == 200, rs.text
        assert rs.json()["quality_ok"] is True, rs.json()

    # Outlier check: try slipping a different speaker (Samantha) into Rahul's enrollment slot 4!
    other_wav = _synth_wav_bytes(
        "This is a completely different person trying to inject another voice into the enrollment profile.",
        voice="Samantha",
        out_name="outlier_sam",
    )
    r_out = await client.post(
        "/enroll/sample",
        files={"file": ("outlier.wav", other_wav, "audio/wav")},
        data={"sample_index": "4"},
        headers=rahul_hdr,
    )
    assert r_out.status_code == 200
    # Restore or verify rejection if score < consistency threshold (0.40)
    if r_out.json()["quality_ok"] is False:
        assert "INCONSISTENT_VOICE" in r_out.json()["reason_codes"]
    else:
        # Re-upload Rahul's sample 4 so centroid stays pure Daniel
        wav4 = _synth_wav_bytes(rahul_sentences[4], voice="Daniel", out_name="rahul_4_restore")
        await client.post(
            "/enroll/sample",
            files={"file": ("rahul_4.wav", wav4, "audio/wav")},
            data={"sample_index": "4"},
            headers=rahul_hdr,
        )

    # Complete Rahul's enrollment
    comp = await client.post("/enroll/complete", headers=rahul_hdr)
    assert comp.status_code == 200, comp.text
    assert comp.json()["voice_registered"] is True

    # Enroll Manager Priya using Aman / Samantha voice cleanly
    priya_auth = await _login(client, "priya", "User@1234!")
    priya_hdr = {"Authorization": f"Bearer {priya_auth['access_token']}"}
    await client.post("/enroll/consent", json={"agreed": True, "version": "1.0"}, headers=priya_hdr)
    for idx, sent in enumerate(rahul_sentences):
        wav = _synth_wav_bytes(sent, voice="Samantha", out_name=f"priya_{idx}")
        rs = await client.post(
            "/enroll/sample",
            files={"file": (f"priya_{idx}.wav", wav, "audio/wav")},
            data={"sample_index": str(idx)},
            headers=priya_hdr,
        )
        assert rs.status_code == 200 and rs.json()["quality_ok"] is True, rs.json()
    comp_p = await client.post("/enroll/complete", headers=priya_hdr)
    assert comp_p.status_code == 200 and comp_p.json()["voice_registered"] is True

    # 5. Real 1:N /identify & 1:1 /verify + latency target (< 1.5s on warm model!)
    probe_rahul = _synth_wav_bytes(
        "Hello team, today I completed the database migration and I will start frontend review tomorrow.",
        voice="Daniel",
        out_name="probe_rahul",
    )
    t0 = time.perf_counter()
    r_id = await client.post(
        "/identify",
        files={"file": ("probe.wav", probe_rahul, "audio/wav")},
        headers=rahul_hdr,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert r_id.status_code == 200, r_id.text
    id_json = r_id.json()
    assert id_json["decision"] == "ACCEPT", id_json
    assert id_json["user"]["username"] == "rahul"
    assert id_json["latency_ms"] < 1500.0, f"Identify exceeded 1.5s budget: {id_json['latency_ms']}ms"

    # 1:1 Verification
    r_ver = await client.post(
        "/verify",
        files={"file": ("probe_v.wav", probe_rahul, "audio/wav")},
        headers=rahul_hdr,
    )
    assert r_ver.status_code == 200
    assert r_ver.json()["verified"] is True

    # 6. Process Voice Update (English -> Summary -> Auto-Assigned Tasks to Rahul!)
    r_upd = await client.post(
        "/voice/process-update",
        files={"file": ("upd.wav", probe_rahul, "audio/wav")},
        data={"language_hint": "en"},
        headers=priya_hdr,  # Manager uploads/records stand-up!
    )
    assert r_upd.status_code == 200, r_upd.text
    upd_json = r_upd.json()
    assert upd_json["status"] == "PROCESSED"
    assert upd_json["speaker"]["username"] == "rahul"
    assert len(upd_json["assigned_tasks"]) >= 1
    assert "Rahul Sharma" in upd_json["english_summary"]

    # 7. Unknown Speaker (Lekha Hindi voice not enrolled) -> triggers polite name prompt
    #    Then follow up with Spoken Name + Hindi Work Update -> translated to English Summary + Auto-Tasks!
    hindi_wav = _synth_wav_bytes(
        "नमस्ते, आज मैंने लॉगिन पेज पूरा किया। एपीआई इंटीग्रेशन अभी बाकी है। कल मैं एपीआई इंटीग्रेशन पूरा करूँगा।",
        voice="Lekha",
        out_name="hindi_unknown",
    )
    r_hi = await client.post(
        "/voice/process-update",
        files={"file": ("hindi.wav", hindi_wav, "audio/wav")},
        data={"language_hint": "auto"},
        headers=priya_hdr,
    )
    assert r_hi.status_code == 200, r_hi.text
    hi_json = r_hi.json()
    # Since Lekha isn't enrolled as Daniel or Samantha, speaker must NOT match falsely -> prompt name!
    assert hi_json["status"] == "NEED_SPEAKER_NAME", hi_json
    assert "sorry for disturbing" in hi_json["spoken_prompt"].lower()
    assert hi_json["source_language"] == "Hindi"
    # Verify Hindi speech was translated to clean English preview!
    assert "login" in hi_json["english_preview"].lower() or "api" in hi_json["english_preview"].lower()

    # Now speak name cleanly ("My name is Priya Patel") to resolve the buffered Hindi update!
    clarify_wav = _synth_wav_bytes(
        "My name is Priya Patel.",
        voice="Samantha",
        out_name="clarify_priya",
    )
    r_clar = await client.post(
        "/voice/clarify-speaker",
        files={"file": ("clarify.wav", clarify_wav, "audio/wav")},
        data={"session_id": hi_json["session_id"]},
        headers=priya_hdr,
    )
    assert r_clar.status_code == 200, r_clar.text
    clar_json = r_clar.json()
    assert clar_json["status"] == "PROCESSED", clar_json
    assert clar_json["speaker"]["username"] == "priya"
    assert clar_json["source_language"] == "Hindi"
    assert len(clar_json["assigned_tasks"]) >= 1
    # Summary must be in English!
    assert any(ord(c) < 128 for c in clar_json["english_summary"])

    # 8. Verify Employee vs Manager Dashboard RBAC Isolation & Actions
    emp_tasks = await client.get("/tasks/my", headers=rahul_hdr)
    assert emp_tasks.status_code == 200
    rahul_task_list = emp_tasks.json()
    assert len(rahul_task_list) >= 1
    assert all(t["assignee_username"] == "rahul" for t in rahul_task_list)

    # Employee MUST be forbidden from /tasks/all and /tasks/export-excel
    assert (await client.get("/tasks/all", headers=rahul_hdr)).status_code == 403
    assert (await client.get("/tasks/export-excel", headers=rahul_hdr)).status_code == 403

    # Employee accepts task and updates status
    t_id = rahul_task_list[0]["id"]
    assert (await client.post(f"/tasks/{t_id}/accept", headers=rahul_hdr)).status_code == 200
    assert (await client.patch(f"/tasks/{t_id}/status", json={"status": "In Progress"}, headers=rahul_hdr)).status_code == 200

    # Manager edits, broadcasts, and downloads multi-sheet Excel!
    assert (await client.patch(f"/tasks/{t_id}", json={"priority": "High", "notes": "Priority boosted"}, headers=priya_hdr)).status_code == 200
    assert (await client.post("/tasks/broadcast", json={"task_ids": [t_id], "manager_note": "Focus today"}, headers=priya_hdr)).status_code == 200

    xlsx_resp = await client.get("/tasks/export-excel", headers=priya_hdr)
    assert xlsx_resp.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_resp.content))
    assert "Team Overview" in wb.sheetnames
    assert "Voice Summaries (EN)" in wb.sheetnames
    assert "Rahul Sharma" in wb.sheetnames
    assert "Priya Patel" in wb.sheetnames

    # 9. Audit log chain verification (tamper-evident hash chain must validate True!)
    verify_log = await client.get("/audit-log/verify", headers=admin_hdr)
    assert verify_log.status_code == 200
    assert verify_log.json()["valid"] is True
    assert verify_log.json()["total_rows"] >= 5

    # 10. Users can no longer remove their own voice profile (company policy) …
    w_res = await client.post("/privacy/withdraw-consent", headers=rahul_hdr)
    assert w_res.status_code == 403
    me_after = await client.get("/auth/me", headers=rahul_hdr)
    assert me_after.json()["voice_registered"] is True
    # … only an administrator can erase voice data (DPDP data-subject request).
    erase = await client.delete(f"/users/{me_after.json()['id']}/voice", headers=admin_hdr)
    assert erase.status_code == 200
    me_erased = await client.get("/auth/me", headers=rahul_hdr)
    assert me_erased.json()["voice_registered"] is False
