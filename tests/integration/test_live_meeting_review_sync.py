"""
tests/integration/test_live_meeting_review_sync.py
A live meeting finished from "Voice Host & Live Meeting" must show up in Meetings & Review:
transcript + minutes, the staged tasks as already-accepted items linked to those tasks (no duplicates),
and unmatched speech as open proposals.
"""
import io
import os
import wave

os.environ["VM_SECRET_KEY"] = "test-secret-key-not-for-production"
from cryptography.fernet import Fernet
os.environ.setdefault("VM_ENCRYPTION_KEY", Fernet.generate_key().decode())
os.environ["VM_DATABASE_URL"] = "sqlite+aiosqlite:///./data/test_live_meeting_review_sync.db"

from types import SimpleNamespace

import numpy as np
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from app.db.session import init_db
from app.main import _seed_admin, app

DB_PATH = "data/test_live_meeting_review_sync.db"


def _wav(seconds: float = 3.0, sr: int = 16000) -> bytes:
    t = np.arange(int(seconds * sr)) / sr
    sig = (0.3 * np.sin(2 * np.pi * 180 * t) * (1 + 0.5 * np.sin(2 * np.pi * 3 * t))
           + 0.02 * np.random.default_rng(0).standard_normal(len(t)))
    pcm = (np.clip(sig, -1, 1) * 32767).astype("<i2").tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm)
    return buf.getvalue()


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
async def test_live_meeting_appears_in_meetings_review(client: AsyncClient, monkeypatch):
    from app.api import live as live_api
    from app.db.models import Task
    from app.db.session import AsyncSessionLocal

    admin = await _login(client, "admin", "Admin@1234!")
    ids = {}
    for uname, fname, role in [("lm_mgr", "Lalita Livehost", "manager"), ("lm_emp", "Kiran Livespeaker", "employee")]:
        cr = await client.post("/auth/register", headers=admin, json={
            "username": uname, "email": f"{uname}@co.com", "full_name": fname,
            "password": "User@1234!", "role": role, "department": "Engineering",
        })
        assert cr.status_code == 201, cr.text
        ids[uname] = cr.json()["id"]
    mgr = await _login(client, "lm_mgr")
    emp = await _login(client, "lm_emp")
    for h in (mgr, emp):
        assert (await client.post("/enroll/non-voice", json={"method": "pin", "pin": "123456"}, headers=h)).status_code == 200

    segs = [
        dict(start_sec=0.0, end_sec=2.0, speaker_id=ids["lm_emp"], speaker_name="Kiran Livespeaker", identified=True,
             confidence_pct=90.0, raw_score=0.7, overlap_suspected=False, low_confidence=False, source_language="en",
             english_text="I finished the login page today and I still need to fix the payment bug."),
        dict(start_sec=2.1, end_sec=4.0, speaker_id=None, speaker_name="Unknown Speaker 1", identified=False,
             confidence_pct=30.0, raw_score=0.3, overlap_suspected=False, low_confidence=True, source_language="en",
             english_text="Someone should prepare the quarterly budget sheet by Friday."),
    ]
    monkeypatch.setattr(live_api, "diarize_audio", lambda *a, **k: [SimpleNamespace(**s) for s in segs])

    async with AsyncSessionLocal() as db:
        tasks_before = (await db.execute(select(func.count()).select_from(Task))).scalar_one()

    r = await client.post(
        "/live/diarize-meeting", headers=mgr,
        files={"file": ("meeting.wav", _wav(), "audio/wav")},
        data={"language_hint": "en", "auto_assign": "true", "stage_as_draft": "true"},
    )
    assert r.status_code == 200, r.text
    d = r.json()
    staged_ids = {t["id"] for s in d["speaker_summaries"] for t in s.get("assigned_tasks", [])}
    assert staged_ids, "live meeting should still stage tasks for the staging card"
    assert d.get("meeting_id"), "live meeting must be recorded in Meetings & Review"
    mid = d["meeting_id"]

    # Listed in Meetings & Review for the host
    listed = (await client.get("/meetings", headers=mgr)).json()["items"]
    assert any(m["id"] == mid for m in listed)

    # Transcript is there
    detail = (await client.get(f"/meetings/{mid}", headers=mgr)).json()
    seg_texts = " ".join(s.get("text", "") for s in detail.get("segments", []))
    assert "login page" in seg_texts and "budget sheet" in seg_texts

    # Staged tasks appear as accepted items linked to the real tasks (no duplicate proposals for them)
    items = (await client.get(f"/meetings/{mid}/review", headers=mgr)).json()
    accepted = [i for i in items if i["status"] == "accepted"]
    assert {i["created_task_id"] for i in accepted} == staged_ids
    proposed_titles = " ".join(i["title"].lower() for i in items if i["status"] == "proposed")
    assert "login page" not in proposed_titles and "payment bug" not in proposed_titles
    # Unmatched speech is open for review
    assert "budget" in proposed_titles

    # No extra tasks were created by recording the meeting
    async with AsyncSessionLocal() as db:
        tasks_after = (await db.execute(select(func.count()).select_from(Task))).scalar_one()
    assert tasks_after - tasks_before == len(staged_ids)

    # The employee who spoke can see the meeting too
    emp_list = (await client.get("/meetings", headers=emp)).json()["items"]
    assert any(m["id"] == mid for m in emp_list)

    # Tests share one database across modules: remove what this test created so org-wide views
    # (e.g. Ask-AI "latest daily reports") in later modules start clean.
    from sqlalchemy import delete
    from app.db.models import MeetingSummary
    from app.db.models_meetings import Meeting, MeetingReviewItem, MeetingTranscriptSegment
    async with AsyncSessionLocal() as db:
        user_ids = list(ids.values())
        await db.execute(delete(MeetingReviewItem).where(MeetingReviewItem.meeting_id == mid))
        await db.execute(delete(MeetingTranscriptSegment).where(MeetingTranscriptSegment.meeting_id == mid))
        await db.execute(delete(Meeting).where(Meeting.id == mid))
        await db.execute(delete(MeetingSummary).where(MeetingSummary.user_id.in_(user_ids)))
        await db.execute(delete(Task).where(Task.assignee_id.in_(user_ids)))
        await db.commit()
