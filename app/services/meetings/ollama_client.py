"""
Optional local LLM (Ollama) — OFF by default, loopback only, strict JSON schema, always falls back.

  • enabled only when meetings.ollama_enabled (config) or the admin DB override is true
  • the URL must resolve to a loopback address (127.0.0.0/8, ::1, localhost) — anything else is refused
  • proxies disabled, redirects refused, short timeout
  • the model's JSON is validated against a tiny schema; ANY error/timeout/invalid field → None,
    and callers keep the rule-based result
"""
from __future__ import annotations

import json
import logging
import urllib.request
from typing import Any, Callable, Optional

from app.services.meetings.settings_store import meetings_cfg
from app.services.work_summarizer import is_loopback_url, loopback_opener

logger = logging.getLogger("taskmeet.meetings.llm")

DEFAULT_URL = "http://127.0.0.1:11434"


def ollama_settings() -> dict:
    cfg = meetings_cfg()
    return {
        "url": str(cfg.get("ollama_url", DEFAULT_URL)).rstrip("/"),
        "model": str(cfg.get("ollama_model", "llama3.2:1b")),
        "timeout": float(cfg.get("ollama_timeout_seconds", 15)),
    }


def _post_json(url: str, payload: dict, timeout: float) -> dict:
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with loopback_opener().open(req, timeout=timeout) as resp:  # nosec B310 - loopback-validated URL
        raw = resp.read(2_000_000)
    return json.loads(raw.decode("utf-8"))


def generate_json(prompt: str, validator: Callable[[Any], Optional[dict]], enabled: bool,
                  settings: Optional[dict] = None) -> Optional[dict]:
    """Run one Ollama /api/generate call with format=json and validate. None on any failure."""
    if not enabled:
        return None
    s = settings or ollama_settings()
    if not is_loopback_url(s["url"]):
        logger.warning("Ollama URL refused (not loopback).")
        return None
    try:
        body = _post_json(f"{s['url']}/api/generate",
                          {"model": s["model"], "prompt": prompt, "stream": False, "format": "json",
                           "options": {"temperature": 0}}, s["timeout"])
        parsed = json.loads(body.get("response", "") or "{}")
        return validator(parsed)
    except Exception as exc:  # timeout, connection refused, bad JSON …
        logger.info("Ollama unavailable/invalid (%s) — using the rule-based path.", type(exc).__name__)
        return None


def _str_list(v: Any, max_items: int = 25, max_len: int = 300) -> Optional[list]:
    if not isinstance(v, list) or len(v) > max_items:
        return None
    out = []
    for x in v:
        if not isinstance(x, str):
            return None
        x = " ".join(x.split())
        if not x or len(x) > max_len:
            return None
        out.append(x)
    return out


def validate_minutes_polish(obj: Any) -> Optional[dict]:
    """Strict schema: {summary: str, decisions: [str], blockers: [str], risks: [str], titles: [{index:int, title:str}]}"""
    if not isinstance(obj, dict):
        return None
    allowed = {"summary", "decisions", "blockers", "risks", "titles"}
    if set(obj) - allowed or not {"summary", "decisions", "blockers", "risks"} <= set(obj):
        return None
    summary = obj.get("summary")
    if not isinstance(summary, str) or not summary.strip() or len(summary) > 1200:
        return None
    out = {"summary": " ".join(summary.split())}
    for k in ("decisions", "blockers", "risks"):
        lst = _str_list(obj.get(k))
        if lst is None:
            return None
        out[k] = lst
    titles = obj.get("titles", [])
    if not isinstance(titles, list) or len(titles) > 50:
        return None
    clean_titles = []
    for t in titles:
        if not isinstance(t, dict) or set(t) != {"index", "title"}:
            return None
        if not isinstance(t["index"], int) or isinstance(t["index"], bool) or not isinstance(t["title"], str):
            return None
        title = " ".join(t["title"].split())
        if not (3 <= len(title) <= 120):
            return None
        clean_titles.append({"index": t["index"], "title": title})
    out["titles"] = clean_titles
    return out


def polish_minutes(transcript_lines: list, minutes: dict, proposal_titles: list, enabled: bool) -> Optional[dict]:
    """Ask the local LLM to tidy minutes + proposal titles. Returns validated JSON or None (→ keep rule-based)."""
    if not enabled:
        return None
    transcript = "\n".join(transcript_lines)[:12000]
    prompt = (
        "You turn a software team meeting transcript into concise English minutes. "
        "Reply with ONLY a JSON object with exactly these keys: "
        '"summary" (string, <= 3 sentences), "decisions" (array of strings), "blockers" (array of strings), '
        '"risks" (array of strings), "titles" (array of {"index": int, "title": string}) where each title is a '
        "short imperative rewrite of the numbered action item with the same index. Do not invent facts.\n\n"
        f"Draft minutes: {json.dumps(minutes)[:4000]}\n"
        f"Action items: {json.dumps([{'index': i, 'title': t} for i, t in enumerate(proposal_titles)])[:4000]}\n"
        f"Transcript:\n{transcript}"
    )
    res = generate_json(prompt, validate_minutes_polish, enabled)
    if res is None:
        return None
    res["titles"] = [t for t in res["titles"] if 0 <= t["index"] < len(proposal_titles)]
    return res
