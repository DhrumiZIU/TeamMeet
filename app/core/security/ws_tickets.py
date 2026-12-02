"""
app/core/security/ws_tickets.py
Single-use, 30-second WebSocket tickets (SECURITY item 2).

The browser obtains a ticket with an authenticated POST /live/ticket and opens
ws://…/live?ticket=<opaque>. Tickets are random, bound to user + token_version +
session id + Origin, expire after 30 s and are deleted on first use, so a
leaked URL (logs, history) is useless. Access tokens never appear in URLs.
"""
from __future__ import annotations

import secrets
import threading
import time
from typing import Optional

TICKET_TTL_SECONDS = 30.0
_lock = threading.Lock()
_tickets: dict[str, dict] = {}


def issue_ticket(user_id: str, token_version: int, sid: Optional[str], origin: Optional[str],
                 ttl: float = TICKET_TTL_SECONDS) -> str:
    ticket = secrets.token_urlsafe(32)
    now = time.monotonic()
    with _lock:
        for k in [k for k, v in _tickets.items() if v["exp"] < now]:
            _tickets.pop(k, None)
        _tickets[ticket] = {"user_id": user_id, "tv": int(token_version), "sid": sid, "origin": origin,
                            "exp": now + ttl}
    return ticket


def consume_ticket(ticket: str) -> Optional[dict]:
    """Return the ticket payload once; None if unknown, expired or already used."""
    if not ticket or len(ticket) > 100:
        return None
    with _lock:
        data = _tickets.pop(ticket, None)
    if not data or data["exp"] < time.monotonic():
        return None
    return data
