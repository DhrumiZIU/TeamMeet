"""
Meeting transcript → human-in-the-loop review proposals.

Each proposal carries a confidence score, a High/Medium/Low label and the plain-language reasons
behind it (owner match, due date, priority phrase, speaker identification, duplicates …) so the
reviewer can see *why* it was proposed. Nothing here creates Tasks — only accepted items do.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, List, Optional

from app.services.work_summarizer import (
    extract_action_items,
    find_possible_duplicates,
    match_user_by_spoken_name,
)

HIGH, MEDIUM, LOW = "High", "Medium", "Low"


def confidence_label(score: float) -> str:
    return HIGH if score >= 0.75 else (MEDIUM if score >= 0.5 else LOW)


def task_ref_label(task) -> str:
    key = getattr(task, "issue_key", None)
    return key if key else f"task {str(getattr(task, 'id', ''))[:8]}"


def _owner_match_quality(spoken: str, user) -> str:
    s = (spoken or "").strip().lower()
    full = (user.full_name or "").lower()
    if s in (full, (user.username or "").lower()) or s in full.split():
        return "exact"
    return "fuzzy"


@dataclass
class Proposal:
    title: str
    kind: str                    # task | delegation
    item_status: str
    owner_id: Optional[str]
    owner_name: Optional[str]
    owner_spoken: Optional[str]
    speaker_id: Optional[str]
    speaker_label: Optional[str]
    requires_confirmation: bool
    priority: str
    due_date: Optional[date]
    due_phrase: Optional[str]
    project: str
    complexity: str
    estimated_minutes: float
    confidence: float
    confidence_label: str
    reasons: List[str]
    source_segment_ids: List[str]
    source_text: str
    start_sec: Optional[float]
    duplicate_of_task_id: Optional[str] = None
    duplicate_of_label: Optional[str] = None
    duplicate_score: Optional[float] = None
    extra: Dict[str, Any] = field(default_factory=dict)


def score_candidate(cand, owner, owner_quality: Optional[str], speaker_resolution: Optional[str], low_conf_segment: bool,
                    dup: Optional[tuple], owner_out_of_scope: bool = False) -> tuple[float, List[str]]:
    score = 0.45
    reasons: List[str] = []
    if cand.owner_name:
        if owner is not None and owner_quality == "exact":
            score += 0.2
            reasons.append(f"Owner “{cand.owner_name}” matched to {owner.full_name}")
        elif owner is not None:
            score += 0.08
            reasons.append(f"Owner “{cand.owner_name}” fuzzy-matched to {owner.full_name} — please check")
        elif owner_out_of_scope:
            score -= 0.15
            reasons.append(f"Owner “{cand.owner_name}” is outside your scope — pick an owner")
        else:
            score -= 0.15
            reasons.append(f"Spoken owner “{cand.owner_name}” is not a known team member")
    elif owner is not None:
        score += 0.1
        reasons.append("Speaker's own action (no other owner named)")
    else:
        score -= 0.1
        reasons.append("No owner named and the speaker was not identified")
    if cand.explicit_command:
        score += 0.1
        reasons.append("Explicit assignment / command phrasing")
    for s in cand.signals[:1]:
        reasons.append("Detected from " + s)
    if cand.due:
        score += 0.1
        reasons.append(f"Due “{cand.due_phrase}” → {cand.due.isoformat()}")
    else:
        reasons.append("No due date mentioned")
    if cand.priority_phrase:
        score += 0.05
        reasons.append(f"Priority {cand.priority} from “{cand.priority_phrase}”")
    if speaker_resolution == "voice" and not low_conf_segment:
        score += 0.05
        reasons.append("Speaker identified by voice")
    elif speaker_resolution == "voice":
        score -= 0.05
        reasons.append("Low-confidence or overlapping speech")
    elif speaker_resolution == "name":
        reasons.append("Speaker matched by name in the transcript")
    else:
        score -= 0.1
        reasons.append("Speaker not identified")
    if len(cand.title.split()) < 2:
        score -= 0.1
        reasons.append("Very short title")
    if cand.language != "en":
        score -= 0.03
        reasons.append(f"Parsed from {'Hinglish' if cand.language == 'hinglish' else 'Gujlish'} phrasing")
    if cand.status == "Completed":
        reasons.append("Reported as already completed (logs work)")
    if dup:
        score -= 0.1
        reasons.append(f"Possible duplicate of {task_ref_label(dup[0])} ({int(round(dup[1] * 100))}% similar)")
    return max(0.05, min(0.98, round(score, 3))), reasons


def build_proposals(segments: List[dict], users: list, scoped_user_ids: set, open_tasks: list,
                    ref_date: Any, dup_threshold: float = 0.82) -> List[Proposal]:
    """
    segments: [{id, speaker_id, speaker_label, text, start_sec, identified, low_confidence}]
    users: active User rows (for name matching); scoped_user_ids: who the host may assign to.
    """
    by_id = {u.id: u for u in users}
    out: List[Proposal] = []
    seen: dict = {}
    for seg in segments:
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        speaker = by_id.get(seg.get("speaker_id")) if seg.get("speaker_id") else None
        for cand in extract_action_items(text, speaker_name=seg.get("speaker_label"), ref_date=ref_date):
            owner, quality, out_of_scope = None, None, False
            if cand.owner_name:
                m = match_user_by_spoken_name(cand.owner_name, users)
                if m is not None and m.id in scoped_user_ids:
                    owner, quality = m, _owner_match_quality(cand.owner_name, m)
                elif m is not None:
                    out_of_scope = True
            elif speaker is not None and speaker.id in scoped_user_ids:
                owner = speaker
            dups = find_possible_duplicates(cand.title, open_tasks, threshold=dup_threshold, limit=1)
            dup = dups[0] if dups else None
            resolution = None
            if speaker is not None:
                resolution = "voice" if seg.get("identified") else "name"
            score, reasons = score_candidate(cand, owner, quality, resolution, bool(seg.get("low_confidence")),
                                             dup, out_of_scope)
            is_delegation = cand.status != "Completed" and (
                (owner is not None and speaker is not None and owner.id != speaker.id)
                or (owner is not None and speaker is None and cand.owner_kind in ("delegation", "assignment"))
                or (owner is None and cand.owner_name is not None)
            )
            key = (cand.title.lower(), owner.id if owner else (cand.owner_name or "").lower(), cand.status)
            if key in seen:
                prev = seen[key]
                if seg.get("id") and seg["id"] not in prev.source_segment_ids:
                    prev.source_segment_ids.append(seg["id"])
                continue
            if is_delegation:
                reasons.append("Delegation — confirm the new owner before accepting")
            p = Proposal(
                title=cand.title, kind="delegation" if is_delegation else "task", item_status=cand.status,
                owner_id=owner.id if owner else None, owner_name=owner.full_name if owner else None,
                owner_spoken=cand.owner_name, speaker_id=speaker.id if speaker else None,
                speaker_label=seg.get("speaker_label"), requires_confirmation=is_delegation,
                priority=cand.priority if cand.priority in ("High", "Medium", "Low") else "Medium",
                due_date=cand.due, due_phrase=(cand.due_phrase or None) and cand.due_phrase[:64],
                project=cand.project or "Meeting", complexity=cand.complexity,
                estimated_minutes=float(cand.estimated_minutes or 60.0), confidence=score,
                confidence_label=confidence_label(score), reasons=reasons,
                source_segment_ids=[seg["id"]] if seg.get("id") else [], source_text=cand.source_text[:1000],
                start_sec=seg.get("start_sec"),
                duplicate_of_task_id=dup[0].id if dup else None,
                duplicate_of_label=task_ref_label(dup[0]) if dup else None,
                duplicate_score=round(dup[1], 3) if dup else None,
            )
            seen[key] = p
            out.append(p)
    return out
