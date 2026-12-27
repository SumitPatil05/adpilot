"""What a manager is asking for, from a chat or meeting line.

The offline reader below covers the everyday asks an account executive gets: reports
(once or on a schedule), goal changes, monthly budgets, temporary budget pushes or cuts,
pausing a product's ads, negative keywords, "let me know if ...", status and cancel.
Anything else goes to the analyst as a question. With Claude switched on, Claude reads the
message into the same ``Request`` (see ``claude_read``), which handles far more phrasing.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime

from adpilot.assistant import when as W

KINDS = ("report", "goal", "monthly_budget", "budget_change", "pause", "negative", "watch",
         "status", "cancel", "is_ai", "smalltalk", "question")
REPORTS = {"pacing": "budget pacing", "performance": "performance", "spend": "spend",
           "alerts": "alerts", "wasted": "wasted spend", "search_terms": "search terms",
           "sbsd": "Sponsored Brands and Display", "share": "share of voice",
           "client": "client report"}


@dataclass
class Request:
    kind: str
    brand: str | None = None  # brand name as AdPilot knows it
    params: dict = field(default_factory=dict)
    schedule: dict | None = None  # {"at": "18:00", "every": "day"|None, "first": iso}
    until: str | None = None  # iso: end of a temporary change
    missing: list[str] = field(default_factory=list)  # what to ask the manager
    text: str = ""

    def to_json(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_json(d: dict) -> Request:
        return Request(**{k: d.get(k) for k in Request.__dataclass_fields__ if k in d})

    def sched(self) -> W.Schedule | None:
        if not self.schedule:
            return None
        h, m = (int(x) for x in self.schedule["at"].split(":"))
        first = datetime.fromisoformat(self.schedule["first"]) if self.schedule.get(
            "first") else None
        return W.Schedule(W.time(h, m), self.schedule.get("every"), first)


def _sched_json(s: W.Schedule | None) -> dict | None:
    if s is None:
        return None
    return {"at": s.at.strftime("%H:%M"), "every": s.every,
            "first": s.first.isoformat() if s.first else None}


def money(text: str) -> float | None:
    """₹ amounts: "15 lakh", "15L", "1.5 cr", "50k", "₹40,000"."""
    t = text.lower().replace(",", "")
    for m in re.finditer(r"(?:₹|rs\.?\s*|inr\s*)?(\d+(?:\.\d+)?)\s*(lakhs?|lacs?|l\b|cr\b|"
                         r"crores?|k\b|thousand)?", t):
        n, unit = float(m.group(1)), (m.group(2) or "")
        if not unit and not re.search(r"(₹|rs|inr)\s*$", t[:m.start(1)]) and n < 1000:
            continue
        mult = (1e5 if unit.startswith(("l", "lac")) else 1e7 if unit.startswith("cr") else
                1e3 if unit in ("k", "thousand") else 1)
        return n * mult
    return None


def percent(text: str) -> float | None:
    m = re.search(r"(\d+(?:\.\d+)?)\s*(%|percent|per cent)", text.lower())
    return float(m.group(1)) / 100 if m else None


def _metric(t: str) -> str | None:
    for k, pat in (("acos", r"\bacos\b"), ("roas", r"\broas\b"), ("tacos", r"\btacos\b"),
                   ("spend", r"\bspend|spent|spending\b"), ("sales", r"\bsales\b"),
                   ("orders", r"\borders\b"), ("cpc", r"\bcpc\b")):
        if re.search(pat, t):
            return k
    return None


def _report_kind(t: str) -> str:
    for k, pat in (("pacing", r"pacing|pace|on track|budget (update|status)"),
                   ("wasted", r"wast|no orders|bleed"),
                   ("search_terms", r"search terms?"),
                   ("sbsd", r"sponsored (brands|display)|\bsb\b|\bsd\b"),
                   ("share", r"share of voice|\bsov\b"),
                   ("alerts", r"alerts?|issues|problems"),
                   ("client", r"client report|weekly report|wbr|mbr"),
                   ("spend", r"\bspends?\b")):
        if re.search(pat, t):
            return k
    return "performance"


class Reader:
    """The offline reader. ``brands`` maps brand name -> profile id; ``products`` maps
    SKU -> (product name, brand name)."""

    def __init__(self, brands: dict[str, int], products: dict[str, tuple[str, str]],
                 campaigns: dict[str, tuple[str, str]] | None = None):
        self.brands, self.products = brands, products
        self.campaigns = campaigns or {}  # campaign id -> (name, brand)

    def brand_in(self, t: str) -> str | None:
        for name in self.brands:
            first = name.lower().split()[0]
            if re.search(rf"\b{re.escape(first)}\b", t) or name.lower() in t:
                return name
        return None

    def sku_in(self, t: str, brand: str | None = None) -> str | None:
        for sku in self.products:
            if sku.lower() in t:
                return sku
        best, score = None, 0
        for sku, (pname, b) in self.products.items():
            if brand and b != brand:
                continue
            words = [w for w in re.findall(r"[a-z0-9]+", pname.lower())[1:]
                     if len(w) > 2 and w not in {"with", "for", "and", "the", "men", "women"}]
            s = sum(1 for w in words if re.search(rf"\b{w}s?\b", t))
            if s > score:
                best, score = sku, s
        return best if score else None

    def read(self, text: str, now: datetime) -> Request:
        t = " " + text.lower().strip() + " "
        brand = self.brand_in(t)
        sku = self.sku_in(t, brand)
        if sku and not brand:
            brand = self.products[sku][1]
        r = Request("question", brand, text=text)

        if re.search(r"\bare you (an? )?(bot|ai|robot|human|real|person|machine)|"
                     r"\b(is this|am i talking to) (an? )?(bot|ai|human|real person)|"
                     r"\byou('re| are) (an? )?(bot|ai)\b", t):
            r.kind = "is_ai"
            return r
        if re.fullmatch(r"\s*(hi|hello|hey|good (morning|afternoon|evening)|thanks|thank you|"
                        r"thx|ok|okay|great|cool|perfect|noted|got it|sounds good|"
                        r"awesome|nice|super)[\s!.,]*(team|there)?[\s!.]*", t):
            r.kind = "smalltalk"
            return r
        if re.search(r"what('s| is| are) (on your plate|you working on|pending)|"
                     r"(status|update) (of|on) (my|the|all)? ?(tasks|requests|asks)|"
                     r"\bmy (tasks|requests)\b|what did i ask|pending tasks", t):
            r.kind = "status"
            return r
        if re.search(r"^\s*(stop|cancel|no need|don't send|dont send|drop|scrap|forget)\b|"
                     r"\b(stop|cancel) (the|that|this|sending)\b", t):
            r.kind = "cancel"
            r.params["about"] = text
            return r

        # "let me know / ping me / alert me if X"
        if re.search(r"\b(let me know|tell me|ping me|alert me|inform me|notify me|"
                     r"message me|update me|keep an eye|keep a watch|watch)\b.*\b(if|when|once|"
                     r"as soon as)\b", t):
            return self._watch(r, t, sku, now)

        # recurring or one-off reports
        if re.search(r"\b(send|share|give|mail|drop|prepare|pull|get|need|want|email)\b.*\b(report|update|"
                     r"numbers|summary|snapshot|pacing|performance|status|overview|deck|"
                     r"dump)\b|\b(daily|weekly|eod)\s+(report|update|summary|numbers)\b", t):
            r.kind = "report"
            r.params["report"] = _report_kind(t)
            s = W.schedule_in(t, now)
            r.schedule = _sched_json(s or W.Schedule(now.time(), None, now))
            if "last week" in t or "this week" in t and r.params["report"] != "pacing":
                r.params["period"] = "last_week" if "last week" in t else "this_week"
            elif re.search(r"yesterday", t):
                r.params["period"] = "yesterday"
            elif "month" in t:
                r.params["period"] = "this_month"
            return r

        # goals: "bring Voltra's ACoS down to 15%", "target ROAS of 6"
        metric = _metric(t)
        if metric in ("acos", "roas", "tacos") and re.search(
                r"\b(target|goal|bring|get|keep|reduce|lower|cut|improve|increase|raise|"
                r"push|maintain|hold|aim|make|set|down to|under|below|above|to)\b", t) \
                and not re.search(r"\b(what|how|why|which)\b", t):
            r.kind = "goal"
            r.params["metric"] = metric
            if metric == "roas":
                m = re.search(r"(\d+(?:\.\d+)?)\s*x?\b(?!\s*%)", t.split("roas", 1)[1]) or \
                    re.search(r"(\d+(?:\.\d+)?)\s*x\b", t)
                r.params["value"] = float(m.group(1)) if m else None
            else:
                r.params["value"] = percent(t)
            if sku:
                r.params["sku"] = sku
            if r.params["value"] is None:
                r.missing.append("value")
            if not brand:
                r.missing.append("brand")
            return r

        # monthly budget
        if re.search(r"\b(monthly|month's|months|this month|december|january|february|march|"
                     r"april|may|june|july|august|september|october|november)\b.*\bbudget\b|"
                     r"\bbudget\b.*\b(for the month|monthly|this month)\b", t) and money(t):
            r.kind = "monthly_budget"
            r.params["amount"] = money(t)
            if not brand:
                r.missing.append("brand")
            return r

        # pause / resume a product's or brand's ads
        if re.search(r"\b(pause|stop|switch off|turn off|halt)\b.*\b(ads?|campaigns?|"
                     r"spend|advertising)\b|\b(pause|switch off|turn off)\b", t) \
                and not re.search(r"\breport|update\b", t):
            r.kind = "pause"
            if sku:
                r.params["sku"] = sku
            camp = self._campaign_in(t, brand)
            if camp:
                r.params["campaign_id"] = camp
            u = W.until_in(t, now)
            r.until = u.isoformat() if u else None
            if not sku and not camp:
                r.missing.append("what")
            return r
        if re.search(r"\b(resume|unpause|restart|switch on|turn on|turn back on|enable)\b", t):
            r.kind = "pause"
            r.params["resume"] = True
            if sku:
                r.params["sku"] = sku
            camp = self._campaign_in(t, brand)
            if camp:
                r.params["campaign_id"] = camp
            if not sku and not camp:
                r.missing.append("what")
            return r

        # budget changes: "increase budgets on the air fryer by 20% for the weekend"
        if re.search(r"\bbudgets?\b|\bspend\b", t) and re.search(
                r"\b(increase|raise|up|boost|push|scale|double|cut|reduce|lower|decrease|"
                r"trim|halve|bump)\b", t):
            r.kind = "budget_change"
            p = percent(t)
            down = bool(re.search(r"\b(cut|reduce|lower|decrease|trim|halve)\b", t))
            if p is None and "double" in t:
                p = 1.0
            if p is None and "halve" in t:
                p = 0.5
            r.params["pct"] = (-p if down else p) if p is not None else None
            if sku:
                r.params["sku"] = sku
            camp = self._campaign_in(t, brand)
            if camp:
                r.params["campaign_id"] = camp
            u = W.until_in(t, now)
            r.until = u.isoformat() if u else None
            if r.params["pct"] is None:
                r.missing.append("pct")
            if not brand:
                r.missing.append("brand")
            return r

        # negatives
        if re.search(r"\bnegative|\bnegate\b|\bblock\b|\bexclude\b", t):
            m = re.search(r"['\"“‘]([^'\"”’]+)['\"”’]", text) or re.search(
                r"\b(?:negate|block|exclude|add)\s+(?!as\b)([a-z0-9 ]+?)\s+(?:as|from|in|for|"
                r"across)\b", t)
            r.kind = "negative"
            term = m.group(1).strip() if m else None
            r.params["term"] = None if not term or "negative" in term or term in (
                "it", "this", "that", "the search term", "a search term") else term
            if not r.params["term"]:
                r.missing.append("term")
            if not brand:
                r.missing.append("brand")
            return r
        return r

    def _campaign_in(self, t: str, brand: str | None) -> str | None:
        best, score = None, 0
        for cid, (name, b) in self.campaigns.items():
            if brand and b != brand:
                continue
            parts = [p.strip().lower() for p in name.split("|")[1:] if p.strip()]
            s = sum(1 for p in parts if len(p) > 3 and p in t)
            if s > score:
                best, score = cid, s
        return best if score >= 2 else None

    def _watch(self, r: Request, t: str, sku: str | None, now: datetime) -> Request:
        r.kind = "watch"
        if re.search(r"buy ?box", t):
            r.params.update(what="buy_box", sku=sku)
        elif re.search(r"\b(back in stock|restock|stock)\b", t):
            r.params.update(what="stock", sku=sku)
        else:
            metric = _metric(t) or "spend"
            above = not re.search(r"\b(below|under|drops?|falls?|less than|goes down)\b", t)
            if metric == "roas":
                m = re.search(r"(\d+(?:\.\d+)?)\s*x?\b(?!\s*%)", t.split("roas", 1)[1])
                val = float(m.group(1)) if m else None
            elif metric in ("acos", "tacos"):
                val = percent(t)
            else:
                val = money(t)
            r.params.update(what="metric", metric=metric, above=above, value=val, sku=sku,
                            period="month" if "month" in t else "today")
            if val is None:
                r.missing.append("value")
        if r.params.get("what") in ("buy_box", "stock") and not sku:
            r.missing.append("sku")
        if not r.brand:
            r.missing.append("brand")
        return r


def claude_read(client, model: str, text: str, now: datetime, brands: list[str],
                products: dict[str, tuple[str, str]], history: list[str], *, db,
                profile_id: int) -> Request:
    """Claude reads the message into a Request, using structured output. ``brands`` and
    ``products`` are one brand's only; the call goes through adpilot.ai.gateway."""
    from adpilot.ai import gateway
    schema = {
        "type": "object", "additionalProperties": False,
        "required": ["kind", "brand", "sku", "report", "metric", "value", "pct", "amount",
                     "term", "every", "at", "first", "until", "above", "missing"],
        "properties": {
            "kind": {"type": "string", "enum": list(KINDS)},
            "brand": {"type": ["string", "null"], "enum": [*brands, None]},
            "sku": {"type": ["string", "null"]},
            "report": {"type": ["string", "null"], "enum": [*REPORTS, None]},
            "metric": {"type": ["string", "null"],
                       "enum": ["acos", "roas", "tacos", "spend", "sales", "orders", None]},
            "value": {"type": ["number", "null"],
                      "description": "goal or threshold; ACoS/TACoS as a fraction (0.15)"},
            "pct": {"type": ["number", "null"],
                    "description": "budget change as a signed fraction, -0.2 = cut 20%"},
            "amount": {"type": ["number", "null"], "description": "rupees"},
            "term": {"type": ["string", "null"], "description": "negative keyword text"},
            "every": {"type": ["string", "null"],
                      "enum": ["day", "weekday", *W.DAYS, None]},
            "at": {"type": ["string", "null"], "description": "HH:MM, 24h"},
            "first": {"type": ["string", "null"], "description": "ISO time, one-off"},
            "until": {"type": ["string", "null"], "description": "ISO time a change ends"},
            "above": {"type": ["boolean", "null"]},
            "missing": {"type": "array", "items": {"type": "string",
                        "enum": ["brand", "value", "pct", "sku", "what", "term"]}},
        }}
    prods = "; ".join(f"{s} = {n} ({b})" for s, (n, b) in products.items())
    system = (
        "You read messages that an ad agency manager sends to their Amazon ads account "
        "executive, and file them as one request. Kinds: report (send numbers once or on "
        "a schedule), goal (change a brand's or product's ACoS/ROAS/TACoS target), "
        "monthly_budget, budget_change (raise or cut campaign budgets, maybe until a time), "
        "pause (pause or resume ads; resume = pct 1), negative (add a negative keyword), "
        "watch (tell the manager when a condition happens), status (what's pending), "
        "cancel (stop a task), is_ai (asks whether you are an AI or a person), smalltalk, "
        "question (anything to answer from data). List in 'missing' only what you cannot "
        f"do without. Brands: {', '.join(brands)}. Products: {prods}. Now: "
        f"{now:%A %Y-%m-%d %H:%M} (India).")
    msgs = [{"role": "user", "content": "\n".join(
        [*(f"Earlier: {h}" for h in history[-6:]), f"Message: {text}"])}]
    resp = gateway.call(
        db, client, profile_id=profile_id, purpose="read request",
        model=model, max_tokens=4000, system=system, messages=msgs,
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
        betas=["server-side-fallback-2026-07-01"], fallbacks="default")
    if resp.stop_reason == "refusal":
        return Request("question", None, text=text)
    d = json.loads(next(b.text for b in resp.content if b.type == "text"))
    r = Request(d["kind"], d["brand"], text=text, missing=d["missing"])
    for k in ("sku", "report", "metric", "value", "pct", "amount", "term", "above"):
        if d.get(k) is not None:
            r.params[k] = d[k]
    if r.kind == "pause" and d.get("pct") == 1:
        r.params["resume"] = True
    if d.get("at") or d.get("first"):
        first = datetime.fromisoformat(d["first"]) if d.get("first") else None
        at = d["at"] or (first.strftime("%H:%M") if first else "10:00")
        r.schedule = {"at": at, "every": d.get("every"), "first": d.get("first")}
    elif r.kind == "report":
        r.schedule = _sched_json(W.Schedule(now.time(), None, now))
    r.until = d.get("until")
    if r.kind == "watch":
        r.params["what"] = ("buy_box" if "buy box" in text.lower() else
                            "stock" if "stock" in text.lower() else "metric")
        r.params.setdefault("above", True)
        r.params.setdefault("period", "today")
    return r
