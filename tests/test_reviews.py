"""A product's sales slump that nothing on the listing explains (e.g. bad reviews)."""
from datetime import timedelta

from adpilot.engine.monitors import open_alerts
from tests.test_execution import VOLTRA, live  # noqa: F401
from tests.test_pipeline import engine  # noqa: F401


def test_conversion_slump_is_flagged_with_review_topics(live):  # noqa: F811
    start = live.clock.now()
    live.http.post("/_mock/scenarios", json={
        "id": "reviews", "name": "cvr_crash", "start": start.isoformat(),
        "params": {"profile_id": VOLTRA, "sku": "VOL-SW1", "factor": 0.35,
                   "review_topic": "strap breaks within a week"}}).raise_for_status()
    seen_at = None
    while live.clock.now() < start + timedelta(days=5):
        now, _ = live.hour()
        al = [a for a in open_alerts(live.db, VOLTRA) if a["kind"] == "conversion_slump"]
        if al and seen_at is None:
            seen_at = now
            alert = al[0]
        if seen_at is not None:
            assert al, f"alert closed at {now} while sales were still down"
    assert seen_at is not None and seen_at - start <= timedelta(days=3, hours=12)
    assert alert["scope_id"] == "VOL-SW1"
    assert "strap breaks within a week" in alert["message"]
    others = [a for a in open_alerts(live.db, VOLTRA) if a["kind"] == "conversion_slump"
              and a["scope_id"] != "VOL-SW1"]
    assert not others  # no false alarms on the brand's other products
