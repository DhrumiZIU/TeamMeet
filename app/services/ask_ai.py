"""
app/services/ask_ai.py
Free local natural-language Ask-AI assistant over team / employee operational data.
Respects strict role permissions (employees only query their own data; managers/admins query all,
sub-managers only their department). Supports text and voice queries (voice is transcribed to English
first, then answered here) and always returns {answer, sources, permission_scoped}.

The engine is rule-based (no external model). It detects what the question is about (a person, a time
window, a status, a priority, a project …), filters the role-scoped tasks/reports accordingly and answers
with the matching items — instead of falling back to a generic snapshot.
"""
import json
import re
from collections import Counter
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security.auth import ensure_utc, utcnow, visible_users_for_actor
from app.db.models import Attendance, AttendanceTypeEnum, DecisionEnum, MeetingSummary, RoleEnum, SpoofEvent, Task, User

MAX_ITEMS = 8

_STOPWORDS = {
    "the", "and", "for", "are", "was", "were", "with", "what", "which", "who", "whom", "whose", "when", "where",
    "how", "many", "much", "any", "all", "show", "list", "give", "tell", "about", "from", "that", "this", "these",
    "those", "have", "has", "had", "does", "did", "doing", "done", "can", "could", "would", "should", "please",
    "task", "tasks", "team", "today", "tomorrow", "week", "month", "is", "my", "me", "our", "your", "there",
    "status", "update", "updates", "report", "reports", "work", "working", "on", "in", "of", "to", "a", "an",
    "get", "find", "need", "want", "know", "let", "see", "you", "i", "we", "it", "its", "be", "been", "being",
}

HELP_EXAMPLES = [
    "Who has the most pending tasks?",
    "Which tasks are due today / tomorrow / this week?",
    "What is overdue?",
    "What is blocked? / Which tasks have issues raised?",
    "What did <name> complete this week?",
    "What is <name> working on?",
    "Show high priority tasks",
    "Which tasks are in progress?",
    "Who is on leave?",
    "Which project is delayed?",
    "Give me a team summary",
]


# ── small helpers ─────────────────────────────────────────────────────────────

def _has(low: str, *phrases: str) -> bool:
    """Word-boundary match for any phrase (so 'check' does not match 'checklist')."""
    return any(re.search(r"(?<![a-z0-9])" + re.escape(p) + r"(?![a-z0-9])", low) for p in phrases)


def _d(dt) -> Optional[date]:
    return ensure_utc(dt).date() if dt else None


def _is_open(t: Task) -> bool:
    return (t.status or "") != "Completed"


def _completed_on(t: Task) -> Optional[date]:
    if (t.status or "") != "Completed":
        return None
    return _d(getattr(t, "resolved_at", None) or t.updated_at)


def _bullets(lines: List[str], limit: int = MAX_ITEMS) -> str:
    shown = [f"- {x}" for x in lines[:limit]]
    if len(lines) > limit:
        shown.append(f"…and {len(lines) - limit} more")
    return "\n".join(shown)


def _task_sources(items: Iterable[Task], limit: int = MAX_ITEMS) -> List[dict]:
    return [{"type": "task", "id": t.id, "title": t.title} for t in list(items)[:limit]]


def _json_list(raw) -> List[str]:
    try:
        val = json.loads(raw or "[]")
        return [str(x) for x in val if str(x).strip()] if isinstance(val, list) else []
    except (TypeError, ValueError):
        return []


def _time_window(low: str, today: date):
    """Return (label, start, end) for a time phrase in the question, or None."""
    if _has(low, "today", "tonight"):
        return ("today", today, today)
    if _has(low, "tomorrow"):
        t = today + timedelta(days=1)
        return ("tomorrow", t, t)
    if _has(low, "yesterday"):
        y = today - timedelta(days=1)
        return ("yesterday", y, y)
    if _has(low, "last week", "past week", "previous week"):
        start = today - timedelta(days=today.weekday() + 7)
        return ("last week", start, start + timedelta(days=6))
    if _has(low, "this week", "week"):
        start = today - timedelta(days=today.weekday())
        return ("this week", start, start + timedelta(days=6))
    if _has(low, "this month", "month"):
        start = today.replace(day=1)
        nxt = (start + timedelta(days=32)).replace(day=1)
        return ("this month", start, nxt - timedelta(days=1))
    return None


def _match_user(low: str, users: List[User]) -> Optional[User]:
    """Find the person the question is about. Full name > username > first name (word boundary)."""
    for u in users:
        if u.full_name and _has(low, u.full_name.lower()):
            return u
    for u in users:
        if u.username and len(u.username) >= 3 and _has(low, u.username.lower()):
            return u
    candidates = []
    for u in users:
        if u.role in (RoleEnum.admin, RoleEnum.auditor):
            continue  # "System Administrator" must not match the word "system"
        first = (u.full_name or "").strip().split()[0].lower() if (u.full_name or "").strip() else ""
        if len(first) >= 3 and first not in _STOPWORDS and _has(low, first):
            candidates.append(u)
    return candidates[0] if candidates else None


# ── main entry point ─────────────────────────────────────────────────────────

async def answer_ask_ai(
    db: AsyncSession,
    question: str,
    current_user: User,
) -> Dict[str, Any]:
    """Answer natural-language operational questions directly from the local DB with source links."""
    q = (question or "").strip()
    low = " ".join(q.lower().replace("?", " ").replace("’", "'").split())
    is_manager = current_user.role in (RoleEnum.sub_manager, RoleEnum.manager, RoleEnum.admin, RoleEnum.auditor)
    scoped = not is_manager

    # Role-scoped data (sub_manager isolated to own department, employee to own data)
    if is_manager:
        all_u = list((await db.execute(select(User).where(User.is_active == True))).scalars().all())  # noqa: E712
        users = visible_users_for_actor(current_user, all_u)
        uid_set = {u.id for u in users}
        all_tasks = list((await db.execute(select(Task))).scalars().all())
        tasks = [t for t in all_tasks if t.assignee_id in uid_set]
        unassigned = [t for t in all_tasks if not t.assignee_id] if current_user.role in (RoleEnum.manager, RoleEnum.admin) else []
        summaries = [
            s for s in (await db.execute(select(MeetingSummary).order_by(MeetingSummary.meeting_date.desc()).limit(200))).scalars().all()
            if s.user_id in uid_set and s.resolution_method != "manager_feedback"
        ][:80]
    else:
        users = [current_user]
        tasks = list((await db.execute(select(Task).where(Task.assignee_id == current_user.id))).scalars().all())
        unassigned = []
        summaries = list((await db.execute(
            select(MeetingSummary).where(MeetingSummary.user_id == current_user.id)
            .order_by(MeetingSummary.meeting_date.desc()).limit(30)
        )).scalars().all())
        summaries = [s for s in summaries if s.resolution_method != "manager_feedback"]

    users_by_id = {u.id: u for u in users}
    today = utcnow().date()

    def who(t: Task) -> str:
        if not t.assignee_id:
            return "Unassigned"
        u = users_by_id.get(t.assignee_id)
        return u.full_name if u else "Unknown"

    def line(t: Task, show_who: bool = True) -> str:
        bits = [t.title]
        meta = []
        if show_who and is_manager:
            meta.append(who(t))
        if t.project:
            meta.append(t.project)
        if t.deadline and _is_open(t):
            meta.append(f"due {_d(t.deadline).isoformat()}")
        if t.priority == "High":
            meta.append("High priority")
        return bits[0] + (f" ({', '.join(meta)})" if meta else "")

    def none_msg(what: str) -> str:
        return f"You have no {what}." if not is_manager else f"There are no {what} in your team."

    open_tasks = [t for t in tasks if _is_open(t)]
    overdue = [t for t in open_tasks if t.deadline and _d(t.deadline) < today]
    issues = [t for t in open_tasks if (t.workflow_state or "") == "Issue Raised"]
    window = _time_window(low, today)

    # 0. Greetings / help
    if not low or low in {"hi", "hello", "hey", "help", "hii", "hello there"} or _has(low, "what can you", "how do i use", "what should i ask"):
        return {
            "answer": "I can answer questions about tasks, deadlines, blockers, daily reports and the team. Try:\n" + _bullets(HELP_EXAMPLES, 20),
            "sources": [], "permission_scoped": scoped,
        }

    # 1. Security / spoof alerts (manager/admin/auditor only)
    if _has(low, "spoof", "spoofing", "security", "attack", "replay", "impersonation", "impersonate", "alert", "alerts"):
        if not is_manager:
            return {
                "answer": "Access restricted: only managers, admins, or auditors can inspect organization-wide spoof alerts.",
                "sources": [], "permission_scoped": True,
            }
        spoofs = list((await db.execute(select(SpoofEvent).order_by(SpoofEvent.created_at.desc()).limit(10))).scalars().all())
        if not spoofs:
            return {"answer": "No replay or spoof alerts have been recorded.", "sources": [], "permission_scoped": True}
        lines = []
        sources = []
        for s in spoofs[:5]:
            u = users_by_id.get(s.user_id)
            lines.append(f"{s.spoof_type} (score {s.spoof_score}) on {u.full_name if u else 'another user'}")
            sources.append({"type": "spoof_event", "id": s.id})
        return {"answer": f"{len(spoofs)} recent replay/spoof alert(s):\n" + _bullets(lines), "sources": sources, "permission_scoped": True}

    # 2. Questions about one person
    person = _match_user(low, users) if is_manager else None
    if person:
        ut = [t for t in tasks if t.assignee_id == person.id]
        u_open = [t for t in ut if _is_open(t)]
        u_done = [t for t in ut if not _is_open(t)]
        u_overdue = [t for t in u_open if t.deadline and _d(t.deadline) < today]
        u_issues = [t for t in u_open if (t.workflow_state or "") == "Issue Raised"]
        u_sums = [s for s in summaries if s.user_id == person.id]
        name = person.full_name
        if window and _has(low, "complete", "completed", "finish", "finished", "done", "did", "closed"):
            lbl, start, end = window
            hits = [t for t in u_done if _completed_on(t) and start <= _completed_on(t) <= end]
            ans = (f"{name} completed {len(hits)} task(s) {lbl}:\n" + _bullets([line(t, False) for t in hits])) if hits \
                else f"{name} has not completed any tasks {lbl}."
            return {"answer": ans, "sources": _task_sources(hits), "permission_scoped": False}
        if _has(low, "complete", "completed", "finish", "finished", "done", "did", "closed", "achieve", "achieved"):
            ans = (f"{name} has completed {len(u_done)} task(s):\n" + _bullets([line(t, False) for t in u_done])) if u_done \
                else f"{name} has not completed any tasks yet."
            return {"answer": ans, "sources": _task_sources(u_done), "permission_scoped": False}
        if _has(low, "overdue", "late", "delayed", "behind", "missed"):
            ans = (f"{name} has {len(u_overdue)} overdue task(s):\n" + _bullets([line(t, False) for t in u_overdue])) if u_overdue \
                else f"{name} has no overdue tasks."
            return {"answer": ans, "sources": _task_sources(u_overdue), "permission_scoped": False}
        if _has(low, "block", "blocked", "blocker", "blockers", "issue", "issues", "stuck", "problem"):
            lines = [f"{t.title}: {t.issue_note or 'issue raised'}" for t in u_issues]
            for s in u_sums[:3]:
                lines += [f"From daily report: {b}" for b in _json_list(s.blockers)]
            ans = (f"{name}'s blockers and raised issues:\n" + _bullets(lines)) if lines else f"{name} has no blockers or raised issues."
            return {"answer": ans, "sources": _task_sources(u_issues), "permission_scoped": False}
        if _has(low, "report", "summary", "update", "stand-up", "standup", "said"):
            if not u_sums:
                return {"answer": f"No daily reports from {name} yet.", "sources": [], "permission_scoped": False}
            s = u_sums[0]
            when = _d(s.meeting_date).isoformat() if s.meeting_date else "recently"
            ans = f"Latest daily report from {name} ({when}):\n{s.summary or '—'}"
            pend = _json_list(s.pending_work) if hasattr(s, "pending_work") else []
            if pend:
                ans += "\nPending: " + "; ".join(pend[:5])
            return {"answer": ans, "sources": [{"type": "meeting_summary", "id": s.id, "employee": name}], "permission_scoped": False}
        # general profile ("What is Harsh working on?", "How is Dhrumi doing?")
        in_prog = [t for t in u_open if t.status == "In Progress"]
        parts = [f"{name}{' (on leave)' if getattr(person, 'on_leave', False) else ''}: {len(u_open)} open task(s), "
                 f"{len(in_prog)} in progress, {len(u_done)} completed, {len(u_overdue)} overdue, {len(u_issues)} with issues raised."]
        if u_open:
            parts.append("Working on:\n" + _bullets([line(t, False) for t in sorted(u_open, key=lambda t: (t.status != "In Progress", t.deadline is None, ensure_utc(t.deadline) if t.deadline else 0))], 6))
        if u_sums:
            parts.append(f"Latest daily report: {u_sums[0].summary or '—'}")
        return {"answer": "\n".join(parts), "sources": _task_sources(u_open, 6), "permission_scoped": False}

    # 3. Raised issues on tasks
    if _has(low, "issue", "issues", "raised", "raise"):
        if not issues:
            return {"answer": none_msg("tasks with issues raised"), "sources": [], "permission_scoped": scoped}
        lines = [f"{line(t)} — {t.issue_note or 'no details'}" for t in issues]
        return {"answer": f"{len(issues)} task(s) with issues raised:\n" + _bullets(lines), "sources": _task_sources(issues), "permission_scoped": scoped}

    # 4. Blockers
    if _has(low, "block", "blocked", "blocker", "blockers", "stuck", "problem", "problems", "impediment", "risk", "risks"):
        lines = [f"{line(t)} — issue: {t.issue_note or 'raised'}" for t in issues]
        sources = _task_sources(issues)
        for s in summaries[:30]:
            for b in _json_list(s.blockers):
                u = users_by_id.get(s.user_id)
                lines.append(f"{u.full_name if u else 'Team member'} (daily report): {b}")
                sources.append({"type": "meeting_summary", "id": s.id, "employee": u.full_name if u else ""})
        for t in overdue:
            if t not in issues and t.priority == "High":
                lines.append(f"{line(t)} — high priority and overdue")
        if not lines:
            return {"answer": "Nothing is blocked right now: no raised issues, no blockers in daily reports and no overdue high-priority tasks.",
                    "sources": [], "permission_scoped": scoped}
        return {"answer": "Current blockers:\n" + _bullets(lines), "sources": sources[:MAX_ITEMS], "permission_scoped": scoped}

    # 5. Leave
    if _has(low, "leave", "on leave", "vacation", "holiday", "off today", "out of office"):
        if not is_manager:
            return {"answer": "You are marked on leave." if getattr(current_user, "on_leave", False) else "You are not marked on leave.",
                    "sources": [], "permission_scoped": True}
        on_leave = [u.full_name for u in users if getattr(u, "on_leave", False)]
        ans = (f"{len(on_leave)} team member(s) on leave:\n" + _bullets(on_leave)) if on_leave else "Nobody in your team is marked on leave."
        return {"answer": ans, "sources": [], "permission_scoped": False}

    # 6. Attendance
    if _has(low, "attendance", "checked in", "check-in", "check in", "checkin", "absent", "present", "missed stand-up", "missed standup", "missed the stand-up"):
        att_rows = list((await db.execute(select(Attendance).order_by(Attendance.timestamp.desc()).limit(300))).scalars().all())
        if not is_manager:
            mine = [a for a in att_rows if a.user_id == current_user.id and _d(a.timestamp) == today]
            return {"answer": f"You have {len(mine)} attendance record(s) today.", "sources": [], "permission_scoped": True}
        checked = {a.user_id for a in att_rows if a.type == AttendanceTypeEnum.checkin and _d(a.timestamp) == today
                   and a.decision == DecisionEnum.accept and a.user_id in users_by_id}
        missed = [u.full_name for u in users if u.role in (RoleEnum.employee, RoleEnum.sub_manager, RoleEnum.manager)
                  and not getattr(u, "on_leave", False) and u.id not in checked]
        return {
            "answer": f"Today {len(checked)} team member(s) checked in. Not checked in ({len(missed)}): {', '.join(missed) or 'None'}.",
            "sources": [], "permission_scoped": False,
        }

    # 7. Workload ranking
    if _has(low, "most pending", "most tasks", "most open", "highest pending", "workload", "busiest", "overloaded",
            "least", "free", "capacity", "available", "who should", "lightest", "fewest"):
        if not is_manager:
            return {"answer": f"You currently have {len(open_tasks)} open task(s):\n" + (_bullets([line(t) for t in open_tasks]) or "- None"),
                    "sources": _task_sources(open_tasks), "permission_scoped": True}
        members = [u for u in users if u.role in (RoleEnum.employee, RoleEnum.sub_manager, RoleEnum.manager)]
        counts = Counter(t.assignee_id for t in open_tasks if t.assignee_id)
        if _has(low, "least", "free", "available", "lightest", "fewest", "who should", "capacity"):
            ranked = sorted(members, key=lambda u: (getattr(u, "on_leave", False), counts.get(u.id, 0)))
            lines = [f"{u.full_name}: {counts.get(u.id, 0)} open task(s){' (on leave)' if getattr(u, 'on_leave', False) else ''}" for u in ranked]
            return {"answer": "Lightest workload first (best candidates for new work):\n" + _bullets(lines, 6),
                    "sources": [{"type": "user", "id": u.id, "name": u.full_name} for u in ranked[:6]], "permission_scoped": False}
        if not counts:
            return {"answer": "There are zero open tasks across the team.", "sources": [], "permission_scoped": False}
        ranked = counts.most_common(8)
        lines = []
        for uid, cnt in ranked:
            od = sum(1 for t in overdue if t.assignee_id == uid)
            lines.append(f"{users_by_id[uid].full_name if uid in users_by_id else 'Unknown'}: {cnt} open task(s){f', {od} overdue' if od else ''}")
        return {"answer": "Open tasks per person (most first):\n" + _bullets(lines),
                "sources": [{"type": "user", "id": uid, "name": users_by_id[uid].full_name} for uid, _ in ranked if uid in users_by_id],
                "permission_scoped": False}

    # 8. Unassigned
    if _has(low, "unassigned", "not assigned", "no assignee", "without assignee"):
        if not is_manager:
            return {"answer": "Unassigned tasks are only visible to managers.", "sources": [], "permission_scoped": True}
        ua = [t for t in unassigned if _is_open(t)]
        ans = (f"{len(ua)} open unassigned task(s):\n" + _bullets([line(t, False) for t in ua])) if ua else "There are no unassigned open tasks."
        return {"answer": ans, "sources": _task_sources(ua), "permission_scoped": False}

    # 9. Projects (delayed / per project)
    if _has(low, "project", "projects"):
        by_proj: Dict[str, Dict[str, int]] = {}
        for t in tasks:
            p = by_proj.setdefault(t.project or "General", {"open": 0, "done": 0, "overdue": 0})
            if _is_open(t):
                p["open"] += 1
                if t in overdue:
                    p["overdue"] += 1
            else:
                p["done"] += 1
        if not by_proj:
            return {"answer": none_msg("projects with tasks"), "sources": [], "permission_scoped": scoped}
        if _has(low, "delay", "delayed", "late", "behind", "overdue", "at risk", "slipping"):
            late = sorted(((n, v) for n, v in by_proj.items() if v["overdue"]), key=lambda x: -x[1]["overdue"])
            if not late:
                return {"answer": "No project is delayed — none has overdue tasks.", "sources": [], "permission_scoped": scoped}
            lines = [f"{n}: {v['overdue']} overdue of {v['open']} open task(s)" for n, v in late]
            return {"answer": f"{len(late)} delayed project(s):\n" + _bullets(lines),
                    "sources": _task_sources([t for t in overdue]), "permission_scoped": scoped}
        lines = []
        for n, v in sorted(by_proj.items(), key=lambda x: -(x[1]["open"] + x[1]["done"])):
            total = v["open"] + v["done"]
            pct = round(100 * v["done"] / total) if total else 0
            od_txt = f", {v['overdue']} overdue" if v["overdue"] else ""
            lines.append(f"{n}: {v['done']}/{total} done ({pct}%), {v['open']} open{od_txt}")
        return {"answer": "Projects:\n" + _bullets(lines), "sources": [], "permission_scoped": scoped}

    # 10. Due dates (today / tomorrow / this week / upcoming)
    if _has(low, "due", "deadline", "deadlines", "upcoming", "next"):
        if window:
            lbl, start, end = window
        else:
            lbl, start, end = ("in the next 7 days", today, today + timedelta(days=7))
        hits = sorted([t for t in open_tasks if t.deadline and start <= _d(t.deadline) <= end], key=lambda t: ensure_utc(t.deadline))
        if not hits:
            return {"answer": none_msg(f"open tasks due {lbl}"), "sources": [], "permission_scoped": scoped}
        return {"answer": f"{len(hits)} open task(s) due {lbl}:\n" + _bullets([line(t) for t in hits]),
                "sources": _task_sources(hits), "permission_scoped": scoped}

    # 11. Overdue
    if _has(low, "overdue", "late", "delay", "delayed", "past due", "missed deadline", "behind"):
        if not overdue:
            return {"answer": none_msg("overdue tasks"), "sources": [], "permission_scoped": scoped}
        od = sorted(overdue, key=lambda t: ensure_utc(t.deadline))
        lines = [f"{line(t)} — {(today - _d(t.deadline)).days} day(s) late" for t in od]
        return {"answer": f"{len(od)} overdue task(s):\n" + _bullets(lines), "sources": _task_sources(od), "permission_scoped": scoped}

    # 12. Priority
    if _has(low, "high priority", "priority", "urgent", "critical", "important"):
        want = "Low" if _has(low, "low priority") else ("Medium" if _has(low, "medium priority") else "High")
        hits = [t for t in open_tasks if (t.priority or "Medium") == want]
        if not hits:
            return {"answer": none_msg(f"open {want.lower()}-priority tasks"), "sources": [], "permission_scoped": scoped}
        return {"answer": f"{len(hits)} open {want.lower()}-priority task(s):\n" + _bullets([line(t) for t in hits]),
                "sources": _task_sources(hits), "permission_scoped": scoped}

    # 13. Status lists
    if _has(low, "in progress", "in-progress", "ongoing", "working on", "currently doing", "doing now"):
        hits = [t for t in open_tasks if t.status == "In Progress"]
        if not hits:
            return {"answer": none_msg("tasks in progress"), "sources": [], "permission_scoped": scoped}
        return {"answer": f"{len(hits)} task(s) in progress:\n" + _bullets([line(t) for t in hits]), "sources": _task_sources(hits), "permission_scoped": scoped}

    if _has(low, "completed", "complete", "finished", "finish", "done", "closed", "accomplished", "achieved"):
        done = [t for t in tasks if not _is_open(t)]
        lbl = "so far"
        if window:
            lbl, start, end = window
            done = [t for t in done if _completed_on(t) and start <= _completed_on(t) <= end]
        done.sort(key=lambda t: _completed_on(t) or date.min, reverse=True)
        if not done:
            return {"answer": none_msg(f"tasks completed {lbl}"), "sources": [], "permission_scoped": scoped}
        return {"answer": f"{len(done)} task(s) completed {lbl}:\n" + _bullets([line(t) for t in done]), "sources": _task_sources(done), "permission_scoped": scoped}

    if _has(low, "pending", "open", "to do", "todo", "not started", "remaining", "left"):
        hits = [t for t in open_tasks if t.status == "Pending"] if _has(low, "not started", "to do", "todo") else open_tasks
        if not hits:
            return {"answer": none_msg("open tasks"), "sources": [], "permission_scoped": scoped}
        lead = "You have" if not is_manager else "The team has"
        return {"answer": f"{lead} {len(hits)} open task(s):\n" + _bullets([line(t) for t in hits]), "sources": _task_sources(hits), "permission_scoped": scoped}

    # 14. Daily reports
    if _has(low, "daily report", "daily reports", "stand-up", "standup", "summary of today", "reports", "report", "summaries"):
        recent = summaries[:6]
        if not recent:
            return {"answer": "No daily reports have been recorded yet.", "sources": [], "permission_scoped": scoped}
        lines = []
        for s in recent:
            u = users_by_id.get(s.user_id)
            lines.append(f"{u.full_name if u else 'Team member'} ({_d(s.meeting_date).isoformat() if s.meeting_date else '—'}): {(s.summary or '—')[:160]}")
        return {"answer": "Latest daily reports:\n" + _bullets(lines),
                "sources": [{"type": "meeting_summary", "id": s.id} for s in recent], "permission_scoped": scoped}

    # 15. Team / personal summary
    if _has(low, "summary", "overview", "how is", "how are", "how's", "progress", "doing", "performance", "productivity", "snapshot", "status"):
        return _summary_answer(tasks, open_tasks, overdue, issues, users, summaries, is_manager, today)

    # 16. Free-text search over task titles / projects / notes / reports
    words = [w for w in re.findall(r"[a-z0-9]+", low) if len(w) >= 3 and w not in _STOPWORDS]
    if words:
        def score(t: Task) -> int:
            # title/project hits count double compared with notes/description hits
            head = f"{t.title} {t.project or ''}".lower()
            body = f"{t.notes or ''} {t.description or ''}".lower()
            return sum(2 if _has(head, w) else (1 if _has(body, w) else 0) for w in words)
        scored = [(score(t), t) for t in tasks + unassigned]
        best = max((s for s, _ in scored), default=0)
        task_hits = [t for s, t in sorted(scored, key=lambda x: -x[0]) if s > 0 and s == best]
        if task_hits:
            return {"answer": f"I found {len(task_hits)} task(s) matching \"{q}\":\n" + _bullets([f"{line(t)} — {t.status}" for t in task_hits]),
                    "sources": _task_sources(task_hits), "permission_scoped": scoped}

    return {
        "answer": "I could not find anything for that question in your tasks or daily reports. You can ask, for example:\n" + _bullets(HELP_EXAMPLES, 20),
        "sources": [], "permission_scoped": scoped,
    }


def _summary_answer(tasks, open_tasks, overdue, issues, users, summaries, is_manager, today) -> Dict[str, Any]:
    total = len(tasks)
    done = total - len(open_tasks)
    pct = round(100 * done / total) if total else 0
    in_prog = sum(1 for t in open_tasks if t.status == "In Progress")
    week_start = today - timedelta(days=today.weekday())
    done_week = sum(1 for t in tasks if _completed_on(t) and _completed_on(t) >= week_start)
    due_today = sum(1 for t in open_tasks if t.deadline and _d(t.deadline) == today)
    lines = [
        f"{done}/{total} tasks completed ({pct}%) — {done_week} this week",
        f"{len(open_tasks)} open: {in_prog} in progress, {due_today} due today, {len(overdue)} overdue",
        f"{len(issues)} task(s) with issues raised",
        f"{len(summaries)} daily report(s) on record",
    ]
    if is_manager:
        counts = Counter(t.assignee_id for t in open_tasks if t.assignee_id)
        by_id = {u.id: u for u in users}
        if counts:
            uid, cnt = counts.most_common(1)[0]
            if uid in by_id:
                lines.append(f"Heaviest workload: {by_id[uid].full_name} ({cnt} open)")
        on_leave = [u.full_name for u in users if getattr(u, "on_leave", False)]
        if on_leave:
            lines.append(f"On leave: {', '.join(on_leave)}")
    head = "Team summary:" if is_manager else "Your summary:"
    return {"answer": head + "\n" + _bullets(lines, 10), "sources": _task_sources(overdue, 5), "permission_scoped": not is_manager}
