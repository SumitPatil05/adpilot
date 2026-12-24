"""Product pages (ASINs) in the search-term report: converting competitor pages become
product targets, wasteful ones become negative product targets."""
from adpilot.engine.targeting import is_asin
from tests.test_execution import KELVORA, VOLTRA, cycle, live  # noqa: F401
from tests.test_pipeline import engine  # noqa: F401


def test_is_asin():
    assert is_asin("b0c100121") is False  # 9 characters
    assert is_asin("b0c1001211") and not is_asin("bluetooth speaker")


def test_product_pages_are_harvested_and_negated(live):  # noqa: F811
    w = live.app.state.mock.world
    _, ds, done = cycle(live)
    new = [d for d in ds if d.action == "create_target" and d.status == "proposed"]
    assert any(d.profile_id == VOLTRA for d in new)
    assert not any(d.profile_id == KELVORA for d in new)  # its pages do not sell
    v = new[0].proposed_value
    assert v["expression"][0]["type"] == "ASIN_SAME_AS" and v["expression"][0]["value"][:2] == "B0"
    assert "product page" in new[0].explanation
    moved = [d for d in ds if d.action == "create_negative_target" and d.module == "harvest"]
    assert moved, "the harvested page is blocked where it came from"
    neg = [d for d in ds if d.action == "create_negative_target" and d.module == "negatives"
           and d.status == "proposed"]
    assert neg and any(d.profile_id == KELVORA for d in neg)
    assert sum(o.status == "executed" for o in done) >= len(new) + len(neg)
    # in the account: a new product target and negative product targets exist
    asins = {t.expression[0].get("value") for t in w.targets.values()
             if t.expression[0]["type"] == "ASIN_SAME_AS"}
    assert v["expression"][0]["value"] in asins
    blocked = {(n.adGroupId, n.expression[0]["value"]) for n in w.negative_targets.values()}
    assert (neg[0].ad_group_id, neg[0].proposed_value["expression"][0]["value"]) in blocked
    # next cycle: nothing is proposed again for the same pages
    _, ds2, _ = cycle(live)
    again = {d.entity_id for d in ds2 if d.action in ("create_target", "create_negative_target")
             and d.status == "proposed"}
    assert not again & {d.entity_id for d in new + neg}
