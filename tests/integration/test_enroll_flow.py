"""
tests/integration/test_enroll_flow.py
Integration test: register user → login → give consent → upload samples → complete
Run: pytest tests/integration/test_enroll_flow.py -v
"""
import os
os.environ["VM_SECRET_KEY"] = "test-secret-key-not-for-production"
from cryptography.fernet import Fernet
os.environ["VM_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
os.environ["VM_DATABASE_URL"] = "sqlite+aiosqlite:///./data/test_integration.db"

import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport
from app.main import app, _seed_admin
from app.db.session import init_db


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def client():
    if os.path.exists("data/test_integration.db"):
        os.remove("data/test_integration.db")
    await init_db()
    await _seed_admin()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.mark.asyncio
async def test_health(client):
    r = await client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


@pytest.mark.asyncio
async def test_login_admin(client):
    r = await client.post("/auth/login", data={
        "username": "admin", "password": "Admin@1234!"
    })
    assert r.status_code == 200
    data = r.json()
    assert "access_token" in data
    assert data["role"] == "admin"


@pytest.mark.asyncio
async def test_me_requires_auth(client):
    r = await client.get("/auth/me")
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_enroll_blocked_without_consent(client):
    # Login as admin
    r = await client.post("/auth/login", data={"username":"admin","password":"Admin@1234!"})
    token = r.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    # Try uploading sample without consent (non-admin would be blocked; admin is pre-enrolled)
    # Create a test employee first
    r2 = await client.post("/auth/register", json={
        "username": "testuser1", "email": "t1@test.com",
        "full_name": "Test User One", "password": "Test@1234!", "role": "employee"
    }, headers=headers)
    # Could be 201 or 409
    assert r2.status_code in (201, 409)
