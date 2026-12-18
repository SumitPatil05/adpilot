"""Run the decision engine for every account and store what it decided."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.engine import Engine

from adpilot.config import HardLimits
from adpilot.engine import decisions as DS
from adpilot.engine.explain import template
from adpilot.engine.goals import load_account_policies
from adpilot.engine.optimise import OPTIMISERS, Context
from adpilot.engine.targeting import TARGETING


def run_engine(db: Engine, now: datetime, global_limits: HardLimits | None = None,
               modules=OPTIMISERS + TARGETING) -> list[DS.Decision]:
    out: list[DS.Decision] = []
    for policy in load_account_policies(db, global_limits).values():
        if policy.limits.kill_switch:
            continue  # monitoring continues in the pipeline; no decisions are made
        ctx = Context(db, policy, now)
        for fn in modules:
            for d in fn(ctx):
                d.explanation = d.explanation or template(d)
                out.append(d)
    DS.save(db, out, now)
    return out
