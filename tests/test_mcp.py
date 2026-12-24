"""AdPilot's MCP server: other AI agents read AdPilot's data and act through it, inside
the same hard limits and audit log as everyone else."""
import asyncio
import json

from sqlalchemy import select

from adpilot.mcp_server import create_server
from adpilot.store import schema as S
from tests.test_execution import VOLTRA, kw, live  # noqa: F401
from tests.test_pipeline import engine  # noqa: F401


def call(srv, name, **args):
    r = asyncio.run(srv.call_tool(name, args))
    assert not r.is_error if hasattr(r, "is_error") else not r.isError, r
    sc = getattr(r, "structured_content", None) or getattr(r, "structuredContent", None)
    if sc is not None:
        return sc.get("result", sc)
    return json.loads(r.content[0].text)


def names(srv):
    return {t.name for t in asyncio.run(srv.list_tools())}


def test_read_only_by_default(live):  # noqa: F811
    srv = create_server(live.db, live.client, client="Test agent", writes=False,
                        now=live.clock.now)
    assert "get_kpis" in names(srv) and "set_keyword_bid" not in names(srv)
    brands = call(srv, "list_brands")
    assert "Voltra" in json.dumps(brands)
    y = (live.clock.now().date()).isoformat()
    k = call(srv, "get_kpis", start="2026-01-01", end=y, brand="Voltra")
    assert k["spend"] > 0 and 0 < k["acos"] < 1
    top = call(srv, "top_items", start="2026-01-01", end=y, level="campaign", brand="Voltra",
               n=3)
    assert len(json.dumps(top)) > 50


def test_writes_go_through_limits_and_audit(live):  # noqa: F811
    srv = create_server(live.db, live.client, live.pipe.sync_entities, client="Test agent",
                        writes=True, now=live.clock.now)
    k = kw(live, "smartwatch for men")
    before = k.bid  # (k is the simulator's live object)
    found = call(srv, "find_items", brand="Voltra", text="smartwatch for men")
    assert any(i["id"] == k.keywordId for i in found["items"])
    ok = call(srv, "set_keyword_bid", brand="Voltra", keyword_id=k.keywordId,
              bid=round(before * 0.9, 2))
    assert ok["results"][0]["status"] == "executed"
    assert abs(kw(live, "smartwatch for men").bid - round(before * 0.9, 2)) < 0.01
    big = call(srv, "set_keyword_bid", brand="Voltra", keyword_id=k.keywordId,
               bid=round(before * 3, 2))
    assert big["results"][0]["status"] == "blocked"  # over the bid step limit
    a = S.audit_log
    with live.db.connect() as cx:
        actors = set(cx.execute(select(a.c.actor).where(a.c.profile_id == VOLTRA)).scalars())
    assert "user:MCP: Test agent" in actors
    back = call(srv, "revert_change", audit_id=ok["results"][0]["audit_id"])
    assert back["status"] == "reverted"
    assert abs(kw(live, "smartwatch for men").bid - before) < 0.01
