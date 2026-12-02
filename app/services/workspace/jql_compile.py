"""
app/services/workspace/jql_compile.py — compile a parsed query (jql.Query) into SQLAlchemy expressions.

Safety model:
  • only fields in jql.FIELDS are reachable; each maps to a fixed column / sub-select here
  • every user value becomes a bound parameter (SQLAlchemy `==`, `in_`, `like(…, escape=…)`)
  • LIKE wildcards in user text are escaped, so `%`/`_` are matched literally
  • no `text()`, no string-built SQL anywhere in this module
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, false, func, not_, or_, select, true
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from app.db.models import Task, User
from app.db.models_workspace import WsProject, WsSprint, WsWatcher
from app.services.workspace import jql
from app.services.workspace.constants import (
    PRIORITIES,
    PRIORITY_RANK,
    canonical_category,
    canonical_priority,
    canonical_type,
    normalize_label,
)
from app.services.workspace.jql import Clause, QueryError, Value

_LIKE_ESCAPE = "\\"
_ParentTask = aliased(Task)
_REL_UNITS = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}


@dataclass(frozen=True)
class CompileContext:
    actor_id: str
    now: datetime


def escape_like(value: str) -> str:
    """Escape LIKE wildcards so user text is matched literally."""
    return value.replace(_LIKE_ESCAPE, _LIKE_ESCAPE * 2).replace("%", _LIKE_ESCAPE + "%").replace("_", _LIKE_ESCAPE + "_")


def _text(v: Value, what: str = "value") -> str:
    if v.kind == "func":
        raise QueryError(f"Function {v.raw}() is not valid as a {what} here.", v.pos)
    return v.raw.strip()


# ── value converters ───────────────────────────────────────────────────────────

def _user_ids(v: Value, ctx: CompileContext):
    """A user value → either the actor id or a sub-select of matching user ids."""
    if (v.kind == "func" and v.raw in ("me", "currentuser")) or (v.kind == "word" and v.raw.lower() in ("me", "currentuser")):
        return ctx.actor_id
    if v.kind == "func":
        raise QueryError(f"Function {v.raw}() is not a user.", v.pos)
    name = _text(v).lower()
    return select(User.id).where(or_(func.lower(User.username) == name, func.lower(User.email) == name)).scalar_subquery()


def _in_users(column, values: tuple, ctx: CompileContext) -> ColumnElement:
    parts = []
    for v in values:
        target = _user_ids(v, ctx)
        parts.append(column == target if isinstance(target, str) else column.in_(target))
    return or_(*parts)


def _priority(v: Value) -> str:
    p = canonical_priority(_text(v))
    if not p:
        raise QueryError(f"Unknown priority '{v.raw[:30]}'. Use one of: {', '.join(PRIORITIES)}.", v.pos)
    return p


def _issue_type(v: Value) -> str:
    t = canonical_type(_text(v))
    if not t:
        raise QueryError(f"Unknown issue type '{v.raw[:30]}'.", v.pos)
    return t


def _category(v: Value) -> str:
    c = canonical_category(_text(v))
    if not c:
        raise QueryError(f"Unknown status category '{v.raw[:30]}'. Use To Do, In Progress, Blocked or Done.", v.pos)
    return c


def _label(v: Value) -> str:
    lab = normalize_label(_text(v))
    if not lab:
        raise QueryError(f"Invalid label '{v.raw[:30]}'.", v.pos)
    return lab


def _number(v: Value) -> float:
    if v.kind != "number":
        raise QueryError(f"Expected a number but found '{v.raw[:30]}'.", v.pos)
    return float(v.raw)


def _start_of_day(dt: datetime) -> datetime:
    return dt.replace(hour=0, minute=0, second=0, microsecond=0)


def _date(v: Value, ctx: CompileContext) -> tuple[datetime, bool]:
    """Return (instant, is_whole_day)."""
    now = ctx.now
    if v.kind == "func":
        sod = _start_of_day(now)
        table = {
            "now": (now, False), "today": (sod, True), "startofday": (sod, False),
            "endofday": (sod + timedelta(days=1), False),
            "startofweek": (sod - timedelta(days=sod.weekday()), False),
            "endofweek": (sod - timedelta(days=sod.weekday()) + timedelta(days=7), False),
        }
        if v.raw not in table:
            raise QueryError(f"Function {v.raw}() is not a date.", v.pos)
        return table[v.raw]
    if v.kind == "reldate":
        m = re.fullmatch(r"([+-]?)(\d+)([mhdw])", v.raw)
        assert m  # guaranteed by the tokenizer
        amount = int(m.group(2)) * (-1 if m.group(1) == "-" else 1)
        return now + timedelta(**{_REL_UNITS[m.group(3)]: amount}), False
    raw = _text(v, "date")
    for fmt, whole in (("%Y-%m-%d", True), ("%Y-%m-%dT%H:%M", False), ("%Y-%m-%d %H:%M", False)):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=UTC), whole
        except ValueError:
            continue
    raise QueryError(f"Invalid date '{raw[:30]}'. Use YYYY-MM-DD, a relative date like -7d, or now().", v.pos)


# ── per-kind compilers ─────────────────────────────────────────────────────────

def _labels_clause(column, c: Clause) -> ColumnElement:
    if c.op == "is empty":
        return or_(column.is_(None), column == "")
    if c.op == "is not empty":
        return and_(column.is_not(None), column != "")
    likes = [column.like("%," + escape_like(_label(v)) + ",%", escape=_LIKE_ESCAPE) for v in c.values]
    if c.op in ("=", "in"):
        return or_(*likes)
    return or_(column.is_(None), and_(*[not_(x) for x in likes]))


def _text_clause(c: Clause) -> ColumnElement:
    columns = {"text": (Task.title, Task.description, Task.issue_key), "summary": (Task.title,),
               "description": (Task.description,)}[c.field]
    if c.op == "is empty":
        return or_(columns[0].is_(None), columns[0] == "")
    if c.op == "is not empty":
        return and_(columns[0].is_not(None), columns[0] != "")
    needle = _text(c.values[0], "text")
    if not needle:
        raise QueryError("Search text cannot be empty.", c.values[0].pos)
    pattern = "%" + escape_like(needle) + "%"
    hit = or_(*[col.ilike(pattern, escape=_LIKE_ESCAPE) for col in columns])
    if c.op == "~":
        return hit
    return and_(*[or_(col.is_(None), not_(col.ilike(pattern, escape=_LIKE_ESCAPE))) for col in columns])


def _date_clause(column, c: Clause, ctx: CompileContext) -> ColumnElement:
    if c.op == "is empty":
        return column.is_(None)
    if c.op == "is not empty":
        return column.is_not(None)
    instant, whole_day = _date(c.values[0], ctx)
    end = instant + timedelta(days=1) if whole_day else instant
    if c.op == "=":
        return and_(column >= instant, column < end) if whole_day else column == instant
    if c.op == "!=":
        return or_(column < instant, column >= end) if whole_day else column != instant
    if c.op == ">":
        return column >= end if whole_day else column > instant
    if c.op == ">=":
        return column >= instant
    if c.op == "<":
        return column < instant
    return column < end if whole_day else column <= instant  # "<="


def _cmp(column, op: str, value: Any) -> ColumnElement:
    return {"=": column == value, "!=": column != value, ">": column > value, ">=": column >= value,
            "<": column < value, "<=": column <= value}[op]


def _number_clause(column, c: Clause) -> ColumnElement:
    if c.op == "is empty":
        return column.is_(None)
    if c.op == "is not empty":
        return column.is_not(None)
    if c.op in ("in", "not in"):
        nums = [_number(v) for v in c.values]
        return column.in_(nums) if c.op == "in" else column.not_in(nums)
    return _cmp(column, c.op, _number(c.values[0]))


def _priority_clause(c: Clause) -> ColumnElement:
    if c.op in ("in", "not in"):
        values = [_priority(v) for v in c.values]
        return Task.priority.in_(values) if c.op == "in" else Task.priority.not_in(values)
    p = _priority(c.values[0])
    rank = PRIORITY_RANK[p]
    if c.op in ("=", "!="):
        return Task.priority == p if c.op == "=" else Task.priority != p
    pick = {">": lambda r: r > rank, ">=": lambda r: r >= rank, "<": lambda r: r < rank, "<=": lambda r: r <= rank}[c.op]
    allowed = [name for name, r in PRIORITY_RANK.items() if pick(r)]
    return Task.priority.in_(allowed) if allowed else false()


def _set_clause(column, c: Clause, convert) -> ColumnElement:
    values = [convert(v) for v in c.values]
    if c.op in ("=", "in"):
        return column.in_(values) if len(values) > 1 else column == values[0]
    return column.not_in(values) if len(values) > 1 else column != values[0]


def _sprint_ids(v: Value):
    if v.kind == "func":
        if v.raw != "opensprints":
            raise QueryError(f"Function {v.raw}() is not a sprint.", v.pos)
        return select(WsSprint.id).where(WsSprint.state == "active")
    name = _text(v, "sprint").lower()
    return select(WsSprint.id).where(or_(func.lower(WsSprint.name) == name, WsSprint.id == _text(v)))


def _project_ids(v: Value):
    raw = _text(v, "project")
    return select(WsProject.id).where(or_(func.upper(WsProject.key) == raw.upper(), func.lower(WsProject.name) == raw.lower()))


def _subselect_clause(column, c: Clause, subselect) -> ColumnElement:
    if c.op == "is empty":
        return column.is_(None)
    if c.op == "is not empty":
        return column.is_not(None)
    hit = or_(*[column.in_(subselect(v)) for v in c.values])
    if c.op in ("=", "in"):
        return hit
    return or_(column.is_(None), not_(hit))


def _parent_ids(v: Value):
    return select(_ParentTask.id).where(_ParentTask.issue_key == _text(v, "issue key").upper())


def compile_clause(c: Clause, ctx: CompileContext) -> ColumnElement:
    kind = jql.FIELDS[c.field].kind
    if kind == "user":
        column = Task.assignee_id if c.field == "assignee" else Task.created_by
        if c.op == "is empty":
            return column.is_(None)
        if c.op == "is not empty":
            return column.is_not(None)
        hit = _in_users(column, c.values, ctx)
        return hit if c.op in ("=", "in") else or_(column.is_(None), not_(hit))
    if kind == "watcher":
        hit = Task.id.in_(select(WsWatcher.task_id).where(_in_users(WsWatcher.user_id, c.values, ctx)))
        return hit if c.op in ("=", "in") else not_(hit)
    if kind == "labels":
        return _labels_clause(Task.labels if c.field == "labels" else Task.components, c)
    if kind == "text":
        return _text_clause(c)
    if kind == "date":
        column = {"due": Task.deadline, "start": Task.start_date, "created": Task.created_at,
                  "updated": Task.updated_at, "resolved": Task.resolved_at}[c.field]
        return _date_clause(column, c, ctx)
    if kind == "number":
        column = {"points": Task.story_points, "carryforward": Task.carry_forward_count}[c.field]
        return _number_clause(column, c)
    if kind == "priority":
        return _priority_clause(c)
    if kind == "type":
        return _set_clause(Task.issue_type, c, _issue_type)
    if kind == "category":
        return _set_clause(Task.ws_category, c, _category)
    if kind == "status":
        return _set_clause(func.lower(Task.ws_status), c, lambda v: _text(v, "status").lower())
    if kind == "key":
        return _set_clause(Task.issue_key, c, lambda v: _text(v, "issue key").upper())
    if kind == "project":
        return _subselect_clause(Task.ws_project_id, c, _project_ids)
    if kind == "sprint":
        return _subselect_clause(Task.sprint_id, c, _sprint_ids)
    if kind == "parent":
        return _subselect_clause(Task.parent_id, c, _parent_ids)
    if kind == "department":
        def dept_users(v: Value):
            return select(User.id).where(func.lower(func.trim(User.department)) == _text(v, "department").lower())
        return _subselect_clause(Task.assignee_id, c, dept_users)
    raise QueryError(f"Field '{c.field}' cannot be used in a condition.", c.pos)  # pragma: no cover


def compile_node(node: jql.Node | None, ctx: CompileContext) -> ColumnElement:
    if node is None:
        return true()
    if isinstance(node, Clause):
        return compile_clause(node, ctx)
    if isinstance(node, jql.Not):
        return not_(compile_node(node.item, ctx))
    parts = [compile_node(x, ctx) for x in node.items]
    return and_(*parts) if node.op == "and" else or_(*parts)


def _priority_order():
    return case(*[(Task.priority == p, r) for p, r in PRIORITY_RANK.items()], else_=0)


_ORDER_COLUMNS = {
    "key": lambda: (Task.ws_project_id, Task.issue_number),
    "type": lambda: (Task.issue_type,),
    "status": lambda: (Task.ws_status,),
    "priority": lambda: (_priority_order(),),
    "assignee": lambda: (Task.assignee_id,),
    "summary": lambda: (Task.title,),
    "due": lambda: (Task.deadline,),
    "start": lambda: (Task.start_date,),
    "created": lambda: (Task.created_at,),
    "updated": lambda: (Task.updated_at,),
    "resolved": lambda: (Task.resolved_at,),
    "points": lambda: (Task.story_points,),
    "carryforward": lambda: (Task.carry_forward_count,),
    "rank": lambda: (Task.backlog_rank,),
}


def compile_order(items: tuple) -> list:
    out = []
    for item in items:
        for col in _ORDER_COLUMNS[item.field]():
            out.append((col.desc() if item.descending else col.asc()).nulls_last())
    return out


def compile_query(query: jql.Query, ctx: CompileContext) -> tuple[ColumnElement, list]:
    """Return (where_clause, order_by_list) — both made of bound SQLAlchemy expressions only."""
    return compile_node(query.where, ctx), compile_order(query.order_by)


def compile_text(src: str, ctx: CompileContext) -> tuple[ColumnElement, list]:
    return compile_query(jql.parse(src), ctx)
