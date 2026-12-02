"""
app/services/teams_webhook.py
100% free Microsoft Teams integration via:
  1. Direct Chat Deep Link (https://teams.microsoft.com/l/chat/0/0?users=<teams_id>&message=...) — zero setup, free on all Teams accounts
  2. Incoming Webhook / Free Teams Workflows Webhook URL (auto-posts JSON payload to channel or employee DM workflow)
"""
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple


def validate_teams_webhook_url(url: str, resolve: bool = False) -> str:
    """https-only + Teams/Power Automate domain allowlist (SSRF guard; DNS is checked at send time)."""
    from app.core.security.outbound import validate_outbound_url
    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    return validate_outbound_url(cleaned, "teams", resolve=resolve)


def mask_webhook_url(url: str) -> str:
    if not url:
        return ""
    if len(url) <= 28:
        return url[:10] + "…"
    return url[:24] + "…" + url[-8:]


def build_teams_chat_link(teams_id: Optional[str], message: str) -> Optional[str]:
    """
    Build a 100% free Microsoft Teams Deep Link to open/pre-fill a direct 1:1 chat
    from the Manager's Teams app straight to the employee's Teams ID / email.
    """
    tid = (teams_id or "").strip()
    if not tid:
        return None
    q = urllib.parse.urlencode({"users": tid, "message": message[:1500]})
    return f"https://teams.microsoft.com/l/chat/0/0?{q}"


def send_teams_message(
    webhook_url: str,
    title: str,
    text: str,
    facts: Optional[List[Dict[str, str]]] = None,
    theme_color: str = "A3492F",
    recipient_teams_id: Optional[str] = None,
) -> Tuple[bool, str]:
    """
    Post a formatted payload to a Microsoft Teams Incoming Webhook or Workflows Webhook.
    Includes recipient_teams_id so Power Automate / Workflows can also auto-route a DM.
    Returns (success, detail_message).
    """
    url = validate_teams_webhook_url(webhook_url)
    if not url:
        return False, "Microsoft Teams channel is not connected yet."

    sections = []
    if facts:
        sections.append({
            "facts": [
                {"name": str(f.get("name", ""))[:80], "value": str(f.get("value", ""))[:500]}
                for f in facts
            ],
            "markdown": True,
        })

    tid = (recipient_teams_id or "").strip()
    full_text = f"**To:** {tid}\n\n{text}" if tid else text

    payload: dict = {
        "@type": "MessageCard",
        "@context": "https://schema.org/extensions",
        "themeColor": theme_color,
        "summary": title[:120],
        "title": title[:160],
        "text": full_text[:3000],
        "teams_id": tid or None,
        "recipient_email": tid or None,
    }
    if sections:
        payload["sections"] = sections

    from app.core.security.outbound import OutboundBlocked, safe_request
    try:
        status_code, _ = safe_request("POST", url, "teams",
                                      headers={"Content-Type": "application/json; charset=utf-8"}, body=payload)
        if 200 <= status_code < 300:
            return True, "Delivered to the Microsoft Teams channel"
        return False, f"Teams returned HTTP {status_code}"
    except OutboundBlocked as exc:
        return False, f"Blocked by SSRF guard: {exc}"
    except urllib.error.HTTPError as exc:
        return False, f"Teams HTTP {exc.code}: {exc.reason}"
    except Exception as exc:
        return False, f"Teams connection error: {exc}"
