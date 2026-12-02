"""Shared vocabulary for the Sprint Workspace (no DB access)."""
from __future__ import annotations

import re

ISSUE_TYPES = ("Epic", "Story", "Task", "Sub-task", "Bug")
PRIORITIES = ("Highest", "High", "Medium", "Low", "Lowest")
PRIORITY_RANK = {p: len(PRIORITIES) - i for i, p in enumerate(PRIORITIES)}   # Highest=5 … Lowest=1
CATEGORIES = ("todo", "progress", "blocked", "done")
LEGACY_STATUSES = ("Pending", "In Progress", "Completed")
CATEGORY_LEGACY = {"todo": "Pending", "progress": "In Progress", "blocked": "In Progress", "done": "Completed"}
LINK_TYPES = ("blocks", "relates", "duplicates")
LINK_INPUT_TYPES = ("blocks", "is_blocked_by", "relates", "duplicates", "is_duplicated_by")
DRAFT_STATES = ("Draft", "Edited", "Checked")
ISSUE_RAISED = "Issue Raised"

DEFAULT_WORKFLOW = (
    # name, category, legacy Task.status, WIP limit
    ("To Do", "todo", "Pending", None),
    ("In Progress", "progress", "In Progress", None),
    ("In Review", "progress", "In Progress", None),
    ("Blocked", "blocked", "In Progress", None),
    ("Done", "done", "Completed", None),
)
DEFAULT_PROJECT_KEY = "TM"
DEFAULT_PROJECT_NAME = "TaskMeet"

PROJECT_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]{1,9}$")
LABEL_RE = re.compile(r"^[a-z0-9][a-z0-9_.\-]{0,39}$")

_TYPE_ALIASES = {t.lower().replace("-", ""): t for t in ISSUE_TYPES}
_CATEGORY_ALIASES = {
    "todo": "todo", "to do": "todo", "open": "todo",
    "progress": "progress", "in progress": "progress", "inprogress": "progress",
    "blocked": "blocked",
    "done": "done", "closed": "done", "resolved": "done",
}


def canonical_priority(value: str | None) -> str | None:
    v = (value or "").strip().lower()
    for p in PRIORITIES:
        if p.lower() == v:
            return p
    return None


def canonical_type(value: str | None) -> str | None:
    return _TYPE_ALIASES.get((value or "").strip().lower().replace("-", "").replace(" ", ""))


def canonical_category(value: str | None) -> str | None:
    return _CATEGORY_ALIASES.get((value or "").strip().lower())


def normalize_label(value: str) -> str | None:
    """Labels/components are lower-case slugs, so they are safe inside the ',a,b,' encoding."""
    v = re.sub(r"\s+", "-", (value or "").strip().lower())
    return v if LABEL_RE.match(v) else None


def encode_labels(values) -> str | None:
    seen: list[str] = []
    for raw in values or []:
        v = normalize_label(str(raw))
        if v and v not in seen:
            seen.append(v)
    return ("," + ",".join(seen[:30]) + ",") if seen else None


def decode_labels(stored: str | None) -> list[str]:
    return [x for x in (stored or "").split(",") if x]


def legacy_signature(status: str | None, workflow_state: str | None) -> str:
    """What a legacy endpoint can change: Task.status plus the 'Issue Raised' flag."""
    return (status or "Pending") + ("!" if workflow_state == ISSUE_RAISED else "")
