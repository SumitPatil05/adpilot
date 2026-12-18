"""Step A3 check: the pipeline pulls, validates and stores continuously, and a broken
or stalled feed raises a clear alert within one cycle."""
import os
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from adpilot.amazon.client import AmazonAdsClient, StreamConsumer
from adpilot.config import Settings
from adpilot.mock_amazon.app import create_app
from adpilot.pipeline.ingest import MockClock, Pipeline
from adpilot.store import schema as S

DB_URL = os.getenv("ADPILOT_TEST_DATABASE_URL",
                   "postgresql+psycopg://adpilot:adpilot@127.0.0.1:5432/adpilot_test")
BASE = "http://testserver"
VOLTRA = 3_100_000_001


@pytest.fixture
def engine():
    eng = S.make_engine(DB_URL)
    try:
        with eng.connect() as cx:
            cx.execute(text("select 1"))
    except Exception:  # noqa: BLE001
        pytest.skip("Postgres not available")
    S.metadata.drop_all(eng)
    S.create_all(eng)
    yield eng
    eng.dispose()


def build(engine, history_days=120, backfill_days=120):
    app = create_app(history_days=history_days)
    http = TestClient(app, base_url=BASE)
    s = Settings(_env_file=None, amazon_base_url=BASE)
    client = AmazonAdsClient(s, http=http, backoff_s=0.0, max_retries=2, report_poll_s=0)
    clock = MockClock(http)
    pipe = Pipeline(engine, client, clock, StreamConsumer(http), s)
    pipe.setup(backfill_days=backfill_days)
    return app, http, pipe, clock


def count(engine, table, *where):
    with engine.connect() as cx:
        return cx.execute(select(func.count()).select_from(table).where(*where)).scalar_one()


def alerts(pipe, kind=None, feed=None):
    return [a for a in pipe.open_alerts() if (kind is None or a["kind"] == kind)
            and (feed is None or a["feed"].startswith(feed))]


def hours(pipe, clock, n):
    for _ in range(n):
        clock.advance(1)
        pipe.run_cycle()


def test_setup_loads_accounts_entities_and_history(engine):
    _, _, pipe, _ = build(engine)
    assert {a["name"] for a in pipe.accounts()} == {"Voltra", "Kelvora Kitchen",
                                                   "Mirevo Grooming"}
    assert count(engine, S.entities, S.entities.c.entity_type == "keyword") >= 70
    with engine.connect() as cx:
        lo, hi = cx.execute(select(func.min(S.fact_target_daily.c.date),
                                   func.max(S.fact_target_daily.c.date))).one()
        sources = set(cx.execute(select(S.fact_target_daily.c.source).distinct()).scalars())
    assert lo <= date(2026, 12, 18) - timedelta(days=110)  # older than Amazon's 95 days
    assert hi == date(2026, 12, 17)
    assert sources == {"backfill", "report"}
    for t in (S.fact_search_term_daily, S.fact_placement_daily, S.fact_product_daily):
        assert count(engine, t) > 1000
    assert not alerts(pipe, kind="failed")


def test_continuous_cycles_fill_hourly_facts_and_stay_healthy(engine):
    _app, _, pipe, clock = build(engine)
    hours(pipe, clock, 27)  # into the second simulated day
    assert count(engine, S.stream_hourly, S.stream_hourly.c.profile_id == VOLTRA) > 100
    with engine.connect() as cx:
        n_hours = cx.execute(select(func.count(func.distinct(S.stream_hourly.c.hour)))).scalar()
        stream_cost = float(cx.execute(select(func.sum(S.stream_hourly.c.cost)).where(
            S.stream_hourly.c.hour < datetime(2026, 12, 19))).scalar())
        report_cost = float(cx.execute(select(func.sum(S.fact_target_daily.c.cost)).where(
            S.fact_target_daily.c.date == date(2026, 12, 18))).scalar())
    assert n_hours == 27
    assert stream_cost == pytest.approx(report_cost, rel=0.001)  # stream reconciles with reports
    assert count(engine, S.sales_daily) > 0 and count(engine, S.inventory) > 0
    assert count(engine, S.budget_usage) > 0
    assert pipe.open_alerts() == []


def test_stalled_stream_raises_alert_then_resolves(engine):
    _app, http, pipe, clock = build(engine)
    hours(pipe, clock, 2)
    assert not alerts(pipe, "stale", "stream")
    http.post("/_mock/config", json={"stream_paused": True})
    hours(pipe, clock, 2)
    assert not alerts(pipe, "stale", "stream")  # one quiet hour is within tolerance
    hours(pipe, clock, 1)  # the cycle where the gap passes 2 h raises it
    stale = alerts(pipe, "stale", "stream")
    assert len(stale) == 3 and stale[0]["severity"] == "critical"
    assert "No hourly data from Amazon Marketing Stream" in stale[0]["message"]
    http.post("/_mock/config", json={"stream_paused": False})
    hours(pipe, clock, 1)
    assert not alerts(pipe, "stale", "stream")


def test_malformed_report_rows_are_rejected_and_alerted(engine):
    _app, http, pipe, clock = build(engine)
    http.post("/_mock/config", json={"corrupt_reports": True})
    clock.advance(7)  # makes a report pull due
    pipe.run_cycle()
    bad = alerts(pipe, "invalid_rows", "report:")
    assert bad and "were malformed" in bad[0]["message"]
    with engine.connect() as cx:
        neg = cx.execute(select(func.count()).select_from(S.fact_target_daily).where(
            S.fact_target_daily.c.clicks < 0)).scalar()
        rejected = cx.execute(select(func.sum(S.pull_runs.c.rejected))).scalar()
    assert neg == 0 and rejected > 0


def test_api_outage_raises_plain_english_alert(engine):
    _app, http, pipe, clock = build(engine)
    http.post("/_mock/config", json={"error_rate": 1.0})
    clock.advance(1)
    pipe.run_cycle()
    failed = alerts(pipe, "failed")
    assert failed and all(a["severity"] == "critical" for a in failed)
    assert any("server errors" in a["message"] for a in failed)
    http.post("/_mock/config", json={"error_rate": 0.0})
    clock.advance(1)
    pipe.run_cycle()
    assert not alerts(pipe, "failed")


def test_duplicate_stream_messages_are_counted_once(engine):
    app, _http, pipe, clock = build(engine)
    clock.advance(1)
    market = app.state.mock.market
    market.stream_ready.extend([dict(m) for m in market.stream_ready])  # every message twice
    pipe.run_cycle()
    facts = market.facts()
    expected = facts[facts.granularity == "HOUR"]["cost"].sum()
    with engine.connect() as cx:
        got = float(cx.execute(select(func.sum(S.stream_hourly.c.cost))).scalar())
    assert got == pytest.approx(expected, abs=0.1)


def test_bid_changes_are_snapshotted(engine):
    _app, _http, pipe, clock = build(engine)
    kw = next(k for k in pipe.api.list_entities(VOLTRA, "keywords") if k["matchType"] == "EXACT")
    before = count(engine, S.entity_snapshots, S.entity_snapshots.c.entity_id == kw["keywordId"])
    pipe.api.update_keyword_bids(VOLTRA, {kw["keywordId"]: kw["bid"] + 1})
    clock.advance(1)
    pipe.run_cycle()
    after = count(engine, S.entity_snapshots, S.entity_snapshots.c.entity_id == kw["keywordId"])
    assert after == before + 1
