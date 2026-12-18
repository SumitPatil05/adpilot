"""Step B7 check: planted wasted terms are negated, converting terms promoted, and
custom rules run alongside the AI."""
import pytest

from adpilot.config import HardLimits
from adpilot.engine.run import run_engine
from adpilot.engine.targeting import save_rule
from tests.test_analytics import env  # noqa: F401
from tests.test_optimise import find, now_of, ready  # noqa: F401
from tests.test_pipeline import engine  # noqa: F401

LIM = HardLimits(_env_file=None)
VOLTRA = 3_100_000_001


def test_planted_wasted_terms_negated_and_converting_term_promoted(ready):  # noqa: F811
    app, eng = ready
    ds = run_engine(eng, now_of(app), LIM)
    negs = {d.proposed_value["keywordText"]: d for d in find(ds, module="negatives",
                                                             profile=VOLTRA)}
    for term in ("earbuds case", "earbuds cover", "wired earphones"):
        assert term in negs, sorted(negs)
        assert negs[term].proposed_value["matchType"] == "NEGATIVE_EXACT"
        assert "Auto" in negs[term].label  # negated where it wastes money
    # brand terms and good terms are never negated
    assert not [t for t in negs if "voltra" in t or t == "earbuds with anc under 2000"]
    promoted = [d for d in find(ds, module="harvest", profile=VOLTRA)
                if d.action == "create_keyword"]
    anc = next(d for d in promoted if d.proposed_value["keywordText"] ==
               "earbuds with anc under 2000")
    assert anc.proposed_value["matchType"] == "EXACT"
    assert "VOL-EB1 | SP | Exact" in anc.explanation
    assert 1 <= anc.proposed_value["bid"] <= 120
    # and it is negated in the auto campaign it came from, so traffic moves over
    moved = [d for d in find(ds, module="harvest", profile=VOLTRA) if d.action ==
             "create_negative" and d.proposed_value["keywordText"] == anc.proposed_value[
                 "keywordText"]]
    assert moved and "Auto" in moved[0].label
    assert "so its traffic moves to the new exact keyword" in moved[0].explanation


def test_custom_rules_run_alongside_the_ai(ready):  # noqa: F811
    app, eng = ready
    rid = save_rule(eng, {
        "profile_id": VOLTRA, "name": "Pause money-losers", "scope": "keyword",
        "window_days": 14, "conditions": [{"metric": "spend", "op": ">=", "value": 5000},
                                          {"metric": "acos", "op": ">=", "value": 0.35}],
        "action": {"type": "pause"}})
    save_rule(eng, {"profile_id": None, "name": "Trim weak campaigns", "scope": "campaign",
                    "window_days": 14, "conditions": [{"metric": "acos", "op": ">",
                                                       "value": 0.5}],
                    "action": {"type": "budget_pct", "value": -50}})
    ds = run_engine(eng, now_of(app), LIM)
    paused = find(ds, module="rule", profile=VOLTRA)
    sw = [d for d in paused if d.action == "set_state"]
    assert sw and all(d.evidence["spend"] >= 5000 and d.evidence["acos"] >= 0.35 for d in sw)
    assert "smartwatch for men (exact)" in {d.label for d in sw}
    assert all(d.evidence["rule_id"] == rid for d in sw)
    assert "matched rule 'Pause money-losers'" in sw[0].explanation
    cuts = [d for d in find(ds, module="rule") if d.action == "set_budget"]
    for d in cuts:  # the rule asked for -50%, the brand's limit caps the step
        step = (d.current_value - d.proposed_value) / d.current_value
        assert 0 < step <= 0.25 + 1e-6


def test_bad_rules_are_rejected(ready):  # noqa: F811
    _, eng = ready
    with pytest.raises(ValueError):
        save_rule(eng, {"profile_id": None, "name": "x", "scope": "keyword", "window_days": 7,
                        "conditions": [{"metric": "spend", "op": ">", "value": 1}],
                        "action": {"type": "negate"}})
    with pytest.raises(ValueError):
        save_rule(eng, {"profile_id": None, "name": "x", "scope": "keyword", "window_days": 7,
                        "conditions": [{"metric": "profit", "op": ">", "value": 1}],
                        "action": {"type": "pause"}})
