"""
app/services/scheduled_jobs.py
Background security/compliance jobs (local, in-process):

  audit_chain_verify   daily HMAC chain verification; alerts admins if broken
  session_prune        drops expired refresh-token rows older than 30 days
  retention_purge      daily DPDP retention purge (if privacy.auto_retention is true)

Results are stored in scheduled_jobs so the Admin/Auditor UI can show them.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta

from sqlalchemy import delete, select

from app.config.settings import get_config
from app.core.security.audit import verify_audit_chain, write_audit
from app.core.security.auth import ensure_utc, utcnow
from app.db.models import RefreshToken, RoleEnum, User
from app.db.models_security import ScheduledJob

logger = logging.getLogger("voicemanager.jobs")
JOB_INTERVALS = {"audit_chain_verify": timedelta(hours=24), "session_prune": timedelta(hours=6),
                 "retention_purge": timedelta(hours=24), "workspace_due_soon": timedelta(hours=1),
                 "leave_sync": timedelta(hours=1)}


async def _due(db, name: str) -> bool:
    job = await db.get(ScheduledJob, name)
    if job is None or job.last_run_at is None:
        return True
    return utcnow() - ensure_utc(job.last_run_at) >= JOB_INTERVALS[name]


async def _record(db, name: str, status: str, result: dict) -> None:
    job = await db.get(ScheduledJob, name)
    if job is None:
        job = ScheduledJob(name=name)
        db.add(job)
    job.last_run_at = utcnow()
    job.last_status = status
    job.last_result = json.dumps(result, default=str)[:4000]


async def run_audit_chain_verification(db) -> dict:
    from app.services.notifications import push_notification
    res = await verify_audit_chain(db)
    await _record(db, "audit_chain_verify", "ok" if res["valid"] else "failed", res)
    await write_audit(db, "audit_chain_verified_scheduled", details={"valid": res["valid"], "rows": res["total_rows"]})
    if not res["valid"]:
        admins = (await db.execute(select(User).where(User.role.in_([RoleEnum.admin, RoleEnum.auditor]),
                                                      User.is_active == True))).scalars().all()  # noqa: E712
        for a in admins:
            await push_notification(db, a.id, "Audit chain integrity FAILED",
                                    f"Scheduled verification found a break at row {res['broken_at_id']} ({res.get('reason')}).",
                                    category="security", link_section="audit")
    return res


async def run_session_prune(db) -> dict:
    cutoff = utcnow() - timedelta(days=30)
    r = await db.execute(delete(RefreshToken).where(RefreshToken.expires_at < cutoff))
    res = {"deleted": r.rowcount or 0}
    await _record(db, "session_prune", "ok", res)
    return res


async def run_due_jobs(session_factory) -> dict:
    out = {}
    async with session_factory() as db:
        try:
            if await _due(db, "audit_chain_verify"):
                out["audit_chain_verify"] = await run_audit_chain_verification(db)
            if await _due(db, "session_prune"):
                out["session_prune"] = await run_session_prune(db)
            if get_config().get("privacy", {}).get("auto_retention", False) and await _due(db, "retention_purge"):
                from app.services.retention import run_retention_cleanup
                out["retention_purge"] = await run_retention_cleanup(db, actor_id=None)
                await _record(db, "retention_purge", "ok", out["retention_purge"])
            if await _due(db, "workspace_due_soon"):
                try:
                    from app.services.workspace.automation import scan_due_soon
                    res = await scan_due_soon(db)
                    await _record(db, "workspace_due_soon", "ok", res if isinstance(res, dict) else {"result": str(res)})
                except ImportError:
                    pass
            if await _due(db, "leave_sync"):
                try:
                    from app.services.people.leave import sync_user_leave
                    changed = 0
                    for u in (await db.execute(select(User).where(User.is_active == True))).scalars().all():  # noqa: E712
                        changed += int(bool(await sync_user_leave(db, u)))
                    await _record(db, "leave_sync", "ok", {"changed": changed})
                except ImportError:
                    pass
            await db.commit()
        except Exception as e:  # pragma: no cover - never crash the loop
            logger.exception("scheduled security job failed: %s", e)
            await db.rollback()
    return out


async def security_jobs_loop(session_factory, interval_seconds: int = 900) -> None:
    await asyncio.sleep(5)
    while True:
        await run_due_jobs(session_factory)
        await asyncio.sleep(interval_seconds)
