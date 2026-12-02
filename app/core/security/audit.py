"""
app/core/security/audit.py
Tamper-evident, hash-chained audit log (SECURITY item 11).

v1 rows: SHA-256(action|actor|target|details|ts|prev_hash)            hash_alg = "sha256" / NULL
v2 rows: HMAC-SHA256(key, action|actor|target|details|ts|prev|ip|ua)   hash_alg = "hmac-sha256"

The HMAC key comes from VM_AUDIT_KEY (or is derived from VM_SECRET_KEY with HKDF),
so someone with only DB write access can no longer recompute a valid chain.
Verification walks both kinds; once the first HMAC row appears, any later SHA-256
row is treated as tampering (no downgrade). Details are redacted: tokens,
passwords, biometrics and direct PII are never written.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AuditLog

HMAC_ALG = "hmac-sha256"
_REDACT_KEY_RE = re.compile(
    r"(pass(word)?|token|secret|pin|totp|otp|email|phone|mobile|embedding|vector|audio|wav|transcript|"
    r"full_name|address|cookie|authorization|api_key|webhook|ssn|aadhaar|pan)", re.I)
_MAX_DETAIL_CHARS = 4000


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _audit_key() -> bytes:
    explicit = os.environ.get("VM_AUDIT_KEY")
    if explicit:
        return explicit.encode()
    base = os.environ.get("VM_SECRET_KEY", "CHANGE_ME_IN_PRODUCTION_ENV").encode()
    # HKDF-SHA256 (RFC 5869) with a fixed context → a key distinct from the JWT key.
    prk = hmac.new(b"taskmeet-audit-salt-v1", base, hashlib.sha256).digest()
    return hmac.new(prk, b"taskmeet-audit-chain-v1\x01", hashlib.sha256).digest()


def redact(details: Any, _depth: int = 0) -> Any:
    """Recursively redact sensitive keys; never log tokens, biometrics or PII."""
    if _depth > 6:
        return "[truncated]"
    if isinstance(details, dict):
        out = {}
        for k, v in details.items():
            if _REDACT_KEY_RE.search(str(k)):
                out[k] = "[redacted]"
            else:
                out[k] = redact(v, _depth + 1)
        return out
    if isinstance(details, (list, tuple)):
        return [redact(v, _depth + 1) for v in list(details)[:100]]
    if isinstance(details, (bytes, bytearray)):
        return "[binary redacted]"
    if isinstance(details, str) and len(details) > 1000:
        return details[:1000] + "…"
    return details


def _norm_ts(timestamp: datetime) -> str:
    if timestamp.tzinfo is not None:
        timestamp = timestamp.astimezone(timezone.utc).replace(tzinfo=None)
    return timestamp.isoformat()


def compute_hmac(action: str, actor_id: Optional[str], target_id: Optional[str], details: Optional[str],
                 timestamp: datetime, prev_hash: Optional[str], ip: Optional[str], ua: Optional[str]) -> str:
    raw = f"{action}|{actor_id}|{target_id}|{details}|{_norm_ts(timestamp)}|{prev_hash}|{ip}|{ua}"
    return hmac.new(_audit_key(), raw.encode(), hashlib.sha256).hexdigest()


def client_meta(request) -> tuple[Optional[str], Optional[str]]:
    if request is None:
        return None, None
    ip = request.client.host if getattr(request, "client", None) else None
    ua = (request.headers.get("user-agent") or "")[:255] or None
    return ip, ua


async def write_audit(
    db: AsyncSession,
    action: str,
    actor_id: Optional[str] = None,
    target_id: Optional[str] = None,
    details: Optional[Any] = None,
    ip_address: Optional[str] = None,
    request=None,
    user_agent: Optional[str] = None,
) -> AuditLog:
    """
    Append a new HMAC-chained audit entry. Call db.commit() afterwards to persist.
    Pass `request=` to capture IP + user agent automatically.
    """
    req_ip, req_ua = client_meta(request)
    ip_address = ip_address or req_ip
    user_agent = (user_agent or req_ua or None)
    result = await db.execute(select(AuditLog.row_hash).order_by(AuditLog.id.desc()).limit(1))
    prev_hash = result.scalar_one_or_none()

    details_str = None
    if details is not None:
        details_str = json.dumps(redact(details), default=str, sort_keys=True)[:_MAX_DETAIL_CHARS]
    ts = utcnow()
    row_hash = compute_hmac(action, actor_id, target_id, details_str, ts, prev_hash, ip_address, user_agent)

    entry = AuditLog(
        action=action,
        actor_id=actor_id,
        target_id=target_id,
        details=details_str,
        ip_address=ip_address,
        user_agent=user_agent,
        timestamp=ts,
        prev_hash=prev_hash,
        row_hash=row_hash,
        hash_alg=HMAC_ALG,
    )
    db.add(entry)
    return entry


def _expected_hash(row: AuditLog, prev_hash: Optional[str]) -> str:
    if (row.hash_alg or "sha256") == HMAC_ALG:
        return compute_hmac(row.action, row.actor_id, row.target_id, row.details, row.timestamp, prev_hash,
                            row.ip_address, row.user_agent)
    return AuditLog.compute_hash(action=row.action, actor_id=row.actor_id, target_id=row.target_id,
                                 details=row.details, timestamp=row.timestamp, prev_hash=prev_hash)


async def verify_audit_chain(db: AsyncSession) -> dict:
    """
    Walk every audit row in order and recompute hashes.
    Returns {"valid", "broken_at_id", "total_rows", "legacy_rows", "hmac_rows", "reason"}.
    """
    result = await db.execute(select(AuditLog).order_by(AuditLog.id.asc()))
    rows: list[AuditLog] = list(result.scalars().all())

    prev_hash = None
    seen_hmac = False
    legacy = hm = 0
    for row in rows:
        alg = row.hash_alg or "sha256"
        if alg == HMAC_ALG:
            seen_hmac = True
            hm += 1
        else:
            legacy += 1
            if seen_hmac:
                return {"valid": False, "broken_at_id": row.id, "total_rows": len(rows), "legacy_rows": legacy,
                        "hmac_rows": hm, "reason": "downgrade: legacy SHA-256 row after HMAC rows"}
        if row.prev_hash != prev_hash or not hmac.compare_digest(_expected_hash(row, prev_hash), row.row_hash or ""):
            return {"valid": False, "broken_at_id": row.id, "total_rows": len(rows), "legacy_rows": legacy,
                    "hmac_rows": hm, "reason": "hash mismatch"}
        prev_hash = row.row_hash

    return {"valid": True, "broken_at_id": None, "total_rows": len(rows), "legacy_rows": legacy,
            "hmac_rows": hm, "reason": None}


def sign_export(payload: dict) -> dict:
    """Wrap an export in a detached HMAC-SHA256 signature over canonical JSON."""
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    sig = hmac.new(_audit_key(), body.encode(), hashlib.sha256).hexdigest()
    return {"payload": payload, "signature": {"alg": "HMAC-SHA256", "value": sig,
                                              "key_id": hashlib.sha256(_audit_key()).hexdigest()[:12]}}


def verify_export(doc: dict) -> bool:
    body = json.dumps(doc.get("payload"), sort_keys=True, separators=(",", ":"), default=str)
    expected = hmac.new(_audit_key(), body.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, (doc.get("signature") or {}).get("value", ""))
