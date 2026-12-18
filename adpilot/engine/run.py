"""Run the decision engine for every account and store what it decided."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.engine import Engine

from adpilot.config import HardLimits
from adpilot.engine import decisions as DS
from adpilot.engine.explain import template
from adpilot.engine.goals import load_account_policies
from adpilot.engine.monitors import MODULE as MONITOR
from adpilot.engine.monitors import MONITORS, sync_alerts
from adpilot.engine.optimise import OPTIMISERS, Context
from adpilot.engine.targeting import TARGETING

ALL_MODULES = OPTIMISERS + TARGETING + MONITORS


def run_engine(db: Engine, now: datetime, global_limits: HardLimits | None = None,
               modules=ALL_MODULES) -> list[DS.Decision]:
    out: list[DS.Decision] = []
    for policy in load_account_policies(db, global_limits).values():
        ctx = Context(db, policy, now)
        ctx.alerts = []
        mine: list[DS.Decision] = []
        for fn in modules:
            if policy.limits.kill_switch and fn not in MONITORS:
                continue  # kill switch: monitors still raise alerts, nothing else runs
            for d in fn(ctx):
                d.explanation = d.explanation or template(d)
                mine.append(d)
        if policy.limits.kill_switch:
            mine = []
        if any(fn in MONITORS for fn in modules):
            sync_alerts(db, policy.profile_id, now, ctx.alerts)
        out += _resolve_conflicts(mine)
    DS.save(db, out, now)
    return out


def _resolve_conflicts(ds: list[DS.Decision]) -> list[DS.Decision]:
    """One proposal per entity and action. Monitors (incidents: crash, stock-out, sale)
    win over routine optimisation; the overruled proposal becomes a skip note."""
    held = {(d.entity_id, d.action): d for d in ds
            if d.module == MONITOR and d.status == "proposed"}
    out = []
    for d in ds:
        k = (d.entity_id, d.action)
        if d.status == "proposed" and d.module != MONITOR and k in held:
            d.status = "skipped"
            d.skip_reason = f"On hold: {held[k].trigger}."
            d.proposed_value = None
        out.append(d)
    return out
