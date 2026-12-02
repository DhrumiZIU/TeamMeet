"""
tests/integration/test_profile_and_settings.py
Integration test for Profile update, Change Password, TOTP 2FA, Fallback PIN, and /settings API.
"""
import os
os.environ["VM_SECRET_KEY"] = "test-secret-key-not-for-production"
from cryptography.fernet import Fernet
os.environ["VM_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
os.environ["VM_DATABASE_URL"] = "sqlite+aiosqlite:///./data/test_profile_settings.db"

import pyotp
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.config.settings import CONFIG_PATH, reload_config
from app.db.session import init_db
from app.main import _seed_admin, app


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def client():
    db_path = "data/test_profile_settings.db"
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


@pytest.mark.asyncio
async def test_profile_security_and_settings(client: AsyncClient):
    with open(CONFIG_PATH, "rb") as f:
        orig_cfg_bytes = f.read()

    try:
        # 1. Login as admin
        r = await client.post("/auth/login", data={"username": "admin", "password": "Admin@1234!"})
        assert r.status_code == 200
        admin_tok = r.json()["access_token"]
        admin_hdr = {"Authorization": f"Bearer {admin_tok}"}

        # 2. Create employee user
        r = await client.post(
            "/auth/register",
            headers=admin_hdr,
            json={
                "username": "rohit",
                "email": "rohit@company.com",
                "full_name": "Rohit Verma",
                "password": "User@1234!",
                "role": "employee",
                "department": "Engineering",
            },
        )
        assert r.status_code == 201

        r = await client.post("/auth/login", data={"username": "rohit", "password": "User@1234!"})
        assert r.status_code == 200
        emp_tok = r.json()["access_token"]
        emp_hdr = {"Authorization": f"Bearer {emp_tok}"}

        # 3. Profile PATCH /auth/me
        r = await client.patch(
            "/auth/me",
            headers=emp_hdr,
            json={"full_name": "Rohit K. Verma", "department": "Platform QA"},
        )
        assert r.status_code == 200
        assert r.json()["full_name"] == "Rohit K. Verma"
        assert r.json()["department"] == "Platform QA"

        # 4. Change password + verify new login
        r = await client.post(
            "/auth/change-password",
            headers=emp_hdr,
            json={"current_password": "Wrong@123!", "new_password": "User@5678!"},
        )
        assert r.status_code == 401

        r = await client.post(
            "/auth/change-password",
            headers=emp_hdr,
            json={"current_password": "User@1234!", "new_password": "User@5678!"},
        )
        assert r.status_code == 200

        r = await client.post("/auth/login", data={"username": "rohit", "password": "User@5678!"})
        assert r.status_code == 200
        emp_hdr = {"Authorization": f"Bearer {r.json()['access_token']}"}

        # 5. Setup & Verify TOTP 2FA
        r = await client.post("/auth/totp/setup", headers=emp_hdr)
        assert r.status_code == 200
        secret = r.json()["secret"]
        code = pyotp.TOTP(secret).now()

        r = await client.post("/auth/totp/enable", headers=emp_hdr, json={"code": code})
        assert r.status_code == 200
        assert r.json()["totp_enabled"] is True

        r = await client.get("/auth/me", headers=emp_hdr)
        assert r.json()["totp_enabled"] is True

        # Password-only login still succeeds without a 2FA code prompt
        r = await client.post("/auth/login", data={"username": "rohit", "password": "User@5678!"})
        assert r.status_code == 200
        assert "access_token" in r.json()

        # Disable TOTP
        r = await client.post("/auth/totp/disable", headers=emp_hdr, json={"password": "User@5678!"})
        assert r.status_code == 200
        assert r.json()["totp_enabled"] is False

        # 6. Fallback Attendance PIN
        r = await client.post("/auth/pin/setup", headers=emp_hdr, json={"password": "User@5678!", "pin": "123456"})
        assert r.status_code == 200
        assert r.json()["has_pin"] is True
        assert (await client.get("/auth/me", headers=emp_hdr)).json()["has_pin"] is True

        # 7. Settings RBAC: Employee read-only, Admin editable (requires enrollment for employee if require_enrolled)
        r = await client.get("/settings", headers=emp_hdr)
        assert r.status_code == 200
        assert r.json()["can_edit"] is False

        # Enroll check: employee is blocked from admin endpoint with 403
        r = await client.patch("/settings", headers=emp_hdr, json={"similarity_threshold": 0.52})
        assert r.status_code == 403

        r = await client.get("/settings", headers=admin_hdr)
        assert r.status_code == 200
        assert r.json()["can_edit"] is True

        r = await client.patch("/settings", headers=admin_hdr, json={"similarity_threshold": 0.52})
        assert r.status_code == 200
        assert r.json()["matching"]["similarity_threshold"] == 0.52
    finally:
        with open(CONFIG_PATH, "wb") as f:
            f.write(orig_cfg_bytes)
        reload_config()
