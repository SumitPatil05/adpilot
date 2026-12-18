"""The Decision record every engine module produces, and how decisions are stored.

A decision carries its trigger, the numbers behind it, the goal it serves, the
expected effect and a plain-English explanation, so every action can be explained
and reverted later. Modules also record skips ("why I didn't act") when data is too
thin or a limit stops them.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import datetime

from sqlalchemy import and_, select, update
from sqlalchemy.engine import Engine

from adpilot.store import schema as S


@dataclass
class Decision:
    profile_id: int
    module: str
    entity_type: str
    entity_id: str
    action: str
    trigger: str
    campaign_id: str | None = None
    ad_group_id: str | None = None
    current_value: object = None
    proposed_value: object = None
    evidence: dict = field(default_factory=dict)
    goal: str | None = None
    expected_effect: str | None = None
    confidence: float | None = None
    status: str = "proposed"
    skip_reason: str | None = None
    explanation: str | None = None
    label: str | None = None  # human name of the entity (keyword text, campaign name)

    def row(self, now: datetime) -> dict:
        d = _clean(asdict(self))
        label = d.pop("label")
        if label:
            d["evidence"] = {**d["evidence"], "label": label}
        return {**d, "created_at": now, "updated_at": now}


def _clean(v):
    """JSON-safe: NaN and infinities become None, numpy numbers become Python numbers."""
    if isinstance(v, dict):
        return {k: _clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_clean(x) for x in v]
    if hasattr(v, "item") and not isinstance(v, (str, bytes)):
        v = v.item()
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    return v


def save(engine: Engine, decisions: list[Decision], now: datetime) -> int:
    """Store decisions. A new proposal supersedes an older open proposal for the same
    entity and action, so the queue always shows the latest view."""
    if not decisions:
        return 0
    t = S.decisions
    with engine.begin() as cx:
        for d in decisions:
            if d.status == "proposed":
                cx.execute(update(t).where(and_(
                    t.c.profile_id == d.profile_id, t.c.entity_id == d.entity_id,
                    t.c.action == d.action, t.c.status == "proposed")).values(
                    status="superseded", updated_at=now))
            else:  # keep one skip note per entity and reason, refreshed
                cx.execute(t.delete().where(and_(
                    t.c.profile_id == d.profile_id, t.c.entity_id == d.entity_id,
                    t.c.module == d.module, t.c.status == "skipped")))
        cx.execute(t.insert(), [d.row(now) for d in decisions])
    return len(decisions)


def open_proposals(engine: Engine, profile_id: int | None = None) -> list[dict]:
    t = S.decisions
    q = select(t).where(t.c.status == "proposed")
    if profile_id is not None:
        q = q.where(t.c.profile_id == profile_id)
    with engine.connect() as cx:
        return [dict(r._mapping) for r in cx.execute(q.order_by(t.c.created_at))]


def recently_executed(engine: Engine, profile_id: int, since: datetime) -> set[tuple[str, str]]:
    """(entity_id, action) pairs changed since ``since`` (for cool-downs)."""
    t = S.decisions
    with engine.connect() as cx:
        return set(cx.execute(select(t.c.entity_id, t.c.action).where(and_(
            t.c.profile_id == profile_id, t.c.status == "executed",
            t.c.updated_at >= since))).all())
