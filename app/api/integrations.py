"""
app/api/integrations.py
100% Free Local & Webhook Integrations:
  1. Microsoft Teams (Direct Chat Deep Link to employee's Teams ID + optional Free Incoming/Workflows Webhook)
"""
import copy
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config, save_config
from app.core.security.audit import write_audit
from app.core.security.auth import require_manager, require_meeting_manager, require_supervisor
from app.core.security.crypto import open_secret, seal_secret
from app.db.models import Task, User
from app.db.session import get_db
from app.services.teams_webhook import (
    build_teams_chat_link,
    mask_webhook_url,
    send_teams_message,
    validate_teams_webhook_url,
)

router = APIRouter(prefix="/integrations", tags=["integrations"])


class TeamsConfigBody(BaseModel):
    webhook_url: str = Field("", max_length=1000)
    auto_broadcast: bool = False


class TeamsSendBody(BaseModel):
    title: str = Field(..., min_length=2, max_length=160)
    message: str = Field(..., min_length=2, max_length=3000)
    facts: Optional[List[Dict[str, str]]] = None
    recipient_user_id: Optional[str] = None
    teams_id: Optional[str] = None


@router.get("/teams")
async def get_teams_status(actor: User = Depends(require_supervisor)):
    cfg = get_config()
    integ = cfg.get("integrations", {})
    url = open_secret(integ.get("teams_webhook_url", "")) or ""
    return {
        "configured": bool(url),
        "webhook_url_masked": mask_webhook_url(url),
        "auto_broadcast": bool(integ.get("teams_auto_broadcast", False)),
    }


@router.post("/teams/config")
async def save_teams_config(
    body: TeamsConfigBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_manager),
):
    try:
        clean_url = validate_teams_webhook_url(body.webhook_url)
    except ValueError as exc:
        raise HTTPException(422, str(exc))

    cfg = copy.deepcopy(get_config())
    cfg.setdefault("integrations", {})
    cfg["integrations"]["teams_webhook_url"] = seal_secret(clean_url) if clean_url else ""
    cfg["integrations"]["teams_auto_broadcast"] = bool(body.auto_broadcast)
    save_config(cfg)

    await write_audit(
        db,
        "teams_webhook_updated",
        actor_id=actor.id,
        details={"configured": bool(clean_url), "auto_broadcast": bool(body.auto_broadcast)},
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    return {
        "configured": bool(clean_url),
        "webhook_url_masked": mask_webhook_url(clean_url),
        "auto_broadcast": bool(body.auto_broadcast),
    }


@router.post("/teams/test")
async def test_teams_webhook(actor: User = Depends(require_supervisor)):
    cfg = get_config()
    url = open_secret(cfg.get("integrations", {}).get("teams_webhook_url", "")) or ""
    if not url:
        raise HTTPException(400, "Connect a Microsoft Teams channel in Settings first (or add employee Teams IDs in their profiles for direct chat).")
    ok, detail = send_teams_message(
        url,
        title="TaskMeet Connection Test",
        text=f"Hello from TaskMeet! Triggered by **{actor.full_name}** ({actor.role.value}).",
        facts=[{"name": "Mode", "value": "Team channel notification"}],
    )
    if not ok:
        raise HTTPException(502, detail)
    return {"ok": True, "detail": detail}


@router.post("/teams/send")
async def send_to_teams(
    body: TeamsSendBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(require_supervisor),
):
    """
    Free dual-mode Teams delivery:
    1. If employee has a `teams_id` (from profile/enrollment), builds a direct free Microsoft Teams chat deep link
       pre-addressed to that employee from the Manager's Teams.
    2. If a free Teams Incoming/Workflows Webhook URL is also configured, posts automatically to the channel/workflow.
    """
    target_teams_id = (body.teams_id or "").strip() or None
    target_name = None
    if not target_teams_id and body.recipient_user_id:
        u = (await db.execute(select(User).where(User.id == body.recipient_user_id))).scalar_one_or_none()
        if u:
            target_teams_id = getattr(u, "teams_id", None) or u.email
            target_name = u.full_name

    plain_msg = f"{body.title}\n\n{body.message}"
    if body.facts:
        plain_msg += "\n" + "\n".join(f"- {f.get('name')}: {f.get('value')}" for f in body.facts)

    chat_url = build_teams_chat_link(target_teams_id, plain_msg)
    cfg = get_config()
    webhook_url = open_secret(cfg.get("integrations", {}).get("teams_webhook_url", "")) or ""

    webhook_sent = False
    webhook_detail = None
    if webhook_url:
        webhook_sent, webhook_detail = send_teams_message(
            webhook_url,
            title=body.title,
            text=body.message,
            facts=body.facts,
            recipient_teams_id=target_teams_id,
        )

    if not webhook_sent and not chat_url:
        raise HTTPException(
            400,
            "No employee Teams ID or connected Teams channel found. Ask the employee to add their Microsoft Teams ID in My Profile, or connect a Teams channel in Settings.",
        )

    await write_audit(
        db,
        "teams_message_sent",
        actor_id=actor.id,
        details={"title": body.title, "teams_id": target_teams_id, "webhook_sent": webhook_sent},
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    return {
        "ok": True,
        "webhook_sent": webhook_sent,
        "detail": webhook_detail or f"Direct Microsoft Teams chat ready for {target_name or target_teams_id}",
        "teams_id": target_teams_id,
        "teams_chat_url": chat_url,
    }
