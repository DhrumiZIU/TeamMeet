"""
tests/integration/test_reenroll_consent.py
Regression: recording a voice sample returned HTTP 500 (MultipleResultsFound) when the user
had given consent more than once — e.g. after "Re-record my voice", a page refresh during
enrollment, or an aborted earlier attempt. Every /enroll/sample call then crashed.
"""
import os

os.environ["VM_SECRET_KEY"] = "test-secret-key-not-for-production"
from cryptography.fernet import Fernet
os.environ.setdefault("VM_ENCRYPTION_KEY", Fernet.generate_key().decode())
os.environ["VM_DATABASE_URL"] = "sqlite+aiosqlite:///./data/test_reenroll_consent.db"

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.db.models import Consent, User
from app.db.session import AsyncSessionLocal, init_db
from app.main import _seed_admin, app

DB_PATH = "data/test_reenroll_consent.db"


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


async def _active_consents(username: str) -> int:
    async with AsyncSessionLocal() as db:
        uid = (await db.execute(select(User.id).where(User.username == username))).scalar_one()
        rows = (await db.execute(
            select(Consent).where(Consent.user_id == uid, Consent.withdrawn_at == None)  # noqa: E711
        )).scalars().all()
        return len(rows)


@pytest.mark.asyncio(loop_scope="session")
async def test_sample_upload_survives_repeated_consent(client: AsyncClient):
    r = await client.post("/auth/login", data={"username": "admin", "password": "Admin@1234!"})
    admin = {"Authorization": f"Bearer {r.json()['access_token']}"}
    cr = await client.post("/auth/register", headers=admin, json={
        "username": "re_enroll", "email": "re_enroll@co.com", "full_name": "Re Enroll",
        "password": "User@1234!", "role": "employee", "department": "QA",
    })
    assert cr.status_code == 201, cr.text
    r = await client.post("/auth/login", data={"username": "re_enroll", "password": "User@1234!"})
    h = {"Authorization": f"Bearer {r.json()['access_token']}"}

    consent = {"agreed": True, "version": "1.0", "user_agent": "pytest"}
    for _ in range(3):  # refresh / retry the enrollment page three times
        assert (await client.post("/enroll/consent", headers=h, json=consent)).status_code == 200
    assert await _active_consents("re_enroll") == 1

    # Re-record wipes the voice and the page asks for consent again
    assert (await client.post("/me/re-record", headers=h, data={"password": "User@1234!"})).status_code == 200
    assert (await client.post("/enroll/consent", headers=h, json=consent)).status_code == 200

    r = await client.post(
        "/enroll/sample", headers=h,
        files={"file": ("s.webm", b"not really audio", "audio/webm")},
        data={"sample_index": "0", "device_info": "{}"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["quality_ok"] is False  # rejected cleanly, not a server crash


@pytest.mark.asyncio(loop_scope="session")
async def test_sample_upload_with_legacy_duplicate_consents(client: AsyncClient):
    """Users who already have several active consent rows (existing data) can still record."""
    async with AsyncSessionLocal() as db:
        u = (await db.execute(select(User).where(User.username == "re_enroll"))).scalar_one()
        db.add_all([Consent(user_id=u.id, version="1.0", purpose="legacy") for _ in range(2)])
        await db.commit()
    r = await client.post("/auth/login", data={"username": "re_enroll", "password": "User@1234!"})
    h = {"Authorization": f"Bearer {r.json()['access_token']}"}
    r = await client.post(
        "/enroll/sample", headers=h,
        files={"file": ("s.webm", b"not really audio", "audio/webm")},
        data={"sample_index": "1", "device_info": "{}"},
    )
    assert r.status_code == 200, r.text
