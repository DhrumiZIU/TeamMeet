"""
app/services/workspace/reports.py — agile & flow reports computed from issues + the activity log.

  burndown / burnup / velocity / sprint report  (sprint snapshots + status history)
  cumulative flow, cycle time, lead time, created vs resolved  (status history per day)
  capacity  (leave-aware; reuses analytics.fair_performance_scores for Fair Score + What-If Leave)

Issues created before the activity log existed fall back to created_at / started_at / resolved_at.
"""
from __future__ import annotations

import json
import statistics
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import get_config
from app.core.security import scope
from app.core.security.auth import ensure_utc, utcnow
from app.db.models import RoleEnum, Task, User
from app.db.models_workspace import WsActivity, WsProject, WsSprint
from app.services.workspace.constants import CATEGORIES
from app.services.workspace.issues import remaining_hours

MAX_DAYS = 180
_BUCKETS = ((0, 1, "< 1d"), (1, 2, "1–2d"), (2, 4, "2–4d"), (4, 7, "4–7d"), (7, 14, "1–2w"), (14, 30, "2–4w"),
            (30, 10**6, "30d+"))


def _days(start: date, end: date) -> list[date]:
    n = max(0, min(MAX_DAYS, (end - start).days))
    return [start + timedelta(days=i) for i in range(n + 1)]


def _eod(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=UTC) + timedelta(days=1)


async def _status_events(db: AsyncSession, task_ids: Iterable[str]) -> dict[str, list[tuple[datetime, str, str]]]:
    ids = list(task_ids)
    out: dict[str, list] = defaultdict(list)
    for chunk in (ids[i:i + 500] for i in range(0, len(ids), 500)):
        rows = (await db.execute(select(WsActivity).where(WsActivity.task_id.in_(chunk), WsActivity.field == "status")
                                 .order_by(WsActivity.created_at, WsActivity.id))).scalars().all()
        for r in rows:
            meta = json.loads(r.meta) if r.meta else {}
            out[r.task_id].append((ensure_utc(r.created_at), meta.get("from_cat") or "todo", meta.get("to_cat") or "todo"))
    return out


def timeline(task: Task, evts: list[tuple[datetime, str, str]]) -> list[tuple[datetime, str]]:
    """[(since, category)] for one issue, oldest first."""
    created = ensure_utc(task.created_at) or utcnow()
    if evts:
        out = [(created, evts[0][1])]
        out += [(ts, to_cat) for ts, _, to_cat in evts]
        return out
    out = [(created, "todo")]
    if task.started_at:
        out.append((ensure_utc(task.started_at), "progress"))
    if task.ws_category == "done":
        out.append((ensure_utc(task.resolved_at) or ensure_utc(task.updated_at) or created, "done"))
    elif task.ws_category in ("progress", "blocked"):
        out.append((ensure_utc(task.started_at) or created, task.ws_category))
    return out


def category_at(tl: list[tuple[datetime, str]], when: datetime) -> str | None:
    """Category at `when`, or None if the issue did not exist yet."""
    if not tl or when < tl[0][0]:
        return None
    cat = tl[0][1]
    for ts, c in tl:
        if ts <= when:
            cat = c
        else:
            break
    return cat


def _points(tasks: list[Task]) -> tuple[dict[str, float], str]:
    """Story points per issue, or 1 per issue when nothing is estimated."""
    pts = {t.id: float(t.story_points or 0.0) for t in tasks}
    if sum(pts.values()) <= 0:
        return {t.id: 1.0 for t in tasks}, "issues"
    return pts, "points"


# ── Sprint reports ─────────────────────────────────────────────────────────────

async def _sprint_scope(db: AsyncSession, sprint: WsSprint) -> tuple[list[Task], dict[str, datetime]]:
    committed = {x["id"] for x in json.loads(sprint.start_snapshot or "[]")}
    carried = {x["id"] for x in json.loads(sprint.end_snapshot or "{}").get("carried", [])}
    current = {t for t in (await db.execute(select(Task.id).where(Task.sprint_id == sprint.id))).scalars().all()}
    ids = committed | carried | current
    tasks = list((await db.execute(select(Task).where(Task.id.in_(ids)))).scalars().all()) if ids else []
    start = ensure_utc(sprint.start_date) or ensure_utc(sprint.created_at)
    added: dict[str, datetime] = {}
    rows = (await db.execute(select(WsActivity).where(WsActivity.task_id.in_(ids), WsActivity.field == "sprint_id",
                                                      WsActivity.new_value == sprint.id))).scalars().all() if ids else []
    for r in rows:
        added[r.task_id] = max(added.get(r.task_id, start), ensure_utc(r.created_at))
    joined = {t.id: (start if t.id in committed else added.get(t.id, start)) for t in tasks}
    return tasks, joined


async def burn_charts(db: AsyncSession, sprint: WsSprint) -> dict:
    tasks, joined = await _sprint_scope(db, sprint)
    pts, unit = _points(tasks)
    evts = await _status_events(db, [t.id for t in tasks])
    tls = {t.id: timeline(t, evts.get(t.id, [])) for t in tasks}
    start = (ensure_utc(sprint.start_date) or ensure_utc(sprint.created_at)).date()
    end_dt = ensure_utc(sprint.end_date) or utcnow()
    end = end_dt.date()
    today = (ensure_utc(sprint.completed_at) or utcnow()).date()
    days = _days(start, end)
    committed_total = sum(pts[t.id] for t in tasks if joined[t.id].date() <= start)
    labels, remaining, completed, scope_line, ideal = [], [], [], [], []
    for i, d in enumerate(days):
        labels.append(d.isoformat())
        ideal.append(round(committed_total * (1 - i / max(1, len(days) - 1)), 2))
        if d > today:
            remaining.append(None)
            completed.append(None)
            scope_line.append(None)
            continue
        eod = _eod(d)
        in_scope = [t for t in tasks if joined[t.id] < eod]
        done = sum(pts[t.id] for t in in_scope if category_at(tls[t.id], eod) == "done")
        total = sum(pts[t.id] for t in in_scope)
        remaining.append(round(total - done, 2))
        completed.append(round(done, 2))
        scope_line.append(round(total, 2))
    return {"sprint_id": sprint.id, "unit": unit, "labels": labels, "ideal": ideal, "remaining": remaining,
            "completed": completed, "scope": scope_line}


async def velocity(db: AsyncSession, project_id: str, limit: int = 8) -> dict:
    sprints = list((await db.execute(select(WsSprint).where(WsSprint.project_id == project_id,
                                                            WsSprint.state == "completed")
                                     .order_by(WsSprint.completed_at.desc()).limit(limit))).scalars().all())
    rows = []
    for s in reversed(sprints):
        start = json.loads(s.start_snapshot or "[]")
        end = json.loads(s.end_snapshot or "{}")
        rows.append({"sprint_id": s.id, "name": s.name,
                     "committed": round(sum(x.get("points", 0) for x in start), 2),
                     "completed": round(sum(x.get("points", 0) for x in end.get("completed", [])), 2),
                     "completed_issues": len(end.get("completed", [])), "carried_issues": len(end.get("carried", []))})
    avg = round(statistics.mean(r["completed"] for r in rows), 2) if rows else 0.0
    return {"sprints": rows, "average_velocity": avg}


async def sprint_report(db: AsyncSession, sprint: WsSprint) -> dict:
    tasks, _ = await _sprint_scope(db, sprint)
    by_id = {t.id: t for t in tasks}
    committed = {x["id"] for x in json.loads(sprint.start_snapshot or "[]")}
    end = json.loads(sprint.end_snapshot or "{}")
    carried = {x["id"] for x in end.get("carried", [])}

    def brief(t: Task) -> dict:
        return {"id": t.id, "key": t.issue_key, "title": t.title, "status": t.ws_status, "category": t.ws_category,
                "points": t.story_points, "carry_forward_count": int(t.carry_forward_count or 0)}

    in_sprint = [t for t in tasks if t.sprint_id == sprint.id]
    completed = [t for t in in_sprint if t.ws_category == "done"]
    not_completed = [t for t in in_sprint if t.ws_category != "done"] + [by_id[i] for i in carried if i in by_id]
    added = [t for t in tasks if t.id not in committed and (t.sprint_id == sprint.id or t.id in carried)]
    removed = [t for t in tasks if t.id in committed and t.sprint_id != sprint.id and t.id not in carried]
    return {"sprint_id": sprint.id, "name": sprint.name, "state": sprint.state, "goal": sprint.goal,
            "completed": [brief(t) for t in completed], "not_completed": [brief(t) for t in not_completed],
            "added_during_sprint": [brief(t) for t in added], "removed": [brief(t) for t in removed],
            "carried_to": end.get("target_name"),
            "summary": {"committed_issues": len(committed), "completed_issues": len(completed),
                        "completed_points": round(sum(float(t.story_points or 0) for t in completed), 2)}}


# ── Flow reports ───────────────────────────────────────────────────────────────

async def _project_tasks(db: AsyncSession, project_id: str, visibility) -> list[Task]:
    return list((await db.execute(select(Task).where(Task.ws_project_id == project_id, visibility))).scalars().all())


async def cumulative_flow(db: AsyncSession, project_id: str, visibility, days: int = 30) -> dict:
    tasks = await _project_tasks(db, project_id, visibility)
    evts = await _status_events(db, [t.id for t in tasks])
    tls = {t.id: timeline(t, evts.get(t.id, [])) for t in tasks}
    today = utcnow().date()
    span = _days(today - timedelta(days=min(days, MAX_DAYS)), today)
    series = {c: [] for c in CATEGORIES}
    for d in span:
        eod = _eod(d)
        counts = defaultdict(int)
        for t in tasks:
            c = category_at(tls[t.id], eod)
            if c:
                counts[c] += 1
        for c in CATEGORIES:
            series[c].append(counts[c])
    return {"labels": [d.isoformat() for d in span], "series": series}


def _stats(values: list[float]) -> dict:
    if not values:
        return {"count": 0, "average": None, "median": None, "p85": None}
    vs = sorted(values)
    p85 = vs[min(len(vs) - 1, int(round(0.85 * (len(vs) - 1))))]
    return {"count": len(vs), "average": round(statistics.mean(vs), 2), "median": round(statistics.median(vs), 2),
            "p85": round(p85, 2)}


def _histogram(values: list[float]) -> list[dict]:
    return [{"bucket": label, "count": sum(1 for v in values if lo <= v < hi)} for lo, hi, label in _BUCKETS]


async def cycle_lead(db: AsyncSession, project_id: str, visibility, days: int = 90) -> dict:
    since = utcnow() - timedelta(days=min(days, 365))
    tasks = [t for t in await _project_tasks(db, project_id, visibility)
             if t.ws_category == "done" and t.resolved_at and ensure_utc(t.resolved_at) >= since]
    lead, cycle, rows = [], [], []
    for t in tasks:
        res = ensure_utc(t.resolved_at)
        lt = max(0.0, (res - ensure_utc(t.created_at)).total_seconds() / 86400.0)
        ct = max(0.0, (res - (ensure_utc(t.started_at) or ensure_utc(t.created_at))).total_seconds() / 86400.0)
        lead.append(lt)
        cycle.append(ct)
        rows.append({"key": t.issue_key, "title": t.title, "lead_days": round(lt, 2), "cycle_days": round(ct, 2),
                     "resolved_at": res.isoformat()})
    rows.sort(key=lambda r: r["resolved_at"], reverse=True)
    return {"lead_time": {**_stats(lead), "histogram": _histogram(lead)},
            "cycle_time": {**_stats(cycle), "histogram": _histogram(cycle)}, "issues": rows[:50]}


async def created_vs_resolved(db: AsyncSession, project_id: str, visibility, days: int = 30) -> dict:
    tasks = await _project_tasks(db, project_id, visibility)
    today = utcnow().date()
    span = _days(today - timedelta(days=min(days, MAX_DAYS)), today)
    created = defaultdict(int)
    resolved = defaultdict(int)
    for t in tasks:
        if t.created_at:
            created[ensure_utc(t.created_at).date()] += 1
        if t.resolved_at and t.ws_category == "done":
            resolved[ensure_utc(t.resolved_at).date()] += 1
    c_series = [created[d] for d in span]
    r_series = [resolved[d] for d in span]
    gap, running = [], 0
    for c, r in zip(c_series, r_series, strict=True):
        running += c - r
        gap.append(running)
    return {"labels": [d.isoformat() for d in span], "created": c_series, "resolved": r_series, "open_delta": gap}


# ── Capacity (leave-aware; reuses analytics Fair Score + What-If Leave) ─────────

def _working_days(start: date, end: date) -> list[date]:
    return [d for d in _days(start, end) if d.weekday() < 5]


def _leave_days(user: User, days: list[date], what_if: set[str]) -> int:
    if user.id in what_if:
        return len(days)
    if not getattr(user, "on_leave", False):
        return 0
    until = ensure_utc(getattr(user, "leave_until", None))
    return len(days) if until is None else sum(1 for d in days if d <= until.date())


async def capacity(db: AsyncSession, actor: User, project: WsProject, sprint: WsSprint | None,
                   what_if_leave: Iterable[str] = ()) -> dict:
    from app.api.analytics import fair_performance_scores  # reuse — never reimplement the Fair Score
    what_if = set(what_if_leave)
    hours_per_day = float((get_config().get("workspace", {}) or {}).get("capacity_hours_per_day", 6))
    today = utcnow().date()
    if sprint is not None:
        start = max(today, (ensure_utc(sprint.start_date) or utcnow()).date())
        end = (ensure_utc(sprint.end_date) or utcnow() + timedelta(days=14)).date()
        issue_filter = Task.sprint_id == sprint.id
    else:
        start, end = today, today + timedelta(days=13)
        issue_filter = Task.ws_project_id == project.id
    days = _working_days(start, end)
    issues = list((await db.execute(select(Task).where(issue_filter, Task.ws_category != "done"))).scalars().all())
    members = list((await db.execute(scope.scope_users(
        select(User).where(User.is_active.is_(True), User.role.in_([RoleEnum.employee, RoleEnum.sub_manager,
                                                                     RoleEnum.manager])), actor).limit(200))).scalars().all())
    member_ids = {m.id for m in members}
    load = defaultdict(float)
    open_by_user: dict[str, list[Task]] = defaultdict(list)
    for t in issues:
        if t.assignee_id in member_ids:
            load[t.assignee_id] += remaining_hours(t)
            open_by_user[t.assignee_id].append(t)
    def dept(u: User) -> str:
        return (u.department or "").strip().lower()

    # the team = people with work here + their department peers (or the project's own department)
    teams = {project.department.strip().lower()} if project.department else {dept(m) for m in members if m.id in load}
    relevant = [m for m in members if m.id in load or (dept(m) and dept(m) in teams)]
    fair = await fair_performance_scores(db=db, actor=actor)
    fair_by_user = {s["user_id"]: s for s in fair.get("scores", [])}
    rows = []
    for m in relevant:
        leave = _leave_days(m, days, what_if)
        cap = round(max(0, len(days) - leave) * hours_per_day, 1)
        used = round(load[m.id], 1)
        rows.append({"user_id": m.id, "full_name": m.full_name, "department": m.department or "General",
                     "on_leave": bool(getattr(m, "on_leave", False)) or m.id in what_if, "leave_days": leave,
                     "capacity_hours": cap, "load_hours": used,
                     "utilization": round(100.0 * used / cap, 1) if cap else (None if used == 0 else 999.0),
                     "over_capacity": used > cap, "open_issues": len(open_by_user[m.id]),
                     "fair_score": fair_by_user.get(m.id, {}).get("overall_score")})
    available = [r for r in rows if not r["on_leave"] and r["capacity_hours"] > 0]
    projected = {a["user_id"]: a["load_hours"] for a in available}
    suggestions = []
    for r in rows:
        if not (r["on_leave"] or r["over_capacity"]) or not available:
            continue
        for t in sorted(open_by_user[r["user_id"]], key=lambda x: -{"Highest": 5, "High": 4}.get(x.priority or "", 0))[:3]:
            peers = [a for a in available if a["user_id"] != r["user_id"]]
            if not peers:
                break
            best = min(peers, key=lambda a: (projected[a["user_id"]] / a["capacity_hours"], -(a["fair_score"] or 0)))
            suggestions.append({"issue_key": t.issue_key, "issue_id": t.id, "title": t.title,
                                "from_user": r["full_name"], "to_user_id": best["user_id"], "to_user": best["full_name"],
                                "reason": f"{r['full_name']} is {'on leave' if r['on_leave'] else 'over capacity'}; "
                                          f"{best['full_name']} has the most free capacity."})
            projected[best["user_id"]] += remaining_hours(t)
    legacy = [x for x in fair.get("leave_reassignments", []) if x.get("task_id") in {t.id for t in issues}]
    return {"working_days": len(days), "hours_per_day": hours_per_day, "members": rows,
            "suggestions": suggestions, "analytics_leave_reassignments": legacy,
            "totals": {"capacity_hours": round(sum(r["capacity_hours"] for r in rows), 1),
                       "load_hours": round(sum(r["load_hours"] for r in rows), 1)}}
