"""Step C10 check: changes execute within minutes of a trigger, a change that would
break a hard limit is blocked, and one is reverted; everything is in the audit log."""
from datetime import datetime

import pytest
from sqlalchemy import select

from adpilot.config import HardLimits
from adpilot.engine import decisions as DS
from adpilot.engine.goals import set_kill_switch
from adpilot.engine.run import run_engine
from adpilot.execute.executor import Executor, audit_rows
from adpilot.store import schema as S
from tests.test_monitors import Autopilot
from tests.test_pipeline import engine  # noqa: F401

LIM = HardLimits(_env_file=None)
VOLTRA, KELVORA = 3_100_000_001, 3_100_000_002


@pytest.fixture
def live(engine):  # noqa: F811
    a = Autopilot(engine)
    a.exe = Executor(engine, a.client, refresh=a.pipe.sync_entities, global_limits=LIM)
    return a


def cycle(a):
    """One worker cycle: pull, decide, execute."""
    now, ds = a.hour()
    return now, ds, a.exe.execute_open(now)


def kw(a, text, match="EXACT"):
    return next(k for k in a.app.state.mock.world.keywords.values()
                if k.keywordText == text and k.matchType == match)


def test_changes_execute_in_the_same_cycle_and_are_audited(live):
    before = kw(live, "smartwatch for men").bid
    _, _, done = cycle(live)
    ex = [o for o in done if o.status == "executed"]
    assert len(ex) > 20
    after = kw(live, "smartwatch for men").bid  # read back from the simulator
    assert after < before and after >= round(before * 0.8, 2) - 0.01
    log = {r["label"]: r for r in audit_rows(live.db, limit=None)}
    row = log["smartwatch for men (exact)"]
    assert row["status"] == "executed" and row["actor"] == "agent"
    assert float(row["before"]) == before and float(row["after"]) == after
    assert row["api_request_id"] and "ACoS" in row["reason"]
    with live.db.connect() as cx:
        assert not cx.execute(select(S.decisions).where(
            S.decisions.c.status == "proposed")).all()
    # harvested keywords and negatives really exist in the account now
    w = live.app.state.mock.world
    assert any(k.keywordText == "earbuds with anc under 2000" and k.matchType == "EXACT"
               and "Exact" in w.campaigns[k.campaignId].name for k in w.keywords.values())
    assert any(n.keywordText == "earbuds case" for n in w.negatives.values())
    # next cycle: no second step on the same bid before its effect can show
    _, ds2, _ = cycle(live)
    again = [d for d in ds2 if d.label == "smartwatch for men (exact)" and d.module == "bids"]
    assert not again or (again[0].status == "skipped" and "waits" in again[0].skip_reason)


def proposal(a, **kw):
    d = DS.Decision(profile_id=VOLTRA, module="test", trigger="test", **kw)
    DS.save(a.db, [d], a.clock.now())
    with a.db.connect() as cx:
        return cx.execute(select(S.decisions.c.id).where(S.decisions.c.module == "test")
                          .order_by(S.decisions.c.id.desc())).scalar()


def test_changes_that_break_a_hard_limit_are_blocked(live):
    cycle(live)  # leaves no open proposals behind
    k = kw(live, "wireless earbuds")
    mine = [proposal(live, entity_type="keyword", entity_id=k.keywordId, campaign_id=k.campaignId,
             action="set_bid", current_value=k.bid, proposed_value=round(k.bid * 1.5, 2),
             label="wireless earbuds (exact)")]
    camp = next(c for c in live.app.state.mock.world.campaigns.values()
                if c.name == "Voltra | VOL-SW1 | SP | Exact")
    total = sum(c.budget for c in live.app.state.mock.world.campaigns.values()
                if c.profile_id == VOLTRA and c.state == "ENABLED")
    mine.append(proposal(live, entity_type="campaign", entity_id=camp.campaignId,
             campaign_id=camp.campaignId, action="set_budget", current_value=camp.budget,
             proposed_value=camp.budget * 1.2 + total * 0.2, label=camp.name))
    done = {o.decision_id: o for o in live.exe.execute_open(live.clock.now())}
    log = [r for r in audit_rows(live.db, limit=None) if r["status"] == "blocked"]
    reasons = " | ".join(r["block_reason"] for r in log)
    assert "step limit" in reasons
    assert kw(live, "wireless earbuds").bid == k.bid  # never sent
    assert camp.budget == next(r for r in log if r["action"] == "set_budget")["before"]
    assert all(done[i].status == "blocked" for i in mine)
    # kill switch: an open proposal is blocked, not sent
    proposal(live, entity_type="keyword", entity_id=k.keywordId, campaign_id=k.campaignId,
             action="set_bid", current_value=k.bid, proposed_value=round(k.bid * 1.1, 2))
    set_kill_switch(live.db, VOLTRA, True)
    out = live.exe.execute_open(live.clock.now())
    assert [o.reason for o in out] == ["this account's kill switch is on"]
    assert kw(live, "wireless earbuds").bid == k.bid


def test_revert_restores_the_account_and_adpilot_backs_off(live):
    now, _, _ = cycle(live)
    row = next(r for r in audit_rows(live.db, limit=None) if r["label"] == "smartwatch for men (exact)")
    out = live.exe.revert(row["id"], now, actor="user:Sumit")
    assert out.status == "reverted"
    assert kw(live, "smartwatch for men").bid == float(row["before"])
    rows = audit_rows(live.db, limit=None)
    undo = next(r for r in rows if r["reverts_audit_id"] == row["id"])
    assert undo["action"] == "revert:set_bid" and undo["actor"] == "user:Sumit"
    assert next(r for r in rows if r["id"] == row["id"])["status"] == "reverted"
    # a reverted negative keyword is archived in the account
    neg = next(r for r in rows if r["action"] == "create_negative" and r["status"] ==
               "executed")
    live.exe.revert(neg["id"], now, actor="user:Sumit")
    w = live.app.state.mock.world
    assert w.negatives[neg["after"]["keywordId"]].state == "ARCHIVED"
    # AdPilot respects the person's call for a week
    ds = run_engine(live.db, datetime(2026, 12, 18, 6), LIM)
    sw = [d for d in ds if d.label == "smartwatch for men (exact)"]
    assert sw and all(d.status == "skipped" and "reverted" in d.skip_reason for d in sw)
