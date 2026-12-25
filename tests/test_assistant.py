"""AdPilot as a team member: takes a task in chat, confirms, does it, follows up."""
from datetime import datetime, timedelta

from adpilot.assistant import when as W
from adpilot.assistant.core import Assistant
from adpilot.config import Settings
from adpilot.store import schema as S
from tests.test_execution import VOLTRA, cycle, live  # noqa: F401
from tests.test_pipeline import engine  # noqa: F401

KELVORA = 3_100_000_002


def test_when_reads_office_times():
    now = datetime(2026, 12, 23, 11, 0)  # a Wednesday
    s = W.schedule_in("send it every evening at 6", now)
    assert (s.every, s.at.hour) == ("day", 18)
    assert s.next_after(now) == datetime(2026, 12, 23, 18, 0)
    assert W.schedule_in("every monday 10am", now).next_after(now) == datetime(2026, 12, 28, 10)
    assert W.due_in("by 9am", now) == datetime(2026, 12, 24, 9, 0)  # 9 am has passed
    assert W.due_in("tomorrow morning", now) == datetime(2026, 12, 24, 10, 0)
    assert W.until_in("for the weekend", now) == datetime(2026, 12, 28, 0, 0)
    assert W.until_in("till friday", now) == datetime(2026, 12, 25, 0, 0)  # back on Friday


def _bot(live):  # noqa: F811
    s = Settings(_env_file=None, amazon_base_url="http://testserver")
    return Assistant(live.db, s, api=live.client, refresh=live.pipe.sync_entities)


def _msgs(db):
    c = S.chat_messages
    with db.connect() as cx:
        return [dict(r._mapping) for r in cx.execute(c.select().order_by(c.c.id))]


def test_task_loop_in_chat(live):  # noqa: F811
    bot = _bot(live)
    cycle(live)
    now = live.clock.now()

    # asks when something is missing, then carries on with the answer
    r = bot.handle(now, "Priya", "bring ACoS down to 15%")
    assert "which brand" in r.lower()
    r = bot.handle(now, "Priya", "Voltra")
    assert "15%" in r and "Voltra" in r
    with live.db.connect() as cx:
        g = cx.execute(S.goals.select().where(
            (S.goals.c.profile_id == VOLTRA) & S.goals.c.campaign_id.is_(None))).one()
    assert (g.kind, round(g.value, 2)) == ("target_acos", 0.15)

    # a recurring report goes out at the time asked, and again the next day
    r = bot.handle(now, "Priya", "Send me Voltra's pacing every day at "
                   f"{W.clock((now + timedelta(hours=2)).time().replace(minute=0))}")
    assert "every day" in r

    # a temporary pause, undone on time
    sku_ads = [a for a in live.app.state.mock.world.product_ads.values()
               if a.sku == "VOL-SW1" and a.state == "ENABLED"]
    assert sku_ads
    r = bot.handle(now, "Priya", "pause the smartwatch ads for a day")
    assert "Paused" in r, r
    assert all(a.state == "PAUSED" for a in sku_ads)

    # a watch that fires once
    r = bot.handle(now, "Priya", "let me know if Voltra's spend crosses 1k today")
    assert "watch" in r.lower() or "heads up" in r.lower()

    r = bot.handle(now, "Priya", "what's on your plate?")
    assert "pacing" in r.lower() and "pause" in r.lower()

    r = bot.handle(now, "Priya", "are you a bot?")
    assert "I'm an AI" in r

    sent = []
    for _ in range(30):
        now, _, _ = cycle(live)
        sent += bot.run_due(now)
    texts = [m["text"] for m in _msgs(live.db) if m["id"] in sent]
    assert any("pacing" in t.lower() and "as promised" in t for t in texts), texts
    assert any("heads up" in t.lower() for t in texts), texts
    assert any("has ended" in t and "running again" in t for t in texts), texts
    assert all(a.state == "ENABLED" for a in sku_ads)
    kinds = {m["kind"] for m in _msgs(live.db)}
    assert {"plan", "eod"} <= kinds  # a morning plan and an end-of-day note

    # stop the recurring report by asking
    r = bot.handle(now, "Priya", "stop the pacing update")
    assert "stopped" in r and "pacing" in r.lower()
    assert not [t for t in bot.tasks(("scheduled",)) if t["kind"] == "report"]
    import os
    if os.environ.get("SHOW_CHAT"):
        for m in _msgs(live.db):
            if m["kind"] != "actions":
                print(f"--- {m['at']:%a %H:%M} {m['author']} [{m['kind']}]\n{m['text']}")


def test_budget_push_and_negative(live):  # noqa: F811
    bot = _bot(live)
    now, _, _ = cycle(live)
    camps = {c.campaignId: c.budget for c in live.app.state.mock.world.campaigns.values()
             if c.profile_id == KELVORA and c.state == "ENABLED"}
    r = bot.handle(now, "Rohan", "cut Kelvora budgets by 10% till tomorrow")
    assert "down 10%" in r, r
    after = {c.campaignId: c.budget for c in live.app.state.mock.world.campaigns.values()
             if c.campaignId in camps}
    assert sum(after.values()) < sum(camps.values())
    r = bot.handle(now, "Rohan", "add 'second hand' as a negative for Kelvora")
    assert "negative phrase" in r, r


def test_teams_chat(live):  # noqa: F811
    from adpilot import teams as T
    bot = _bot(live)
    now, _, _ = cycle(live)
    r = T.on_message(bot, now, "19:abc@thread.v2", "Priya Shah",
                     "<at>Asha</at> link this chat to Kelvora", kind="channel",
                     title="Kelvora ads", service_url="https://smba.example/in/")
    assert "this chat is now for Kelvora Kitchen" in r
    at = W.clock((now + timedelta(hours=1)).time().replace(minute=0))
    r = T.on_message(bot, now, "19:abc@thread.v2", "Priya Shah",
                     f"<at>Asha</at> send me the pacing update every day at {at}")
    assert "Kelvora Kitchen" in r and "every day" in r  # the chat's brand is the default
    assert T.outbox(live.db) == []  # replies went out in the same turn
    for _ in range(12):
        now, _, _ = cycle(live)
        bot.run_due(now)
    out = T.outbox(live.db)
    assert out and all(m["teams_id"] == "19:abc@thread.v2" for m in out)
    assert any("as promised" in m["text"] for m in out)
    assert out[0]["service_url"] == "https://smba.example/in/"
    T.mark_sent(live.db, out[0]["id"], now)
    assert len(T.outbox(live.db)) == len(out) - 1


def test_meeting_becomes_tasks(live):  # noqa: F811
    from adpilot.meetings import Meeting, parse_vtt, process
    from tests.test_meetings import TEAMS_VTT, ZOOM_VTT
    bot = _bot(live)
    now, _, _ = cycle(live)
    m = Meeting("zoom", "z1", "Kelvora sync", now, parse_vtt(ZOOM_VTT) + parse_vtt(TEAMS_VTT)
                + [("Priya Shah", "Also please add a negative for the search term.")])
    recap = process(bot, m, now)
    assert "Kelvora sync" in recap and "On it:" in recap
    assert "Pause ads for Kelvora 750W mixer grinder" in recap
    assert "pacing" in recap.lower() and "ACoS goal of 15% for Voltra" in recap
    assert "Need a quick answer on:" in recap  # which term, which brand
    kinds = sorted(t["kind"] for t in bot.tasks())
    assert kinds == ["goal", "negative", "pause", "report"]
    assert all(t["source"] == "meeting" for t in bot.tasks())
    assert process(bot, m, now) is None  # each meeting once
    import os
    if os.environ.get("SHOW_CHAT"):
        print(recap)
