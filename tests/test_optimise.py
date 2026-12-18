"""Step B6 check: planted bid and budget problems are caught within an hour of
simulated time, every change respects the hard limits, and thin data is left alone."""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from adpilot.config import HardLimits
from adpilot.engine.goals import BrandPolicy, save_policy, seed_demo_goals, set_kill_switch
from adpilot.engine.run import run_engine
from adpilot.mock_amazon.market import HOUR_CVR
from adpilot.store import schema as S
from tests.test_analytics import env  # noqa: F401
from tests.test_pipeline import engine  # noqa: F401

LIM = HardLimits(_env_file=None)
VOLTRA, KELVORA, MIREVO = 3_100_000_001, 3_100_000_002, 3_100_000_003


@pytest.fixture
def ready(env):  # noqa: F811
    app, eng = env  # pipeline set up, 5 simulated hours of cycles already run
    seed_demo_goals(eng)
    return app, eng


def find(ds, label=None, module=None, status="proposed", profile=None):
    return [d for d in ds if (label is None or d.label == label)
            and (module is None or d.module == module) and d.status == status
            and (profile is None or d.profile_id == profile)]


def now_of(app):
    return app.state.mock.market.now


def test_planted_problems_caught_within_one_hour(ready):
    app, eng = ready
    ds = run_engine(eng, now_of(app), LIM)  # one engine run = one cycle (an hour)
    sw = find(ds, "smartwatch for men (exact)")
    assert sw and sw[0].proposed_value < sw[0].current_value  # over-bid -> cut
    pb = find(ds, "power bank 20000mah (exact)")
    assert pb and pb[0].proposed_value > pb[0].current_value  # under-bid -> raise
    tr = find(ds, "trimmer (exact)", profile=MIREVO)
    assert tr and tr[0].proposed_value < tr[0].current_value  # over-bid -> cut
    eb = find(ds, "Voltra | VOL-EB1 | SP | Exact", "budget")
    assert eb and eb[0].proposed_value > eb[0].current_value  # runs out -> more budget
    assert find(ds, module="placement", profile=KELVORA)  # top of search converts 2x
    # every proposal is explained in words with its numbers
    assert all(d.explanation and d.trigger and d.evidence for d in ds)
    assert "₹51.78" in sw[0].explanation and "25%" in sw[0].explanation


def test_every_change_respects_hard_limits(ready):
    app, eng = ready
    ds = run_engine(eng, now_of(app), LIM)
    for d in find(ds, module="bids"):
        step = 0.15 if d.profile_id == KELVORA else 0.20  # Kelvora tightened its step
        cur, new = d.current_value, d.proposed_value
        assert abs(new - cur) <= cur * step + 0.011, d.explanation
        assert 1.0 <= new <= (120 if d.profile_id == VOLTRA else 150)
    for d in find(ds, module="budget"):
        step = 0.20 if d.profile_id == KELVORA else 0.25
        assert abs(d.proposed_value - d.current_value) <= d.current_value * step + 1


def test_protected_campaigns_and_kill_switch(ready):
    app, eng = ready
    with eng.connect() as cx:
        prot = cx.execute(select(S.entities.c.entity_id).where(
            S.entities.c.name == "Mirevo Grooming | SP | Brand defence | Exact")).scalar()
    set_kill_switch(eng, VOLTRA, True)
    ds = run_engine(eng, now_of(app), LIM)
    assert not [d for d in ds if d.profile_id == VOLTRA]
    assert not [d for d in ds if d.campaign_id == prot and d.status == "proposed"]
    assert find(ds, profile=KELVORA)  # other brands carry on


def test_budget_reallocation_when_the_spend_ceiling_binds(ready):
    app, eng = ready
    save_policy(eng, BrandPolicy(profile_id=VOLTRA, daily_spend_ceiling_pct=1.0))
    ds = run_engine(eng, now_of(app), LIM)
    budget = find(ds, module="budget", profile=VOLTRA)
    raise_ = [d for d in budget if d.proposed_value > d.current_value]
    cuts = [d for d in budget if d.proposed_value < d.current_value]
    assert raise_ and cuts
    assert raise_[0].evidence["funded_from"]
    net = sum(d.proposed_value - d.current_value for d in budget)
    assert net <= 1  # total budget does not grow: the ceiling is 100%
    assert "Funded by moving unused budget" in raise_[0].explanation


def test_thin_data_is_left_alone_with_a_note(ready):
    app, eng = ready
    # a brand that wants more evidence per change: low-traffic targets get a note instead
    strict = HardLimits(_env_file=None, min_clicks_for_bid_change=300)
    ds = run_engine(eng, now_of(app), strict)
    skipped = find(ds, module="bids", status="skipped")
    assert skipped and all("clicks" in d.skip_reason or "limit" in d.skip_reason
                           for d in skipped)
    day = find(ds, module="daypart", status="skipped")
    assert len(day) == 3 and "days of settled hourly data" in day[0].skip_reason


def test_dayparting_learns_weak_night_hours(ready):
    app, eng = ready
    now = now_of(app)
    start = datetime.combine(now.date() - timedelta(days=11), datetime.min.time())
    rows = []
    for d in range(8):  # 8 days of hourly data where nights convert poorly
        for h in range(24):
            clicks = 40
            sales = 40 * 0.05 * HOUR_CVR[h] * 2000
            rows.append({"profile_id": VOLTRA, "hour": start + timedelta(days=d, hours=h),
                         "target_id": "x", "placement": "TOP_OF_SEARCH", "campaign_id": "c",
                         "ad_group_id": "a", "impressions": 4000, "clicks": clicks,
                         "cost": clicks * 12.0, "orders": 2, "units": 2, "sales": sales,
                         "updated_at": now})
    with eng.begin() as cx:
        cx.execute(S.stream_hourly.insert(), rows)
    ds = run_engine(eng, now, LIM)
    dp = find(ds, module="daypart", profile=VOLTRA)
    assert dp, [d.skip_reason for d in ds if d.module == "daypart"]
    m = dp[0].proposed_value
    assert m[3] < 1.0 and m[20] > m[3]  # 3 am bids lower than 8 pm
    assert all(0.7 <= x <= 1.2 for x in m)
