import math

import pandas as pd
import pytest

from adpilot import metrics as m

FACTS = pd.DataFrame(
    [
        # date, campaign, sku, impressions, clicks, spend, orders, units, ad_sales
        ("2026-11-01", "C1", "VOL-EB1", 1000, 50, 500.0, 5, 5, 5000.0),
        ("2026-11-02", "C1", "VOL-EB1", 3000, 50, 1000.0, 0, 0, 0.0),
        ("2026-11-01", "C2", "VOL-PB1", 2000, 40, 800.0, 4, 6, 4000.0),
        ("2026-11-02", "C3", "VOL-SW1", 0, 0, 0.0, 0, 0, 0.0),
    ],
    columns=["date", "campaign", "sku", *m.SUMS],
)


def test_campaign_kpis_hand_calculated():
    s = m.summarise(FACTS, ["campaign"]).set_index("campaign")
    c1 = s.loc["C1"]
    assert c1.spend == 1500 and c1.ad_sales == 5000
    assert c1.ctr == pytest.approx(100 / 4000)
    assert c1.cpc == pytest.approx(15.0)
    assert c1.cvr == pytest.approx(0.05)
    assert c1.roas == pytest.approx(5000 / 1500)
    assert c1.acos == pytest.approx(0.30)
    # ratios come from summed measures: day 1 alone has ACoS 10%, day 2 has no sales


def test_zero_denominators_give_nan_not_errors():
    c3 = m.summarise(FACTS, ["campaign"]).set_index("campaign").loc["C3"]
    assert all(math.isnan(c3[k]) for k in ("ctr", "cpc", "cvr", "roas", "acos"))


def test_date_range_filter():
    s = m.summarise(FACTS, ["campaign"], start="2026-11-02", end="2026-11-02")
    assert set(s.campaign) == {"C1", "C3"}
    assert s.set_index("campaign").loc["C1"].spend == 1000


def test_tacos_and_organic_sales():
    ts = pd.DataFrame(
        [("2026-11-01", "VOL-EB1", 12000.0), ("2026-11-02", "VOL-EB1", 8000.0)],
        columns=["date", "sku", "total_sales"],
    )
    s = m.summarise(FACTS, ["sku"], total_sales=ts).set_index("sku").loc["VOL-EB1"]
    assert s.tacos == pytest.approx(1500 / 20000)
    assert s.organic_sales == pytest.approx(15000)
    assert s.ad_share_of_sales == pytest.approx(0.25)


def test_account_kpis():
    k = m.kpis(FACTS, total_sales=30000)
    assert k["spend"] == 2300 and k["ad_sales"] == 9000
    assert k["roas"] == pytest.approx(9000 / 2300)
    assert k["tacos"] == pytest.approx(2300 / 30000)


def test_report_v3_columns_are_mapped():
    rows = [{"date": "2026-11-01", "campaignId": "1", "impressions": "10", "clicks": 2,
             "cost": 20.5, "purchases7d": 1, "unitsSoldClicks7d": 1, "sales7d": 999}]
    df = m.from_report_v3(rows)
    assert df.loc[0, "spend"] == 20.5 and df.loc[0, "ad_sales"] == 999
    assert df.loc[0, "impressions"] == 10


def test_margin_guardrail_break_even_acos():
    costs = pd.DataFrame([{
        "sku": "VOL-EB1", "selling_price": 1180.0, "cogs": 400.0, "gst_pct": 0.18,
        "amazon_fee_pct": 0.15, "shipping_per_unit": 60.0, "return_rate": 0.05,
    }])
    econ = m.unit_economics(costs).iloc[0]
    # 1000 net - 400 cogs - 177 fees - 60 ship - 0.05*(120+40)=8 returns = 355
    assert econ.contribution_per_unit == pytest.approx(355.0)
    assert econ.breakeven_acos == pytest.approx(round(355 / 1180, 4))

    s = m.summarise(FACTS, ["sku"])
    g = m.add_margin_guardrail(s, m.unit_economics(costs)).set_index("sku").loc["VOL-EB1"]
    assert g.profit_after_ads == pytest.approx(5 * 355 - 1500)
    # ACoS 30.0% sits just under break-even 30.08%, so this SKU still makes money
    assert not bool(g.loses_money)
    tighter = m.unit_economics(costs.assign(cogs=500.0))  # break-even drops to ~21.6%
    assert bool(m.add_margin_guardrail(s, tighter).set_index("sku").loc["VOL-EB1"].loses_money)
