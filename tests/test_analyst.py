"""Step C9 check: ten test questions answered with correct figures.

The analyst (offline mode: no API key yet) answers in words; each figure in its answer
is checked against an independent SQL sum over the stored facts. A second test drives
the Claude tool-use loop with a scripted client, so the wiring is tested without a key.
"""
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from adpilot.ai.analyst import Analyst, inr, pct
from adpilot.amazon.client import AmazonAdsClient, StreamConsumer
from adpilot.config import Settings
from adpilot.engine.goals import seed_demo_goals
from adpilot.engine.run import run_engine
from adpilot.mock_amazon.app import create_app
from adpilot.pipeline.ingest import MockClock, Pipeline
from adpilot.store import schema as S
from tests.test_pipeline import DB_URL

VOLTRA, KELVORA, MIREVO = 3_100_000_001, 3_100_000_002, 3_100_000_003


@pytest.fixture(scope="module")
def db():
    eng = S.make_engine(DB_URL)
    try:
        with eng.connect() as cx:
            cx.execute(text("select 1"))
    except Exception:  # noqa: BLE001
        pytest.skip("Postgres not available")
    S.metadata.drop_all(eng)
    S.create_all(eng)
    app = create_app(history_days=460)
    http = TestClient(app, base_url="http://testserver")
    s = Settings(_env_file=None, amazon_base_url="http://testserver")
    pipe = Pipeline(eng, AmazonAdsClient(s, http=http, backoff_s=0, report_poll_s=0),
                    MockClock(http), StreamConsumer(http), s)
    pipe.setup(backfill_days=460)  # back to Sep 2025: covers last year's festival
    seed_demo_goals(eng)
    for _ in range(4):
        MockClock(http).advance(1)
        pipe.run_cycle()
    run_engine(eng, MockClock(http).now())
    yield eng
    eng.dispose()


@pytest.fixture(scope="module")
def analyst(db):
    return Analyst(db, Settings(_env_file=None))


TODAY = date(2026, 12, 18)
YDAY = TODAY - timedelta(days=1)


def sql(db, q, **kw):
    with db.connect() as cx:
        return cx.execute(text(q), kw).one()


def camp_sums(db, pids, start, end):
    r = sql(db, "select sum(cost), sum(sales), sum(orders) from fact_placement_daily "
                "where profile_id = any(:p) and date between :s and :e",
            p=list(pids), s=start, e=end)
    return float(r[0]), float(r[1]), float(r[2])


def test_ten_questions_with_correct_figures(db, analyst):
    assert analyst.mode == "offline"
    a = analyst

    # 1. KPI for a brand over a relative period
    cost, sales, _ = camp_sums(db, [VOLTRA], YDAY - timedelta(days=6), YDAY)
    ans = a.ask("What was Voltra's ACoS over the last 7 days?").text
    # the tools round ratios to 4 places, which can tip the last digit at .x5
    assert pct(round(cost / sales, 4)) in ans and inr(cost) in ans

    # 2. Month against the month before
    c1, s1, _ = camp_sums(db, [KELVORA], date(2026, 11, 1), date(2026, 11, 30))
    c0, s0, _ = camp_sums(db, [KELVORA], date(2026, 10, 2), date(2026, 10, 31))
    ans = a.ask("How did Kelvora do last month compared with the month before?").text
    assert pct(c1 / s1) in ans and pct(c0 / s0) in ans and inr(c1) in ans

    # 3. Ranking campaigns
    r = sql(db, "select e.name, sum(f.cost) c from fact_placement_daily f join entities e "
                "on e.entity_id = f.campaign_id where f.date between :s and :e "
                "group by e.name order by c desc limit 1",
            s=YDAY - timedelta(days=6), e=YDAY)
    ans = a.ask("Which campaigns spent the most last week?").text
    first = ans.splitlines()[1]
    assert r[0] in first and inr(float(r[1])) in first

    # 4. Wasted search terms (falls back to worst ACoS when none has zero orders)
    r = sql(db, "select search_term, sum(cost)/nullif(sum(sales),0) acos from "
                "fact_search_term_daily where profile_id = :p and date between :s and :e "
                "group by search_term, campaign_id having sum(clicks) >= 50 "
                "order by acos desc nulls first limit 1",
            p=VOLTRA, s=YDAY - timedelta(days=29), e=YDAY)
    ans = a.ask("Top 5 search terms with spend but no orders for Voltra in the last 30 "
                "days").text
    assert r[0] in ans.splitlines()[2 if ans.startswith("No search term") else 1]

    # 5. A past sale event (history lookup)
    c, s_, _o = camp_sums(db, [MIREVO], date(2025, 9, 23), date(2025, 10, 6))
    ans = a.ask("How did the Great Indian Festival 2025 go for Mirevo?").text
    assert "Great Indian Festival 2025" in ans and inr(c) in ans and inr(s_) in ans

    # 6. This year's sale against last year's
    _c26, s26, _ = camp_sums(db, [VOLTRA], date(2026, 9, 23), date(2026, 10, 8))
    _c25, s25, _ = camp_sums(db, [VOLTRA], date(2025, 9, 23), date(2025, 10, 6))
    ans = a.ask("Compare this year's Great Indian Festival with last year's for Voltra").text
    assert inr(s26) in ans and inr(s25) in ans and f"{(s26 - s25) / s25:+.0%}" in ans

    # 7. Why did a product's ACoS move (decomposition)
    def sku_day(start, end):
        r = sql(db, "select sum(cost), sum(sales), sum(clicks), sum(orders) from "
                    "fact_product_daily where sku = 'KEL-AF1' and date between :s and :e",
                s=start, e=end)
        return [float(x) for x in r]
    now, before = sku_day(YDAY, YDAY), sku_day(YDAY - timedelta(days=1),
                                               YDAY - timedelta(days=1))
    ans = a.ask("Why did the air fryer's ACoS jump yesterday?").text
    assert "KEL-AF1" in ans and pct(now[0] / now[1]) in ans
    assert pct(before[0] / before[1]) in ans
    assert pct(now[3] / now[2], 2) in ans  # conversion rate yesterday

    # 8. What AdPilot did
    n = sql(db, "select count(*) from decisions where status = 'proposed'")[0]
    ans = a.ask("What did AdPilot change in the last 24 hours?").text
    assert f"{n} proposed" in ans

    # 9. TACoS against the same period last year
    c_now, _, _ = camp_sums(db, [MIREVO], date(2026, 12, 1), YDAY)
    tot = float(sql(db, "select sum(sales) from sales_daily where profile_id = :p and "
                        "date between :s and :e", p=MIREVO, s=date(2026, 12, 1), e=YDAY)[0])
    c_ly, _, _ = camp_sums(db, [MIREVO], date(2025, 12, 2), YDAY - timedelta(days=364))
    tot_ly = float(sql(db, "select sum(sales) from sales_daily where profile_id = :p and "
                           "date between :s and :e", p=MIREVO, s=date(2025, 12, 2),
                       e=YDAY - timedelta(days=364))[0])
    ans = a.ask("What is Mirevo's TACoS this month vs the same period last year?").text
    assert pct(c_now / tot) in ans and pct(c_ly / tot_ly) in ans

    # 10. Products ranked by ACoS
    r = sql(db, "select sku, sum(cost)/sum(sales) acos from fact_product_daily where date "
                "between :s and :e group by sku having sum(clicks) >= 10 "
                "order by acos desc limit 1", s=YDAY - timedelta(days=29), e=YDAY)
    ans = a.ask("Which products have the worst ACoS for all brands in the last 30 days?").text
    name = sql(db, "select max(product_name) from inventory where sku = :s", s=r[0])[0]
    assert name in ans.splitlines()[1] and pct(float(r[1])) in ans.splitlines()[1]

    # and an unknown name fails politely instead of guessing
    assert "couldn't" in a.ask("How did the Big Billion Days 2019 sale event go?").text


class ScriptedClient:
    """Stands in for anthropic.Anthropic: first asks for a tool, then answers."""

    def __init__(self):
        self.calls = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **kw):
        self.calls.append(kw)
        if len(self.calls) == 1:
            use = SimpleNamespace(type="tool_use", id="tu_1", name="get_kpis", input={
                "start": "2026-12-11", "end": "2026-12-17", "brand": "Voltra",
                "campaign": None, "sku": None})
            return SimpleNamespace(stop_reason="tool_use", content=[use])
        result = kw["messages"][-1]["content"][0]["content"]
        return SimpleNamespace(stop_reason="end_turn", content=[
            SimpleNamespace(type="text", text=f"From the tool: {result[:40]}")])


def test_claude_tool_loop_wiring(db):
    client = ScriptedClient()
    a = Analyst(db, Settings(_env_file=None), client=client)
    ans = a.ask("What was Voltra's ACoS last week?")
    assert ans.mode == "claude" and ans.tool_calls[0]["name"] == "get_kpis"
    first = client.calls[0]
    assert first["model"] == "claude-opus-5-5"
    assert all(t["strict"] for t in first["tools"])
    assert first["fallbacks"] == "default"
    assert "only numbers returned by your tools" in first["system"]
    # the tool result sent back holds the exact figures the offline analyst quotes
    assert ans.tool_calls[0]["result"]["acos"] == a.tools.get_kpis(
        "2026-12-11", "2026-12-17", "Voltra")["acos"]


def test_rewrites_that_change_a_number_are_rejected(db):
    from adpilot.ai.writer import Writer, keeps_numbers
    from adpilot.engine.decisions import Decision
    orig = "Lowering the bid for tws earbuds from ₹16.30 to ₹13.04 (-20%): ACoS 41%."
    assert keeps_numbers(orig, "Cut tws earbuds from ₹16.30 to ₹13.04 (-20%); ACoS was 41%.")
    assert not keeps_numbers(orig, "Cut tws earbuds from ₹16.30 to ₹13.00 (-20%); ACoS 41%.")

    class Fake:
        def __init__(self, texts):
            self.texts = texts
            self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

        def create(self, **kw):
            import json
            items = [{"id": i, "text": t} for i, t in enumerate(self.texts)]
            return SimpleNamespace(stop_reason="end_turn", content=[
                SimpleNamespace(type="text", text=json.dumps({"items": items}))])
    ds = [Decision(3100000001, "bids", "keyword", str(i), "set_bid", "t", explanation=orig)
          for i in range(2)]
    w = Writer(Settings(_env_file=None), db=db, client=Fake([
        "Bid on tws earbuds cut ₹16.30 → ₹13.04 (-20%) because ACoS was 41%.",
        "Bid on tws earbuds cut to about ₹13 because ACoS was high."]))
    assert w.polish(ds) == 1
    assert ds[0].explanation.startswith("Bid on tws earbuds cut ₹16.30")
    assert ds[1].explanation == orig  # dropped a number: the template stays
