"""Ask the analyst: plain-language questions over all accounts and their history.

Two modes, same tools and therefore the same figures:

* ``claude``: Claude answers with tool use (adpilot.ai.tools), quoting only numbers the
  tools returned. Needs ADPILOT_AI_MODE=claude and an Anthropic API key.
* ``offline`` (default until there is a key): a small question parser routes the
  question to one tool and writes the answer from a template. It covers the common
  questions (KPIs, comparisons, rankings, wasted spend, sale events, why ACoS moved,
  what AdPilot did, alerts) so the demo never breaks.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy.engine import Engine

from adpilot.ai.tools import METRICS, TOOL_SPECS, ToolError, Tools, run_tool
from adpilot.config import Settings, get_settings

MAX_TOOL_ROUNDS = 8
log = logging.getLogger(__name__)


@dataclass
class Answer:
    text: str
    tool_calls: list[dict] = field(default_factory=list)  # name, args, result (audit)
    mode: str = "offline"


def inr(v) -> str:
    if v is None:
        return "n/a"
    return f"₹{v:,.0f}" if abs(v) >= 100 else f"₹{v:,.2f}"


def pct(v, digits=1) -> str:
    return "n/a" if v is None else f"{v * 100:.{digits}f}%"


def fmt(metric: str, v) -> str:
    if v is None:
        return "n/a"
    if metric in ("spend", "ad_sales", "cpc", "total_sales", "organic_sales"):
        return inr(v)
    if metric in ("acos", "ctr", "cvr", "tacos"):
        return pct(v, 2 if metric == "ctr" else 1)
    if metric == "roas":
        return f"{v:.2f}x"
    return f"{v:,.0f}"


LABEL = {"spend": "spend", "ad_sales": "ad sales", "orders": "orders", "clicks": "clicks",
         "impressions": "impressions", "roas": "ROAS", "acos": "ACoS", "cpc": "CPC",
         "ctr": "CTR", "cvr": "conversion rate", "tacos": "TACoS",
         "total_sales": "total sales", "organic_sales": "organic sales"}


class Analyst:
    def __init__(self, db: Engine, settings: Settings | None = None, client=None):
        self.db = db
        self.s = settings or get_settings()
        self.tools = Tools(db)
        self._client = client  # injectable for tests

    @property
    def mode(self) -> str:
        return "claude" if (self.s.ai_enabled or self._client is not None) else "offline"

    def ask(self, question: str, history: list[tuple[str, str]] | None = None,
            profile_id: int | None = None) -> Answer:
        """Claude answers only questions about ONE brand (``profile_id``, or the one brand the
        question names), with tools that can't see other brands. Anything else, and any call
        the gateway blocks, is answered by the built-in analyst."""
        if self.mode == "claude":
            pid = profile_id if profile_id is not None else self._one_brand(question)
            if pid is not None:
                from adpilot.ai.gateway import Blocked
                try:
                    return self._ask_claude(question, history or [], int(pid))
                except Blocked as e:
                    log.info("Claude call not sent (%s); answering offline", e)
        return self._ask_offline(question)

    def _one_brand(self, q: str) -> int | None:
        hits = [int(p) for p, n in zip(self.tools._acc["profile_id"], self.tools._acc["name"],
                                       strict=True)
                if re.search(r"(?<![a-z])" + re.escape(n.lower().split()[0]) + r"(?![a-z])",
                             q.lower())]
        return hits[0] if len(hits) == 1 else None

    def _brand_tools(self, pid: int) -> Tools:
        """Tools for one brand: on a brand-locked database session when isolation is set up,
        and filtered to that brand either way."""
        from adpilot.store import isolation
        try:
            return Tools(isolation.brand_engine(self.db, pid), only=pid)
        except Exception as e:  # noqa: BLE001 - isolation not set up: filter in Python
            log.warning("brand database session unavailable (%s); filtering in Python", e)
            return Tools(self.db, only=pid)

    # ------------------------------------------------------------- Claude
    def _client_or_new(self):
        if self._client is None:
            from adpilot.ai.gateway import new_client
            self._client = new_client(self.s)  # API key, or the `ant auth login` profile
        return self._client

    def system_prompt(self) -> str:
        return (
            "You are AdPilot's performance analyst for Amazon Ads in India (currency INR, ₹). "
            "Most tools cover Sponsored Products; ad_types adds Sponsored Brands and "
            "Sponsored Display, so use it when asked about those or about total ad spend. "
            "Answer questions about the brands' advertising using only "
            "numbers returned by your tools: never estimate, never do arithmetic the tools "
            "did not do, and say so when a tool has no data. Resolve relative dates "
            "against today's date from list_accounts; 'last 7 days' ends yesterday, since "
            "today is partial. Conversions take up to 3 days to settle, so mention it when "
            "a range includes the last 3 days. Lead with the answer in one or two "
            "sentences, then the key figures. ACoS and TACoS are percentages; ROAS is a "
            "multiple. Keep answers short.")

    def _ask_claude(self, question: str, history: list[tuple[str, str]], pid: int) -> Answer:
        from adpilot.ai import gateway
        client = self._client_or_new()
        scoped = self._brand_tools(pid)
        tools = [{**t, "strict": True} for t in TOOL_SPECS]
        messages: list = []
        for q, a in history[-6:]:
            messages += [{"role": "user", "content": q}, {"role": "assistant", "content": a}]
        messages.append({"role": "user", "content": question})
        calls: list[dict] = []
        for _ in range(MAX_TOOL_ROUNDS):
            r = gateway.call(
                self.db, client, profile_id=pid, purpose="analyst",
                model=self.s.ai_chat_model, max_tokens=16000,
                system=self.system_prompt(), tools=tools, messages=messages,
                output_config={"effort": "medium"},
                cache_control={"type": "ephemeral"},
                betas=["server-side-fallback-2026-07-01"], fallbacks="default")
            if r.stop_reason == "refusal":
                return Answer("I can't answer that one.", calls, "claude")
            uses = [b for b in r.content if b.type == "tool_use"]
            if r.stop_reason != "tool_use" or not uses:
                text = "".join(b.text for b in r.content if b.type == "text").strip()
                return Answer(text or "(no answer)", calls, "claude")
            messages.append({"role": "assistant", "content": r.content})
            results = []
            for u in uses:
                try:
                    out = run_tool(scoped, u.name, dict(u.input))
                    results.append({"type": "tool_result", "tool_use_id": u.id,
                                    "content": json.dumps(out, default=str)})
                    calls.append({"name": u.name, "args": dict(u.input), "result": out})
                except (ToolError, TypeError) as e:
                    results.append({"type": "tool_result", "tool_use_id": u.id,
                                    "content": f"Error: {e}", "is_error": True})
                    calls.append({"name": u.name, "args": dict(u.input), "error": str(e)})
            messages.append({"role": "user", "content": results})
        return Answer("I couldn't finish that analysis; try a narrower question.", calls,
                      "claude")

    # ------------------------------------------------------------ offline
    def _ask_offline(self, q: str) -> Answer:
        p = parse(q, self.tools)
        try:
            name, args = p["tool"], p["args"]
            out = run_tool(self.tools, name, args)
            calls = [{"name": name, "args": args, "result": out}]
            prefix = ""
            if name == "rank" and args.get("level") == "search_term" and args.get("only_without_orders") and not out.get("rows"):
                # nothing spent with zero orders: show the worst converters instead
                args = {**args, "only_without_orders": False, "metric": "acos",
                        "ascending": False, "min_clicks": 50}
                out = run_tool(self.tools, name, args)
                calls.append({"name": name, "args": args, "result": out})
                prefix = ("No search term spent money without any orders. These had "
                          "the highest ACoS (50+ clicks) instead.\n")
        except ToolError as e:
            return Answer(f"I couldn't answer that: {e}.")
        return Answer(prefix + render(name, args, out, p), calls)


# --------------------------------------------------------------- parsing
_WORDNUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "seven": 7, "ten": 10,
            "fourteen": 14, "thirty": 30}


def parse_period(q: str, today: date) -> tuple[date, date, str]:
    ql = q.lower()
    last = today - timedelta(days=1)
    m = re.search(r"(?:last|past|previous)\s+(\d+|\w+)\s+days?", ql)
    if m:
        n = int(m.group(1)) if m.group(1).isdigit() else _WORDNUM.get(m.group(1), 7)
        return last - timedelta(days=n - 1), last, f"the last {n} days"
    if "yesterday" in ql or "last night" in ql:
        return last, last, "yesterday"
    if re.search(r"\btoday\b", ql):
        return today, today, "today so far"
    if "last week" in ql or "past week" in ql:
        return last - timedelta(days=6), last, "the last 7 days"
    if "this month" in ql or "month to date" in ql or "mtd" in ql:
        return last.replace(day=1), last, "this month to date"
    if "last month" in ql:
        end = last.replace(day=1) - timedelta(days=1)
        return end.replace(day=1), end, f"{end:%B %Y}"
    m = re.search(r"(?:last|past)\s+(\d+)\s+weeks?", ql)
    if m:
        n = int(m.group(1)) * 7
        return last - timedelta(days=n - 1), last, f"the last {n} days"
    return last - timedelta(days=6), last, "the last 7 days"


def _metric(q: str, default: str = "spend") -> str:
    ql = q.lower()
    order = [("tacos", "tacos"), ("acos", "acos"), ("roas", "roas"), ("cpc", "cpc"),
             ("cost per click", "cpc"), ("ctr", "ctr"), ("click-through", "ctr"),
             ("conversion", "cvr"), ("cvr", "cvr"), ("ad sales", "ad_sales"),
             ("revenue", "ad_sales"), ("sales", "ad_sales"), ("orders", "orders"),
             ("clicks", "clicks"), ("impressions", "impressions"), ("spen", "spend"),
             ("cost", "spend")]
    return next((m for k, m in order if k in ql), default)


def _brand(q: str, tools: Tools) -> str | None:
    ql = q.lower()
    for name in tools._acc["name"]:
        if name.lower().split()[0] in ql:
            return name
    return None


_GENERIC = {"with", "for", "and", "the", "smart", "electric", "portable", "wireless", "men"}


def _sku(q: str, tools: Tools, brand: str | None) -> str | None:
    ql = q.lower()
    best, score = None, 0
    for r in tools.products().itertuples():
        words = [w for w in re.findall(r"[a-z]+", str(r.product_name or "").lower())[1:]
                 if len(w) > 2 and w not in _GENERIC]
        sc = sum(1 for w in words if re.search(rf"\b{w}s?\b", ql))
        if r.sku.lower() in ql:
            sc += 5
        if sc > score:
            best, score = r.sku, sc
    return best


def parse(q: str, tools: Tools) -> dict:
    ql = q.lower()
    today = tools.today()
    start, end, label = parse_period(q, today)
    brand = _brand(q, tools)
    sku = _sku(q, tools, brand)
    base = {"start": start.isoformat(), "end": end.isoformat(), "brand": brand}
    p = {"label": label, "question": q}
    if any(k in ql for k in ("festival", "prime day", "republic day", "diwali", "gif ",
                             "big billion", "sale event")):
        tool = ("compare_sale_events" if re.search(r"compare|\bvs\b|versus|against|"
                                                   r"than last|last year", ql)
                else "sale_event")
        return p | {"tool": tool, "args": {"name": ql, "brand": brand}}
    if re.search(r"sponsored brands?|sponsored display|\bsb\b|\bsd\b|ad types?|"
                 r"new.to.brand|all ads|total ad spend", ql):
        return p | {"tool": "ad_types", "args": base}
    if re.search(r"monthly budget|pace|pacing|month.end|on track", ql):
        return p | {"tool": "budget_pace", "args": {"brand": brand}}
    if brand and re.search(r"share of voice|brand terms?|brand name|rival|competitor.*"
                           r"(bid|brand)", ql):
        return p | {"tool": "share_of_voice", "args": {"brand": brand, "queries": 5}}
    if "alert" in ql or "anything wrong" in ql or "any problem" in ql:
        return p | {"tool": "alerts", "args": {"brand": brand}}
    if re.search(r"what did (adpilot|you)|what has adpilot|adpilot (do|change|did)|"
                 r"actions|changes? (did|has|have|made)|what changed", ql):
        since = (today - timedelta(days=1)).isoformat()
        if "week" in ql or re.search(r"last \d+ days", ql):
            since = start.isoformat()
        return p | {"tool": "agent_actions",
                    "args": {"brand": brand, "since": since, "limit": 10}}
    if ql.startswith("why") or " why " in ql:
        return p | {"tool": "explain_change", "args": base | {"sku": sku}}
    wasted = any(k in ql for k in ("no orders", "without orders", "zero orders", "wasted",
                                   "wasting", "not converting", "no sales"))
    if wasted or re.search(r"\b(top|most|highest|lowest|worst|best|biggest|which)\b", ql):
        level = ("search_term" if re.search(r"search terms?|keywords?|queries", ql) else
                 "sku" if re.search(r"products?|skus?|items?", ql) else
                 "brand" if re.search(r"brands?|accounts?", ql) and not brand else "campaign")
        metric = "spend" if wasted else _metric(q)
        asc = bool(re.search(r"\b(lowest|worst|least)\b", ql)) and metric not in (
            "acos", "cpc")
        if re.search(r"\bworst\b", ql) and metric in ("acos", "cpc"):
            asc = False
        if re.search(r"\bbest\b", ql) and metric in ("acos", "cpc"):
            asc = True
        m = re.search(r"\btop\s+(\d+)", ql)
        return p | {"tool": "rank", "args": base | {
            "level": level, "metric": metric, "n": int(m.group(1)) if m else 5,
            "ascending": asc, "only_without_orders": wasted,
            "min_clicks": 10 if metric in ("acos", "roas", "cvr") else 0}}
    if re.search(r"\bvs\b|versus|compare|compared|change|last year|growth|grow", ql):
        return p | {"tool": "compare", "args": base | {
            "against": "last_year" if "last year" in ql or "yoy" in ql else "previous",
            "sku": sku}}
    return p | {"tool": "get_kpis", "args": base | {"sku": sku},
                "metric": _metric(q, default="")}


# --------------------------------------------------------------- rendering
def _cap(s: str) -> str:
    return s[:1].upper() + s[1:]


def _scope(out: dict) -> str:
    s = out.get("scope")
    return f"{out.get('brand', '')}" + (f" ({s})" if s and s != "all campaigns" else "")


def _settle_note(out: dict) -> str:
    return (" Conversions from the last 3 days are still settling, so sales and ACoS "
            "will improve a little.") if out.get("unsettled_days") else ""


def render(name: str, args: dict, out: dict, p: dict) -> str:
    label = p["label"]
    if name == "ad_types":
        parts = []
        for r in out.get("by_ad_type", []):
            if not r.get("spend"):
                continue
            ntb = (f", {r['new_to_brand_orders']:,} new-to-brand orders"
                   if r.get("new_to_brand_orders") is not None else "")
            parts.append(f"{r['ad_type']}: {inr(r['spend'])} spend, {inr(r.get('ad_sales'))} "
                         f"ad sales, ACoS {pct(r.get('acos'))}{ntb}")
        t = out.get("all_ad_types") or {}
        return (f"{out.get('brand')}, {label}, by ad type. " + "; ".join(parts) + ". "
                f"All ad types: {inr(t.get('spend'))} spend, {inr(t.get('ad_sales'))} ad "
                f"sales, ACoS {pct(t.get('acos'))}.") if parts else f"No ad data for {label}."
    if name == "budget_pace":
        lines = []
        for b in out.get("brands", []):
            if not b.get("monthly_budget"):
                lines.append(f"{b['brand']} has no monthly budget set.")
                continue
            word = {"over": "heading over", "under": "heading under", "on": "on pace for"}[
                b["status"]]
            lines.append(f"{b['brand']} has spent {inr(b['spent'])} of its "
                         f"{inr(b['monthly_budget'])} {b['month']} budget and is {word} it "
                         f"(forecast {inr(b['forecast'])}, {b['days_left']} days left, about "
                         f"{inr(b['room_per_day'])} a day of room).")
        return " ".join(lines) or "No monthly budgets are set."
    if name == "share_of_voice":
        bt = out.get("brand_terms_top_of_search_share") or {}
        line = f"{out['brand']}: "
        if bt:
            line += (f"top-of-search share on its brand-name keywords was "
                     f"{pct(bt.get('last_7_days'))} in the last 7 days vs "
                     f"{pct(bt.get('previous_7_days'))} the week before. ")
        qs = out.get("queries") or []
        if qs:
            line += (f"Week of {out['week_start']}, top searches: " + "; ".join(
                f"{q['query']} ({pct(q['click_share'])} of clicks, "
                f"{pct(q['purchase_share'])} of purchases)" for q in qs[:5]) + ".")
        return line.strip()
    if name == "get_kpis":
        if out.get("note"):
            return f"No data for {label}."
        m = p.get("metric")
        head = (f"{_cap(LABEL[m])} for {_scope(out)} over {label} was "
                f"{fmt(m, out.get(m))}. ") if m else f"{_scope(out)}, {label}: "
        rest = ", ".join(f"{LABEL[k]} {fmt(k, out.get(k))}" for k in
                         ("spend", "ad_sales", "roas", "acos", "tacos", "orders", "cpc", "cvr")
                         if k != m and out.get(k) is not None)
        return head + rest[0].upper() + rest[1:] + "." + _settle_note(out)
    if name == "compare":
        c, r, ch = out["current"], out["reference"], out["change_pct"]
        if c.get("note") or r.get("note"):
            return f"Not enough data to compare {label} with the {out['against']}."
        m = _metric(p["question"], default="acos")
        lines = [f"{_scope(c)}, {label} ({c['start']} to {c['end']}) against the "
                 f"{out['against']} ({r['start']} to {r['end']}): {LABEL[m]} "
                 f"{fmt(m, c.get(m))} vs {fmt(m, r.get(m))}"
                 + (f" ({ch[m]:+.1%})" if m in ch else "") + "."]
        others = [f"{LABEL[k]} {fmt(k, c.get(k))} vs {fmt(k, r.get(k))}"
                  for k in ("spend", "ad_sales", "roas", "acos", "tacos", "orders")
                  if k != m and c.get(k) is not None]
        lines.append("Also: " + ", ".join(others) + ".")
        return " ".join(lines) + _settle_note(c)
    if name == "rank":
        rows = out.get("rows") or []
        if not rows:
            return f"Nothing matched for {label}."
        m = out["metric"]
        what = {"search_term": "search terms", "sku": "products", "campaign": "campaigns",
                "brand": "brands"}[out["level"]]
        head = (f"{what.capitalize()} with spend but no orders" if args.get(
            "only_without_orders") else f"{'Bottom' if args['ascending'] else 'Top'} "
            f"{len(rows)} {what} by {LABEL[m]}") + f" for {out['brand']}, {label}:"
        items = []
        for i, r in enumerate(rows, 1):
            nm = r.get("search_term") or r.get("product") or r.get("sku") or r.get(
                "campaign") or r.get("account")
            extra = f" in {r['campaign']}" if r.get("search_term") and r.get("campaign") else ""
            items.append(f"{i}. {nm}{extra}: {LABEL[m]} {fmt(m, r.get(m))}"
                         + (f", spend {inr(r['spend'])}" if m != "spend" else "")
                         + f", {r['orders']:.0f} order{'' if round(r['orders']) == 1 else 's'}"
                         + (f", ACoS {pct(r['acos'])}" if r.get("acos") is not None
                            and m != "acos" else ""))
        return head + "\n" + "\n".join(items)
    if name == "sale_event":
        d, b, lift = out["during"], out["baseline_14_days_before"], out[
            "daily_lift_vs_baseline"]
        txt = (f"{out['event']} ({out['start']} to {out['end']}, {out['days']} days) for "
               f"{out['brand']}: spend {inr(d.get('spend'))}, ad sales "
               f"{inr(d.get('ad_sales'))}, ROAS {fmt('roas', d.get('roas'))}, ACoS "
               f"{pct(d.get('acos'))}, {d.get('orders', 0):,.0f} orders.")
        if lift:
            txt += (f" Per day that was {lift.get('ad_sales', 0):.1f}x the ad sales and "
                    f"{lift.get('spend', 0):.1f}x the spend of the two weeks before "
                    f"(ACoS then {pct(b.get('acos'))}).")
        return txt
    if name == "compare_sale_events":
        c, o, ch = out["current"], out["previous"], out["change_pct"]
        cd, od = c["during"], o["during"]
        txt = (f"{c['event']} against {o['event']} for {c['brand']}: ad sales "
               f"{inr(cd.get('ad_sales'))} vs {inr(od.get('ad_sales'))}"
               + (f" ({ch['ad_sales']:+.0%})" if "ad_sales" in ch else "")
               + f", spend {inr(cd.get('spend'))} vs {inr(od.get('spend'))}"
               + (f" ({ch['spend']:+.0%})" if "spend" in ch else "")
               + f", ROAS {fmt('roas', cd.get('roas'))} vs {fmt('roas', od.get('roas'))}, "
               f"ACoS {pct(cd.get('acos'))} vs {pct(od.get('acos'))}, orders "
               f"{cd.get('orders', 0):,.0f} vs {od.get('orders', 0):,.0f}.")
        if c["days"] != o["days"]:
            txt += f" Note the sales ran {c['days']} and {o['days']} days."
        return txt
    if name == "explain_change":
        c, r, dr = out["current"], out["reference"], out["drivers"]
        if c.get("note") or r.get("note"):
            return f"Not enough data to explain {label}."
        scope = _scope(c)
        move = "rose" if (c.get("acos") or 0) > (r.get("acos") or 0) else "fell"
        parts = []
        if dr.get("cpc_ratio"):
            parts.append(f"cost per click {inr(r['cpc'])} to {inr(c['cpc'])} "
                         f"({dr['cpc_ratio'] - 1:+.0%})")
        if dr.get("cvr_ratio"):
            parts.append(f"conversion rate {pct(r['cvr'], 2)} to {pct(c['cvr'], 2)} "
                         f"({dr['cvr_ratio'] - 1:+.0%})")
        if dr.get("aov_ratio"):
            parts.append(f"order value {inr(dr['aov_reference'])} to "
                         f"{inr(dr['aov_current'])} ({dr['aov_ratio'] - 1:+.0%})")
        contrib = out.get("acos_change_contributions") or {}
        sign = 1 if move == "rose" else -1
        pushing = {k: v * sign for k, v in contrib.items() if v * sign > 0}
        main = max(pushing, key=pushing.get) if pushing else None
        if main:
            word = {"cost per click": ("higher" if sign > 0 else "lower") + " cost per click",
                    "conversion rate": ("weaker" if sign > 0 else "stronger") + " conversion",
                    "order value": ("smaller" if sign > 0 else "bigger") + " orders"}
            main = word[main]
        txt = (f"ACoS for {scope} {move} from {pct(r.get('acos'))} to {pct(c.get('acos'))} "
               f"over {label} against the period before. ACoS = CPC / (conversion rate x "
               f"order value), and the moves were: " + "; ".join(parts) + ".")
        if main:
            txt += f" The biggest driver was {main}."
        camps = out.get("campaigns_driving_it") or []
        if camps and move == "rose":
            txt += " Campaigns behind it: " + ", ".join(
                f"{x['campaign']} (spend {inr(x['spend_before'])} to {inr(x['spend'])})"
                for x in camps[:3]) + "."
        acts = out.get("agent_actions_in_period") or []
        if acts:
            txt += f" AdPilot logged {len(acts)} related actions in that period."
        return txt + _settle_note(c)
    if name == "agent_actions":
        acts = out["actions"]
        counts = out.get("counts", {})
        if not acts:
            return "AdPilot made no changes in that window."
        summary = ", ".join(f"{v} {k}" for k, v in sorted(counts.items()))
        lines = [f"Since {out['since'][:16].replace('T', ' ')}: {summary}. Latest:"]
        for a in acts[:5]:
            lines.append(f"- {a['what'] or a['action']}: {a['from']} to {a['to']} "
                         f"({a['status']}). {a['why'] or ''}".strip())
        return "\n".join(lines)
    if name == "alerts":
        al = out["alerts"]
        if not al:
            return "No open alerts."
        return f"{len(al)} open alerts:\n" + "\n".join(
            f"- [{a['severity']}] {a['brand']}: {a['title']}. {a['message']}" for a in al)
    return json.dumps(out)[:2000]


__all__ = ["METRICS", "Analyst", "Answer", "parse", "parse_period", "render"]
