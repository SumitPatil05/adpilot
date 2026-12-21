"""Run the decision engine for every account and store what it decided."""
from __future__ import annotations

from datetime import datetime, timedelta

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
        mine = _resolve_conflicts(mine)
        mine = _respect_reverts(mine, db, policy.profile_id, now)
        out += _cool_down(mine, db, policy.profile_id, now)
    DS.save(db, out, now)
    return out


# After a change, wait for its effect to show in the data before changing it again.
COOL_DOWN = {"set_bid": timedelta(hours=48), "set_budget": timedelta(hours=20),
             "set_placement_top": timedelta(days=3), "set_daypart_schedule": timedelta(days=7),
             "set_state": timedelta(hours=24)}


def _cool_down(ds: list[DS.Decision], db, profile_id: int, now: datetime
               ) -> list[DS.Decision]:
    from sqlalchemy import and_, select

    from adpilot.store import schema as S
    t = S.decisions
    since = now - max(COOL_DOWN.values())
    with db.connect() as cx:
        rows = cx.execute(select(t.c.entity_id, t.c.action, t.c.module, t.c.updated_at)
                          .where(and_(t.c.profile_id == profile_id,
                                      t.c.status.in_(["executed", "shadow"]),
                                      t.c.updated_at >= since))).all()
    last: dict[tuple[str, str], tuple] = {}
    for eid, act, module, at in rows:
        if (eid, act) not in last or at > last[(eid, act)][1]:
            last[(eid, act)] = (module, at)
    for d in ds:
        hit = last.get((str(d.entity_id), d.action))
        wait = COOL_DOWN.get(d.action)
        if d.status != "proposed" or not hit or not wait or d.module == MONITOR:
            continue
        module, at = hit
        if now - at < wait:
            d.status = "skipped"
            d.proposed_value = None
            d.skip_reason = (f"Changed {int((now - at).total_seconds() // 3600)} hours ago; "
                             f"AdPilot waits {int(wait.total_seconds() // 3600)} hours for "
                             f"the effect to show before changing it again.")
    return ds


def _respect_reverts(ds: list[DS.Decision], db, profile_id: int, now: datetime
                     ) -> list[DS.Decision]:
    """A person undid AdPilot's change or made their own: leave it alone for a week."""
    from adpilot.execute.executor import recently_reverted
    held = recently_reverted(db, profile_id, now)
    for d in ds:
        at = held.get((str(d.entity_id), d.action))
        if at is not None and d.status == "proposed":
            d.status = "skipped"
            d.proposed_value = None
            d.skip_reason = (f"A person reverted or changed this on {at:%d %b %H:%M}; "
                             f"AdPilot leaves it alone for 7 days.")
    return ds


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
