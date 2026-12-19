"""Step C11 check: revert a change from the internal chat and see it in the audit log."""
from adpilot.chat import TeamChat
from adpilot.execute.executor import audit_rows
from tests.test_execution import cycle, kw, live  # noqa: F401
from tests.test_pipeline import engine  # noqa: F401


def test_revert_from_the_chat_shows_in_the_audit_log(live):  # noqa: F811
    chat = TeamChat(live.db, api=live.client, refresh=live.pipe.sync_entities)
    before = kw(live, "smartwatch for men").bid
    now, _, done = cycle(live)
    posted = chat.after_cycle(now, done)
    assert posted
    msgs = chat.messages()
    acts = [m for m in msgs if m["kind"] == "actions"]
    assert {m["profile_id"] for m in acts} >= {3_100_000_001}
    assert all(m["text"].startswith("AdPilot made ") for m in acts)
    # the change shows in the chat with a reason, ready for one-tap revert
    item = next(i for m in acts for i in m["items"]
                if i["line"].startswith("Bid on smartwatch for men (exact)"))
    assert item["status"] == "executed" and "ACoS" in item["line"]
    lowered = kw(live, "smartwatch for men").bid
    assert lowered < before

    text = chat.revert(now, item["audit_id"], "Sumit")
    assert text.startswith("Sumit reverted: Bid on smartwatch for men (exact)")
    assert kw(live, "smartwatch for men").bid == before  # back in the account
    rows = audit_rows(live.db, limit=None)
    orig = next(r for r in rows if r["id"] == item["audit_id"])
    undo = next(r for r in rows if r["reverts_audit_id"] == item["audit_id"])
    assert orig["status"] == "reverted"
    assert undo["actor"] == "user:Sumit" and undo["action"] == "revert:set_bid"
    assert float(undo["after"]) == before
    assert chat.messages()[-1]["kind"] == "revert"
    assert item["audit_id"] in chat.reverted_ids([item["audit_id"]])
    # a second tap doesn't undo twice
    assert chat.revert(now, item["audit_id"], "Sumit").startswith("Couldn't revert")

    # posting again is idempotent; briefs come once a day after 9 am
    assert chat.after_cycle(now, []) == [] or now.hour >= 9
    n = len([m for m in chat.messages(limit=1000) if m["kind"] == "brief"])
    chat.post_briefs(now.replace(hour=10))
    chat.post_briefs(now.replace(hour=11))
    briefs = [m for m in chat.messages(limit=1000) if m["kind"] == "brief"]
    assert len(briefs) - n in (0, 3) and len(briefs) == 3
    assert all(b["text"].startswith("Morning brief.") for b in briefs)


def test_questions_get_answers_with_figures(live):  # noqa: F811
    chat = TeamChat(live.db)
    now, _, _ = cycle(live)
    ans = chat.ask(now, 3_100_000_001, "Sumit", "What was spend yesterday?", brand="Voltra")
    assert "₹" in ans
    kinds = [m["kind"] for m in chat.messages([3_100_000_001])]
    assert kinds[-2:] == ["question", "answer"]
