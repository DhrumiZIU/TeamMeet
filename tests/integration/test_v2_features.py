"""
tests/integration/test_v2_features.py
Isolated end-to-end integration test suite for all Copy_app v2 features:
  - All HTML pages return 200, contain zero Jira references, and legacy pages stay clean
  - Auth /auth/policy, /auth/sessions, /auth/step-up
  - Security Center (/admin/security/overview, /audit/verify, /rbac-matrix, /consent-policies, /incidents)
  - Admin Ops (/admin/ops/health, /flags, encrypted backups + verify + staging restore + DSR export)
  - Voice Lab (/voice-admin/asr, /voice-admin/quality-check, /voice-admin/drift)
  - Local Workspace (/workspace/projects, sprints, issues, transition, burndown, JQL validate, no Jira route)
  - Meetings Review (mixed EN/HI/GU + greetings filtered cleanly, edit/accept/reject/finalize, PDF/XLSX export)
  - My Work (/mywork/summary, /mywork/focus, timer start/stop, leave preview + request, OKR goals)
  - Live WebSocket ticket issuance (POST /live/ticket)
"""
import io
import math
import os
import struct
import time
import wave
from datetime import date, timedelta

os.environ["VM_SECRET_KEY"] = "v2-features-test-secret-key-32chars"
from cryptography.fernet import Fernet

os.environ["VM_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
os.environ["VM_DATABASE_URL"] = "sqlite+aiosqlite:///./data/test_v2_features.db"

import openpyxl
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.db.session import init_db
from app.main import _seed_admin, app


def _make_speech_like_wav(duration_sec: float = 2.0, sr: int = 16000) -> bytes:
    """Create a synthetic speech-band WAV clip purely in Python (no external tools required)."""
    buf = io.BytesIO()
    n_samples = int(duration_sec * sr)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        frames = bytearray()
        for i in range(n_samples):
            t = i / sr
            # Modulated fundamental + harmonics with slight pause mid-clip for natural SNR contrast
            env = 0.05 if 0.9 < t < 1.1 else 0.35
            val = env * (
                0.6 * math.sin(2 * math.pi * 165.0 * t)
                + 0.3 * math.sin(2 * math.pi * 330.0 * t)
                + 0.1 * math.sin(2 * math.pi * 660.0 * t)
            )
            sample = max(-32767, min(32767, int(val * 32767)))
            frames.extend(struct.pack("<h", sample))
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def _next_weekday(d: date) -> date:
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def client():
    if os.path.exists("data/test_v2_features.db"):
        os.remove("data/test_v2_features.db")
    await init_db()
    await _seed_admin()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    if os.path.exists("data/test_v2_features.db"):
        os.remove("data/test_v2_features.db")


async def _login(client: AsyncClient, username: str, password: str) -> dict:
    r = await client.post("/auth/login", data={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return r.json()


def _hdr(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_frontend_pages_and_auth_v2(client: AsyncClient):
    pages = [
        "/",
        "/pages/enroll.html",
        "/pages/dashboard.html",
        "/pages/manager.html",
        "/pages/admin.html",
        "/pages/mywork.html",
        "/pages/workspace.html",
        "/pages/meetings.html",
        "/pages/voice-lab.html",
        "/pages/security.html",
    ]
    for path in pages:
        res = await client.get(path)
        assert res.status_code == 200, f"{path} returned {res.status_code}"
        body = res.text.lower()
        assert "jira" not in body, f"Unexpected Jira reference found in {path}"
        if path in ("/pages/dashboard.html", "/pages/manager.html", "/pages/admin.html"):
            assert "attendance" not in body, f"Unexpected attendance term in {path}"

    # Auth policy + Admin login + Sessions + Step-Up
    pol = await client.get("/auth/policy")
    assert pol.status_code == 200
    assert pol.json()["password_min_length"] >= 8

    adm = await _login(client, "admin", "Admin@1234!")
    adm_tok = adm["access_token"]

    sess = await client.get("/auth/sessions", headers=_hdr(adm_tok))
    assert sess.status_code == 200
    assert len(sess.json()["items"]) >= 1

    su = await client.post(
        "/auth/step-up",
        headers=_hdr(adm_tok),
        json={"method": "password", "code": "Admin@1234!"},
    )
    assert su.status_code == 200, su.text
    assert su.json()["access_token"]


@pytest.mark.asyncio
async def test_security_center_and_admin_ops(client: AsyncClient):
    adm = await _login(client, "admin", "Admin@1234!")
    adm_tok = (
        await client.post(
            "/auth/step-up",
            headers=_hdr(adm["access_token"]),
            json={"method": "password", "code": "Admin@1234!"},
        )
    ).json()["access_token"]

    # Register supervisor & employee for org-scoped tests
    mgr_reg = await client.post(
        "/auth/register",
        headers=_hdr(adm_tok),
        json={
            "username": "v2_manager",
            "email": "v2_manager@company.com",
            "full_name": "Harsh Manager",
            "password": "Manager@1234!",
            "role": "manager",
            "department": "Engineering",
        },
    )
    assert mgr_reg.status_code == 201, mgr_reg.text

    emp_reg = await client.post(
        "/auth/register",
        headers=_hdr(adm_tok),
        json={
            "username": "v2_emp",
            "email": "v2_emp@company.com",
            "full_name": "Katha Patel",
            "password": "Employee@1234!",
            "role": "employee",
            "department": "Engineering",
        },
    )
    assert emp_reg.status_code == 201, emp_reg.text
    emp_id = emp_reg.json()["id"]

    # Complete enrollment (PIN non-voice option) for v2_manager & v2_emp
    for uname, pw in (("v2_manager", "Manager@1234!"), ("v2_emp", "Employee@1234!")):
        tok = (await _login(client, uname, pw))["access_token"]
        nv = await client.post("/enroll/non-voice", headers=_hdr(tok), json={"method": "pin", "pin": "123456"})
        assert nv.status_code == 200, nv.text

    # Security Center
    ov = await client.get("/admin/security/overview", headers=_hdr(adm_tok))
    assert ov.status_code == 200
    assert "active_sessions" in ov.json()

    av = await client.post("/admin/security/audit/verify", headers=_hdr(adm_tok))
    assert av.status_code == 200
    assert av.json()["valid"] is True

    rbac = await client.get("/admin/security/rbac-matrix", headers=_hdr(adm_tok))
    assert rbac.status_code == 200
    assert len(rbac.json()["items"]) > 20

    cp_list = await client.get("/admin/security/consent-policies", headers=_hdr(adm_tok))
    assert cp_list.status_code == 200

    inc_create = await client.post(
        "/admin/security/incidents",
        headers=_hdr(adm_tok),
        json={
            "title": "Test DPDP drill incident",
            "description": "Routine tabletop incident response test.",
            "severity": "low",
            "affected_users": 0,
            "data_categories": ["audit"],
        },
    )
    assert inc_create.status_code == 201, inc_create.text
    inc_id = inc_create.json()["id"]
    inc_list = await client.get("/admin/security/incidents", headers=_hdr(adm_tok))
    assert any(i["id"] == inc_id for i in inc_list.json()["items"])

    # Admin Ops: Health + Feature Flags
    hl = await client.get("/admin/ops/health", headers=_hdr(adm_tok))
    assert hl.status_code == 200
    assert "database" in hl.json() and "audit_chain" in hl.json()

    fl = await client.get("/admin/ops/flags", headers=_hdr(adm_tok))
    assert fl.status_code == 200
    assert any(i["key"] == "leave_self_service" for i in fl.json()["items"])

    # Encrypted Backup -> Verify -> Restore-to-Staging -> DSR Export
    bk = await client.post("/admin/ops/backups", headers=_hdr(adm_tok))
    assert bk.status_code == 201, bk.text
    bk_name = bk.json()["name"]

    vr = await client.post(f"/admin/ops/backups/{bk_name}/verify", headers=_hdr(adm_tok))
    assert vr.status_code == 200
    assert vr.json()["ok"] is True

    st = await client.post(f"/admin/ops/backups/{bk_name}/restore", headers=_hdr(adm_tok))
    assert st.status_code == 200, st.text
    assert st.json()["live_database_modified"] is False

    rst_list = await client.get("/admin/ops/restores", headers=_hdr(adm_tok))
    assert rst_list.status_code == 200
    assert len(rst_list.json()["items"]) >= 1

    dsr = await client.get(f"/admin/ops/dsr/{emp_id}/export", headers=_hdr(adm_tok))
    assert dsr.status_code == 200
    assert dsr.json()["user"]["username"] == "v2_emp"


@pytest.mark.asyncio
async def test_voice_lab_and_live_ticket(client: AsyncClient):
    adm = await _login(client, "admin", "Admin@1234!")
    mgr = await _login(client, "v2_manager", "Manager@1234!")

    asr = await client.get("/voice-admin/asr", headers=_hdr(adm["access_token"]))
    assert asr.status_code == 200
    assert "status" in asr.json() and "effective_vocabulary" in asr.json()

    drift = await client.get("/voice-admin/drift", headers=_hdr(adm["access_token"]))
    assert drift.status_code == 200

    wav_bytes = _make_speech_like_wav(duration_sec=2.2)
    qc = await client.post(
        "/voice-admin/quality-check",
        headers=_hdr(mgr["access_token"]),
        files={"file": ("coach_test.wav", wav_bytes, "audio/wav")},
    )
    assert qc.status_code == 200, qc.text
    qc_data = qc.json()
    assert {"ok", "verdict", "score", "snr_db", "tips", "targets", "persisted"}.issubset(qc_data.keys())
    assert qc_data["persisted"] is False

    tkt = await client.post("/live/ticket", headers=_hdr(mgr["access_token"]))
    assert tkt.status_code == 200, tkt.text
    assert tkt.json()["ticket"]
    assert tkt.json()["ws_path"] == "/live"


@pytest.mark.asyncio
async def test_workspace_meetings_and_mywork_flows(client: AsyncClient):
    mgr = await _login(client, "v2_manager", "Manager@1234!")
    emp = await _login(client, "v2_emp", "Employee@1234!")
    mgr_tok = mgr["access_token"]
    emp_tok = emp["access_token"]

    emp_me = (await client.get("/auth/me", headers=_hdr(emp_tok))).json()
    emp_id = emp_me["id"]

    # ── Local Workspace (Zero Jira) ───────────────────────────────────────────
    proj = await client.post(
        "/workspace/projects",
        headers=_hdr(mgr_tok),
        json={"key": "CORE", "name": "Core Platform", "description": "Local agile sprint board", "department": "Engineering"},
    )
    assert proj.status_code == 201, proj.text
    proj_id = proj.json()["id"]

    # Confirm no Jira endpoints exist
    jira_gone = await client.get(f"/workspace/projects/{proj_id}/jira", headers=_hdr(mgr_tok))
    assert jira_gone.status_code == 404

    sp = await client.post(
        f"/workspace/projects/{proj_id}/sprints",
        headers=_hdr(mgr_tok),
        json={"name": "Sprint 1", "goal": "Ship v2 suite"},
    )
    assert sp.status_code == 201, sp.text
    sp_id = sp.json()["id"]

    sp_start = await client.post(f"/workspace/sprints/{sp_id}/start", headers=_hdr(mgr_tok))
    assert sp_start.status_code == 200
    assert sp_start.json()["state"] == "active"

    iss = await client.post(
        "/workspace/issues",
        headers=_hdr(mgr_tok),
        json={
            "project_id": proj_id,
            "title": "Harden live speaker diarization pipeline",
            "description": "Verify fast speaker switch latency",
            "issue_type": "Task",
            "priority": "High",
            "assignee_id": emp_id,
            "sprint_id": sp_id,
            "story_points": 3,
        },
    )
    assert iss.status_code == 201, iss.text
    iss_id = iss.json()["id"]

    brd = await client.get(f"/workspace/board?project_id={proj_id}", headers=_hdr(mgr_tok))
    assert brd.status_code == 200
    cols = brd.json()["columns"]
    assert len(cols) >= 2
    next_status = next((c["status"] for c in cols if c["category"] == "in_progress"), cols[1]["status"])

    tr = await client.post(
        f"/workspace/issues/{iss_id}/transition",
        headers=_hdr(emp_tok),
        json={"status": next_status},
    )
    assert tr.status_code == 200, tr.text

    jq = await client.post("/workspace/query/validate", headers=_hdr(mgr_tok), json={"q": "priority = High"})
    assert jq.status_code == 200 and jq.json()["ok"] is True

    burn = await client.get(f"/workspace/reports/burndown?sprint_id={sp_id}", headers=_hdr(mgr_tok))
    assert burn.status_code == 200

    # ── Meetings + Multilingual Greeting Filter + HITL Review + Export ────────
    transcript = (
        "Harsh Manager: Good morning everyone, hello! Haha that was funny.\n"
        "Katha Patel: Hi Harsh, good morning! Thank you so much. "
        "Please make sure I deploy the payment gateway patch tomorrow and review the API schema.\n"
        "Katha Patel: Aaje hu login screen bug fix karish ane test cases lakhish.\n"
        "Harsh Manager: Shukriya, bye everyone, have a great day!"
    )
    mtg = await client.post(
        "/meetings",
        headers=_hdr(mgr_tok),
        json={"title": "Morning Sync", "transcript": transcript},
    )
    assert mtg.status_code == 201, mtg.text
    mtg_data = mtg.json()
    mtg_id = mtg_data["meeting"]["id"]

    items = mtg_data["review_items"]
    assert len(items) >= 1
    for item in items:
        low = (item["title"] or "").lower()
        for social in ("good morning", "haha", "thank you", "shukriya", "bye everyone"):
            assert social not in low, f"Greeting leaked into proposed task: {item['title']}"

    first_item = items[0]
    edited = await client.patch(
        f"/meetings/{mtg_id}/review/{first_item['id']}",
        headers=_hdr(mgr_tok),
        json={"title": "Deploy the payment gateway patch and verify API schema"},
    )
    assert edited.status_code == 200

    acc = await client.post(
        f"/meetings/{mtg_id}/review/{first_item['id']}/accept",
        headers=_hdr(mgr_tok),
        json={"confirm_delegation": True, "as_draft": False},
    )
    assert acc.status_code == 200, acc.text
    assert acc.json()["task"]["id"]

    fin = await client.post(f"/meetings/{mtg_id}/finalize", headers=_hdr(mgr_tok))
    assert fin.status_code == 200 and fin.json()["meeting"]["status"] == "finalized"

    # Exports require step-up token when step_up enforced (send step-up first)
    mgr_su = (
        await client.post(
            "/auth/step-up",
            headers=_hdr(mgr_tok),
            json={"method": "pin", "code": "123456"},
        )
    ).json()["access_token"]

    pdf_res = await client.get(f"/meetings/{mtg_id}/export?format=pdf", headers=_hdr(mgr_su))
    assert pdf_res.status_code == 200
    assert pdf_res.content.startswith(b"%PDF")

    xlsx_res = await client.get(f"/meetings/{mtg_id}/export?format=xlsx", headers=_hdr(mgr_su))
    assert xlsx_res.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_res.content))
    assert len(wb.sheetnames) >= 2

    # ── My Work: Summary + Focus + Timer + Leave + OKRs ──────────────────────
    mw = await client.get("/mywork/summary", headers=_hdr(emp_tok))
    assert mw.status_code == 200, mw.text

    pin = await client.put("/mywork/focus", headers=_hdr(emp_tok), json={"task_ids": [iss_id]})
    assert pin.status_code == 200, pin.text

    t_start = await client.post("/mywork/timer/start", headers=_hdr(emp_tok), json={"task_id": iss_id, "note": "Working"})
    assert t_start.status_code == 201, t_start.text
    time.sleep(0.15)
    t_stop = await client.post("/mywork/timer/stop", headers=_hdr(emp_tok))
    assert t_stop.status_code == 200, t_stop.text

    leave_day = _next_weekday(date.today() + timedelta(days=14)).isoformat()
    lp = await client.get(f"/mywork/leave/preview?start={leave_day}&end={leave_day}", headers=_hdr(emp_tok))
    assert lp.status_code == 200 and lp.json()["days"] == 1.0

    lv = await client.post(
        "/mywork/leave",
        headers=_hdr(emp_tok),
        json={"leave_type": "annual", "start_date": leave_day, "end_date": leave_day, "reason": "Family trip"},
    )
    assert lv.status_code == 201, lv.text
    assert lv.json()["status"] == "pending"

    goal = await client.post(
        "/mywork/goals",
        headers=_hdr(emp_tok),
        json={
            "title": "Improve sprint delivery consistency",
            "status": "on_track",
            "key_results": [{"title": "Complete assigned tasks on time", "target_value": 100.0, "current_value": 50.0, "unit": "%"}],
        },
    )
    assert goal.status_code == 201, goal.text
    assert len(goal.json()["key_results"]) == 1


@pytest.mark.asyncio
async def test_live_diarize_merge_draft_check_edit_broadcast_teams_decrypt(client: AsyncClient, monkeypatch):
    from types import SimpleNamespace
    from sqlalchemy import select
    from app.config import settings as _settings_mod
    from app.core.security.crypto import seal_secret
    from app.db.models import User
    from app.db.session import AsyncSessionLocal
    from app.api import live as _live_api

    mgr_tok = (await _login(client, "v2_manager", "Manager@1234!"))["access_token"]
    emp_tok = (await _login(client, "v2_emp", "Employee@1234!"))["access_token"]

    async with AsyncSessionLocal() as db:
        mgr_u = (await db.execute(select(User).where(User.username == "v2_manager"))).scalar_one()
        emp_u = (await db.execute(select(User).where(User.username == "v2_emp"))).scalar_one()
        mgr_id, mgr_name = mgr_u.id, mgr_u.full_name
        emp_id, emp_name = emp_u.id, emp_u.full_name

    # Interleaved turns: Employee -> Manager -> Employee (2nd turn arrives unidentified, rescued by live_hints_json)
    fake_segments = [
        SimpleNamespace(
            start_sec=0.0, end_sec=2.0, speaker_id=emp_id, speaker_name=emp_name,
            identified=True, confidence_pct=91.0, raw_score=0.72, overlap_suspected=False,
            low_confidence=False, source_language="en",
            english_text="I finished the OAuth token refresh fix today.",
        ),
        SimpleNamespace(
            start_sec=2.1, end_sec=4.2, speaker_id=mgr_id, speaker_name=mgr_name,
            identified=True, confidence_pct=89.0, raw_score=0.70, overlap_suspected=False,
            low_confidence=False, source_language="en",
            english_text="I reviewed the sprint board and cleared blocked tickets.",
        ),
        SimpleNamespace(
            start_sec=4.3, end_sec=6.8, speaker_id=None, speaker_name="Unknown Speaker 1",
            identified=False, confidence_pct=44.0, raw_score=0.31, overlap_suspected=True,
            low_confidence=True, source_language="en",
            english_text="Next I need to prepare the CI load test suite by tomorrow.",
        ),
    ]
    monkeypatch.setattr(_live_api, "diarize_audio", lambda *args, **kwargs: [SimpleNamespace(**vars(s)) for s in fake_segments])

    import json as _json
    live_hints = _json.dumps([
        {"speaker_id": emp_id, "speaker_name": emp_name, "start_sec": 4.4, "end_sec": 6.6, "confidence_pct": 86.0}
    ])

    diar = await client.post(
        "/live/diarize-meeting",
        headers=_hdr(mgr_tok),
        files={"file": ("meeting.wav", _make_speech_like_wav(2.5), "audio/wav")},
        data={
            "language_hint": "en",
            "auto_assign": "true",
            "stage_as_draft": "true",
            "live_hints_json": live_hints,
        },
    )
    assert diar.status_code == 200, diar.text
    djson = diar.json()
    assert len(djson["speaker_summaries"]) == 2
    by_name = {s["speaker_name"]: s for s in djson["speaker_summaries"]}
    assert by_name[emp_name]["turn_count"] == 2
    emp_tasks = by_name[emp_name]["assigned_tasks"]
    assert len(emp_tasks) >= 1
    assert all(t["workflow_state"] == "Draft" for t in emp_tasks)

    sum_id = by_name[emp_name].get("summary_id")
    assert sum_id
    # Employee cannot PATCH manager-edited summary, Manager can
    r_forbid = await client.patch(
        f"/tasks/summaries/{sum_id}",
        headers=_hdr(emp_tok),
        json={"english_summary": "Unauthorized edit"},
    )
    assert r_forbid.status_code == 403
    r_sum_ok = await client.patch(
        f"/tasks/summaries/{sum_id}",
        headers=_hdr(mgr_tok),
        json={"english_summary": "Consolidated OAuth fix completed and load test suite planned for tomorrow."},
    )
    assert r_sum_ok.status_code == 200, r_sum_ok.text
    assert "Consolidated OAuth fix" in r_sum_ok.json()["english_summary"]

    task_id = emp_tasks[0]["id"]
    chk = await client.post(f"/tasks/{task_id}/check", headers=_hdr(mgr_tok), json={"checked": True})
    assert chk.status_code == 200 and chk.json()["checked"] is True

    # Configure encrypted Teams webhook in mocked config and verify plaintext decryption on broadcast & edit
    plain_webhook = "https://example.invalid/webhook/secret-path"
    sealed_webhook = seal_secret(plain_webhook)
    base_cfg = _settings_mod.get_config()
    patched_cfg = {
        **base_cfg,
        "integrations": {
            **base_cfg.get("integrations", {}),
            "teams_webhook_url": sealed_webhook,
            "teams_auto_broadcast": False,
        },
    }
    monkeypatch.setattr(_settings_mod, "get_config", lambda: patched_cfg)

    sent_calls = []
    from app.services import teams_webhook as _tw_mod
    monkeypatch.setattr(
        _tw_mod,
        "send_teams_message",
        lambda url, title, text="", recipient_teams_id=None: (sent_calls.append((url, title, text, recipient_teams_id)) or (True, "ok")),
    )

    bc = await client.post(
        "/tasks/broadcast",
        headers=_hdr(mgr_tok),
        json={"task_ids": [task_id], "require_all_checked": True, "notify_teams": True},
    )
    assert bc.status_code == 200, bc.text
    bcj = bc.json()
    assert bcj["broadcast_count"] == 1
    assert bcj["teams_sent"] is True
    assert len(bcj["teams_chat_links"]) == 1
    assert sent_calls[-1][0] == plain_webhook

    edt = await client.patch(
        f"/tasks/{task_id}",
        headers=_hdr(mgr_tok),
        json={"priority": "High", "notes": "Updated priority after review"},
    )
    assert edt.status_code == 200, edt.text
    assert edt.json()["teams_webhook_sent"] is True
    assert len(sent_calls) == 2 and sent_calls[-1][0] == plain_webhook
