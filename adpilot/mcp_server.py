"""AdPilot as an MCP server: other AI agents can read AdPilot's data and act through it.

Any MCP client (Claude Desktop, Claude Code, an agency's own agent) connects over stdio:

    python -m adpilot.mcp_server                 # read-only
    ADPILOT_MCP_WRITES=true python -m adpilot.mcp_server --client "Agency agent"

Reading covers KPIs, comparisons, rankings, alerts, AdPilot's own changes, budget pace
and share of voice. Writing (bids, budgets, pausing, negatives, undo) is off unless
ADPILOT_MCP_WRITES is true, and every change goes through the same path as a person's
bulk edit: AdPilot's hard limits are checked first, the change is in the audit log with
the client's name as the actor, it can be reverted, and AdPilot leaves that item alone
for a week afterwards.
"""
from __future__ import annotations

import argparse
import os
from datetime import timedelta

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import and_, select
from sqlalchemy.engine import Engine

from adpilot.store import schema as S

INSTRUCTIONS = (
    "AdPilot runs Amazon Sponsored Products for the brands listed by list_brands. Money is "
    "in Indian rupees. Dates are YYYY-MM-DD in India time; the latest complete day is "
    "yesterday, and the last 3 days' sales still rise as late conversions settle. Prefer "
    "reading before acting. Changes are checked against each brand's hard limits (bid "
    "steps, daily spend ceiling, protected campaigns) and may come back blocked; say so "
    "rather than retrying.")


def _writes_on() -> bool:
    return os.getenv("ADPILOT_MCP_WRITES", "").lower() in ("1", "true", "yes")


def create_server(db: Engine, api=None, refresh=None, client: str = "MCP client",
                  writes: bool | None = None, now=None) -> MCPServer:
    """``api``/``refresh``: the Amazon client and entity refresh used for writes.
    ``now``: a callable giving account-local time (the simulator's clock in mock mode)."""
    from adpilot.ai.tools import Tools
    writes = _writes_on() if writes is None else writes
    actor = f"MCP: {client}"
    if now is None:
        from adpilot.pipeline.ingest import SystemClock
        now = SystemClock().now
    clock = now
    srv = MCPServer("AdPilot", instructions=INSTRUCTIONS, version="0.1")

    def tools() -> Tools:
        return Tools(db)

    def pid_of(brand: str) -> int:
        pids = tools().brands(brand)
        if len(pids) != 1:
            raise ToolError(f"name one brand (got {brand!r}); see list_brands")
        return pids[0]

    # ------------------------------------------------------------------ read
    @srv.tool(description="The brands (Amazon advertising accounts) AdPilot manages, with "
                          "their goals and whether AdPilot is paused for them.")
    def list_brands() -> dict:
        return tools().list_accounts()

    @srv.tool(description="Headline KPIs (spend, ad sales, ROAS, ACoS, TACoS, orders, "
                          "clicks, CPC, conversion rate) for a date range. Optional brand, "
                          "campaign (name or part of it) or SKU.")
    def get_kpis(start: str, end: str, brand: str | None = None, campaign: str | None = None,
                 sku: str | None = None) -> dict:
        return tools().get_kpis(start, end, brand, campaign, sku)

    @srv.tool(description="KPIs for a date range against the previous period or the same "
                          "period last year (against = 'previous' or 'year').")
    def compare_periods(start: str, end: str, against: str = "previous",
                        brand: str | None = None, campaign: str | None = None) -> dict:
        return tools().compare(start, end, against, brand, campaign)

    @srv.tool(description="Rank campaigns, keywords, search terms or products by a metric. "
                          "level: campaign | keyword | search_term | sku. metric: spend, "
                          "ad_sales, acos, roas, orders, clicks...")
    def top_items(start: str, end: str, level: str = "campaign", metric: str = "spend",
                  brand: str | None = None, n: int = 10, ascending: bool = False,
                  only_without_orders: bool = False) -> dict:
        return tools().rank(start, end, level, metric, brand, min(int(n), 50), ascending,
                            only_without_orders)

    @srv.tool(description="Why ACoS or sales moved between two periods: the drivers "
                          "(CPC, conversion rate, order value) and the campaigns behind it.")
    def explain_change(start: str, end: str, brand: str | None = None) -> dict:
        return tools().explain_change(start, end, brand)

    @srv.tool(description="Open alerts: stock-outs, lost Buy Box, conversion crashes, spend "
                          "spikes, budget pace, rivals on brand terms, data-feed problems.")
    def open_alerts(brand: str | None = None) -> dict:
        return tools().alerts(brand)

    @srv.tool(description="What AdPilot changed, proposed or was blocked from doing, newest "
                          "first, with the reason for each. since/until: YYYY-MM-DD.")
    def recent_changes(brand: str | None = None, since: str | None = None,
                       until: str | None = None, limit: int = 20) -> dict:
        return tools().agent_actions(brand, since, until, None, min(int(limit), 100))

    @srv.tool(description="This month's spend against each brand's monthly budget, with the "
                          "month-end forecast and the daily room left.")
    def budget_pace(brand: str | None = None) -> dict:
        from adpilot.engine import pacing as P
        t = tools()
        today = t.today() + timedelta(days=1)
        out = []
        for pid in t.brands(brand):
            b = P.budgets_for(db, pid, today).get("")
            if not b:
                out.append({"brand": t.brand_name([pid]), "monthly_budget": None})
                continue
            f = P.forecast(db, pid, b, today)
            out.append({"brand": t.brand_name([pid]), "month": f"{today:%B %Y}",
                        "monthly_budget": b, "spent": round(f.spent), "forecast":
                        round(f.projected), "status": f.status, "room_per_day":
                        round(f.ideal_daily), "days_left": f.days_left})
        return {"brands": out}

    @srv.tool(description="Share of voice for a brand: its share of impressions, clicks and "
                          "purchases on its top search queries in the latest Brand Analytics "
                          "week, and the top-of-search share on its own brand-name keywords.")
    def share_of_voice(brand: str, queries: int = 15) -> dict:
        from adpilot.engine import share as SH
        pid = pid_of(brand)
        t = tools()
        q = SH.query_share(db, [pid])
        out: dict = {"brand": t.brand_name([pid])}
        if len(q):
            wk = q["week_start"].max()
            last = q[q["week_start"] == wk].sort_values("query_volume", ascending=False)
            out["week_start"] = str(wk)
            out["queries"] = [{"query": r.search_query, "searches": int(r.query_volume),
                               "impression_share": round(r.impression_share, 4),
                               "click_share": round(r.click_share, 4),
                               "purchase_share": round(r.purchase_share, 4)}
                              for r in last.head(min(int(queries), 50)).itertuples()]
        kws = SH.branded_keywords(db, pid, out["brand"])
        if len(kws):
            end = t.today()
            d = SH.top_share_daily(db, [pid], end - timedelta(days=13), end,
                                   kws["target_id"].tolist())
            cut = end - timedelta(days=6)
            out["brand_terms_top_of_search_share"] = {
                "last_7_days": SH.weighted_share(d[d["date"] >= cut]),
                "previous_7_days": SH.weighted_share(d[d["date"] < cut])}
        return out

    @srv.tool(description="Find keyword, target or campaign ids by name, to use with the "
                          "change tools.")
    def find_items(brand: str, text: str, kind: str = "keyword") -> dict:
        pid = pid_of(brand)
        if kind not in ("keyword", "target", "campaign"):
            raise ToolError("kind must be keyword, target or campaign")
        e = S.entities
        with db.connect() as cx:
            rows = cx.execute(select(e.c.entity_id, e.c.name, e.c.campaign_id, e.c.ad_group_id,
                                     e.c.state, e.c.bid, e.c.budget).where(and_(
                e.c.profile_id == pid, e.c.entity_type == kind, e.c.state != "ARCHIVED",
                e.c.name.ilike(f"%{text}%"))).limit(50)).all()
        return {"items": [{"id": r.entity_id, "name": r.name, "campaign_id": r.campaign_id,
                           "ad_group_id": r.ad_group_id, "state": r.state,
                           "bid": float(r.bid) if r.bid is not None else None,
                           "daily_budget": float(r.budget) if r.budget is not None else None}
                          for r in rows]}

    if not writes:
        return srv

    # ----------------------------------------------------------------- write
    def change(brand, entity_type, ids, action, value):
        from adpilot.execute.bulk import bulk_change
        if api is None:
            raise ToolError("this AdPilot server has no Amazon connection for changes")
        pid = pid_of(brand)
        outs = bulk_change(db, api, pid, actor, clock(), entity_type, [str(i) for i in ids],
                           action, value=value, refresh=refresh)
        if not outs:
            raise ToolError("nothing found to change; check the ids with find_items")
        return {"results": [{"status": o.status, "reason": o.reason, "audit_id": o.audit_id}
                            for o in outs]}

    @srv.tool(description="Set a keyword's bid (rupees). Checked against the brand's bid "
                          "step limit; the result says executed or blocked, and why.")
    def set_keyword_bid(brand: str, keyword_id: str, bid: float) -> dict:
        return change(brand, "keyword", [keyword_id], "set_bid", round(float(bid), 2))

    @srv.tool(description="Set a campaign's daily budget (rupees). Checked against the "
                          "budget step limit and the daily spend ceiling.")
    def set_campaign_budget(brand: str, campaign_id: str, daily_budget: float) -> dict:
        return change(brand, "campaign", [campaign_id], "set_budget",
                      round(float(daily_budget), 2))

    @srv.tool(description="Pause or enable a campaign (state = PAUSED or ENABLED).")
    def set_campaign_state(brand: str, campaign_id: str, state: str) -> dict:
        if state not in ("PAUSED", "ENABLED"):
            raise ToolError("state must be PAUSED or ENABLED")
        return change(brand, "campaign", [campaign_id], "set_state", state)

    @srv.tool(description="Block a search term in one ad group (negative exact keyword).")
    def add_negative_keyword(brand: str, campaign_id: str, ad_group_id: str,
                             search_term: str) -> dict:
        from adpilot.engine import decisions as DS
        from adpilot.execute.executor import Executor
        pid = pid_of(brand)
        if api is None:
            raise ToolError("this AdPilot server has no Amazon connection for changes")
        term = search_term.strip().lower()
        now = clock()
        DS.save(db, [DS.Decision(
            profile_id=pid, module="mcp", entity_type="search_term",
            entity_id=f"{ad_group_id}:{term}", campaign_id=str(campaign_id),
            ad_group_id=str(ad_group_id), action="create_negative", label=f"'{term}'",
            proposed_value={"campaignId": str(campaign_id), "adGroupId": str(ad_group_id),
                            "keywordText": term, "matchType": "NEGATIVE_EXACT"},
            trigger=f"requested by {actor}", explanation=f"Negative keyword added by {actor}.")],
            now)
        t = S.decisions
        with db.connect() as cx:
            ids = [i for (i,) in cx.execute(select(t.c.id).where(and_(
                t.c.profile_id == pid, t.c.module == "mcp", t.c.status == "proposed",
                t.c.created_at == now)))]
        outs = Executor(db, api, refresh=refresh).execute_open(now, actor=f"user:{actor}",
                                                               only_ids=ids)
        return {"results": [{"status": o.status, "reason": o.reason, "audit_id": o.audit_id}
                            for o in outs]}

    @srv.tool(description="Undo a change by its audit_id (from a change result or "
                          "recent_changes).")
    def revert_change(audit_id: int) -> dict:
        from adpilot.execute.executor import Executor
        if api is None:
            raise ToolError("this AdPilot server has no Amazon connection for changes")
        o = Executor(db, api, refresh=refresh).revert(int(audit_id), clock(),
                                                      actor=f"user:{actor}")
        return {"status": o.status, "reason": o.reason, "audit_id": o.audit_id}

    return srv


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--client", default="MCP client",
                   help="name recorded as the actor on every change")
    a = p.parse_args(argv)
    from adpilot.pipeline import worker
    pipe, clock = worker.build()
    srv = create_server(pipe.db, pipe.api, pipe.sync_entities, a.client,
                        now=clock.now if clock else None)
    srv.run("stdio")


if __name__ == "__main__":
    main()
