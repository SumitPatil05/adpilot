"""Learning from undos and notes: a preference stops matching changes, says why, and
repeated undos turn into a preference on their own."""
from datetime import date, datetime

from adpilot.chat import TeamChat
from adpilot.engine import decisions as DS
from adpilot.engine import preferences as PREF
from adpilot.execute.executor import audit_rows
from tests.test_execution import cycle, live  # noqa: F401
from tests.test_pipeline import engine  # noqa: F401


def test_change_kinds():
    assert PREF.change_kind("set_bid", 10, 8) == "bid_down"
    assert PREF.change_kind("set_budget", "100", "120") == "budget_up"
    assert PREF.change_kind("set_state", "ENABLED", "PAUSED") == "pause"
    assert PREF.change_kind("create_negative", None, {}) == "negative"


def _pref(**over):
    base = {"id": 1, "profile_id": 1, "scope": "campaign", "scope_id": "C1",
            "scope_label": "Air fryer", "change": "bid_down", "during": "always",
            "start_date": None, "end_date": None, "note": None, "source": "manual",
            "created_by": "user:Sumit", "created_at": datetime(2026, 12, 1)}
    return PREF.Preference(**(base | over))


def _dec(**over):
    base = {"profile_id": 1, "module": "bids", "entity_type": "keyword", "entity_id": "K1",
            "action": "set_bid", "trigger": "t", "campaign_id": "C1", "current_value": 10.0,
            "proposed_value": 8.0}
    return DS.Decision(**(base | over))


def test_matching_by_scope_direction_and_period():
    day, sale_day = date(2026, 12, 23), date(2025, 7, 13)  # 13 Jul 2025 is Prime Day
    p = _pref()
    assert PREF.matching([p], _dec(), day, {}) is p
    assert PREF.matching([p], _dec(proposed_value=12.0), day, {}) is None  # a raise
    assert PREF.matching([p], _dec(campaign_id="C2"), day, {}) is None
    # restoring AdPilot's own earlier cut is never blocked
    assert PREF.matching([p], _dec(evidence={"kind": "cvr_drop_restore"}), day, {}) is None
    sku = _pref(scope="sku", scope_id="KEL-AF1", change="any")
    assert PREF.matching([sku], _dec(), day, {"C1": {"KEL-AF1"}}) is sku
    sale = _pref(during="sale_events")
    assert PREF.matching([sale], _dec(), day, {}) is None
    assert PREF.matching([sale], _dec(), sale_day, {}) is sale
    assert "during sale events" in sale.describe()


def test_dont_do_this_again_and_learning_from_repeated_undos(live):  # noqa: F811
    chat = TeamChat(live.db, api=live.client, refresh=live.pipe.sync_entities)
    now, _, done = cycle(live)
    rows = {r["id"]: r for r in audit_rows(live.db, limit=None)}
    cuts = [rows[o.audit_id] for o in done if o.status == "executed"
            and rows[o.audit_id]["action"] == "set_bid"
            and float(rows[o.audit_id]["after"]) < float(rows[o.audit_id]["before"])]
    by_camp: dict[str, list] = {}
    for r in cuts:
        by_camp.setdefault(r["campaign_id"], []).append(r)
    cid, two = next((c, rs[:2]) for c, rs in by_camp.items() if len(rs) >= 2)

    # undo one cut and say "don't do this again for this keyword"
    chat.revert(now, two[0]["id"], "Sumit")
    text = chat.remember(now, two[0]["id"], "Sumit", "entity", note="hero keyword")
    assert text.startswith("Got it, Sumit. From now on: Don't cut bids for ")
    [p] = PREF.load(live.db, two[0]["profile_id"])
    assert p.scope == "entity" and p.source == "undo" and p.note == "hero keyword"

    # the engine now skips a cut on that keyword, naming the preference
    d = _dec(profile_id=two[0]["profile_id"], entity_id=two[0]["entity_id"],
             campaign_id=cid, current_value=10.0, proposed_value=8.0)
    PREF.respect([d], live.db, d.profile_id, now)
    assert d.status == "skipped" and d.skip_reason.startswith("Team preference: Don't cut")
    assert "hero keyword" in d.skip_reason and "Sumit" in d.skip_reason

    # a second undo of a bid cut in the same campaign: AdPilot learns the pattern
    chat.revert(now, two[1]["id"], "Asha")
    learned = [p for p in PREF.load(live.db, two[0]["profile_id"]) if p.source == "learned"]
    assert len(learned) == 1 and learned[0].scope == "campaign"
    assert learned[0].scope_id == str(cid) and learned[0].change == "bid_down"
    assert chat.messages()[-1]["kind"] == "preference"
    assert "keeps undoing" in chat.messages()[-1]["text"]

    # and from the next cycle on, AdPilot proposes no bid cuts in that campaign
    _, ds, _ = cycle(live)
    cut_here = [x for x in ds if str(x.campaign_id) == str(cid) and x.action == "set_bid"
                and x.status == "proposed" and x.proposed_value < x.current_value
                and not (x.evidence or {}).get("kind", "").endswith(("_restore", "_rise"))]
    assert not cut_here

    # removing it takes effect straight away
    PREF.remove(live.db, learned[0].id)
    assert all(p.source != "learned" for p in PREF.load(live.db, two[0]["profile_id"]))
