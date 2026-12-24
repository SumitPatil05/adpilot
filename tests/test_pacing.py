"""Monthly budget pacing and flights: AdPilot forecasts month-end spend, steers daily
budgets onto a monthly budget, and runs flighted campaigns only on their dates."""
from datetime import date, timedelta

import pandas as pd

from adpilot.engine import pacing as P
from adpilot.engine.monitors import open_alerts
from tests.test_execution import VOLTRA, cycle, live  # noqa: F401
from tests.test_pipeline import engine  # noqa: F401


def _days(today: date, per_day: float, month_days: int):
    rows = [{"date": today - timedelta(days=i), "campaign_id": "C1", "spend": per_day,
             "ad_sales": per_day * 5} for i in range(1, max(month_days, 8) + 1)]
    rows.append({"date": today, "campaign_id": "C1", "spend": per_day / 2,
                 "ad_sales": per_day * 2})
    return pd.DataFrame(rows)


def test_forecast_and_pace():
    today = date(2026, 3, 11)  # no sale event in March: every day weighs 1
    f = P.forecast(None, 1, 31_000, today, days=_days(today, 1_000, 10))
    assert f.spent_complete == 10_000 and f.today_so_far == 500
    assert f.run_rate == 1_000 and f.days_left == 21
    assert f.projected == 31_000 and f.status == "on"
    over = P.forecast(None, 1, 20_000, today, days=_days(today, 1_000, 10))
    assert over.status == "over" and round(over.ideal_daily) == round(10_000 / 21)
    under = P.forecast(None, 1, 50_000, today, days=_days(today, 1_000, 10))
    assert under.status == "under"


def test_sale_days_weigh_more():
    assert P.day_weight(date(2025, 7, 13)) > 1  # Prime Day 2025
    assert P.day_weight(date(2026, 3, 11)) == 1


def test_over_pace_brings_budgets_down_and_holds_raises(live):  # noqa: F811
    now = live.clock.now()
    P.set_budget(live.db, VOLTRA, now.date(), 50_000, now=now)  # far below its run rate
    _, ds, done = cycle(live)
    mine = [d for d in ds if d.profile_id == VOLTRA]
    cuts = [d for d in mine if d.module == "pacing" and d.action == "set_budget"]
    assert cuts and all(d.proposed_value < d.current_value for d in cuts)
    assert all(d.proposed_value >= d.current_value * 0.75 - 1 for d in cuts)  # capped step
    assert not [d for d in mine if d.module == "budget" and d.status == "proposed"
                and d.proposed_value and d.proposed_value > d.current_value]
    al = [a for a in open_alerts(live.db, VOLTRA) if a["kind"] == "monthly_pace"]
    assert al and al[0]["severity"] == "warning" and "monthly budget" in al[0]["title"]
    assert any(o.status == "executed" for o in done)


def test_flights_switch_campaigns_on_and_off(live):  # noqa: F811
    now = live.clock.now()
    camps = live.app.state.mock.world.campaigns
    on = next(c for c in camps.values() if c.name == "Voltra | VOL-EB1 | SP | Exact")
    P.add_flight(live.db, VOLTRA, on.campaignId, now.date() + timedelta(days=3),
                 now.date() + timedelta(days=10), "Sumit", now, note="New Year sale")
    _, ds, _ = cycle(live)
    fl = [d for d in ds if d.module == "pacing" and d.action == "set_state"]
    assert len(fl) == 1 and fl[0].proposed_value == "PAUSED"
    assert "flight runs" in fl[0].explanation
    assert camps[on.campaignId].state == "PAUSED"  # in the account
    # move the flight to start today: it switches back on
    [f] = P.flights_for(live.db, [VOLTRA])
    P.remove_flight(live.db, f["id"])
    P.add_flight(live.db, VOLTRA, on.campaignId, now.date(), now.date() + timedelta(days=5),
                 "Sumit", now)
    _, ds, _ = cycle(live)
    back = [d for d in ds if d.module == "pacing" and d.action == "set_state"]
    assert back and back[0].proposed_value == "ENABLED"
    assert camps[on.campaignId].state == "ENABLED"
