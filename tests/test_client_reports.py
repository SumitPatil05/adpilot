"""The weekly client report email: contact list only, schedule, cap, kill switch, outbox."""
from datetime import timedelta

import pytest

from adpilot import client_reports as C
from adpilot.config import get_settings
from adpilot.engine import goals as G
from adpilot.store import schema as S
from tests.test_execution import VOLTRA, cycle, live  # noqa: F401
from tests.test_pipeline import engine  # noqa: F401


def test_weekly_report_goes_only_to_contacts_once_a_week(live):  # noqa: F811
    now, _, _ = cycle(live)
    db = live.db
    sent = []

    def fake_send(msg, s):
        sent.append(msg)

    assert C.run_scheduled(db, now, send=fake_send) == []  # no schedule yet
    C.set_schedule(db, VOLTRA, True, weekday=now.weekday(), hour=0, by="Asha", now=now)
    assert C.run_scheduled(db, now, send=fake_send) == []  # no contacts: nothing sent
    with pytest.raises(ValueError):
        C.add_contact(db, VOLTRA, "not an email")
    C.add_contact(db, VOLTRA, "Ravi@Voltra.in", "Ravi", now=now)
    C.add_contact(db, VOLTRA, "meera@voltra.in", now=now)
    C.add_contact(db, VOLTRA + 1, "someone@else.in", now=now)  # another brand's contact

    rows = C.run_scheduled(db, now, send=fake_send)
    assert len(rows) == 1 and rows[0]["status"] == "sent"
    msg = sent[0]
    assert msg["To"] == "ravi@voltra.in, meera@voltra.in"
    assert "Voltra" in msg["Subject"] and "weekly report" in msg["Subject"]
    names = [p.get_filename() for p in msg.iter_attachments()]
    assert names[0].endswith(".pdf") and names[1].endswith(".xlsx")
    assert "Spend Rs" in msg.get_body(("plain",)).get_content()

    assert C.run_scheduled(db, now + timedelta(hours=1), send=fake_send) == []  # once a week
    assert len(sent) == 1
    box = C.outbox(db, [VOLTRA])
    assert box[0]["recipients"] == ["ravi@voltra.in", "meera@voltra.in"]
    from adpilot.chat import TeamChat
    assert any("Emailed Voltra's weekly report" in m["text"]
               for m in TeamChat(db).messages([VOLTRA]))
    nxt = now + timedelta(days=7)
    assert C.run_scheduled(db, nxt, send=fake_send)[0]["status"] == "sent"  # next week


def test_no_mail_server_queues_and_kill_switch_holds(live):  # noqa: F811
    now, _, _ = cycle(live)
    db = live.db
    C.add_contact(db, VOLTRA, "ravi@voltra.in", now=now)
    s = get_settings()
    assert not s.smtp_host
    assert C.send_report(db, VOLTRA, now, by="Asha")["status"] == "queued"
    G.set_kill_switch(db, VOLTRA, True)
    row = C.send_report(db, VOLTRA, now, by="Asha", send=lambda m, s: None)
    assert row["status"] == "held" and "kill switch" in row["error"]


def test_daily_cap(engine):  # noqa: F811
    from datetime import datetime
    s = get_settings().model_copy(update={"email_daily_cap": 1})
    now = datetime(2026, 12, 25, 10)
    with engine.begin() as cx:
        cx.execute(S.outbox.insert().values(
            profile_id=1, kind="manual_report", recipients=["a@b.in"], subject="x", body="x",
            status="sent", created_at=now, created_by="t"))
    assert "daily cap" in C._held_reason(engine, 1, now, s)
