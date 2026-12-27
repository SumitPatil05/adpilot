"""A brand's data never reaches another brand or a model call about another brand.

Each test tries to get another brand's data out one way: straight from the database, through
Claude (analyst, Asha's reader, explanations), through a brand-linked Teams chat, and
through the MCP connector.
"""
import asyncio
import json
import re
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text

from adpilot.ai import gateway
from adpilot.ai.analyst import Analyst
from adpilot.config import Settings
from adpilot.store import isolation as I
from adpilot.store import schema as S
from tests.test_execution import KELVORA, VOLTRA, cycle, live  # noqa: F401
from tests.test_pipeline import engine  # noqa: F401

OTHER_NAMES = ("kelvora", "mirevo")


class Recorder:
    """Stands in for anthropic.Anthropic and keeps every request it was sent."""

    def __init__(self, reply=None):
        self.sent = []
        self.reply = reply or (lambda kw: SimpleNamespace(stop_reason="end_turn", content=[
            SimpleNamespace(type="text", text="ok")]))
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **kw):
        self.sent.append(json.loads(gateway._dump(kw)))  # a copy: as it was when sent
        return self.reply(kw)

    def text(self) -> str:
        return gateway._dump(self.sent).lower()


def _locked(live):  # noqa: F811
    if not I.available(live.db):
        pytest.skip("the test database user can't create roles")
    gateway._terms_cache.clear()
    return I.brand_engine(live.db, VOLTRA)


def test_brand_session_sees_and_writes_only_its_brand(live):  # noqa: F811
    cycle(live)
    b = _locked(live)
    for t in I.brand_tables(live.db):
        with b.connect() as cx:
            seen = {r[0] for r in cx.execute(text(f"SELECT DISTINCT profile_id FROM {t}"))}
        assert seen <= {VOLTRA}, t
    with b.connect() as cx:
        assert cx.execute(text("SELECT count(*) FROM accounts")).scalar() == 1
    with live.db.connect() as cx:  # the owner (AdPilot's worker) still sees every brand
        assert cx.execute(text("SELECT count(*) FROM accounts")).scalar() == 3

    for sql in ("SELECT * FROM users", "SELECT * FROM brand_db_roles",
                "SELECT * FROM stream_seen", "SET ROLE adpilot",
                f"UPDATE brand_db_roles SET profile_id = {KELVORA}",
                "ALTER TABLE goals DISABLE ROW LEVEL SECURITY",
                (f"INSERT INTO chat_messages (created_at, profile_id, author, kind, text) "
                 f"VALUES (now(), {KELVORA}, 'x', 'note', 'x')")):
        with b.connect() as cx, pytest.raises(Exception):  # noqa: B017
            cx.execute(text(sql))
    with b.begin() as cx:  # another brand's rows can't be changed: they aren't there
        n = cx.execute(text(f"UPDATE entities SET name = 'x' WHERE profile_id = {KELVORA}"))
        assert n.rowcount == 0


def test_gateway_refuses_calls_without_one_brand_or_with_another_brands_data(live):  # noqa: F811
    cycle(live)
    gateway._terms_cache.clear()
    rec = Recorder()
    ok = {"model": "m", "max_tokens": 10}
    with pytest.raises(gateway.Blocked):
        gateway.call(live.db, rec, profile_id=None, purpose="t", messages=[], **ok)
    with live.db.connect() as cx:
        sku = cx.execute(select(S.inventory.c.sku).where(
            S.inventory.c.profile_id == KELVORA)).scalars().first()
    assert sku
    for leak in ("How is Kelvora doing?", f"compare with {sku}"):
        with pytest.raises(gateway.Blocked):
            gateway.call(live.db, rec, profile_id=VOLTRA, purpose="t",
                         messages=[{"role": "user", "content": leak}], **ok)
    assert rec.sent == []  # nothing left AdPilot
    gateway.call(live.db, rec, profile_id=VOLTRA, purpose="t",
                 messages=[{"role": "user", "content": "How is Voltra doing?"}], **ok)
    assert len(rec.sent) == 1
    with live.db.connect() as cx:
        rows = cx.execute(select(S.ai_calls)).all()
    assert [r.status.split(":")[0] for r in rows] == ["blocked", "blocked", "blocked", "sent"]
    assert {"text", "content", "messages"}.isdisjoint(S.ai_calls.c.keys())  # no content kept


def test_analyst_sends_one_brand_only(live):  # noqa: F811
    cycle(live)
    gateway._terms_cache.clear()

    def reply(kw):  # the model tries to look at another brand through the tools
        if len(rec.sent) == 1:
            return SimpleNamespace(stop_reason="tool_use", content=[SimpleNamespace(
                type="tool_use", id="t1", name="get_kpis", input={
                    "start": "2026-01-01", "end": "2026-12-31", "brand": "Kelvora",
                    "campaign": None, "sku": None})])
        return SimpleNamespace(stop_reason="end_turn", content=[
            SimpleNamespace(type="text", text="done")])
    rec = Recorder(reply)
    a = Analyst(live.db, Settings(_env_file=None), client=rec)
    a.ask("What was Voltra's ACoS last month?")
    # the tool said "unknown brand" (it can't see Kelvora); the follow-up request quoted the
    # model's own mention of Kelvora, so the gateway stopped it and the built-in analyst
    # answered instead
    assert len(rec.sent) == 1 and not any(n in rec.text() for n in OTHER_NAMES)

    rec.sent.clear()
    ans = a.ask("Compare Voltra and Kelvora last week")  # two brands: never sent
    assert rec.sent == [] and ans.mode == "offline"
    a.ask("How are all brands doing?")  # no brand: never sent
    assert rec.sent == []


def test_asha_reads_with_one_brand_only(live):  # noqa: F811
    from adpilot.assistant.core import Assistant
    now, _, _ = cycle(live)
    gateway._terms_cache.clear()
    want = {"kind": "goal", "brand": "Voltra", "sku": None, "report": None,
            "metric": "acos", "value": 0.15, "pct": None, "amount": None, "term": None,
            "every": None, "at": None, "first": None, "until": None, "above": None,
            "missing": []}
    rec = Recorder(lambda kw: SimpleNamespace(stop_reason="end_turn", content=[
        SimpleNamespace(type="text", text=json.dumps(want))]))
    bot = Assistant(live.db, Settings(_env_file=None, amazon_base_url="http://testserver"),
                    api=live.client, refresh=live.pipe.sync_entities, claude=rec)
    r = bot.read("set Voltra's ACoS goal to 15% please", now)
    assert r.kind == "goal" and len(rec.sent) == 1
    assert "voltra" in rec.text() and not any(n in rec.text() for n in OTHER_NAMES)
    bot.read("hey, how's it going?", now)  # no brand named: the built-in reader only
    assert len(rec.sent) == 1


def test_brand_linked_teams_chat_never_gets_another_brand(live):  # noqa: F811
    from adpilot import teams as T
    from adpilot.chat.feed import TeamChat
    now, _, _ = cycle(live)
    gateway._terms_cache.clear()
    conv = T.conv_id("19:client@thread.v2")
    T.remember(live.db, conv, "channel", "Voltra x agency", "https://smba.example/", now)
    with live.db.begin() as cx:
        cx.execute(S.conversations.update().where(S.conversations.c.id == conv)
                   .values(profile_id=VOLTRA))
    chat = TeamChat(live.db)
    chat.post(now, VOLTRA, "adpilot", "note", "Voltra pacing is on track.", conversation=conv)
    chat.post(now + timedelta(minutes=1), VOLTRA, "adpilot", "note",
              "Unlike Mirevo Grooming, Voltra is on track.", conversation=conv)
    out = T.outbox(live.db)
    assert [m["text"] for m in out] == ["Voltra pacing is on track."]
    assert T.outbox(live.db)[0]["text"] == "Voltra pacing is on track."  # held one stays out


def test_mcp_connector_locked_to_one_brand(live):  # noqa: F811
    from adpilot.mcp_server import create_server
    _locked(live)
    srv = create_server(live.db, live.client, client="Voltra's agent", writes=False,
                        now=live.clock.now, brand=VOLTRA)
    r = asyncio.run(srv.call_tool("list_brands", {}))
    body = json.dumps([c.model_dump() for c in (r[0] if isinstance(r, tuple) else r.content)])
    assert "Voltra" in body and not any(n.title() in body for n in OTHER_NAMES)
    with pytest.raises(Exception) as e:
        asyncio.run(srv.call_tool("get_kpis", {"start": "2026-01-01", "end": "2026-12-31",
                                               "brand": "Kelvora"}))
    assert "unknown brand" in str(e.value.__cause__)


def test_every_model_call_goes_through_the_gateway():
    root = Path(__file__).resolve().parents[1] / "adpilot"
    offenders = [str(p.relative_to(root)) for p in root.rglob("*.py")
                 if p.name != "gateway.py" and re.search(r"messages\.create\(", p.read_text())]
    assert offenders == []
