"""
tests/integration/test_taskmeet_workflows.py
Comprehensive TaskMeet specification test:
- Roles & Department Isolation: employee, sub_manager (Engineering vs QA), manager, admin
- Real voice standup + Voice Command ("Add a task: fix payment bug, high priority")
- AI follow-up questions + Employee Review/Approve Report
- Module 7 Gate: Drafts hidden from employees until Edited -> Checked -> Send All (require_all_checked=True)
- High-priority sub_manager task requiring Main Manager approval
- Employee Accept, Raise Issue, Proof of Work relevance check, Personal Insights & Mood/Leave/Streak
- Carry-Forward Automation, Supervisor Feedback & Sub-Manager Escalation
- 7:00 PM Standup Trigger (leave-aware) & Notification Inbox
- 60-Second Executive Digest, Explainable Fair Scores & What-If Leave Reassignment
- 6-Sheet + Per-Employee + Client-Ready Excel export AND Daily/Weekly/Monthly/Client PDF export
"""
import io
import os
import subprocess
import tempfile

os.environ["VM_SECRET_KEY"] = "test-secret-key-not-for-production"
from cryptography.fernet import Fernet
os.environ["VM_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
os.environ["VM_DATABASE_URL"] = "sqlite+aiosqlite:///./data/test_taskmeet_full.db"

import openpyxl
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.core.audio.decode import find_ffmpeg
from app.db.session import init_db
from app.main import _seed_admin, app
from app.services.work_summarizer import summarize_work_update, verify_proof_relevance


def _synth_wav(text: str, voice: str = "Daniel") -> bytes:
    with tempfile.NamedTemporaryFile(suffix=".aiff", delete=False) as tf:
        aiff = tf.name
    wav = aiff.replace(".aiff", ".wav")
    try:
        subprocess.run(["say", "-v", voice, "-o", aiff, text], check=True)
        ff = find_ffmpeg()
        subprocess.run([ff, "-y", "-i", aiff, "-ar", "16000", "-ac", "1", wav], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with open(wav, "rb") as f:
            return f.read()
    finally:
        for p in (aiff, wav):
            if os.path.exists(p):
                os.remove(p)


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def client():
    db_path = "data/test_taskmeet_full.db"
    if os.path.exists(db_path):
        os.remove(db_path)
    await init_db()
    await _seed_admin()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        if os.path.exists(db_path):
            os.remove(db_path)


def test_voice_command_followup_and_proof_unit():
    res = summarize_work_update(
        "Today I completed the login page. API integration is pending. Add a task: fix payment bug, high priority, due tomorrow."
    )
    assert any("Fix payment bug" in t.title for t in res.tasks)
    cmd_tasks = [t for t in res.tasks if "Fix payment bug" in t.title]
    assert cmd_tasks[0].priority == "High"
    assert cmd_tasks[0].deadline_days == 1
    assert any("tomorrow" in q.lower() or "blocker" in q.lower() for q in res.follow_up_questions)
    assert "Verified link/commit" in verify_proof_relevance("Fix payment bug", "https://github.com/org/app/pull/19 fix payment")


@pytest.mark.asyncio
async def test_task_attachment_upload_and_download(client: AsyncClient):
    from app.core.security.uploads import resolve_stored
    from app.db.models_workspace import WsAttachment
    from app.db.session import AsyncSessionLocal

    login = await client.post("/auth/login", data={"username": "admin", "password": "Admin@1234!"})
    assert login.status_code == 200
    admin_hdr = {"Authorization": f"Bearer {login.json()['access_token']}"}

    member = await client.post("/auth/register", headers=admin_hdr, json={
        "username": "attachment_member",
        "email": "attachment.member@co.com",
        "full_name": "Attachment Member",
        "password": "User@1234!",
        "role": "employee",
        "department": "Engineering",
    })
    assert member.status_code == 201, member.text
    task = await client.post("/tasks", headers=admin_hdr, json={
        "title": "Review uploaded document",
        "assignee_id": member.json()["id"],
        "project": "Dtaxo",
    })
    assert task.status_code == 201, task.text

    pdf = b"%PDF-1.4\nTaskMeet attachment test\n%%EOF"
    attachment_id = None
    try:
        upload = await client.post(
            f"/tasks/{task.json()['id']}/attachments",
            headers=admin_hdr,
            files={"file": ("task-notes.pdf", pdf, "application/pdf")},
        )
        assert upload.status_code == 201, upload.text
        attachment_id = upload.json()["id"]
        assert upload.json()["name"] == "task-notes.pdf"

        listed = await client.get("/tasks/all", headers=admin_hdr)
        attached_task = next(row for row in listed.json() if row["id"] == task.json()["id"])
        assert attached_task["attachments"] == [upload.json()]

        download = await client.get(f"/tasks/attachments/{attachment_id}", headers=admin_hdr)
        assert download.status_code == 200
        assert download.content == pdf

        rejected = await client.post(
            f"/tasks/{task.json()['id']}/attachments",
            headers=admin_hdr,
            files={"file": ("not-allowed.exe", b"no", "application/octet-stream")},
        )
        assert rejected.status_code == 415
    finally:
        if attachment_id:
            async with AsyncSessionLocal() as db:
                attachment = await db.get(WsAttachment, attachment_id)
                if attachment:
                    resolve_stored("attachments", attachment.stored_name).unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_taskmeet_end_to_end_spec_workflows(client: AsyncClient):
    # Login admin
    r = await client.post("/auth/login", data={"username": "admin", "password": "Admin@1234!"})
    assert r.status_code == 200
    admin_hdr = {"Authorization": f"Bearer {r.json()['access_token']}"}

    # Create Main Manager, Engineering Sub-Manager, Eng Employee, QA Employee
    users_spec = [
        ("mgr_main", "mgr@co.com", "Main Manager", "manager", "Engineering"),
        ("sub_eng", "sub@co.com", "Eng SubManager", "sub_manager", "Engineering"),
        ("emp_eng", "emp1@co.com", "Amit Developer", "employee", "Engineering"),
        ("emp_qa", "emp2@co.com", "Neha QA", "employee", "QA"),
    ]
    ids = {}
    for uname, email, fname, role, dept in users_spec:
        cr = await client.post("/auth/register", headers=admin_hdr, json={
            "username": uname, "email": email, "full_name": fname,
            "password": "User@1234!", "role": role, "department": dept,
        })
        assert cr.status_code == 201, cr.text
        ids[uname] = cr.json()["id"]

    # Configure non-voice PIN quickly for instant enrollment on test roles,
    # while enrolling emp_eng (Amit) with real Daniel speech for voice recognition!
    hdrs = {}
    for uname in ("mgr_main", "sub_eng", "emp_qa"):
        lr = await client.post("/auth/login", data={"username": uname, "password": "User@1234!"})
        hdrs[uname] = {"Authorization": f"Bearer {lr.json()['access_token']}"}
        assert (await client.post("/enroll/non-voice", json={"method": "pin", "pin": "123456"}, headers=hdrs[uname])).status_code == 200

    lr_amit = await client.post("/auth/login", data={"username": "emp_eng", "password": "User@1234!"})
    hdrs["emp_eng"] = {"Authorization": f"Bearer {lr_amit.json()['access_token']}"}
    await client.post("/enroll/consent", json={"agreed": True, "version": "1.0"}, headers=hdrs["emp_eng"])
    samples = [
        "The quick brown fox jumps over the lazy dog near the quiet river bank while the team starts.",
        "My voice is my identity for TaskMeet daily standup updates across our engineering workspace.",
        "Today I worked on frontend authentication components and started backend API integration tests.",
        "Speaking clearly in my quiet office room so my acoustic embedding quality remains high.",
        "Voice tracking helps teams collaborate transparently without manual written status spreadsheets.",
        "Seven four two green morning task verified for my enrollment liveness confirmation right now.",
    ]
    for i, s in enumerate(samples):
        wav = _synth_wav(s, voice="Daniel")
        rs = await client.post(
            "/enroll/sample",
            files={"file": (f"s_{i}.wav", wav, "audio/wav")},
            data={"sample_index": str(i)},
            headers=hdrs["emp_eng"],
        )
        assert rs.status_code == 200 and rs.json()["quality_ok"] is True, rs.json()
    assert (await client.post("/enroll/complete", headers=hdrs["emp_eng"])).status_code == 200

    # 1. Sub-Manager department isolation test (sub_eng sees Engineering, NOT Neha QA)
    team_sub = await client.get("/tasks/team", headers=hdrs["sub_eng"])
    assert team_sub.status_code == 200
    sub_usernames = {u["username"] for u in team_sub.json()}
    assert "emp_eng" in sub_usernames
    assert "emp_qa" not in sub_usernames

    # 2. Voice standup update (as_draft=True -> Module 7 Draft stage!)
    standup_wav = _synth_wav(
        "Today I completed the login page development and worked on the dashboard UI, but API integration is pending. Add a task: fix payment bug, high priority.",
        voice="Daniel",
    )
    vp = await client.post(
        "/voice/process-update",
        files={"file": ("standup.wav", standup_wav, "audio/wav")},
        data={"language_hint": "en", "as_draft": "true"},
        headers=hdrs["emp_eng"],
    )
    assert vp.status_code == 200, vp.text
    vp_data = vp.json()
    assert vp_data["status"] == "PROCESSED"
    assert vp_data["speaker"]["username"] == "emp_eng"
    assert vp_data["staged_as_draft"] is True
    assert len(vp_data["assigned_tasks"]) >= 1
    draft_task_id = vp_data["assigned_tasks"][0]["id"]
    summary_id = vp_data["summary_id"]

    # Safeguard check: Draft task MUST NOT be visible in Employee's /tasks/my yet!
    my_before = (await client.get("/tasks/my", headers=hdrs["emp_eng"])).json()
    assert all(t["id"] != draft_task_id for t in my_before)

    # Employee reviews & approves their AI report (cannot overwrite summary wording — Manager only)
    ap = await client.post(
        f"/voice/approve-report/{summary_id}",
        json={"english_summary": "UNAUTHORIZED_EMP_SUMMARY", "follow_up_answer": "No external blockers."},
        headers=hdrs["emp_eng"],
    )
    assert ap.status_code == 200 and ap.json()["approved_by_employee"] is True
    assert ap.json()["english_summary"] != "UNAUTHORIZED_EMP_SUMMARY"

    # 3. Module 7 Gate: Broadcast MUST fail with 409 if require_all_checked=True and draft unchecked!
    fail_bc = await client.post(
        "/tasks/broadcast",
        json={"task_ids": [draft_task_id], "require_all_checked": True},
        headers=hdrs["mgr_main"],
    )
    assert fail_bc.status_code == 409

    # Sub-manager creates a High-Priority task -> requires Main Manager approval!
    hi_task = await client.post(
        "/tasks",
        json={"title": "Urgent DB Failover Test", "assignee_id": ids["emp_eng"], "priority": "High", "as_draft": True},
        headers=hdrs["sub_eng"],
    )
    assert hi_task.status_code == 201
    hi_id = hi_task.json()["id"]
    assert hi_task.json()["requires_manager_approval"] is True
    assert hi_task.json()["manager_approved"] is False

    # Tick Checked on both tasks & Main Manager approves High-Prio task
    assert (await client.post(f"/tasks/{draft_task_id}/check", json={"checked": True}, headers=hdrs["mgr_main"])).status_code == 200
    assert (await client.post(f"/tasks/{hi_id}/check", json={"checked": True}, headers=hdrs["sub_eng"])).status_code == 200
    assert (await client.post(f"/tasks/{hi_id}/approve", headers=hdrs["mgr_main"])).status_code == 200

    # Preview Per-Employee then Send All!
    prev = await client.post("/tasks/broadcast", json={"task_ids": [draft_task_id, hi_id], "preview_only": True}, headers=hdrs["mgr_main"])
    assert prev.status_code == 200 and prev.json()["preview"] is True

    sent = await client.post(
        "/tasks/broadcast",
        json={"task_ids": [draft_task_id, hi_id], "require_all_checked": True, "manager_note": "Approved for sprint"},
        headers=hdrs["mgr_main"],
    )
    assert sent.status_code == 200 and sent.json()["broadcast_count"] == 2

    # Now Amit sees BOTH tasks cleanly in /tasks/my!
    my_after = (await client.get("/tasks/my", headers=hdrs["emp_eng"])).json()
    my_ids = {t["id"] for t in my_after}
    assert draft_task_id in my_ids and hi_id in my_ids

    # 4. Employee accepts, attaches Proof of Work, raises issue, sets mood & checks notifications
    assert (await client.post(f"/tasks/{draft_task_id}/accept", headers=hdrs["emp_eng"])).status_code == 200
    pr = await client.patch(
        f"/tasks/{draft_task_id}/proof",
        json={"proof_of_work": "https://github.com/taskmeet/core/pull/88", "logged_minutes": 95},
        headers=hdrs["emp_eng"],
    )
    assert pr.status_code == 200
    assert (await client.post(f"/tasks/{hi_id}/raise-issue", json={"issue_note": "Need staging DB credentials"}, headers=hdrs["emp_eng"])).status_code == 200
    assert (await client.patch("/auth/me", json={"current_mood": "Steady", "on_leave": False}, headers=hdrs["emp_eng"])).status_code == 200

    # 5. Sub-manager gives feedback & escalates report to Main Manager
    assert (await client.post(f"/tasks/summaries/{summary_id}/feedback", json={"comment": "Great clarity on API pending work", "rating": 5}, headers=hdrs["sub_eng"])).status_code == 200
    assert (await client.post(f"/tasks/summaries/{summary_id}/escalate", json={"note": "API blocker needs Main Manager coordination"}, headers=hdrs["sub_eng"])).status_code == 200

    # Summary editing is strictly restricted to Main Manager (Employee & Sub-Manager -> 403)
    assert (await client.patch(f"/tasks/summaries/{summary_id}", json={"english_summary": "Blocked edit"}, headers=hdrs["emp_eng"])).status_code == 403
    assert (await client.patch(f"/tasks/summaries/{summary_id}", json={"english_summary": "Sub blocked edit"}, headers=hdrs["sub_eng"])).status_code == 403
    mgr_sum_edit = await client.patch(f"/tasks/summaries/{summary_id}", json={"english_summary": "Verified stand-up summary edited by Manager."}, headers=hdrs["mgr_main"])
    assert mgr_sum_edit.status_code == 200 and "edited by Manager" in mgr_sum_edit.json()["english_summary"]

    # Employee sends task + missed-meeting work update directly to Manager
    upd_resp = await client.post("/tasks/my-update", json={
        "task_title": "Shipped invoice export CSV fix",
        "task_status": "Completed",
        "project": "Engineering",
        "message": "Couldn't attend 7 PM stand-up; finished CSV fix and unit tests.",
        "logged_minutes": 45,
    }, headers=hdrs["emp_eng"])
    assert upd_resp.status_code == 201, upd_resp.text
    upd_data = upd_resp.json()
    assert upd_data["summary"]["resolution_method"] == "manual_update"
    assert upd_data["tasks"][0]["status"] == "Completed"
    mgr_sums = (await client.get("/tasks/summaries", headers=hdrs["mgr_main"])).json()
    assert any(s["id"] == upd_data["summary"]["id"] and "CSV fix" in s["english_summary"] for s in mgr_sums)
    mgr_tasks = (await client.get("/tasks/all", headers=hdrs["mgr_main"])).json()
    assert any(t["id"] == upd_data["tasks"][0]["id"] for t in mgr_tasks)
    mgr_notifs = (await client.get("/notifications", headers=hdrs["mgr_main"])).json()["items"]
    assert any(n["category"] == "employee_update" for n in mgr_notifs)

    # 6. Trigger 7 PM standup notification (skip QA member on leave)
    assert (await client.patch("/auth/me", json={"on_leave": True}, headers=hdrs["emp_qa"])).status_code == 200
    trig = await client.post("/notifications/trigger-standup", headers=hdrs["mgr_main"])
    assert trig.status_code == 200 and trig.json()["standup_reminders_sent"] >= 3

    notif_eng = (await client.get("/notifications", headers=hdrs["emp_eng"])).json()
    notif_qa = (await client.get("/notifications", headers=hdrs["emp_qa"])).json()
    assert any(n["category"] == "standup_reminder" for n in notif_eng["items"])
    assert not any(n["category"] == "standup_reminder" for n in notif_qa["items"])

    # 7. Template task, Carry Forward, Personal Insights, Fair Scores, 60s Digest
    tpl = await client.post("/tasks/from-template", json={"template_key": "qa_cycle", "assignee_id": ids["emp_eng"], "as_draft": True}, headers=hdrs["mgr_main"])
    assert tpl.status_code == 201
    cf = await client.post("/tasks/carry-forward", headers=hdrs["mgr_main"])
    assert cf.status_code == 200

    ins = (await client.get("/analytics/personal-insights", headers=hdrs["emp_eng"])).json()
    assert len(ins["heatmap"]) == 28
    fair = (await client.get("/analytics/fair-scores", headers=hdrs["mgr_main"])).json()
    assert len(fair["scores"]) >= 2
    dig = (await client.get("/analytics/meeting-digest", headers=hdrs["mgr_main"])).json()
    assert "TaskMeet 60-Second Executive Digest" in dig["digest_script"]

    # 8. Module 6: Verify 6-Sheet Excel + Client-Ready Excel + Daily/Weekly/Monthly/Client PDF exports!
    xl_full = await client.get("/tasks/export-excel", headers=hdrs["mgr_main"])
    assert xl_full.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(xl_full.content))
    for req_sheet in ("Daily Report", "Task Tracker", "Performance", "Attendance", "Weekly Report", "Monthly Report", "Team Overview", "Voice Summaries (EN)", "Amit Developer"):
        assert req_sheet in wb.sheetnames, f"Missing sheet {req_sheet} in {wb.sheetnames}"

    xl_client = await client.get("/tasks/export-excel?client_ready=true", headers=hdrs["mgr_main"])
    assert xl_client.status_code == 200
    wb_c = openpyxl.load_workbook(io.BytesIO(xl_client.content))
    assert "Client Project Status" in wb_c.sheetnames

    for period in ("daily", "weekly", "monthly"):
        pdf_r = await client.get(f"/tasks/export-pdf?period={period}", headers=hdrs["mgr_main"])
        assert pdf_r.status_code == 200
        assert pdf_r.headers["content-type"] == "application/pdf"
        assert pdf_r.content.startswith(b"%PDF-1.4")
        assert b"%%EOF" in pdf_r.content[-32:]
        assert b"TaskMeet" in pdf_r.content


@pytest.mark.asyncio
async def test_manager_can_create_employees_and_submanagers(client: AsyncClient):
    lr = await client.post("/auth/login", data={"username": "mgr_main", "password": "User@1234!"})
    assert lr.status_code == 200
    mgr_hdr = {"Authorization": f"Bearer {lr.json()['access_token']}"}

    # Manager creates an employee
    r1 = await client.post("/auth/register", headers=mgr_hdr, json={
        "username": "emp_created_by_mgr",
        "email": "emp.mgr@co.com",
        "full_name": "Created By Manager",
        "password": "User@1234!",
        "role": "employee",
        "department": "Engineering",
    })
    assert r1.status_code == 201, r1.text

    # Manager creates a sub_manager
    r2 = await client.post("/auth/register", headers=mgr_hdr, json={
        "username": "sub_created_by_mgr",
        "email": "sub.mgr@co.com",
        "full_name": "Sub Created By Manager",
        "password": "User@1234!",
        "role": "sub_manager",
        "department": "QA",
    })
    assert r2.status_code == 201, r2.text

    # Duplicate email returns 409
    r_dup = await client.post("/auth/register", headers=mgr_hdr, json={
        "username": "emp_dup_email",
        "email": "emp.mgr@co.com",
        "full_name": "Dup Email",
        "password": "User@1234!",
        "role": "employee",
        "department": "Engineering",
    })
    assert r_dup.status_code == 409

    # Manager cannot create admin
    r_esc = await client.post("/auth/register", headers=mgr_hdr, json={
        "username": "bad_admin",
        "email": "bad@co.com",
        "full_name": "Bad Escalate",
        "password": "User@1234!",
        "role": "admin",
        "department": "General",
    })
    assert r_esc.status_code == 403

    # Sub-manager cannot create accounts
    slr = await client.post("/auth/login", data={"username": "sub_eng", "password": "User@1234!"})
    sub_hdr = {"Authorization": f"Bearer {slr.json()['access_token']}"}
    r_sub = await client.post("/auth/register", headers=sub_hdr, json={
        "username": "no_perm",
        "email": "noperm@co.com",
        "full_name": "No Perm",
        "password": "User@1234!",
        "role": "employee",
        "department": "Engineering",
    })
    assert r_sub.status_code == 403


def test_ui_layout_no_attendance_and_guide_present():
    from pathlib import Path
    root = Path(".")
    dash = (root / "frontend/pages/dashboard.html").read_text()
    mgr = (root / "frontend/pages/manager.html").read_text()
    adm = (root / "frontend/pages/admin.html").read_text()
    enroll = (root / "frontend/pages/enroll.html").read_text()
    prof_js = (root / "frontend/js/profile_settings.js").read_text()

    assert "attendance" not in dash.lower()
    assert "attendance" not in mgr.lower()
    assert "attendance" not in adm.lower()
    assert "attendance" not in prof_js.lower()

    for page_txt in (dash, mgr, adm):
        assert "sidebar-toggle-btn" in page_txt
        assert "tmToggleNotifDrawer" in page_txt
        assert "tmOpenGuideModal" in page_txt
        assert "tmMaybeShowFirstTimeGuide" in page_txt
        assert "sb-logout-btn" in page_txt

    assert "btn-create-user" not in mgr
    assert "+ Add Employee" in prof_js
    assert "+ Add Manager" in adm
    assert "nav-tasks" in mgr
    assert "renderTeamDirectory" in mgr
    assert "openEditUserModal" in mgr and "openEditUserModal" in adm
    assert "latest-summary-edit" not in dash
    assert "submitEmployeeWorkUpdate" in dash
    assert "saveMgrSummaryEdit" in mgr
    assert "vmOpenEditMember" in prof_js
    assert "deleteSummaryFeedback" in mgr and "deleteSummaryFeedback" in adm
    assert "deleteMisidFeedback" in mgr and "deleteMisidFeedback" in adm
    assert "Freeze Drift" not in mgr
    assert "View-Only Profile" in prof_js
    assert "How Voice Storage Works" in enroll
    assert "enroll-teams-id" in enroll
    assert "SENTENCES_BY_LANG" in enroll
    assert "setEnrollLang('hi')" in enroll and "setEnrollLang('gu')" in enroll
    assert "sprint-board" in mgr and "sprint-board" in dash
    assert "downloadExcel(false)" in mgr
    assert "_renderTimedList" in mgr and "_renderTimedList" in dash
    assert "tmStartPageTour" in prof_js
    assert "saveDatedRecording" in mgr
    assert "Record Speaker (Save Only)" in mgr
    assert "Start Live Stream Meeting" in mgr
    assert "AI Host Timer: 05:00" in mgr
    assert "MAX_REC_SECONDS = 300" in mgr
    assert "live-feed-box" in mgr
    assert "cleanupMyCompleted7d" in dash
    assert "cleanupCompleted7d" in mgr
    assert "sendSummaryToTeams" in mgr
    assert "swipeAssignTask" in mgr
    assert "openTaskDetailDrawer" in mgr
    assert "jira" not in mgr.lower() and "jira" not in dash.lower() and "jira" not in prof_js.lower()
    assert 'requireAuthUser(["sub_manager", "manager"])' in mgr
    assert 'requireAuthUser(["admin", "auditor"])' in adm
    assert "startMeetingRec" not in adm and "btn-rec-start" not in adm
    assert "startMeetingRec" not in dash and "btn-rec-start" not in dash
    assert "vmSaveTeamsWebhook" in prof_js
    assert "vmSaveJiraConfig" not in prof_js
    assert "settings-team-mgmt" in prof_js
    assert "vmSettingsAddMember" in prof_js
    assert "vmSettingsRemoveMember" in prof_js
    assert "Remove (Left Office)" in prof_js
    assert "sys-interrupt-alert" in prof_js and "sys-ok-wake" in prof_js
    assert "startOkTaskmeetWakeListener" in mgr and "playSoftFemaleAlert" in mgr


@pytest.mark.asyncio
async def test_teams_id_swipe_reassign_and_cleanup_workflow(client: AsyncClient):
    r_adm = await client.post("/auth/login", data={"username": "admin", "password": "Admin@1234!"})
    assert r_adm.status_code == 200
    adm_hdr = {"Authorization": f"Bearer {r_adm.json()['access_token']}"}

    # Admin CANNOT host/start meetings (/live/diarize-meeting is Manager/Sub-Manager only)
    r_adm_live = await client.post(
        "/live/diarize-meeting",
        files={"file": ("m.wav", b"not-wav", "audio/wav")},
        headers=adm_hdr,
    )
    assert r_adm_live.status_code == 403

    r_mgr = await client.post("/auth/login", data={"username": "mgr_main", "password": "User@1234!"})
    mgr_hdr = {"Authorization": f"Bearer {r_mgr.json()['access_token']}"}
    r_emp1 = await client.post("/auth/login", data={"username": "emp_eng", "password": "User@1234!"})
    emp1_hdr = {"Authorization": f"Bearer {r_emp1.json()['access_token']}"}
    r_emp2 = await client.post("/auth/login", data={"username": "emp_qa", "password": "User@1234!"})
    emp2_hdr = {"Authorization": f"Bearer {r_emp2.json()['access_token']}"}

    # Employee sets their Microsoft Teams ID in profile
    r_upd = await client.patch("/auth/me", json={"teams_id": "neha.qa@teams.company.com"}, headers=emp2_hdr)
    assert r_upd.status_code == 200 and r_upd.json()["teams_id"] == "neha.qa@teams.company.com"
    emp2_id = r_upd.json()["id"]
    emp1_id = (await client.get("/auth/me", headers=emp1_hdr)).json()["id"]

    # Manager creates a task assigned to emp1, then SWIPES/reassigns it to emp2
    t_resp = await client.post("/tasks", json={
        "title": "Verify Teams Swipe Alert",
        "assignee_id": emp1_id,
        "priority": "High",
        "project": "QA",
        "as_draft": False,
    }, headers=mgr_hdr)
    assert t_resp.status_code == 201
    tid = t_resp.json()["id"]

    sw = await client.patch(f"/tasks/{tid}", json={"assignee_id": emp2_id}, headers=mgr_hdr)
    assert sw.status_code == 200
    sw_d = sw.json()
    assert sw_d["reassigned"] is True
    assert sw_d["assignee_teams_id"] == "neha.qa@teams.company.com"
    assert "teams.microsoft.com/l/chat/0/0" in (sw_d["teams_chat_url"] or "")
    assert "neha.qa%40teams.company.com" in sw_d["teams_chat_url"]

    # Emp2 got an app Inbox notification for the swiped task
    notifs = (await client.get("/notifications", headers=emp2_hdr)).json()
    assert any("Swiped/Assigned" in n["title"] for n in notifs["items"])

    # Direct Send to Teams endpoint builds free Teams chat URL for employee's Teams ID
    r_t = await client.post("/integrations/teams/send", json={
        "title": "Standup Ping",
        "message": "Please check your newly assigned task.",
        "recipient_user_id": emp2_id,
    }, headers=mgr_hdr)
    assert r_t.status_code == 200
    assert "neha.qa%40teams.company.com" in r_t.json()["teams_chat_url"]

    # Complete task and verify timing metadata (Completed At + Expected vs Actual) & Excel columns + 7-day cleanup
    assert (await client.patch(f"/tasks/{tid}/status", json={"status": "Completed"}, headers=emp2_hdr)).status_code == 200
    emp2_tasks = (await client.get("/tasks/my", headers=emp2_hdr)).json()
    done_item = next(x for x in emp2_tasks if x["id"] == tid)
    assert done_item["completed_at"] and done_item["completed_label"]
    assert done_item["expected_label"] and done_item["actual_label"] and done_item["time_variance_label"]
    r_xlsx = await client.get("/tasks/export-excel", headers=mgr_hdr)
    assert r_xlsx.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(r_xlsx.content))
    tt_headers = [c.value for c in wb["Task Tracker"][1]]
    assert "Expected Time" in tt_headers and "Actual Time" in tt_headers and "Completed At" in tt_headers

    c7 = (await client.delete("/tasks/my/completed?older_than_days=7", headers=emp2_hdr)).json()
    assert c7["deleted_count"] == 0 and c7["remaining_completed"] >= 1
    c0 = (await client.delete("/tasks/my/completed?older_than_days=0", headers=emp2_hdr)).json()
    assert c0["deleted_count"] >= 1

    # Save, list, fetch, and delete a dated stand-up recording (Manager-only)
    rec_up = await client.post(
        "/live/recordings",
        files={"file": ("test_rec.webm", b"RIFF0000WAVEfmt ", "audio/webm")},
        data={"mode": "speaker"},
        headers=mgr_hdr,
    )
    assert rec_up.status_code == 200, rec_up.text
    rec_d = rec_up.json()
    assert "TaskMeet_speaker_" in rec_d["filename"]
    rec_list = (await client.get("/live/recordings", headers=mgr_hdr)).json()
    assert any(x["filename"] == rec_d["filename"] for x in rec_list["items"])
    assert (await client.get(rec_d["download_url"], headers=mgr_hdr)).status_code == 200
    assert (await client.delete(rec_d["download_url"], headers=mgr_hdr)).status_code == 200

    # Live Meeting Alexa-style delegation with un-enrolled voice -> still assigns to Amit Developer!
    live_deleg_wav = _synth_wav("Hey TaskMeet, tell Amit to verify deployment pipeline tomorrow high priority.", voice="Samantha")
    r_live = await client.post(
        "/live/diarize-meeting",
        files={"file": ("live_deleg.wav", live_deleg_wav, "audio/wav")},
        data={"language_hint": "en", "auto_assign": "true"},
        headers=mgr_hdr,
    )
    assert r_live.status_code == 200, r_live.text
    ld = r_live.json()
    assert len(ld["speaker_summaries"]) >= 1
    assert any(
        s["speaker_name"] == "Amit Developer" and len(s["assigned_tasks"]) >= 1
        for s in ld["speaker_summaries"]
    ), f"Expected Alexa delegation to Amit Developer in {ld}"
    assert any(
        t["assignee_name"] == "Amit Developer" and t["workflow_state"] == "Sent"
        for s in ld["speaker_summaries"]
        for t in s["assigned_tasks"]
    )

    # Manager & Admin Settings Lifecycle: Add Member + Remove (Left Office)
    temp_emp_resp = await client.post("/auth/register", json={
        "full_name": "Leaving Employee",
        "username": "leaving_emp",
        "email": "leaving@co.com",
        "department": "Engineering",
        "role": "employee",
        "password": "User@1234!",
    }, headers=mgr_hdr)
    assert temp_emp_resp.status_code == 201
    leaving_uid = temp_emp_resp.json()["id"]

    # Assign an open task to leaving_emp
    ot_resp = await client.post("/tasks", json={
        "title": "Handover docs",
        "assignee_id": leaving_uid,
        "priority": "Medium",
        "project": "Engineering",
        "as_draft": False,
    }, headers=mgr_hdr)
    assert ot_resp.status_code == 201
    open_tid = ot_resp.json()["id"]

    # Employee cannot remove anyone; Manager cannot remove Admin; Manager removes employee
    assert (await client.delete(f"/users/{leaving_uid}", headers=emp1_hdr)).status_code == 403
    adm_me_id = (await client.get("/auth/me", headers=adm_hdr)).json()["id"]
    assert (await client.delete(f"/users/{adm_me_id}", headers=mgr_hdr)).status_code == 403

    rm_resp = await client.delete(f"/users/{leaving_uid}?reason=left_office", headers=mgr_hdr)
    assert rm_resp.status_code == 200, rm_resp.text
    assert rm_resp.json()["unassigned_tasks"] >= 1

    # Removed employee vanishes from /users, cannot log in, and open task becomes Unassigned
    active_users = (await client.get("/users", headers=mgr_hdr)).json()
    assert all(u["id"] != leaving_uid for u in active_users)
    assert (await client.post("/auth/login", data={"username": "leaving_emp", "password": "User@1234!"})).status_code == 401
    all_t = (await client.get("/tasks/all", headers=mgr_hdr)).json()
    unassigned_tk = next(x for x in all_t if x["id"] == open_tid)
    assert unassigned_tk["assignee_id"] is None and unassigned_tk["assignee_name"] == "Unassigned"

    # Re-creating a newly deleted user with the EXACT same username & email must succeed cleanly
    recreate_resp = await client.post("/auth/register", json={
        "full_name": "Leaving Employee Rejoined",
        "username": "leaving_emp",
        "email": "leaving@co.com",
        "department": "Engineering",
        "role": "employee",
        "password": "User@1234!",
    }, headers=mgr_hdr)
    assert recreate_resp.status_code == 201, recreate_resp.text
    recreated_uid = recreate_resp.json()["id"]

    # Editing employee details persists immediately and reflects in /users
    edit_resp = await client.patch(f"/users/{recreated_uid}", json={
        "full_name": "Leaving Employee Updated",
        "department": "Platform",
        "teams_id": "leaving.updated@teams.co",
        "role": "sub_manager",
    }, headers=mgr_hdr)
    assert edit_resp.status_code == 200, edit_resp.text
    assert edit_resp.json()["full_name"] == "Leaving Employee Updated"
    assert edit_resp.json()["department"] == "Platform"
    assert edit_resp.json()["role"] == "sub_manager"
    assert any(u["id"] == recreated_uid and u["full_name"] == "Leaving Employee Updated"
               for u in (await client.get("/users", headers=mgr_hdr)).json())

    # Admin can add, remove, and permanently purge a user (gone even with include_inactive=true)
    temp_mgr_resp = await client.post("/auth/register", json={
        "full_name": "Departing Manager",
        "username": "departing_mgr",
        "email": "depmgr@co.com",
        "department": "QA",
        "role": "manager",
        "password": "User@1234!",
    }, headers=adm_hdr)
    assert temp_mgr_resp.status_code == 201
    temp_mgr_id = temp_mgr_resp.json()["id"]
    assert (await client.delete(f"/users/{temp_mgr_id}?reason=left_office", headers=adm_hdr)).status_code == 200
    perm_resp = await client.delete(f"/users/{temp_mgr_id}?reason=admin_purged&permanent=true", headers=adm_hdr)
    assert perm_resp.status_code == 200, perm_resp.text
    assert perm_resp.json()["deleted"] is True
    all_inc = (await client.get("/users?include_inactive=true", headers=adm_hdr)).json()
    assert all(u["id"] != temp_mgr_id for u in all_inc)

    # Admin Live Voice Feature Toggles: Don't Disturb (Flo) + "OK TaskMeet" Wake Word
    orig_set = (await client.get("/settings", headers=adm_hdr)).json().get("live", {})
    wake_wav = _synth_wav("OK TaskMeet, please start the meeting.", voice="Samantha")
    try:
        # Manager CANNOT modify admin live toggles
        r_mgr_deny = await client.patch("/settings", json={"interrupt_alert_enabled": True}, headers=mgr_hdr)
        assert r_mgr_deny.status_code == 403

        # Admin turns BOTH OFF -> /live/check-wake returns enabled=False, wake_detected=False
        await client.patch("/settings", json={"interrupt_alert_enabled": False, "ok_taskmeet_wake_enabled": False}, headers=adm_hdr)
        w_off = (await client.post("/live/check-wake", files={"file": ("w.wav", wake_wav, "audio/wav")}, headers=mgr_hdr)).json()
        assert w_off["enabled"] is False and w_off["wake_detected"] is False

        # Admin turns BOTH ON -> /live/voice-prompt serves soft Flo audio AND /live/check-wake triggers wake_detected=True
        r_on = await client.patch("/settings", json={"interrupt_alert_enabled": True, "ok_taskmeet_wake_enabled": True}, headers=adm_hdr)
        assert r_on.status_code == 200
        assert r_on.json()["live"]["interrupt_alert_enabled"] is True
        assert r_on.json()["live"]["ok_taskmeet_wake_enabled"] is True

        r_flo = await client.get("/live/voice-prompt?prompt_type=interrupt", headers=mgr_hdr)
        assert r_flo.status_code in (200, 204)
        if r_flo.status_code == 200:
            assert len(r_flo.content) > 1000

        w_on = (await client.post("/live/check-wake", files={"file": ("w.wav", wake_wav, "audio/wav")}, headers=mgr_hdr)).json()
        assert w_on["enabled"] is True and w_on["wake_detected"] is True, w_on
    finally:
        await client.patch("/settings", json={
            "interrupt_alert_enabled": bool(orig_set.get("interrupt_alert_enabled", False)),
            "ok_taskmeet_wake_enabled": bool(orig_set.get("ok_taskmeet_wake_enabled", False)),
        }, headers=adm_hdr)


@pytest.mark.asyncio
async def test_user_edit_feedback_delete_and_admin_ops(client: AsyncClient):
    """Verify Admin Manager-edit, Manager Employee-edit, Feedback deletion, and ported Admin Ops endpoints."""
    adm_tok = (await client.post("/auth/login", data={"username": "admin", "password": "Admin@1234!"})).json()["access_token"]
    adm_hdr = {"Authorization": f"Bearer {adm_tok}"}

    # Ensure mgr_main and emp_eng exist or create fresh ones for isolated edit test
    r_mgr = await client.post("/auth/register", json={
        "full_name": "Edit Target Manager",
        "username": "edit_mgr_target",
        "email": "edit_mgr@co.com",
        "department": "Engineering",
        "role": "manager",
        "password": "User@1234!",
    }, headers=adm_hdr)
    assert r_mgr.status_code == 201
    mgr_id = r_mgr.json()["id"]

    # Enroll manager with non-voice PIN so Manager token works for employee edit checks
    mgr_tok = (await client.post("/auth/login", data={"username": "edit_mgr_target", "password": "User@1234!"})).json()["access_token"]
    mgr_hdr = {"Authorization": f"Bearer {mgr_tok}"}
    assert (await client.post("/enroll/non-voice", json={"method": "pin", "pin": "123456"}, headers=mgr_hdr)).status_code == 200

    r_emp = await client.post("/auth/register", json={
        "full_name": "Edit Target Employee",
        "username": "edit_emp_target",
        "email": "edit_emp@co.com",
        "department": "Engineering",
        "role": "employee",
        "password": "User@1234!",
    }, headers=mgr_hdr)
    assert r_emp.status_code == 201
    emp_id = r_emp.json()["id"]

    # 1. Admin edits Manager details
    up_mgr = await client.patch(f"/users/{mgr_id}", json={
        "full_name": "Updated Lead Manager",
        "department": "AI Operations",
        "teams_id": "lead.mgr@teams.co",
        "on_leave": True,
    }, headers=adm_hdr)
    assert up_mgr.status_code == 200, up_mgr.text
    assert up_mgr.json()["full_name"] == "Updated Lead Manager"
    assert up_mgr.json()["department"] == "AI Operations"
    assert up_mgr.json()["teams_id"] == "lead.mgr@teams.co"
    assert up_mgr.json()["on_leave"] is True

    # 2. Manager edits Employee details (and cannot edit another Manager)
    up_emp = await client.patch(f"/users/{emp_id}", json={
        "full_name": "Updated Employee Name",
        "department": "Platform QA",
        "teams_id": "emp.qa@teams.co",
        "role": "sub_manager",
        "on_leave": True,
    }, headers=mgr_hdr)
    assert up_emp.status_code == 200, up_emp.text
    assert up_emp.json()["full_name"] == "Updated Employee Name"
    assert up_emp.json()["role"] == "sub_manager"
    assert up_emp.json()["department"] == "Platform QA"

    # Manager cannot edit a Manager or promote to Manager
    assert (await client.patch(f"/users/{mgr_id}", json={"full_name": "Hack"}, headers=mgr_hdr)).status_code == 403
    assert (await client.patch(f"/users/{emp_id}", json={"role": "manager"}, headers=mgr_hdr)).status_code == 403

    # 3. Feedback Dashboard Delete options (Misidentification Log + Daily Report Feedback)
    r_mis = await client.post("/analytics/misidentification", json={
        "true_user_id": emp_id,
        "predicted_id": mgr_id,
        "admin_feedback": "Background noise caused swap",
    }, headers=mgr_hdr)
    assert r_mis.status_code == 200
    mis_id = r_mis.json()["id"]

    mis_list = (await client.get("/analytics/misidentifications", headers=adm_hdr)).json()["items"]
    assert any(x["id"] == mis_id and x["admin_feedback"] == "Background noise caused swap" for x in mis_list)
    assert (await client.delete(f"/analytics/misidentification/{mis_id}", headers=adm_hdr)).status_code == 200
    mis_after = (await client.get("/analytics/misidentifications", headers=adm_hdr)).json()["items"]
    assert all(x["id"] != mis_id for x in mis_after)

    # Seed or pick an existing summary to test Supervisor Feedback add -> delete
    sums = (await client.get("/tasks/summaries", headers=adm_hdr)).json()
    if sums:
        sid = sums[0]["id"]
        assert (await client.post(f"/tasks/summaries/{sid}/feedback", json={"comment": "Temp check", "rating": 5}, headers=mgr_hdr)).status_code == 200
        assert (await client.delete(f"/tasks/summaries/{sid}/feedback", headers=adm_hdr)).status_code == 200
        sums2 = (await client.get("/tasks/summaries", headers=adm_hdr)).json()
        cur = next(x for x in sums2 if x["id"] == sid)
        assert cur["manager_comment"] == "" and cur["manager_rating"] is None
        assert (await client.delete(f"/tasks/summaries/{sid}", headers=adm_hdr)).status_code == 200
        sums3 = (await client.get("/tasks/summaries", headers=adm_hdr)).json()
        assert all(x["id"] != sid for x in sums3)

    # 4. Ported Main Admin Ops endpoints (Holidays, Backups, Sessions, Audit Export, ASR Status)
    r_hol = await client.post("/admin/ops/holidays", json={"date": "2026-12-25", "name": "Christmas", "optional": False}, headers=adm_hdr)
    assert r_hol.status_code == 201, r_hol.text
    hid = r_hol.json()["id"]
    hols = (await client.get("/admin/ops/holidays?year=2026", headers=mgr_hdr)).json()["items"]
    assert any(h["id"] == hid and h["name"] == "Christmas" for h in hols)
    assert (await client.delete(f"/admin/ops/holidays/{hid}", headers=adm_hdr)).status_code == 200

    assert (await client.get("/admin/ops/sessions", headers=adm_hdr)).status_code == 200
    assert (await client.get("/admin/ops/asr", headers=adm_hdr)).status_code == 200
    assert (await client.get("/admin/ops/backups", headers=adm_hdr)).status_code == 200
    r_csv = await client.get("/admin/ops/audit-export?format=csv", headers=adm_hdr)
    assert r_csv.status_code == 200 and "Timestamp" in r_csv.text



def test_onboarding_guide_button_is_first_run_only_and_reopenable():
    """Item 3: the header "? Guide" button is onboarding-only — hidden once the
    user has seen the guide — while Settings keeps a permanent way back in."""
    from pathlib import Path
    root = Path(".")
    prof_js = (root / "frontend/js/profile_settings.js").read_text()

    # Shared first-run gate, and dismissing the guide or finishing a tour retires it.
    for fn in ("tmGuideSeen", "tmMarkGuideSeen", "tmSyncGuideButton"):
        assert f"function {fn}(" in prof_js, fn
    assert "if (remember) tmMarkGuideSeen();" in prof_js
    assert "tmMarkGuideSeen();" in prof_js.split("function tmCloseTour")[1][:400]

    # Settings keeps the guide reachable for every role.
    assert prof_js.count('onclick="tmOpenGuideModal()">Open TaskMeet Guide') == 2

    for name in ("dashboard", "manager", "admin"):
        page = (root / f"frontend/pages/{name}.html").read_text()
        assert page.count('data-tm-guide-btn="1"') == 1, name
        # Starts hidden so it cannot flash before the first-run check runs.
        guide_btn = page.split('data-tm-guide-btn="1"')[1].split(">")[0]
        assert 'style="display:none"' in guide_btn, name
        assert "tmMaybeShowFirstTimeGuide" in page, name


def test_dropdowns_share_one_consistent_style():
    """Item 1: every dropdown uses .input, and the arrow is em-based with an
    enforced padding-right so compact selects never sit text under the arrow."""
    import re
    from pathlib import Path
    root = Path(".")

    theme = (root / "frontend/css/theme.css").read_text()
    select_rule = theme.split("select.input {")[1].split("}")[0]
    assert "padding-right: 1.95em !important;" in select_rule
    assert "0.42em 0.42em" in select_rule
    assert "appearance: none;" in select_rule
    # Readable menus and correct native widget colours in both themes.
    assert "select.input option, select.input optgroup" in theme
    assert '[data-theme="light"] select.input { color-scheme: light; }' in theme
    assert "select.input:focus-visible" in theme

    for path in sorted(root.glob("frontend/**/*.html")) + sorted(root.glob("frontend/js/*.js")):
        for tag in re.findall(r"<select[^>]*>", path.read_text()):
            assert 'class="input' in tag or 'class=\\"input' in tag, f"{path}: {tag}"
            assert not re.search(r"style=\"[^\"]*background", tag), f"{path}: {tag}"
