"""Meeting minutes: Decisions, Action Items, Blockers, Risks (+ a short summary). Rule-based by default."""
from __future__ import annotations

import re
from typing import List, Optional

from app.services.work_summarizer import BLOCKER_RX_V2, DECISION_RX_V2, RISK_RX_V2

_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+|;\s*")


def _sentences(text: str) -> List[str]:
    return [s.strip(" ,;") for s in _SENT_SPLIT.split(text or "") if len(s.strip(" ,;")) >= 4]


def action_items_from_items(items: list, names: dict) -> List[dict]:
    out = []
    for it in items:
        if it.status in ("rejected", "merged"):
            continue
        out.append({
            "item_id": it.id,
            "title": it.title,
            "owner": names.get(it.owner_id) or it.owner_spoken or "Unassigned",
            "due": it.due_date.isoformat() if it.due_date else None,
            "priority": it.priority,
            "state": it.status,
            "confidence_label": it.confidence_label,
        })
    return out


def build_rule_minutes(segments: List[dict], items: list, names: dict) -> dict:
    decisions, blockers, risks = [], [], []
    seen = set()
    speakers = set()
    for seg in segments:
        spk = seg.get("speaker_label") or "Speaker"
        speakers.add(spk)
        for s in _sentences(seg.get("text") or ""):
            entry = {"text": s[0].upper() + s[1:], "speaker": spk, "start_sec": seg.get("start_sec")}
            key = s.lower()
            if key in seen:
                continue
            if DECISION_RX_V2.search(s):
                decisions.append(entry)
                seen.add(key)
            elif BLOCKER_RX_V2.search(s):
                blockers.append(entry)
                seen.add(key)
            elif RISK_RX_V2.search(s):
                risks.append(entry)
                seen.add(key)
    actions = action_items_from_items(items, names)
    parts = [f"{len(speakers)} speaker(s), {len(segments)} turn(s)"]
    parts.append(f"{len(actions)} action item(s)")
    parts.append(f"{len(decisions)} decision(s)")
    parts.append(f"{len(blockers)} blocker(s)")
    parts.append(f"{len(risks)} risk(s)")
    summary = "Meeting with " + ", ".join(parts) + "."
    if decisions:
        summary += " Key decision: " + decisions[0]["text"].rstrip(".") + "."
    return {"summary": summary, "decisions": decisions, "action_items": actions, "blockers": blockers, "risks": risks}


def apply_llm_polish(minutes: dict, polish: Optional[dict]) -> dict:
    """Overlay validated LLM text onto the rule-based minutes (action items stay tied to review items)."""
    if not polish:
        return minutes
    out = dict(minutes)
    out["summary"] = polish["summary"]
    for k in ("decisions", "blockers", "risks"):
        out[k] = [{"text": t, "speaker": None, "start_sec": None} for t in polish[k]]
    return out


def minutes_to_text(minutes: dict) -> str:
    lines = [minutes.get("summary") or ""]
    for k in ("decisions", "blockers", "risks"):
        lines += [e.get("text", "") for e in minutes.get(k) or []]
    lines += [f"{a.get('title', '')} {a.get('owner', '')}" for a in minutes.get("action_items") or []]
    return "\n".join(x for x in lines if x)
