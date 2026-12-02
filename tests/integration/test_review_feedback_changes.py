"""
tests/integration/test_review_feedback_changes.py
Covers the Dec-2026 review feedback changes:
- Managers can give feedback to a team member without an existing daily report (POST /tasks/feedback/direct)
- Employees see that feedback in their own reports list; sub-managers are department-scoped
- Dragging a task out of the "Issues" column (resolve_issue=True) clears the raised issue
- Users cannot remove their own voice profile (withdraw-consent is admin-only)
- Ask-AI answers the actual question (due today, issues raised, a person's work) instead of a generic snapshot
"""
import os

os.environ["VM_SECRET_KEY"] = "test-secret-key-not-for-production"
from cryptography.fernet import Fernet
os.environ.setdefault("VM_ENCRYPTION_KEY", Fernet.generate_key().decode())
os.environ["VM_DATABASE_URL"] = "sqlite+aiosqlite:///./data/test_review_feedback.db"

from datetime import datetime, timezone

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.db.session import init_db
from app.main import _seed_admin, app

DB_PATH = "data/test_review_feedback.db"


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def client():
    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)
    await init_db()
    await _seed_admin()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        if os.path.exists(DB_PATH):
            os.remove(DB_PATH)


async def _login(client, username, password="User@1234!"):
    r = await client.post("/auth/login", data={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.mark.asyncio(loop_scope="session")
async def test_review_feedback_changes(client: AsyncClient):
    admin = await _login(client, "admin", "Admin@1234!")
    ids = {}
    for uname, fname, role, dept in [
        ("fb_mgr", "Meera Manager", "manager", "Engineering"),
        ("fb_sub", "Sunil SubManager", "sub_manager", "QA"),
        ("fb_emp", "Ravi Kumar", "employee", "Engineering"),
    ]:
        cr = await client.post("/auth/register", headers=admin, json={
            "username": uname, "email": f"{uname}@co.com", "full_name": fname,
            "password": "User@1234!", "role": role, "department": dept,
        })
        assert cr.status_code == 201, cr.text
        ids[uname] = cr.json()["id"]
    h = {}
    for uname in ids:
        h[uname] = await _login(client, uname)
        assert (await client.post("/enroll/non-voice", json={"method": "pin", "pin": "123456"}, headers=h[uname])).status_code == 200

    # ── 1. Direct feedback without any daily report ───────────────────────────
    fb = await client.post("/tasks/feedback/direct", headers=h["fb_mgr"],
                           json={"user_id": ids["fb_emp"], "comment": "Great progress this week!", "rating": 5})
    assert fb.status_code == 201, fb.text
    fb_id = fb.json()["id"]
    assert fb.json()["manager_rating"] == 5

    mine = (await client.get("/tasks/my-summaries", headers=h["fb_emp"])).json()
    entry = next(s for s in mine if s["id"] == fb_id)
    assert entry["resolution_method"] == "manager_feedback"
    assert "Great progress this week!" in entry["manager_comment"]
    notes = (await client.get("/notifications", headers=h["fb_emp"])).json()
    assert any("Feedback from Meera Manager" in n["title"] for n in notes["items"])

    # empty feedback / unknown user are rejected; employees cannot use it
    assert (await client.post("/tasks/feedback/direct", headers=h["fb_mgr"], json={"user_id": ids["fb_emp"], "comment": "  "})).status_code == 422
    assert (await client.post("/tasks/feedback/direct", headers=h["fb_mgr"], json={"user_id": "nope", "comment": "x"})).status_code == 404
    assert (await client.post("/tasks/feedback/direct", headers=h["fb_emp"], json={"user_id": ids["fb_mgr"], "comment": "x"})).status_code == 403

    # QA sub-manager cannot give feedback to, or delete feedback of, an Engineering employee
    assert (await client.post("/tasks/feedback/direct", headers=h["fb_sub"], json={"user_id": ids["fb_emp"], "comment": "x"})).status_code == 403
    assert (await client.delete(f"/tasks/summaries/{fb_id}", headers=h["fb_sub"])).status_code == 403

    # Ask-AI daily-report answers ignore feedback-only entries
    ask = (await client.post("/analytics/ask-ai", headers=h["fb_mgr"], json={"question": "Show latest daily reports"})).json()
    assert "No daily reports" in ask["answer"]

    # Manager can delete the feedback entry
    assert (await client.delete(f"/tasks/summaries/{fb_id}", headers=h["fb_mgr"])).status_code == 200

    # ── 2. Drag a task out of the Issues column ──────────────────────────────
    today = datetime.now(timezone.utc).date().isoformat()
    tr = await client.post("/tasks", headers=h["fb_mgr"], json={
        "title": "Fix login redirect", "assignee_id": ids["fb_emp"], "priority": "High", "deadline": today,
    })
    assert tr.status_code == 201, tr.text
    tid = tr.json()["id"]
    ri = await client.post(f"/tasks/{tid}/raise-issue", headers=h["fb_emp"], json={"issue_note": "Waiting for API key"})
    assert ri.status_code == 200 and ri.json()["workflow_state"] == "Issue Raised"

    ask = (await client.post("/analytics/ask-ai", headers=h["fb_mgr"], json={"question": "Which tasks have issues raised?"})).json()
    assert "Fix login redirect" in ask["answer"] and "Waiting for API key" in ask["answer"]

    # plain status change (no drag out of Issues) keeps the issue
    st = await client.patch(f"/tasks/{tid}/status", headers=h["fb_emp"], json={"status": "In Progress"})
    assert st.status_code == 200 and st.json()["workflow_state"] == "Issue Raised"
    # dragging to "To Do" resolves it
    st = await client.patch(f"/tasks/{tid}/status", headers=h["fb_emp"], json={"status": "Pending", "resolve_issue": True})
    assert st.status_code == 200
    assert st.json()["issue_resolved"] is True and st.json()["workflow_state"] != "Issue Raised"
    my = (await client.get("/tasks/my", headers=h["fb_emp"])).json()
    t = next(x for x in my if x["id"] == tid)
    assert t["status"] == "Pending" and t["workflow_state"] != "Issue Raised"

    # ── 3. Ask-AI answers the question that was asked ────────────────────────
    ask = (await client.post("/analytics/ask-ai", headers=h["fb_mgr"], json={"question": "Which tasks are due today?"})).json()
    assert "Fix login redirect" in ask["answer"]
    ask = (await client.post("/analytics/ask-ai", headers=h["fb_mgr"], json={"question": "What is Ravi working on?"})).json()
    assert ask["answer"].startswith("Ravi Kumar") and "Fix login redirect" in ask["answer"]
    ask = (await client.post("/analytics/ask-ai", headers=h["fb_emp"], json={"question": "Show high priority tasks"})).json()
    assert "Fix login redirect" in ask["answer"]

    # ── 4. Users cannot remove their own voice ───────────────────────────────
    assert (await client.post("/privacy/withdraw-consent", headers=h["fb_emp"])).status_code == 403
    assert (await client.post("/privacy/withdraw-consent", headers=h["fb_mgr"])).status_code == 403
