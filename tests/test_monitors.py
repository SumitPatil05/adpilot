"""Step B8 check: a simulated conversion crash at 2 am and a stock-out are both handled
without anyone logged in, and event mode ramps budgets before a sale.

The loop below is what the worker does every cycle: pull from the (mock) API, then
run the engine. Nobody touches anything between cycles. Execution of decisions is
Phase C; here the test plays the executor so the follow-ups (resume, restore) can be
checked too.
"""
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import and_, update

from adpilot import sales_calendar as cal
from adpilot.amazon.client import AmazonAdsClient, StreamConsumer
from adpilot.config import HardLimits, Settings
from adpilot.engine.goals import seed_demo_goals
from adpilot.engine.monitors import open_alerts, poisson_cdf
from adpilot.engine.run import run_engine
from adpilot.mock_amazon.app import create_app
from adpilot.pipeline.ingest import MockClock, Pipeline
from adpilot.store import schema as S
from tests.test_pipeline import engine  # noqa: F401  (fixture)

LIM = HardLimits(_env_file=None)
VOLTRA, KELVORA, MIREVO = 3_100_000_001, 3_100_000_002, 3_100_000_003


class Autopilot:
    def __init__(self, eng):
        self.app = create_app(history_days=120)
        self.http = TestClient(self.app, base_url="http://testserver")
        s = Settings(_env_file=None, amazon_base_url="http://testserver")
        self.client = AmazonAdsClient(s, http=self.http, backoff_s=0, report_poll_s=0)
        self.clock = MockClock(self.http)
        self.pipe = Pipeline(eng, self.client, self.clock, StreamConsumer(self.http), s)
        self.db = eng
        self.pipe.setup(backfill_days=120)
        seed_demo_goals(eng)
        self.log: list[tuple[datetime, list]] = []
        self.shadow = False

    def hour(self):
        self.clock.advance(1)
        self.pipe.run_cycle()
        now = self.clock.now()
        ds = run_engine(self.db, now, LIM, shadow=self.shadow)
        self.log.append((now, ds))
        return now, ds

    def until(self, t: datetime):
        while self.clock.now() < t:
            self.hour()

    def execute(self, ds):
        """Stand-in for the Phase C executor: apply monitor proposals through the API."""
        done = [d for d in ds if d.module == "monitor" and d.status == "proposed"]
        for d in done:
            if d.action == "set_state":
                self.client.update_entities(d.profile_id, "productAds", [
                    {"adId": d.entity_id, "state": d.proposed_value}])
            elif d.entity_type == "keyword":
                self.client.update_keyword_bids(d.profile_id, {d.entity_id: d.proposed_value})
            else:
                self.client.update_entities(d.profile_id, "targets", [
                    {"targetId": d.entity_id, "bid": d.proposed_value}])
        t = S.decisions
        with self.db.begin() as cx:
            for d in done:
                cx.execute(update(t).where(and_(
                    t.c.entity_id == d.entity_id, t.c.action == d.action,
                    t.c.status == "proposed", t.c.module == "monitor")).values(
                    status="executed"))
        for a in {d.profile_id for d in done}:
            self.pipe.sync_entities(a)
        return done


def alerts(eng, kind, profile=None):
    return [a for a in open_alerts(eng, profile) if a["kind"] == kind]


@pytest.fixture
def auto(engine):  # noqa: F811
    return Autopilot(engine)


def test_poisson_tail():
    assert poisson_cdf(0, 5) == pytest.approx(0.006738, abs=1e-6)
    assert poisson_cdf(5, 5) == pytest.approx(0.615961, abs=1e-6)


def test_cvr_crash_at_2am_and_stock_out_handled_unattended(auto):
    http = auto.http
    http.post("/_mock/scenarios", json={
        "id": "crash", "name": "cvr_crash", "params": {"profile_id": VOLTRA, "factor": 0.1},
        "start": "2026-12-19T02:00:00", "end": "2026-12-19T14:00:00"})
    http.post("/_mock/scenarios", json={
        "id": "oos", "name": "stock_out", "params": {"sku": "KEL-MG1"},
        "start": "2026-12-19T03:00:00"})

    # a normal day and night first: no false alarms
    auto.until(datetime(2026, 12, 19, 2))
    assert not [a for a in open_alerts(auto.db) if a["kind"] in (
        "cvr_drop", "ctr_drop", "stock_out", "zero_impressions", "spend_spike")]

    # stock-out at 3 am: alert and ads paused within two hours
    auto.until(datetime(2026, 12, 19, 5))
    oos = alerts(auto.db, "stock_out", KELVORA)
    assert oos and oos[0]["scope_id"] == "KEL-MG1" and oos[0]["severity"] == "critical"
    _, ds = auto.log[-1]
    pauses = [d for d in ds if d.action == "set_state" and d.proposed_value == "PAUSED"]
    assert pauses and all("KEL-MG1" in d.label for d in pauses)
    auto.execute(ds)

    # conversion crash from 2 am: almost nobody shops before 8 am, so it is caught as soon
    # as morning traffic gives enough evidence; bids are cut one capped step once the
    # next hour confirms it
    caught = None
    while auto.clock.now() < datetime(2026, 12, 19, 13):
        now, ds = auto.hour()
        if alerts(auto.db, "cvr_drop", VOLTRA):
            caught = now
            break
    assert caught, "conversion crash not detected by 1 pm"
    alert = alerts(auto.db, "cvr_drop", VOLTRA)[0]
    assert alert["severity"] == "critical" and "expected" in alert["message"]
    # first sighting is an alert only; bids are cut once it is confirmed an hour later
    assert not [d for d in ds if d.module == "monitor" and d.action == "set_bid"]
    auto.execute(ds)
    _, ds = auto.hour()
    cuts = [d for d in ds if d.module == "monitor" and d.action == "set_bid"]
    assert cuts and all(d.profile_id == VOLTRA for d in cuts)
    assert all(d.proposed_value >= round(d.current_value * 0.8, 2) - 0.01 for d in cuts)
    assert not alerts(auto.db, "cvr_drop", KELVORA) + alerts(auto.db, "cvr_drop", MIREVO)
    # routine optimisation never pushes against an incident on the same keyword
    held = {d.entity_id for d in cuts}
    assert not [d for d in ds if d.module == "bids" and d.status == "proposed"
                and d.entity_id in held]
    auto.execute(ds)
    print(f"crash caught at {caught:%H:%M}, {len(cuts)} bids cut")

    # the next hour does not cut the same bids again (cool-down)
    _, ds = auto.hour()
    again = {d.entity_id for d in ds if d.module == "monitor" and d.action == "set_bid"
             and d.status == "proposed"}
    assert not again & held

    # crash over at 2 pm, restock at 2 pm: bids restored and ads resumed, unattended
    auto.until(datetime(2026, 12, 19, 14))
    http.delete("/_mock/scenarios/oos")
    restored = resumed = None
    for _ in range(8):
        now, ds = auto.hour()
        if any(d.action == "set_state" and d.proposed_value == "ENABLED" for d in ds):
            resumed = resumed or now
        if any((d.evidence or {}).get("kind", "").startswith("cvr_drop_") for d in ds):
            restored = restored or now
        auto.execute(ds)
        if restored and resumed:
            break
    assert resumed and restored
    assert not alerts(auto.db, "stock_out", KELVORA)
    assert not alerts(auto.db, "cvr_drop", VOLTRA)
    assert not alerts(auto.db, "zero_impressions")  # paused or changed by us is no fault


def test_event_mode_ramps_before_a_sale_and_compares_with_last_year(auto, monkeypatch):
    auto.hour()
    now = auto.clock.now()
    today = now.date()
    soon = cal.SaleEvent("Year-end sale 2026", "gif", today + timedelta(days=2),
                         today + timedelta(days=4))
    monkeypatch.setattr(cal, "EVENTS", [*cal.EVENTS, soon])
    ds = run_engine(auto.db, now, LIM)
    ramps = [d for d in ds if (d.evidence or {}).get("kind") == "event_ramp"]
    assert ramps and alerts(auto.db, "event_ramp")
    for d in ramps:  # within the brand's budget step, toward last year's lift
        step = 0.20 if d.profile_id == KELVORA else 0.25
        assert d.current_value < d.proposed_value <= d.current_value * (1 + step) + 1
        assert d.evidence["last_year"] == "Great Indian Festival 2026"
    assert "Great Indian Festival 2026" in ramps[0].explanation

    live = cal.SaleEvent("Year-end sale 2026", "gif", today, today + timedelta(days=2))
    monkeypatch.setattr(cal, "EVENTS", [*cal.EVENTS[:-1], live])
    run_engine(auto.db, now, LIM)
    msg = alerts(auto.db, "event_live", VOLTRA)[0]["message"]
    assert "day 1 of 3" in msg and "Same day of Great Indian Festival 2026" in msg

    # cool-down: a sale that ended yesterday, with a campaign budget still raised
    ended = cal.SaleEvent("Flash sale", "flash", today - timedelta(days=5),
                          today - timedelta(days=1))
    monkeypatch.setattr(cal, "EVENTS", [ended])
    cid = ramps[0].entity_id
    with auto.db.begin() as cx:
        cx.execute(S.entity_snapshots.insert().values(
            profile_id=ramps[0].profile_id, entity_type="campaign", entity_id=cid,
            data={"budget": {"budget": ramps[0].current_value * 0.6}},
            observed_at=datetime.combine(ended.start - timedelta(days=10),
                                         datetime.min.time())))
    ds = run_engine(auto.db, now, LIM)
    cool = [d for d in ds if (d.evidence or {}).get("kind") == "event_cooldown"]
    assert [d.entity_id for d in cool] == [cid]
    assert cool[0].proposed_value < cool[0].current_value


def test_protected_campaign_with_room_to_grow_is_flagged(auto):
    """Mirevo's brand defence is protected (AdPilot never changes it) and runs far
    inside its goal, so a person is told instead."""
    auto.hour()
    flags = alerts(auto.db, "protected_headroom")
    assert len(flags) == 1 and flags[0]["severity"] == "info"
    assert "Brand defence" in flags[0]["message"] and "leaves it alone" in flags[0]["message"]
    assert flags[0]["details"]["acos"] < 0.5 * flags[0]["details"]["goal_acos"]


def test_buy_box_loss_and_suppressed_listing_are_caught_within_the_hour(auto):
    """A single product's sales collapsing is often the listing itself: another seller
    took the Buy Box, or Amazon suppressed the listing. The Selling Partner API says so
    directly, so AdPilot doesn't have to wait for the conversion data to prove it."""
    http = auto.http
    t0 = auto.clock.now()
    http.post("/_mock/scenarios", json={
        "id": "bb", "name": "buy_box_lost", "params": {"sku": "VOL-SW1"},
        "start": (t0 + timedelta(hours=2)).isoformat(),
        "end": (t0 + timedelta(hours=7)).isoformat()})
    http.post("/_mock/scenarios", json={
        "id": "sup", "name": "listing_suppressed", "params": {"sku": "KEL-MG1"},
        "start": (t0 + timedelta(hours=2)).isoformat(),
        "end": (t0 + timedelta(hours=7)).isoformat()})
    auto.hour()  # the hour before: nothing
    assert not alerts(auto.db, "buy_box_lost") and not alerts(auto.db, "listing_suppressed")
    auto.hour()  # first cycle after the problems start
    bb = alerts(auto.db, "buy_box_lost", VOLTRA)
    sup = alerts(auto.db, "listing_suppressed", KELVORA)
    assert len(bb) == 1 and bb[0]["scope_id"] == "VOL-SW1"
    assert "A3RESELLER0MOCK" in bb[0]["message"] and "ads have stopped" in bb[0]["message"]
    assert len(sup) == 1 and "main image" in sup[0]["message"]
    # the stopped campaigns are explained, so no separate "stopped serving" alarm
    for _ in range(3):
        auto.hour()
    assert alerts(auto.db, "buy_box_lost", VOLTRA)
    stopped = alerts(auto.db, "zero_impressions")
    assert not stopped, [a["message"] for a in stopped]
    # both clear by themselves once the listing is fine again
    auto.until(t0 + timedelta(hours=9))
    assert not alerts(auto.db, "buy_box_lost") and not alerts(auto.db, "listing_suppressed")
