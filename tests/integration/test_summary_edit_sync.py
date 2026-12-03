"""
tests/integration/test_summary_edit_sync.py
When a Manager edits a stand-up summary, the Completed / Pending / Tomorrow lists
shown to the manager and the employee must update to match the edit.
"""
import os

os.environ["VM_SECRET_KEY"] = "test-secret-key-not-for-production"
from cryptography.fernet import Fernet
os.environ.setdefault("VM_ENCRYPTION_KEY", Fernet.generate_key().decode())
os.environ["VM_DATABASE_URL"] = "sqlite+aiosqlite:///./data/test_summary_edit_sync.db"

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.db.session import init_db
from app.main import _seed_admin, app

DB_PATH = "data/test_summary_edit_sync.db"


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


def _find(rows, sid):
    return next(s for s in rows if s["id"] == sid)


@pytest.mark.asyncio(loop_scope="session")
async def test_manager_summary_edit_updates_work_lists(client: AsyncClient):
    admin = await _login(client, "admin", "Admin@1234!")
    for uname, fname, role in [("se_mgr", "Mona Manager", "manager"), ("se_emp", "Ravi Kumar", "employee")]:
        cr = await client.post("/auth/register", headers=admin, json={
            "username": uname, "email": f"{uname}@co.com", "full_name": fname,
            "password": "User@1234!", "role": role, "department": "Engineering",
        })
        assert cr.status_code == 201, cr.text
    mgr = await _login(client, "se_mgr")
    emp = await _login(client, "se_emp")
    for h in (mgr, emp):
        assert (await client.post("/enroll/non-voice", json={"method": "pin", "pin": "123456"}, headers=h)).status_code == 200

    up = await client.post("/tasks/my-update", headers=emp, json={
        "task_title": "Login page", "task_status": "Completed",
        "pending_work": "Payment gateway", "tomorrow_plan": "Write unit tests",
    })
    assert up.status_code == 201, up.text
    sid = up.json()["summary"]["id"]
    # Dashboard sends pending / tomorrow as free text — they must land in the summary lists.
    assert up.json()["summary"]["pending_work"] == ["Payment gateway"]
    assert up.json()["summary"]["tomorrow_plan"] == ["Write unit tests"]

    # 1. Manager edits the summary TEXT (labelled sections) -> lists follow the text.
    r = await client.patch(f"/tasks/summaries/{sid}", headers=mgr, json={
        "english_summary": (
            "Ravi update — Completed: Login page; Payment gateway. "
            "Tomorrow's plan: Deploy to staging. Blockers noted: Waiting for API keys."
        ),
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["completed_work"] == ["Login page", "Payment gateway"]
    assert body["pending_work"] == []
    assert body["tomorrow_plan"] == ["Deploy to staging"]
    assert body["blockers"] == ["Waiting for API keys"]

    for rows in (
        (await client.get("/tasks/summaries", headers=mgr)).json(),
        (await client.get("/tasks/my-summaries", headers=emp)).json(),
    ):
        s = _find(rows, sid)
        assert s["completed_work"] == ["Login page", "Payment gateway"]
        assert s["pending_work"] == []
        assert s["tomorrow_plan"] == ["Deploy to staging"]
        assert len(s["tomorrow_plan_details"]) == 1

    # 2. Manager edits the LISTS only -> labelled text is rewritten to match.
    r = await client.patch(f"/tasks/summaries/{sid}", headers=mgr, json={
        "completed_work": ["Login page"],
        "pending_work": ["Payment gateway"],
        "tomorrow_plan": ["Deploy to staging", "Load tests"],
        "blockers": [],
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["pending_work"] == ["Payment gateway"]
    assert body["english_summary"] == (
        "Ravi update — Completed: Login page. Pending work: Payment gateway. "
        "Tomorrow's plan: Deploy to staging; Load tests."
    )

    # 3. Explicit lists win over the text when both are sent.
    r = await client.patch(f"/tasks/summaries/{sid}", headers=mgr, json={
        "english_summary": "Ravi had a productive day.",
        "completed_work": ["Login page", "Payment gateway"],
        "pending_work": [],
        "tomorrow_plan": ["Load tests"],
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["english_summary"] == "Ravi had a productive day."
    assert body["completed_work"] == ["Login page", "Payment gateway"]
    assert body["pending_work"] == []
    assert body["tomorrow_plan"] == ["Load tests"]

    # 4. Free-form text (no labels) is auto-sorted into the boxes.
    r = await client.patch(f"/tasks/summaries/{sid}", headers=mgr, json={
        "english_summary": "completed the web app, payment gateway is still pending and tomorrow I will write load tests",
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["completed_work"] == ["Web app"]
    assert body["pending_work"] == ["Payment gateway"]
    assert body["tomorrow_plan"] == ["Write load tests"]

    # 5. Free-form text with no work in it keeps the existing lists.
    r = await client.patch(f"/tasks/summaries/{sid}", headers=mgr, json={"english_summary": "Great day overall."})
    assert r.status_code == 200, r.text
    assert r.json()["completed_work"] == ["Web app"]
    assert r.json()["tomorrow_plan"] == ["Write load tests"]

    # 6. Live preview endpoint (manager only, saves nothing).
    pv = await client.post("/tasks/summaries/classify", headers=mgr, json={"text": "completed the web app"})
    assert pv.status_code == 200, pv.text
    assert pv.json()["completed_work"] == ["Web app"]
    assert pv.json()["source"] in ("rules", "llm")
    assert (await client.post("/tasks/summaries/classify", headers=emp, json={"text": "x"})).status_code == 403
    after = _find((await client.get("/tasks/summaries", headers=mgr)).json(), sid)
    assert after["english_summary"] == "Great day overall."
