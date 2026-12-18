"""Step B5 check: goals and limits load for all three brands."""
import pytest
from pydantic import ValidationError

from adpilot.config import HardLimits
from adpilot.engine.goals import (
    BrandPolicy,
    EffectiveLimits,
    Goal,
    load_account_policies,
    save_goal,
    seed_demo_goals,
    set_kill_switch,
)
from adpilot.store import schema as S
from tests.test_analytics import env  # noqa: F401  (fixture: pipeline set up on the mock)
from tests.test_pipeline import engine  # noqa: F401

GLOBAL = HardLimits(_env_file=None)


def test_goals_and_limits_load_for_all_three_brands(env):  # noqa: F811
    _, eng = env
    assert seed_demo_goals(eng) == 6
    pol = load_account_policies(eng, GLOBAL)
    assert {p.name for p in pol.values()} == {"Voltra", "Kelvora Kitchen", "Mirevo Grooming"}
    with eng.connect() as cx:
        camps = cx.execute(S.entities.select().where(
            S.entities.c.entity_type == "campaign")).all()
    for c in camps:  # every campaign resolves to a goal with a usable target
        g = pol[c.profile_id].goal_for(c.entity_id)
        assert g is not None
        if g.kind != "spend_cap":
            assert 0 < g.target_acos(ad_share_of_sales=0.3) < 1
    by = {p.name: p for p in pol.values()}
    v, k, m = by["Voltra"], by["Kelvora Kitchen"], by["Mirevo Grooming"]
    assert v.default_goal.target_acos() == 0.25
    assert k.default_goal.target_acos() == pytest.approx(0.20)  # ROAS 5x
    assert m.default_goal.target_acos(ad_share_of_sales=0.3) == pytest.approx(0.20)  # TACoS 6%
    brand_def = next(c for c in camps if c.name == "Voltra | SP | Brand defence | Exact")
    assert v.goal_for(brand_def.entity_id).kind == "growth"
    assert v.limits.max_bid == 120 and v.limits.max_bid_change_pct == 0.20
    assert k.limits.max_bid_change_pct == 0.15 and "max_bid_change_pct" in k.limits.tightened
    assert k.limits.daily_spend_ceiling_pct == 1.10
    protected = next(c for c in camps if c.name == "Mirevo Grooming | SP | Brand defence | Exact")
    assert m.can_change(protected.entity_id) == (False, ("campaign is protected by the brand's "
                                                        "policy"))


def test_brand_policy_can_only_tighten_global_limits():
    loose = BrandPolicy(profile_id=1, max_bid_change_pct=0.5, daily_spend_ceiling_pct=1.5,
                        min_bid=0.5, min_clicks_for_bid_change=3)
    e = EffectiveLimits.combine(GLOBAL, loose)
    assert e.max_bid_change_pct == 0.20 and e.daily_spend_ceiling_pct == 1.10
    assert e.min_bid == 1.0 and e.min_clicks_for_bid_change == 15
    assert e.tightened == ()


def test_kill_switch_stops_every_change(env):  # noqa: F811
    _, eng = env
    seed_demo_goals(eng)
    pid = 3_100_000_001
    set_kill_switch(eng, pid, True)
    p = load_account_policies(eng, GLOBAL)[pid]
    assert p.can_change("anything") == (False, "kill switch is on")
    set_kill_switch(eng, pid, False)
    assert load_account_policies(eng, GLOBAL)[pid].can_change("x") == (True, None)
    assert load_account_policies(eng, GLOBAL)[pid].limits.max_bid == 120  # rest kept
    g = HardLimits(_env_file=None, kill_switch=True)
    assert all(not p.can_change("x")[0] for p in load_account_policies(eng, g).values())


def test_goal_validation_and_override_replacement(env):  # noqa: F811
    _, eng = env
    with pytest.raises(ValidationError):
        Goal(profile_id=1, kind="target_acos", value=25)  # must be a fraction
    with pytest.raises(ValidationError):
        Goal(profile_id=1, kind="growth", value=1)  # needs a ceiling
    pid = 3_100_000_002
    save_goal(eng, Goal(profile_id=pid, kind="target_acos", value=0.3))
    save_goal(eng, Goal(profile_id=pid, kind="target_acos", value=0.2))
    assert load_account_policies(eng, GLOBAL)[pid].default_goal.value == 0.2
    assert Goal(profile_id=1, kind="spend_cap", value=2000).describe() == (
        "spend up to ₹2,000 a day")
