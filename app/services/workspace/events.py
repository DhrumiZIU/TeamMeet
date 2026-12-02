"""
app/services/workspace/events.py — issue events fan-out (automation rules + Teams templates).

Every workspace mutation emits an IssueEvent. A `Chain` travels with events caused by
automation so the engine can stop loops: it carries the recursion depth and a shared set of
(rule, issue) pairs that already fired in this chain.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Task
from app.db.models_workspace import WsSprint

logger = logging.getLogger("taskmeet.workspace.events")

EVENT_KINDS = ("created", "transitioned", "assigned", "field_changed", "commented",
               "sprint_started", "sprint_completed", "due_soon")


@dataclass
class _ChainState:
    fired: set = field(default_factory=set)
    executions: int = 0


@dataclass
class Chain:
    depth: int = 0
    state: _ChainState = field(default_factory=_ChainState)

    def child(self) -> Chain:
        return Chain(self.depth + 1, self.state)


@dataclass
class IssueEvent:
    kind: str
    task: Task | None = None
    actor_id: str | None = None
    changes: dict = field(default_factory=dict)       # field -> (old, new)
    sprint: WsSprint | None = None
    chain: Chain = field(default_factory=Chain)
    comment: str | None = None


async def dispatch(db: AsyncSession, event: IssueEvent) -> None:
    """Run automation rules, then the Teams template for this event. Never raises."""
    from app.services.workspace import automation, teams_templates
    try:
        await automation.run(db, event)
    except Exception:  # pragma: no cover - defensive: an engine bug must not break the user's write
        logger.exception("automation failed for %s", event.kind)
    try:
        await teams_templates.notify(db, event)
    except Exception:  # pragma: no cover
        logger.exception("teams template failed for %s", event.kind)
