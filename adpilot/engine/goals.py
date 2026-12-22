"""Goals and hard limits: what the agent steers toward, and what it may never do.

Goals are set in the KPIs teams already use, per account (the default) or per
campaign (an override):

* ``target_acos``  e.g. 0.25 = keep ACoS at 25%
* ``target_roas``  e.g. 4.0  = keep ROAS at 4x (same as ACoS 25%)
* ``target_tacos`` e.g. 0.08 = ad spend at 8% of total sales (needs Seller data)
* ``spend_cap``    e.g. 5000 = spend up to ₹5,000 a day at the best ACoS possible
* ``growth``       buy impression share and sales while ACoS stays under ``acos_ceiling``

Hard limits come from configuration (the global defaults Sumit approved: 20% max
bid step, daily spend at most 110% of budget). A brand's policy can only tighten
them, never loosen them, and the kill switch stops every change at once.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Engine

from adpilot.config import HardLimits, get_settings
from adpilot.store import schema as S

GoalKind = Literal["target_acos", "target_roas", "target_tacos", "spend_cap", "growth"]


class Goal(BaseModel):
    profile_id: int
    campaign_id: str | None = None
    kind: GoalKind
    value: float = Field(gt=0)
    acos_ceiling: float | None = Field(None, gt=0, lt=5)
    daily_spend_cap: float | None = Field(None, gt=0)
    note: str | None = None

    @model_validator(mode="after")
    def _check(self) -> Goal:
        if self.kind in ("target_acos", "target_tacos") and not 0 < self.value < 5:
            raise ValueError(f"{self.kind} is a fraction, e.g. 0.25 for 25%")
        if self.kind == "growth" and self.acos_ceiling is None:
            raise ValueError("growth mode needs an acos_ceiling")
        return self

    def target_acos(self, ad_share_of_sales: float | None = None) -> float | None:
        """The ACoS this goal implies, which is what bid maths works with.

        TACoS = spend / total sales = ACoS x (ad sales / total sales), so a TACoS goal
        converts to ACoS via the current ad share of sales.
        """
        if self.kind == "target_acos":
            return self.value
        if self.kind == "target_roas":
            return 1.0 / self.value
        if self.kind == "growth":
            return self.acos_ceiling
        if self.kind == "target_tacos":
            if not ad_share_of_sales:
                return None
            return self.value / ad_share_of_sales
        return None  # spend_cap: no ACoS target, spend the cap efficiently

    def describe(self) -> str:
        if self.kind == "growth":
            v = f"grow sales while ACoS stays under {self.acos_ceiling:.0%}"
        else:
            v = {"target_acos": f"ACoS at {self.value:.0%}",
                 "target_roas": f"ROAS at {self.value:g}x",
                 "target_tacos": f"TACoS at {self.value:.0%}",
                 "spend_cap": f"spend up to ₹{self.value:,.0f} a day"}[self.kind]
        if self.daily_spend_cap:
            v += f", capped at ₹{self.daily_spend_cap:,.0f} a day"
        return v


class BrandPolicy(BaseModel):
    """A brand's own limits. Any field left empty uses the global default."""

    profile_id: int
    max_bid_change_pct: float | None = Field(None, gt=0, le=1)
    daily_spend_ceiling_pct: float | None = Field(None, ge=1, le=2)
    max_budget_change_pct: float | None = Field(None, gt=0, le=1)
    min_bid: float | None = Field(None, gt=0)
    max_bid: float | None = Field(None, gt=0)
    min_clicks_for_bid_change: int | None = Field(None, ge=1)
    max_actions_per_day: int | None = Field(None, ge=0)
    protected_campaign_ids: list[str] = Field(default_factory=list)
    kill_switch: bool = False


@dataclass(frozen=True)
class EffectiveLimits:
    """Global defaults combined with a brand policy: always the stricter of the two."""

    max_bid_change_pct: float
    daily_spend_ceiling_pct: float
    max_budget_change_pct: float
    min_bid: float
    max_bid: float
    min_clicks_for_bid_change: int
    max_actions_per_day: int
    protected_campaign_ids: frozenset[str] = field(default_factory=frozenset)
    kill_switch: bool = False
    tightened: tuple[str, ...] = ()  # which limits the brand made stricter

    @classmethod
    def combine(cls, g: HardLimits, p: BrandPolicy | None) -> EffectiveLimits:
        p = p or BrandPolicy(profile_id=0)
        tightened = []

        def stricter(name, lower_is_stricter=True):
            gv, pv = getattr(g, name), getattr(p, name)
            if pv is None:
                return gv
            v = min(gv, pv) if lower_is_stricter else max(gv, pv)
            if v != gv:
                tightened.append(name)
            return v

        return cls(
            max_bid_change_pct=stricter("max_bid_change_pct"),
            daily_spend_ceiling_pct=stricter("daily_spend_ceiling_pct"),
            max_budget_change_pct=stricter("max_budget_change_pct"),
            min_bid=stricter("min_bid", lower_is_stricter=False),
            max_bid=stricter("max_bid"),
            min_clicks_for_bid_change=stricter("min_clicks_for_bid_change",
                                               lower_is_stricter=False),
            max_actions_per_day=stricter("max_actions_per_day"),
            protected_campaign_ids=frozenset(p.protected_campaign_ids),
            kill_switch=g.kill_switch or p.kill_switch,
            tightened=tuple(tightened),
        )


@dataclass
class AccountPolicy:
    """Everything the engine needs to decide for one account."""

    profile_id: int
    name: str
    default_goal: Goal | None
    campaign_goals: dict[str, Goal]
    limits: EffectiveLimits

    def goal_for(self, campaign_id: str) -> Goal | None:
        return self.campaign_goals.get(str(campaign_id), self.default_goal)

    def can_change(self, campaign_id: str) -> tuple[bool, str | None]:
        if self.limits.kill_switch:
            return False, "kill switch is on"
        if str(campaign_id) in self.limits.protected_campaign_ids:
            return False, "campaign is protected by the brand's policy"
        return True, None


# ----------------------------------------------------------------- storage
def save_goal(engine: Engine, goal: Goal) -> None:
    row = goal.model_dump()
    with engine.begin() as cx:
        # one goal per scope; Postgres treats NULL campaign_id as distinct, so delete first
        t = S.goals
        cond = (t.c.profile_id == goal.profile_id) & (
            t.c.campaign_id.is_(None) if goal.campaign_id is None
            else t.c.campaign_id == goal.campaign_id)
        cx.execute(t.delete().where(cond))
        cx.execute(t.insert().values(**row))


def delete_goal(engine: Engine, profile_id: int, campaign_id: str | None) -> None:
    t = S.goals
    with engine.begin() as cx:
        cx.execute(t.delete().where((t.c.profile_id == profile_id) & (
            t.c.campaign_id.is_(None) if campaign_id is None else t.c.campaign_id == campaign_id)))


def save_policy(engine: Engine, policy: BrandPolicy) -> None:
    row = policy.model_dump()
    stmt = insert(S.brand_policies).values(**row)
    stmt = stmt.on_conflict_do_update(index_elements=["profile_id"],
                                      set_={k: getattr(stmt.excluded, k) for k in row
                                            if k != "profile_id"})
    with engine.begin() as cx:
        cx.execute(stmt)


def set_kill_switch(engine: Engine, profile_id: int, on: bool) -> None:
    pol = load_policy(engine, profile_id) or BrandPolicy(profile_id=profile_id)
    save_policy(engine, pol.model_copy(update={"kill_switch": on}))


def load_policy(engine: Engine, profile_id: int) -> BrandPolicy | None:
    with engine.connect() as cx:
        r = cx.execute(select(S.brand_policies).where(
            S.brand_policies.c.profile_id == profile_id)).first()
    if r is None:
        return None
    d = {k: v for k, v in r._mapping.items() if k != "updated_at"}
    d["protected_campaign_ids"] = d.get("protected_campaign_ids") or []
    return BrandPolicy(**d)


def load_account_policies(engine: Engine, global_limits: HardLimits | None = None
                          ) -> dict[int, AccountPolicy]:
    g = global_limits or get_settings().limits
    with engine.connect() as cx:
        accts = cx.execute(select(S.accounts.c.profile_id, S.accounts.c.name).where(
            S.accounts.c.active)).all()
        goal_rows = cx.execute(select(S.goals)).all()
    out = {}
    for pid, name in accts:
        goals = [Goal(**{k: v for k, v in r._mapping.items() if k not in ("id", "updated_at")})
                 for r in goal_rows if r.profile_id == pid]
        out[pid] = AccountPolicy(
            profile_id=pid, name=name,
            default_goal=next((x for x in goals if x.campaign_id is None), None),
            campaign_goals={x.campaign_id: x for x in goals if x.campaign_id},
            limits=EffectiveLimits.combine(g, load_policy(engine, pid)))
    return out


# --------------------------------------------------------------- demo seed
def seed_demo_goals(engine: Engine) -> int:
    """Goals and policies for the three fictional demo brands (mock mode only).

    Voltra steers by ACoS, Kelvora by ROAS, Mirevo by TACoS, so the demo shows all
    goal types; each has one campaign override.
    """
    with engine.connect() as cx:
        accts = {n: p for p, n in cx.execute(select(S.accounts.c.profile_id,
                                                    S.accounts.c.name)).all()}
        camps = {n: (i, p) for i, n, p in cx.execute(select(
            S.entities.c.entity_id, S.entities.c.name, S.entities.c.profile_id).where(
            S.entities.c.entity_type == "campaign")).all()}

    def cid(name):
        return camps[name][0]

    n = 0
    if "Voltra" in accts:
        v = accts["Voltra"]
        save_goal(engine, Goal(profile_id=v, kind="target_acos", value=0.25,
                               note="Account default"))
        save_goal(engine, Goal(profile_id=v, campaign_id=cid(
            "Voltra | SP | Brand defence | Exact"), kind="growth", value=1, acos_ceiling=0.15,
            note="Own every branded search while ACoS stays under 15%"))
        save_policy(engine, BrandPolicy(profile_id=v, max_bid=120.0))
        n += 2
    if "Kelvora Kitchen" in accts:
        k = accts["Kelvora Kitchen"]
        save_goal(engine, Goal(profile_id=k, kind="target_roas", value=5.0,
                               note="Account default"))
        save_goal(engine, Goal(profile_id=k, campaign_id=cid(
            "Kelvora Kitchen | KEL-AF1 | SP | Exact"), kind="spend_cap", value=15000,
            note="Air fryer: spend up to ₹15,000 a day"))
        save_policy(engine, BrandPolicy(profile_id=k, max_bid_change_pct=0.15,
                                        max_budget_change_pct=0.20))
        n += 2
    if "Mirevo Grooming" in accts:
        m = accts["Mirevo Grooming"]
        save_goal(engine, Goal(profile_id=m, kind="target_tacos", value=0.06,
                               note="Account default"))
        save_goal(engine, Goal(profile_id=m, campaign_id=cid(
            "Mirevo Grooming | MIR-TR1 | SP | Broad"), kind="target_acos", value=0.25,
            note="Trimmer broad: hold ACoS at 25%"))
        save_policy(engine, BrandPolicy(profile_id=m, protected_campaign_ids=[
            cid("Mirevo Grooming | SP | Brand defence | Exact")]))
        n += 2
    return n
