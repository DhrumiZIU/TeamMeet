"""
app/api/challenge.py
POST /challenge – issues single-use 30-second liveness challenge phrase (en / hi / gu).
"""
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config
from app.core.security.audit import write_audit
from app.core.security.auth import get_current_user
from app.core.security.liveness import issue_challenge
from app.db.models import User
from app.db.session import get_db

router = APIRouter(tags=["liveness"])


class ChallengeRequest(BaseModel):
    language: str = "en"


@router.post("/challenge")
async def create_challenge(
    request: Request,
    body: ChallengeRequest = ChallengeRequest(),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    ch = await issue_challenge(db, user_id=current_user.id, language=body.language)
    await write_audit(
        db,
        "liveness_challenge_issued",
        actor_id=current_user.id,
        details={"challenge_id": ch.id, "language": ch.language},
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    return {
        "challenge_id": ch.id,
        "phrase": ch.phrase,
        "language": ch.language,
        "expires_at": ch.expires_at.isoformat(),
        "expires_in_seconds": int(get_config()["liveness"]["challenge_expire_seconds"]),
    }
