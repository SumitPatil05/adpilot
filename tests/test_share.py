"""Share of voice: top-of-search impression share from Ads reports, Brand Analytics
Search Query Performance from the Selling Partner API, and brand-term defence."""
from datetime import timedelta

from sqlalchemy import and_, func, select, update

from adpilot.engine import share as SH
from adpilot.engine.monitors import open_alerts
from adpilot.engine.run import run_engine
from adpilot.store import schema as S
from tests.test_execution import KELVORA, LIM, live  # noqa: F401
from tests.test_pipeline import engine  # noqa: F401


def test_week_bounds():
    from datetime import date
    assert SH.week_bounds(date(2026, 12, 24)) == (date(2026, 12, 13), date(2026, 12, 19))
    assert SH.week_bounds(date(2026, 12, 20)) == (date(2026, 12, 13), date(2026, 12, 19))
    assert SH.week_bounds(date(2026, 12, 19)) == (date(2026, 12, 6), date(2026, 12, 12))


def test_top_of_search_share_and_query_share_are_stored(live):  # noqa: F811
    db = live.db
    with db.connect() as cx:
        n, avg = cx.execute(select(func.count(), func.avg(S.fact_target_daily.c.top_is)).where(
            S.fact_target_daily.c.top_is.isnot(None))).one()
    assert n > 1000 and 0.02 < float(avg) < 0.98
    live.pipe.run_cycle()
    q = SH.query_share(db, [KELVORA])
    assert q["week_start"].nunique() == 8
    branded = q[q["search_query"].str.startswith("kelvora")]
    generic = q[~q["search_query"].str.startswith("kelvora")]
    assert branded["impression_share"].mean() > 2 * generic["impression_share"].mean()
    assert (q["purchase_share"].dropna().between(0, 1)).all()


def test_rival_on_brand_terms_raises_bids_and_alerts(live):  # noqa: F811
    db, now = live.db, live.clock.now()
    kws = SH.branded_keywords(db, KELVORA, "Kelvora Kitchen")
    assert len(kws)
    # the last two days: a rival takes most of the top slot on Kelvora's brand terms
    t = S.fact_target_daily
    last = now.date() - timedelta(days=1)
    with db.begin() as cx:
        cx.execute(update(t).where(and_(t.c.profile_id == KELVORA,
                                        t.c.target_id.in_(kws["target_id"].tolist()),
                                        t.c.date >= last - timedelta(days=1)))
                   .values(top_is=t.c.top_is * 0.3))
    ds = run_engine(db, now, LIM)
    up = [d for d in ds if (d.evidence or {}).get("kind") == "brand_defence"
          and d.status == "proposed"]
    assert up and all(d.proposed_value > d.current_value for d in up)
    assert all(d.proposed_value <= d.current_value * 1.2 + 0.01 for d in up)
    assert "brand name" in up[0].explanation
    al = [a for a in open_alerts(db, KELVORA) if a["kind"] == "brand_defence"]
    assert al and "rival" in al[0]["title"]
    # an hour later the same keywords are not raised again (one step a day)
    ds2 = run_engine(db, now + timedelta(hours=1), LIM)
    again = {d.entity_id for d in ds2 if (d.evidence or {}).get("kind") == "brand_defence"
             and d.status == "proposed"}
    assert not again & {d.entity_id for d in up}
