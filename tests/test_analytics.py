"""Step A4 check: hand-calculated KPIs for three campaigns match the dashboard numbers.

"By hand" = plain Python loops over the simulator's own ground-truth fact rows, an
independent path from the pipeline -> Postgres -> analytics -> metrics path the
dashboard uses.
"""
from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient

from adpilot import analytics as A
from adpilot import metrics as M
from adpilot.amazon.client import AmazonAdsClient, StreamConsumer
from adpilot.config import Settings
from adpilot.mock_amazon.app import create_app
from adpilot.pipeline.ingest import MockClock, Pipeline
from tests.test_pipeline import engine  # noqa: F401  (fixture)

VOLTRA, KELVORA, MIREVO = 3_100_000_001, 3_100_000_002, 3_100_000_003
START, END = date(2026, 11, 20), date(2026, 12, 10)  # settled days inside the report window


@pytest.fixture
def env(engine):  # noqa: F811
    app = create_app(history_days=120)
    http = TestClient(app, base_url="http://testserver")
    s = Settings(_env_file=None, amazon_base_url="http://testserver")
    pipe = Pipeline(engine, AmazonAdsClient(s, http=http, backoff_s=0, report_poll_s=0),
                    MockClock(http), StreamConsumer(http), s)
    pipe.setup(backfill_days=120)
    for _ in range(5):
        MockClock(http).advance(1)
        pipe.run_cycle()
    return app, engine


def by_hand(rows):
    imp = clicks = orders = 0
    cost = sales = 0.0
    for r in rows:
        imp += r["impressions"]
        clicks += r["clicks"]
        cost += r["cost"]
        orders += r["orders"]
        sales += r["sales"]
    return {"impressions": imp, "clicks": clicks, "spend": cost, "orders": orders,
            "ad_sales": sales, "ctr": clicks / imp, "cpc": cost / clicks,
            "cvr": orders / clicks, "roas": sales / cost, "acos": cost / sales}


def test_three_campaign_kpis_match_hand_calculation(env):
    app, eng = env
    w = app.state.mock.world
    truth = app.state.mock.market.facts()
    truth = truth[(truth.date >= str(START)) & (truth.date <= str(END))]
    picks = [next(c for c in w.campaigns.values() if c.name == n) for n in (
        "Voltra | VOL-SW1 | SP | Exact", "Kelvora Kitchen | KEL-AF1 | SP | Exact",
        "Mirevo Grooming | MIR-TR1 | SP | Broad")]
    camp = A.campaign_daily(eng, [VOLTRA, KELVORA, MIREVO], START, END)
    dash = M.summarise(camp, ["campaign_id"]).set_index("campaign_id")
    for c in picks:
        hand = by_hand(truth[truth.campaign_id == c.campaignId].to_dict("records"))
        got = dash.loc[c.campaignId]
        for k, v in hand.items():
            assert got[k] == pytest.approx(v, rel=1e-6, abs=0.011), (c.name, k)
        assert hand["clicks"] > 50  # a meaningful campaign, not an empty one


def test_cross_account_total_is_sum_of_brands_and_tacos_by_hand(env):
    app, eng = env
    pids = [VOLTRA, KELVORA, MIREVO]
    camp = A.campaign_daily(eng, pids, START, END)
    _, tot = A.sku_daily(eng, pids, START, END)
    agency = M.kpis(camp, total_sales=float(tot["total_sales"].sum()))
    brands = [A.period_kpis(eng, [p], START, END) for p in pids]
    assert agency["spend"] == pytest.approx(sum(b["spend"] for b in brands))
    assert agency["ad_sales"] == pytest.approx(sum(b["ad_sales"] for b in brands))
    # TACoS and organic sales for Voltra by hand from the simulator's seller data
    sales = app.state.mock.market.sales()
    sales = sales[(sales.profile_id == VOLTRA) & (sales.date >= str(START))
                  & (sales.date <= str(END))]
    total = sum(float(x) for x in sales["sales"])
    v = brands[0]
    assert v["tacos"] == pytest.approx(v["spend"] / total, rel=1e-9)
    assert v["organic_sales"] == pytest.approx(total - v["ad_sales"], rel=1e-9)


def test_today_comes_from_the_hourly_stream(env):
    app, eng = env
    today = date(2026, 12, 18)
    camp = A.campaign_daily(eng, [VOLTRA], today, today)
    hourly = app.state.mock.market.facts()
    hourly = hourly[(hourly.granularity == "HOUR") & (hourly.profile_id == VOLTRA)
                    & (hourly.ts < datetime(2026, 12, 18, 5))]
    assert camp["spend"].sum() == pytest.approx(hourly["cost"].sum(), abs=0.05)
    assert camp["clicks"].sum() == hourly["clicks"].sum()


def test_margin_guardrail_flags_loss_making_sku(env):
    _, eng = env
    A.save_sku_costs(eng, [{"profile_id": MIREVO, "sku": "MIR-TR1", "selling_price": 1499,
                            "cogs": 900, "gst_pct": 0.18, "amazon_fee_pct": 0.15,
                            "shipping_per_unit": 60, "return_rate": 0.05}])
    ads, tot = A.sku_daily(eng, [MIREVO], START, END)
    sku = M.summarise(ads, ["profile_id", "sku"], total_sales=tot)
    g = M.add_margin_guardrail(sku, M.unit_economics(A.sku_costs(eng, [MIREVO])))
    tr = g.set_index("sku").loc["MIR-TR1"]
    assert tr["breakeven_acos"] < 0.10 and bool(tr["loses_money"])
    assert g.set_index("sku").loc["MIR-HD1"]["breakeven_acos"] != g.set_index(
        "sku").loc["MIR-HD1"]["breakeven_acos"]  # no cost entered -> no guardrail (NaN)
