"""Step C12 check: a weekly impact report for each brand, with before/after KPIs per
change, revert and edit rates, plus bulk edits and campaign templates."""
from sqlalchemy import select

from adpilot.execute.bulk import TEMPLATES, bulk_change, create_from_template
from adpilot.execute.executor import audit_rows
from adpilot.impact import action_impact, people_overrides, weekly_report, windows
from adpilot.store import schema as S
from tests.test_execution import VOLTRA, cycle, kw, live  # noqa: F401
from tests.test_pipeline import engine  # noqa: F401

BRANDS = (3_100_000_001, 3_100_000_002, 3_100_000_003)


def test_windows_are_equal_and_hour_matched():
    from datetime import datetime, timedelta
    t = datetime(2026, 12, 10, 14)
    s = timedelta(hours=73)  # sales settle
    assert windows(t, t + s + timedelta(minutes=30)) is None
    assert windows(t, t + timedelta(hours=48)) is None
    b, a = windows(t, t + s + timedelta(hours=5))
    assert b == (t - timedelta(days=1), t - timedelta(days=1) + timedelta(hours=5))
    assert a == (t, t + timedelta(hours=5))
    b, a = windows(t, t + s + timedelta(days=3, hours=7))
    assert a[1] - a[0] == b[1] - b[0] == timedelta(days=3)
    b, a = windows(t, t + s + timedelta(days=30))
    assert a[1] - a[0] == timedelta(days=7)


def test_weekly_impact_report_for_each_brand(live):  # noqa: F811
    now, _, done = cycle(live)
    assert sum(o.status == "executed" for o in done) > 20
    # a person reverts one change in the chat and edits another bid in Amazon directly
    rows = [r for r in audit_rows(live.db, limit=None) if r["status"] == "executed"
            and r["action"] == "set_bid" and r["profile_id"] == VOLTRA
            and r["entity_type"] == "keyword"]
    live.exe.revert(rows[0]["id"], now, actor="user:Sumit")
    w = live.app.state.mock.world
    edited = next(k for k in w.keywords.values() if k.keywordId == rows[1]["entity_id"])
    edited.bid = round(edited.bid + 3, 2)
    # let five days pass: two settled days of results
    live.clock.advance(124)
    live.pipe.run_cycle()
    now = live.clock.now()

    imp = action_impact(live.db, now, [VOLTRA])
    bids = imp[imp["action"] == "set_bid"]
    assert len(bids) and {"acos_before", "acos_after", "spend_before", "spend_after"} <= set(
        imp.columns)
    assert (bids["window_days"] == 2).all()  # whole, settled days
    assert set(imp["verdict"]) <= {"helped", "hurt", "neutral", "too early"}
    assert (bids["verdict"] != "too early").any()
    judged = bids[bids["verdict"] != "too early"]
    assert (judged["verdict"] == "helped").sum() > (judged["verdict"] == "hurt").sum()

    ov = people_overrides(live.db, [VOLTRA]).iloc[0]
    assert ov["reverted"] == 1 and ov["edited"] >= 1
    assert 0 < ov["revert_rate"] < 0.2

    for pid in BRANDS:
        rep = weekly_report(live.db, pid, now.date(), now)
        assert rep["changes"].get("executed", 0) + rep["changes"].get("reverted", 0) > 0
        assert rep["text"].splitlines()[0].startswith(rep["brand"] + ", week ")
        assert "AdPilot made" in rep["text"] and "People reverted" in rep["text"]
        assert rep["kpis"]["spend"] > 0
    rep = weekly_report(live.db, VOLTRA, now.date(), now)
    assert rep["reverted"] == 1 and rep["verdicts"].get("helped", 0) > 0
    assert rep["wasted_spend_blocked_per_day"] > 0  # the planted junk terms were blocked


def test_bulk_edits_go_through_the_hard_limits(live):  # noqa: F811
    now, _, _ = cycle(live)
    ks = [k for k in live.app.state.mock.world.keywords.values()
          if k.campaignId == kw(live, "wireless earbuds").campaignId and k.state == "ENABLED"]
    ids = [k.keywordId for k in ks[:3]]
    before = {k.keywordId: k.bid for k in ks[:3]}
    out = bulk_change(live.db, live.client, VOLTRA, "Sumit", now, "keyword", ids, "set_bid",
                      pct=-0.10, refresh=live.pipe.sync_entities)
    assert [o.status for o in out] == ["executed"] * 3
    for k in ks[:3]:
        assert abs(k.bid - round(before[k.keywordId] * 0.9, 2)) < 0.011
    log = [r for r in audit_rows(live.db, limit=None) if r["actor"] == "user:Sumit"]
    assert len(log) == 3 and all(r["trigger"] == "bulk edit by Sumit" for r in log)
    # a bulk step bigger than the hard limit is blocked, like AdPilot's own changes
    out = bulk_change(live.db, live.client, VOLTRA, "Sumit", now, "keyword", ids[:1],
                      "set_bid", pct=0.5)
    assert out[0].status == "blocked" and "step limit" in out[0].reason
    # AdPilot leaves what a person changed alone for a week
    _, ds = live.hour()
    mine = [d for d in ds if d.entity_id in ids and d.action == "set_bid"]
    assert all(d.status == "skipped" for d in mine)


def test_campaign_template_builds_a_working_campaign_set(live):  # noqa: F811
    now, _, _ = cycle(live)
    w = live.app.state.mock.world
    sku = "VOL-SW1"
    terms = sorted(q.text for q in w.queries if q.sku == sku and q.kind == "longtail")[:2]
    made = create_from_template(live.db, live.client, VOLTRA, "Sumit", now, "launch", sku,
                                terms, 1000, 60.0, "Voltra Launch")
    assert set(made) == {"EXACT", "BROAD"} and set(TEMPLATES) >= {"launch", "defence"}
    ex, br = (w.campaigns[made[m]["campaign_id"]] for m in ("EXACT", "BROAD"))
    assert ex.budget == 600 and br.budget == 400
    assert {k.keywordText for k in w.keywords.values()
            if k.campaignId == ex.campaignId} == set(terms)
    assert {n.keywordText for n in w.negatives.values()
            if n.campaignId == br.campaignId} == set(terms)
    assert any(p.sku == sku for p in w.product_ads.values() if p.campaignId == ex.campaignId)
    log = [r for r in audit_rows(live.db, limit=None) if r["action"] == "create_campaign"]
    assert len(log) == 2 and all(r["actor"] == "user:Sumit" for r in log)
    # the new campaigns serve ads in the simulated market
    live.clock.advance(6)
    live.pipe.run_cycle()
    h = S.stream_hourly
    with live.db.connect() as cx:
        imps = cx.execute(select(h.c.impressions).where(
            h.c.campaign_id.in_([ex.campaignId, br.campaignId]))).scalars().all()
    assert sum(imps) > 0
