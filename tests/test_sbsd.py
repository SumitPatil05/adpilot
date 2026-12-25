"""Sponsored Brands and Display: pulled from the API, optimised, written back, revertable."""
from sqlalchemy import func, select

from adpilot.store import schema as S
from tests.test_execution import KELVORA, VOLTRA, cycle, live  # noqa: F401
from tests.test_pipeline import engine  # noqa: F401

MIREVO = 3_100_000_003


def test_sbsd_pull_decide_execute_and_revert(live):  # noqa: F811
    db = live.db
    with db.connect() as cx:
        n = dict(cx.execute(select(S.fact_sbsd_daily.c.ad_product, func.count())
                            .group_by(S.fact_sbsd_daily.c.ad_product)).all())
        types = dict(cx.execute(select(S.entities.c.entity_type, func.count())
                                .group_by(S.entities.c.entity_type)).all())
    assert n["SB"] > 100 and n["SD"] > 100
    assert {"sbCampaign", "sbKeyword", "sdCampaign", "sdTarget"} <= set(types)

    now, ds, _ = cycle(live)
    sb = [d for d in ds if d.entity_type in ("sbKeyword", "sdTarget", "sbCampaign",
                                              "sdCampaign") and d.status == "proposed"]
    by = {(d.profile_id, d.label.split(" · ")[0], d.action): d for d in sb}
    # planted: Voltra's over-bid SB keyword is cut
    cut = by[(VOLTRA, "wireless earbuds (exact)", "set_bid")]
    assert cut.proposed_value < cut.current_value
    # planted: Kelvora's efficient remarketing campaign runs out of budget -> raised
    raise_ = next(d for d in sb if d.profile_id == KELVORA and d.action == "set_budget"
                  and "Views" in d.label)
    assert raise_.proposed_value > raise_.current_value
    # planted: Mirevo's over-bid competitor product targets are cut
    assert any(d.profile_id == MIREVO and d.entity_type == "sdTarget" and d.action == "set_bid"
               and d.proposed_value < d.current_value for d in sb)

    # the changes reached the simulator
    x = live.app.state.mock.market.sbsd
    k = next(k for k in x.sb_keywords.values() if k.keywordText == "wireless earbuds"
             and x.profile_of(k.campaignId) == VOLTRA)
    assert abs(k.bid - cut.proposed_value) < 0.01
    c = x.sd_campaigns[str(raise_.entity_id)]
    assert abs(c.budget - raise_.proposed_value) < 1

    # and can be reverted from the audit log
    from adpilot.execute.executor import audit_rows
    row = next(r for r in audit_rows(db, [VOLTRA], limit=None)
               if r["entity_id"] == cut.entity_id and r["status"] == "executed")
    live.exe.revert(row["id"], now, actor="user:Asha")
    assert abs(k.bid - cut.current_value) < 0.01

    # the analyst answers about all ad types (offline here; Claude gets the same tool)
    from adpilot.ai.analyst import Analyst
    from adpilot.config import Settings
    a = Analyst(db, Settings(_env_file=None))
    ans = a.ask("How did Sponsored Brands and Display do for Voltra in the last 7 days?")
    assert ans.tool_calls[0]["name"] == "ad_types"
    assert "Sponsored Brands:" in ans.text and "Sponsored Display:" in ans.text
    assert "new-to-brand orders" in ans.text
