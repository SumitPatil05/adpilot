"""AdPilot as a member of the account team.

A manager writes (in the team chat, Teams, or says it in a meeting): "send me Voltra's
pacing every evening at 6", "bring Kelvora's ACoS down to 15%", "pause the mixer grinder
till Monday", "let me know if Mirevo's spend crosses 40k today". AdPilot

1. confirms what it understood, in one or two lines, and asks when something it needs is
   missing ("Which brand, Voltra or Kelvora Kitchen?");
2. does it, now or at the time asked, within the same hard limits as everything else
   (every change is in the audit log and can be undone);
3. follows up: scheduled reports go out on time, temporary changes are undone when they
   end, goals get a progress note, watches fire once and say so;
4. reports back in the same conversation, and keeps a morning plan and an end-of-day note.

Every task is a row in ``tasks``; the worker calls ``run_due`` every cycle.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta

import pandas as pd
from sqlalchemy import and_, func, or_, select
from sqlalchemy.engine import Engine

from adpilot.assistant import voice as V
from adpilot.assistant import when as W
from adpilot.assistant.understand import Reader, Request, claude_read
from adpilot.config import Settings, get_settings
from adpilot.store import schema as S

log = logging.getLogger(__name__)
OPEN = ("needs_info", "scheduled", "active")
GOAL_CHECK_DAYS = 3
GOAL_FOLLOW_DAYS = 14
WATCH_DAYS = 7


def _inr(v) -> str:
    if v is None:
        return "n/a"
    v = float(v)
    if abs(v) >= 1e5:
        return f"₹{v / 1e5:.2f} lakh".replace(".00 lakh", " lakh")
    return f"₹{v:,.0f}"


LABEL = {"acos": "ACoS", "roas": "ROAS", "tacos": "TACoS", "spend": "spend",
         "sales": "sales", "orders": "orders"}


def _pct(v) -> str:
    return "n/a" if v is None else f"{v * 100:.1f}%".replace(".0%", "%")


class Assistant:
    def __init__(self, db: Engine, settings: Settings | None = None, api=None, refresh=None,
                 analyst=None, claude=None):
        """``api``/``refresh``: needed for changes (as for the Executor). ``claude``: an
        Anthropic client for reading messages; by default one is made when AI is on."""
        self.db, self.s = db, settings or get_settings()
        self.api, self.refresh = api, refresh
        self._analyst, self._claude = analyst, claude
        self.name = self.s.agent_name

    # ------------------------------------------------------------- lookups
    def _brands(self) -> dict[str, int]:
        with self.db.connect() as cx:
            return {n: int(p) for p, n in cx.execute(select(S.accounts.c.profile_id,
                                                            S.accounts.c.name))}

    def _brand_of(self, pid: int | None) -> str | None:
        return next((n for n, p in self._brands().items() if p == pid), None)

    def _products(self) -> dict[str, tuple[str, str]]:
        names = {p: n for n, p in self._brands().items()}
        inv = S.inventory
        with self.db.connect() as cx:
            rows = cx.execute(select(inv.c.profile_id, inv.c.sku, func.max(inv.c.product_name))
                              .group_by(inv.c.profile_id, inv.c.sku)).all()
        return {sku: (pn or sku, names.get(pid, "")) for pid, sku, pn in rows}

    def _campaigns(self) -> dict[str, tuple[str, str]]:
        names = {p: n for n, p in self._brands().items()}
        e = S.entities
        with self.db.connect() as cx:
            rows = cx.execute(select(e.c.entity_id, e.c.name, e.c.profile_id).where(and_(
                e.c.entity_type == "campaign", e.c.state != "ARCHIVED"))).all()
        return {cid: (n or cid, names.get(pid, "")) for cid, n, pid in rows}

    def _reader(self) -> Reader:
        return Reader(self._brands(), self._products(), self._campaigns())

    def _analyst_(self):
        if self._analyst is None:
            from adpilot.ai.analyst import Analyst
            self._analyst = Analyst(self.db, self.s)
        return self._analyst

    # ------------------------------------------------------------- posting
    def say(self, now: datetime, text: str, profile_id: int | None = None,
            conversation: str | None = None, task_id: int | None = None,
            kind: str = "answer", ref: str | None = None) -> int | None:
        from adpilot.chat.feed import TeamChat
        return TeamChat(self.db, self.s).post(now, profile_id, "adpilot", kind, text, ref=ref,
                                              conversation=conversation, task_id=task_id)

    # ------------------------------------------------------------- tasks
    def tasks(self, statuses=OPEN, conversation: str | None = "*",
              profile_ids: list[int] | None = None) -> list[dict]:
        t = S.tasks
        q = select(t).where(t.c.status.in_(statuses))
        if conversation != "*":
            q = q.where(t.c.conversation.is_(None) if conversation is None
                        else t.c.conversation == conversation)
        if profile_ids:
            q = q.where(or_(t.c.profile_id.in_(profile_ids), t.c.profile_id.is_(None)))
        with self.db.connect() as cx:
            return [dict(r._mapping) for r in cx.execute(q.order_by(t.c.id))]

    def _new_task(self, now, req: Request, user, source, conversation, source_ref,
                  status, summary, next_run=None, ends=None) -> int:
        pid = self._brands().get(req.brand) if req.brand else None
        with self.db.begin() as cx:
            return cx.execute(S.tasks.insert().values(
                profile_id=pid, requested_by=user, source=source, conversation=conversation,
                source_ref=source_ref, kind=req.kind, request=req.to_json(), summary=summary,
                status=status, next_run_at=next_run, ends_at=ends, state={},
                created_at=now, updated_at=now).returning(S.tasks.c.id)).scalar()

    def _update(self, task_id: int, now: datetime, **vals) -> None:
        if "request" in vals and isinstance(vals["request"], Request):
            vals["request"] = vals["request"].to_json()
            req = Request.from_json(vals["request"])
            vals.setdefault("profile_id", self._brands().get(req.brand) if req.brand else None)
            vals.setdefault("kind", req.kind)
        with self.db.begin() as cx:
            cx.execute(S.tasks.update().where(S.tasks.c.id == task_id).values(
                updated_at=now, **vals))

    def _task(self, task_id: int) -> dict:
        with self.db.connect() as cx:
            return dict(cx.execute(select(S.tasks).where(S.tasks.c.id == task_id)).one()._mapping)

    # ------------------------------------------------------------- reading
    def read(self, text: str, now: datetime, history: list[str] | None = None,
             profile_id: int | None = None) -> Request:
        """The built-in reader always reads first. Claude reads too (when switched on) only
        for a message about ONE brand: the chat's linked brand, or the one brand the message
        names. Claude then sees that brand's name and products only, never another's."""
        offline = self._reader().read(text, now)
        brands = self._brands()
        pid = profile_id if profile_id is not None else brands.get(offline.brand)
        if (self.s.ai_enabled or self._claude is not None) and pid is not None:
            from adpilot.ai import gateway
            name = next((n for n, p in brands.items() if p == int(pid)), None)
            prods = {k: v for k, v in self._products().items() if v[1] == name}
            try:
                client = self._claude or gateway.new_client(self.s)
                self._claude = client
                return claude_read(client, self.s.ai_chat_model, text, now, [name], prods,
                                   history or [], db=self.db, profile_id=int(pid))
            except Exception as e:  # noqa: BLE001 - blocked or failed: the built-in reader
                log.info("Claude did not read this message (%s); using the built-in reader", e)
        return offline

    # ------------------------------------------------------------- the inbox
    def handle(self, now: datetime, user: str, text: str, conversation: str | None = None,
               profile_id: int | None = None, source: str = "chat",
               source_ref: str | None = None, post_question: bool = True) -> str:
        """A message from a person. Posts it and AdPilot's reply; returns the reply."""
        from adpilot.chat.feed import TeamChat
        if post_question:
            mid = TeamChat(self.db, self.s).post(now, profile_id, f"user:{user}", "question",
                                                 text, conversation=conversation)
            source_ref = source_ref or (str(mid) if mid else None)
        try:
            reply, task_id = self._handle(now, user, text, conversation, profile_id, source,
                                          source_ref)
        except Exception as e:  # noqa: BLE001 - a colleague always answers something
            reply, task_id = (f"Sorry, I hit a problem with that ({e}). I haven't changed "
                              "anything. Could you rephrase it, or try again in a bit?"), None
        self.say(now, reply, profile_id, conversation, task_id)
        return reply

    def take(self, now: datetime, user: str, text: str, conversation: str | None = None,
             profile_id: int | None = None, source: str = "meeting",
             source_ref: str | None = None) -> tuple[str, int | None]:
        """Like ``handle`` but posts nothing: for asks collected elsewhere (meetings)."""
        return self._handle(now, user, text, conversation, profile_id, source, source_ref)

    def _pending(self, user: str, conversation: str | None, now: datetime) -> dict | None:
        t = S.tasks
        with self.db.connect() as cx:
            r = cx.execute(select(t).where(and_(
                t.c.status == "needs_info", t.c.requested_by == user,
                t.c.conversation.is_(None) if conversation is None
                else t.c.conversation == conversation,
                t.c.created_at >= now - timedelta(days=1))).order_by(t.c.id.desc())).first()
        return dict(r._mapping) if r else None

    def _handle(self, now, user, text, conversation, profile_id, source, source_ref):
        history = []
        req = self.read(text, now, history, profile_id)
        pending = self._pending(user, conversation, now) if source != "meeting" else None
        if pending and req.kind in ("question", "smalltalk") or (
                pending and req.kind == pending["kind"] and not req.brand and
                set(pending["request"].get("missing") or []) & {"brand"} == set()):
            filled = self._fill(Request.from_json(pending["request"]), text, now)
            if filled is not None:
                return self._start(now, filled, user, source, conversation, source_ref,
                                   pending["id"])
        if pending and req.kind not in ("question", "smalltalk", "is_ai", "status"):
            self._update(pending["id"], now, status="cancelled",
                         state={"note": "replaced by a newer request"})
        if req.kind == "is_ai":
            return V.is_ai_answer(self.name, self.s.agent_role), None
        if req.kind == "smalltalk":
            t = text.lower()
            if re.search(r"thank|thx", t):
                return V.pick(V.THANKS, text + str(now)), None
            if re.search(r"^\s*(hi|hello|hey|good)", t):
                name = f", {V.first_name(user)}" if user else ""
                return f"{V.greeting(now)}{name}! {V.pick(V.HELLO, now)}", None
            return "👍", None
        if req.kind == "status":
            return self._status_text(conversation), None
        if req.kind == "cancel":
            return self._cancel(now, text, conversation), None
        if req.kind == "question":
            brand = req.brand or self._brand_of(profile_id)
            q = text if not brand or brand.lower().split()[0] in text.lower() else \
                f"{text} (brand: {brand})"
            return self._analyst_().ask(q, [], self._brands().get(brand)).text, None
        if not req.brand and profile_id:
            req.brand = self._brand_of(profile_id)
            req.missing = [m for m in req.missing if m != "brand"]
        if len(self._brands()) == 1 and not req.brand:
            req.brand = next(iter(self._brands()))
            req.missing = [m for m in req.missing if m != "brand"]
        if req.kind == "report" and not req.brand:
            req.missing = []  # a report with no brand covers all brands
        return self._start(now, req, user, source, conversation, source_ref, None)

    def _fill(self, req: Request, text: str, now: datetime) -> Request | None:
        """Use a reply ("Voltra", "15%", "the air fryer") to fill what was missing."""
        rd = self._reader()
        t = " " + text.lower() + " "
        from adpilot.assistant.understand import money, percent
        still = []
        for m in req.missing:
            if m == "brand":
                b = rd.brand_in(t)
                if b:
                    req.brand = b
                elif re.search(r"\ball\b|\bevery\b|\beach\b", t) and req.kind in (
                        "report", "negative", "watch"):
                    req.brand = None
                else:
                    still.append(m)
            elif m == "value":
                v = percent(t) if req.params.get("metric") in ("acos", "tacos") else None
                if v is None and req.params.get("metric") == "roas":
                    mm = re.search(r"(\d+(?:\.\d+)?)", t)
                    v = float(mm.group(1)) if mm else None
                if v is None and req.params.get("metric") in ("spend", "sales", None):
                    v = money(t)
                if v is None:
                    still.append(m)
                else:
                    req.params["value"] = v
            elif m == "pct":
                v = percent(t)
                if v is None:
                    still.append(m)
                else:
                    down = (req.params.get("pct") or 0) < 0 or bool(re.search(
                        r"cut|reduce|lower|down", t + req.text.lower()))
                    req.params["pct"] = -v if down else v
            elif m in ("sku", "what"):
                sku = rd.sku_in(t, req.brand)
                if sku:
                    req.params["sku"] = sku
                    req.brand = req.brand or rd.products[sku][1]
                else:
                    still.append(m)
            elif m == "term":
                mm = re.search(r"['\"“‘]([^'\"”’]+)['\"”’]", text)
                req.params["term"] = (mm.group(1) if mm else text).strip()
        if len(still) == len(req.missing):
            return None
        req.missing = still
        return req

    # ------------------------------------------------------------- starting a task
    def _ask_for(self, req: Request) -> str:
        brands = list(self._brands())
        m = req.missing[0]
        if m == "brand":
            opts = ", ".join(brands[:-1]) + f" or {brands[-1]}" if len(brands) > 1 else brands[0]
            return f"Sure. Which brand is this for, {opts}?"
        if m == "value":
            metric = req.params.get("metric", "")
            if req.kind == "goal":
                return f"Happy to. What {LABEL.get(metric, metric)} should I aim for?"
            return f"Sure. At what {metric or 'level'} should I ping you?"
        if m == "pct":
            return "Sure. By how much, roughly? For example 10% or 20%."
        if m in ("sku", "what"):
            return "Sure. Which product or campaign do you mean?"
        if m == "term":
            return "Which search term should I add as a negative?"
        return "Could you tell me a bit more about what you need?"

    def _start(self, now, req: Request, user, source, conversation, source_ref,
               task_id: int | None) -> tuple[str, int | None]:
        summary = self.describe(req, now)
        if req.missing:
            if task_id:
                self._update(task_id, now, request=req, summary=summary)
            else:
                task_id = self._new_task(now, req, user, source, conversation, source_ref,
                                         "needs_info", summary)
            return self._ask_for(req), task_id
        if task_id is None:
            task_id = self._new_task(now, req, user, source, conversation, source_ref,
                                     "scheduled", summary)
        else:
            self._update(task_id, now, request=req, summary=summary, status="scheduled")
        return getattr(self, f"_start_{req.kind}")(now, task_id, req), task_id

    def describe(self, req: Request, now: datetime | None = None) -> str:
        p, b = req.params, req.brand or "all brands"

        def until():
            return (f" until {W.when_text(datetime.fromisoformat(req.until), now)}"
                    if req.until else "")
        s = req.sched()
        if req.kind == "report":
            from adpilot.assistant.understand import REPORTS
            what = REPORTS.get(p.get("report", "performance"), "performance")
            return f"{what.capitalize()} update for {b}" + (
                f", {s.describe()}" if s and s.every else "")
        if req.kind == "goal":
            m = p.get("metric", "acos")
            v = p.get("value")
            val = (f"{v:g}" if m == "roas" else _pct(v)) if v is not None else "?"
            on = self._products().get(p.get("sku"), (None,))[0] if p.get("sku") else b
            return f"{LABEL[m]} goal of {val} for {on}"
        if req.kind == "monthly_budget":
            return f"Monthly budget of {_inr(p.get('amount'))} for {b}"
        if req.kind == "budget_change":
            pct = p.get("pct")
            on = self._target_name(req)
            word = "Raise" if (pct or 0) > 0 else "Cut"
            return f"{word} budgets for {on} by {abs(pct or 0):.0%}" + until()
        if req.kind == "pause":
            on = self._target_name(req)
            if p.get("resume"):
                return f"Resume ads for {on}"
            return f"Pause ads for {on}" + until()
        if req.kind == "negative":
            if not p.get("term"):
                return f"Add a negative keyword for {b}"
            return f"Add '{p.get('term')}' as a negative keyword for {b}"
        if req.kind == "watch":
            if p.get("what") == "buy_box":
                return f"Tell you when {self._target_name(req)} wins the Buy Box back"
            if p.get("what") == "stock":
                return f"Tell you when {self._target_name(req)} is back in stock"
            m, v = p.get("metric", "spend"), p.get("value")
            val = _inr(v) if m in ("spend", "sales") else (
                f"{v:g}" if m == "roas" else _pct(v)) if v is not None else "?"
            word = "goes above" if p.get("above", True) else "drops below"
            scope = " today" if p.get("period", "today") == "today" and m in (
                "spend", "sales", "orders") else " this month" if p.get("period") == "month" \
                else ""
            return f"Tell you if {b}'s {LABEL.get(m, m)}{scope} {word} {val}"
        return req.text[:80]

    def _target_name(self, req: Request) -> str:
        p = req.params
        if p.get("sku"):
            return self._products().get(p["sku"], (p["sku"],))[0]
        if p.get("campaign_id"):
            return self._campaigns().get(p["campaign_id"], (p["campaign_id"],))[0]
        return req.brand or "all brands"

    # ----- reports
    def _start_report(self, now, task_id, req: Request) -> str:
        s = req.sched()
        nxt = s.next_after(now - timedelta(seconds=1)) if s else now
        if s is None or (s.every is None and nxt <= now + timedelta(minutes=5)):
            body = self.report_text(req, now)
            self._update(task_id, now, status="done", done_at=now, next_run_at=None)
            return f"{V.pick(V.ACK, task_id)} Here you go.\n\n{body}"
        self._update(task_id, now, status="scheduled", next_run_at=nxt)
        if s.every:
            return (f"{V.pick(V.ACK_LATER, task_id)} I'll send you the "
                    f"{self.describe(req)[0].lower() + self.describe(req)[1:].split(',')[0]} "
                    f"{s.describe()}, starting {W.when_text(nxt, now)}. Just tell me if you "
                    "want to change the time or stop it.")
        return (f"{V.pick(V.ACK_LATER, task_id)} You'll have it here "
                f"{W.when_text(nxt, now)}.")

    def report_text(self, req: Request, now: datetime) -> str:
        p = req.params
        brand = req.brand
        b = brand or "all brands"
        kind = p.get("report", "performance")
        period = p.get("period")
        when_words = {"last_week": "last week", "this_week": "this week",
                      "yesterday": "yesterday", "this_month": "this month"}
        span = when_words.get(period, "yesterday")
        q = {
            "pacing": f"Is {b} on track for the monthly budget pace?",
            "performance": f"How did {b} do {span} compared with the previous period?",
            "spend": f"What was {b} spend {span}?",
            "alerts": f"Any alerts for {b}?",
            "wasted": f"Which search terms had the most spend with no orders {span} for {b}?",
            "search_terms": f"Top search terms by spend {span} for {b}",
            "sbsd": f"How did Sponsored Brands and Display do for {b} {span}?",
            "share": f"Share of voice on brand terms for {b}",
            "client": f"How did {b} do last week compared with the previous period?",
        }.get(kind, f"How did {b} do {span}?")
        if kind == "pacing":
            return self.pacing_text([self._brands()[brand]] if brand else
                                    list(self._brands().values()), now)
        if kind == "share" and not brand:
            parts = [self._analyst_().ask(f"Share of voice on brand terms for {n}", []).text
                     for n in self._brands()]
            return "\n\n".join(parts)
        txt = self._analyst_().ask(q, []).text
        if kind in ("performance", "client", "pacing") and not brand:
            extra = self._analyst_().ask("Any alerts?", []).text
            if extra and "no open alerts" not in extra.lower():
                txt += "\n\nNeeds attention: " + extra
        return txt

    def pacing_text(self, pids: list[int], now: datetime) -> str:
        """Today's spend against daily budgets, how that compares with a normal day by this
        hour, campaigns that ran out, and the month against its budget where one is set."""
        from adpilot.engine.pacing import budgets_for, forecast
        h, e = S.stream_hourly, S.entities
        day0 = datetime.combine(now.date(), V.hm("00:00"))
        names = {p: n for n, p in self._brands().items()}
        out = []
        for pid in pids:
            f = S.fact_placement_daily
            with self.db.connect() as cx:
                today = float(cx.execute(select(func.coalesce(func.sum(h.c.cost), 0)).where(
                    and_(h.c.profile_id == pid, h.c.hour >= day0, h.c.hour < now))).scalar())
                week = cx.execute(select(func.sum(f.c.cost)).where(and_(
                    f.c.profile_id == pid, f.c.date >= now.date() - timedelta(days=7),
                    f.c.date < now.date()))).scalar()
                days = cx.execute(select(func.count(func.distinct(f.c.date))).where(and_(
                    f.c.profile_id == pid, f.c.date >= now.date() - timedelta(days=7),
                    f.c.date < now.date()))).scalar() or 0
                # share of a day's spend usually gone by this hour, from full days of stream
                hours = pd.DataFrame(cx.execute(select(
                    func.date_trunc("day", h.c.hour).label("d"),
                    func.extract("hour", h.c.hour).label("hr"), func.sum(h.c.cost)).where(and_(
                        h.c.profile_id == pid, h.c.hour >= day0 - timedelta(days=7),
                        h.c.hour < day0)).group_by("d", "hr")).all(), columns=["d", "hr", "c"])
                budget = float(cx.execute(select(func.coalesce(func.sum(e.c.budget), 0)).where(
                    and_(e.c.profile_id == pid, e.c.entity_type == "campaign",
                         e.c.state == "ENABLED"))).scalar())
            full = hours.groupby("d").filter(lambda g: len(g) >= 24) if len(hours) else hours
            if len(full) and full.d.nunique() >= 2:
                tot = float(full.c.sum())
                share = float(full[full.hr < now.hour].c.sum()) / tot if tot else now.hour / 24
            else:
                share = now.hour / 24
            usual_day = float(week) / days if week and days else None
            line = f"*{names.get(pid, pid)}*: {_inr(today)} spent so far today"
            if usual_day and share > 0.05:
                expected = share * usual_day
                ratio = today / expected
                pace = ("running well ahead of a normal day" if ratio > 1.3 else
                        "a little ahead of a normal day" if ratio > 1.1 else
                        "well behind a normal day" if ratio < 0.7 else
                        "a little behind a normal day" if ratio < 0.9 else "on pace")
                line += (f", {pace} (a normal day is about {_inr(usual_day)}, and about "
                         f"{_inr(expected)} of it is usually spent by "
                         f"{W.clock(now.time().replace(minute=0))}).")
            else:
                line += "."
            if budget and today / budget > 0.5:
                line += f" That's {today / budget:.0%} of its {_inr(budget)} daily budgets."
            from adpilot.engine.monitors import open_alerts
            oob = [a for a in open_alerts(self.db, pid) if a["kind"] == "out_of_budget"]
            if oob:
                line += f" {len(oob)} campaign{'s' if len(oob) != 1 else ''} ran out of " \
                        "budget; the budget optimiser raises the ones meeting their goal."
            mb = budgets_for(self.db, pid, now.date()).get("")
            if mb:
                f = forecast(self.db, pid, mb, now.date())
                line += (f" Month: {_inr(f.spent)} of {_inr(mb)}, heading for "
                         f"{_inr(f.projected)} ({f.pace:.0%}).")
            out.append(line)
        return "\n".join(out)

    # ----- goals
    def _current(self, pid: int, metric: str, days: int, end) -> float | None:
        from adpilot.analytics import period_kpis
        k = period_kpis(self.db, [pid], end - timedelta(days=days), end - timedelta(days=1))
        return k.get(metric)

    def _start_goal(self, now, task_id, req: Request) -> str:
        from adpilot.engine.goals import Goal, save_goal
        from adpilot.engine.preferences import campaign_skus
        p = req.params
        pid = self._brands()[req.brand]
        metric, value = p["metric"], float(p["value"])
        kind = {"acos": "target_acos", "roas": "target_roas", "tacos": "target_tacos"}[metric]
        t = S.goals
        scopes = [None]
        if p.get("sku"):
            camp = campaign_skus(self.db, pid)
            scopes = [c for c, skus in camp.items() if skus == {p["sku"]}] or [
                c for c, skus in camp.items() if p["sku"] in skus]
        with self.db.connect() as cx:
            before = [dict(r._mapping) for r in cx.execute(select(t).where(and_(
                t.c.profile_id == pid, or_(t.c.campaign_id.in_([s for s in scopes if s]),
                                           t.c.campaign_id.is_(None) if None in scopes
                                           else False))))]
        for c in scopes:
            save_goal(self.db, Goal(profile_id=pid, campaign_id=c, kind=kind, value=value,
                                    note=f"Asked by {self._task(task_id)['requested_by']} "
                                         f"({now:%d %b})"))
        today = now.date()
        cur = self._current(pid, metric, 7, today)
        old = next((g for g in before if g["campaign_id"] is None), None) or (
            before[0] if before else None)
        nxt = datetime.combine(today + timedelta(days=GOAL_CHECK_DAYS), V.hm(self.s.work_start))
        self._update(task_id, now, status="active", next_run_at=nxt,
                     ends_at=now + timedelta(days=GOAL_FOLLOW_DAYS),
                     state={"before": [{k: (str(v) if k == "updated_at" else v)
                                        for k, v in g.items()} for g in before],
                            "start_value": cur, "scopes": scopes})
        fmt = (lambda v: f"{v:.2f}") if metric == "roas" else _pct
        was = (f" (the goal was {fmt(old['value'])})" if old and old["kind"] == kind else "")
        on = self._target_name(req)
        tighter = cur is not None and ((metric != "roas" and value < cur) or
                                       (metric == "roas" and value > cur))
        if cur is None:
            how = ("There isn't enough recent data to say where it stands yet, so I'll steer "
                   f"to it and tell you how it goes {W.on_text(nxt, now)}.")
        elif tighter:
            how = (f"Over the last 7 days it ran at {fmt(cur)}, so I'll trim bids on the "
                   "keywords that cost the most per sale and move spend to what converts, "
                   "within the usual limits. Expect it to move over a few days rather than "
                   f"overnight. I'll update you {W.on_text(nxt, now)}.")
        else:
            how = (f"Heads up: it's already at {fmt(cur)} over the last 7 days, better than "
                   f"{fmt(value)}. So this gives room to push for more sales, and I'll raise "
                   "bids where the extra sales still fit the goal. If you'd rather keep it "
                   f"where it is, just say so. I'll update you {W.on_text(nxt, now)}.")
        return (f"{V.pick(V.ACK, task_id)} I've set the {LABEL[metric]} goal for {on} to "
                f"{fmt(value)}{was}. {how}")

    # ----- monthly budget
    def _start_monthly_budget(self, now, task_id, req: Request) -> str:
        from adpilot.engine.pacing import budgets_for, forecast, set_budget
        pid = self._brands()[req.brand]
        amt = float(req.params["amount"])
        old = budgets_for(self.db, pid, now.date()).get("")
        set_budget(self.db, pid, now.date(), amt, by=self._task(task_id)["requested_by"],
                   now=now)
        f = forecast(self.db, pid, amt, now.date())
        self._update(task_id, now, status="done", done_at=now,
                     state={"old": old, "new": amt})
        was = f" (was {_inr(old)})" if old else ""
        fc = (f" So far this month: {_inr(f.spent)}. At the current pace it would land at "
              f"{_inr(f.projected)}, so I'll steer daily budgets to about "
              f"{_inr(f.ideal_daily)} a day to hit {_inr(amt)}.")
        return (f"{V.pick(V.DONE, task_id)} {req.brand}'s {now:%B} budget is now "
                f"{_inr(amt)}{was}.{fc}")

    # ----- campaign changes (budgets, pause/resume)
    def _campaign_ids(self, req: Request, pid: int) -> list[str]:
        from adpilot.engine.preferences import campaign_skus
        e = S.entities
        if req.params.get("campaign_id"):
            return [req.params["campaign_id"]]
        with self.db.connect() as cx:
            rows = cx.execute(select(e.c.entity_id).where(and_(
                e.c.profile_id == pid, e.c.entity_type == "campaign",
                e.c.state == ("PAUSED" if req.params.get("resume") else "ENABLED")))).all()
        ids = [r[0] for r in rows]
        if req.params.get("sku"):
            camp = campaign_skus(self.db, pid)
            only = {c for c, skus in camp.items() if skus == {req.params["sku"]}}
            ids = [c for c in ids if c in only]
        return ids

    def _product_ads(self, pid: int, sku: str, state: str) -> list[str]:
        e = S.entities
        with self.db.connect() as cx:
            return [r[0] for r in cx.execute(select(e.c.entity_id).where(and_(
                e.c.profile_id == pid, e.c.entity_type == "productAd", e.c.name == sku,
                e.c.state == state)))]

    def _bulk(self, now, task_id, pid, entity_type, ids, action, pct=None, value=None):
        from adpilot.execute.bulk import bulk_change
        user = self._task(task_id)["requested_by"]
        outs = bulk_change(self.db, self.api, pid, f"{self.name} for {user}", now,
                           entity_type, ids, action, pct=pct, value=value,
                           refresh=self.refresh)
        return outs

    def _outcome_note(self, outs) -> str:
        ok = [o for o in outs if o.status == "executed"]
        bad = [o for o in outs if o.status in ("blocked", "failed")]
        if not bad:
            return ""
        reasons = sorted({(o.reason or o.status).split(":")[0] for o in bad})
        return (f" {len(bad)} of {len(ok) + len(bad)} didn't go through ("
                f"{'; '.join(reasons)[:200]}).")

    def _start_budget_change(self, now, task_id, req: Request) -> str:
        if self.api is None:
            raise RuntimeError("no Amazon connection in this window")
        pid = self._brands()[req.brand]
        ids = self._campaign_ids(req, pid)
        if not ids:
            self._update(task_id, now, status="done", done_at=now)
            return (f"I couldn't find an active campaign for {self._target_name(req)}, so "
                    "I haven't changed anything. Which campaign did you mean?")
        e = S.entities
        with self.db.connect() as cx:
            before = {r[0]: float(r[1]) for r in cx.execute(select(e.c.entity_id, e.c.budget)
                      .where(and_(e.c.profile_id == pid, e.c.entity_type == "campaign",
                                  e.c.entity_id.in_(ids)))) if r[1] is not None}
        outs = self._bulk(now, task_id, pid, "campaign", ids, "set_budget",
                          pct=req.params["pct"])
        done = [o for o in outs if o.status == "executed"]
        ends = datetime.fromisoformat(req.until) if req.until else None
        self._update(task_id, now, status="active" if ends else "done",
                     done_at=None if ends else now, next_run_at=ends, ends_at=ends,
                     state={"before": before, "executed": len(done)})
        total_b = sum(before.values())
        word = "up" if req.params["pct"] > 0 else "down"
        back = (f" I'll put them back {W.on_text(ends, now)}." if ends else "")
        lim = self._outcome_note(outs)
        if not done:
            return (f"I tried, but none of the changes went through.{lim} Nothing has "
                    "changed. Want me to do a smaller step?")
        return (f"{V.pick(V.DONE, task_id)} Budgets for {self._target_name(req)} are "
                f"{word} {abs(req.params['pct']):.0%} on {len(done)} campaign"
                f"{'s' if len(done) != 1 else ''} (from {_inr(total_b)} a day in total)."
                f"{lim}{back} I'll leave these campaigns alone in the meantime.")

    def _start_pause(self, now, task_id, req: Request) -> str:
        if self.api is None:
            raise RuntimeError("no Amazon connection in this window")
        pid = self._brands()[req.brand]
        resume = bool(req.params.get("resume"))
        want = "ENABLED" if resume else "PAUSED"
        if req.params.get("sku"):
            ids = self._product_ads(pid, req.params["sku"], "PAUSED" if resume else "ENABLED")
            etype = "productAd"
        else:
            ids = self._campaign_ids(req, pid)
            etype = "campaign"
        if not ids:
            self._update(task_id, now, status="done", done_at=now)
            return (f"Ads for {self._target_name(req)} are already "
                    f"{'running' if resume else 'paused'}, nothing to change.")
        outs = self._bulk(now, task_id, pid, etype, ids, "set_state", value=want)
        done = [o for o in outs if o.status == "executed"]
        ends = datetime.fromisoformat(req.until) if req.until and not resume else None
        self._update(task_id, now, status="active" if ends else "done",
                     done_at=None if ends else now, next_run_at=ends, ends_at=ends,
                     state={"entity_type": etype, "ids": [str(i) for i in ids],
                            "executed": len(done)})
        if resume:
            self._close_pauses(now, pid, req)
        lim = self._outcome_note(outs)
        if not done:
            return f"That didn't go through.{lim} Nothing has changed."
        if resume:
            return (f"{V.pick(V.DONE, task_id)} {self._target_name(req)} ads are running "
                    f"again.{lim}")
        back = (f" I'll restart them {W.on_text(ends, now)}." if ends else
                " They stay paused until you tell me to resume.")
        return (f"{V.pick(V.DONE, task_id)} Paused {len(done)} "
                f"{'ad' if etype == 'productAd' else 'campaign'}{'s' if len(done) != 1 else ''}"
                f" for {self._target_name(req)}.{lim}{back}")

    def _close_pauses(self, now, pid, req: Request) -> None:
        """Resuming by hand ends any timed pause of the same thing."""
        for t in self.tasks(("active",)):
            r = Request.from_json(t["request"])
            if t["kind"] == "pause" and t["profile_id"] == pid and \
                    r.params.get("sku") == req.params.get("sku") and \
                    r.params.get("campaign_id") == req.params.get("campaign_id"):
                self._update(t["id"], now, status="done", done_at=now, next_run_at=None,
                             state={**(t["state"] or {}), "note": "resumed by request"})

    # ----- negatives
    def _start_negative(self, now, task_id, req: Request) -> str:
        if self.api is None:
            raise RuntimeError("no Amazon connection in this window")
        from adpilot.engine import decisions as DS
        from adpilot.execute.executor import Executor
        term = req.params["term"].strip().lower()
        pids = [self._brands()[req.brand]] if req.brand else list(self._brands().values())
        e = S.entities
        user = self._task(task_id)["requested_by"]
        made, outs = 0, []
        for pid in pids:
            with self.db.connect() as cx:
                camps = {r[0]: r[1] for r in cx.execute(select(e.c.entity_id, e.c.name).where(
                    and_(e.c.profile_id == pid, e.c.entity_type == "campaign",
                         e.c.state == "ENABLED")))}
                groups = cx.execute(select(e.c.entity_id, e.c.campaign_id).where(and_(
                    e.c.profile_id == pid, e.c.entity_type == "adGroup",
                    e.c.state == "ENABLED", e.c.campaign_id.in_(list(camps))))).all()
            ds = []
            for gid, cid in groups:
                if "exact" in (camps.get(cid) or "").lower() or "brand" in (
                        camps.get(cid) or "").lower():
                    continue
                ds.append(DS.Decision(
                    profile_id=pid, module="assistant", trigger=f"asked by {user}",
                    entity_type="search_term", entity_id=f"{gid}:{term}", campaign_id=cid,
                    ad_group_id=gid, action="create_negative",
                    label=f"'{term}' in {camps.get(cid)}",
                    proposed_value={"campaignId": cid, "adGroupId": gid, "keywordText": term,
                                    "matchType": "NEGATIVE_PHRASE"},
                    explanation=f"{user} asked to block '{term}'."))
            if not ds:
                continue
            DS.save(self.db, ds, now)
            t = S.decisions
            with self.db.connect() as cx:
                ids = [i for (i,) in cx.execute(select(t.c.id).where(and_(
                    t.c.profile_id == pid, t.c.module == "assistant",
                    t.c.status == "proposed", t.c.created_at == now)))]
            o = Executor(self.db, self.api, refresh=self.refresh).execute_open(
                now, actor=f"user:{self.name} for {user}", only_ids=ids)
            outs += o
            made += sum(1 for x in o if x.status == "executed")
        self._update(task_id, now, status="done", done_at=now, state={"created": made})
        if not made:
            return (f"I couldn't add '{term}' anywhere.{self._outcome_note(outs)} Is it "
                    "already blocked, or did you mean a specific campaign?")
        return (f"{V.pick(V.DONE, task_id)} '{term}' is now a negative phrase in {made} ad "
                f"group{'s' if made != 1 else ''} for {req.brand or 'all brands'} (I left "
                f"exact and brand campaigns alone).{self._outcome_note(outs)}")

    # ----- watches
    def _start_watch(self, now, task_id, req: Request) -> str:
        p = req.params
        period_end = datetime.combine(now.date() + timedelta(days=1), V.hm("00:00")) if \
            p.get("what") == "metric" and p.get("period", "today") == "today" and \
            p.get("metric") in ("spend", "sales", "orders") else now + timedelta(days=WATCH_DAYS)
        self._update(task_id, now, status="active", next_run_at=now, ends_at=period_end)
        hit = self._check_watch(self._task(task_id), now)
        if hit:
            self._update(task_id, now, status="done", done_at=now, next_run_at=None)
            return f"Heads up, that's already the case: {hit}"
        self._update(task_id, now, next_run_at=now + timedelta(hours=1))
        until = ("for the rest of today" if period_end.date() == now.date() + timedelta(days=1)
                 and period_end - now < timedelta(days=1) else "for the next week")
        return f"{V.pick(V.ACK_LATER, task_id)} I'll watch it {until} and ping you here " \
               f"the moment it happens."

    def _check_watch(self, task: dict, now: datetime) -> str | None:
        req = Request.from_json(task["request"])
        p = req.params
        pids = [self._brands()[req.brand]] if req.brand else list(self._brands().values())
        if p.get("what") == "buy_box":
            ls = S.listing_status
            with self.db.connect() as cx:
                r = cx.execute(select(ls.c.has_buy_box).where(and_(
                    ls.c.profile_id.in_(pids), ls.c.sku == p.get("sku"))).order_by(
                    ls.c.observed_at.desc()).limit(1)).first()
            if r is None:
                return None
            return (f"{self._target_name(req)} has the Buy Box again, so its ads are "
                    "running." if r[0] else None)
        if p.get("what") == "stock":
            inv = S.inventory
            with self.db.connect() as cx:
                q = cx.execute(select(inv.c.quantity).where(and_(
                    inv.c.profile_id.in_(pids), inv.c.sku == p.get("sku"))).order_by(
                    inv.c.observed_at.desc()).limit(1)).scalar()
            return (f"{self._target_name(req)} is back in stock ({int(q)} units), and its "
                    "ads resume on their own." if q and q > 0 else None)
        metric, val, above = p.get("metric", "spend"), p.get("value"), p.get("above", True)
        if val is None:
            return None
        cur = self._metric_now(pids, metric, p.get("period", "today"), now)
        if cur is None:
            return None
        hit = cur >= val if above else cur <= val
        if not hit:
            return None
        fmt = _inr if metric in ("spend", "sales") else (
            (lambda v: f"{v:.2f}") if metric == "roas" else _pct)
        scope = "today" if p.get("period", "today") == "today" else "this month"
        who = f"{req.brand}'s" if req.brand else "Total"
        return (f"{who} {LABEL.get(metric, metric)} {scope} is {fmt(cur)}, {'past' if above else 'below'} the {fmt(val)} you "
                f"asked me to watch for (as of {now:%H:%M}).")

    def _metric_now(self, pids, metric, period, now) -> float | None:
        h = S.stream_hourly
        start = datetime.combine(now.date().replace(day=1) if period == "month" else now.date(),
                                 V.hm("00:00"))
        with self.db.connect() as cx:
            r = cx.execute(select(func.sum(h.c.cost), func.sum(h.c.sales),
                                  func.sum(h.c.orders)).where(and_(
                h.c.profile_id.in_(pids), h.c.hour >= start, h.c.hour < now))).first()
        cost, sales, orders = (float(x) if x is not None else None for x in r)
        if metric == "spend":
            return cost
        if metric == "sales":
            return sales
        if metric == "orders":
            return orders
        if metric == "acos":
            return cost / sales if cost and sales else None
        if metric == "roas":
            return sales / cost if cost and sales else None
        return None

    # ------------------------------------------------------------- status / cancel
    def _status_text(self, conversation) -> str:
        ts = [t for t in self.tasks(("scheduled", "active"), conversation)]
        if not ts:
            return "Nothing pending from you right now. Anything you'd like me to pick up?"
        lines = []
        for t in ts:
            req = Request.from_json(t["request"])
            recurring = bool(req.schedule and req.schedule.get("every"))
            bits = [f"for {V.first_name(t['requested_by'])}"] if t["requested_by"] else []
            if t["next_run_at"] and t["kind"] in ("report", "goal") and not recurring:
                bits.append(f"next: {W.when_text(t['next_run_at'], t['updated_at'])}")
            lines.append(f"• {t['summary']}" + (f" ({', '.join(bits)})" if bits else ""))
        return "Here's what I'm working on:\n" + "\n".join(lines)

    def _cancel(self, now: datetime, text: str, conversation) -> str:
        ts = self.tasks(("scheduled", "active", "needs_info"), conversation)
        if not ts:
            return "There's nothing running that I could stop. All clear."
        words = {w for w in re.findall(r"[a-z]+", text.lower()) if len(w) > 3} - {
            "stop", "cancel", "that", "this", "sending", "please", "dont", "don't", "need",
            "anymore", "more", "with", "send"}
        def score(t):
            return sum(1 for w in words if w in (t["summary"] + " " + t["kind"]).lower())
        best = max(ts, key=lambda t: (score(t), t["id"]))
        undo = ""
        if best["kind"] in ("pause", "budget_change") and best["status"] == "active":
            undo = " " + self._undo_temporary(now, best)
        self._update(best["id"], now, status="cancelled", next_run_at=None, done_at=now)
        return f"Done, I've stopped: {best['summary'][0].lower() + best['summary'][1:]}.{undo}"

    def _undo_temporary(self, now: datetime, task: dict) -> str:
        req = Request.from_json(task["request"])
        st = task["state"] or {}
        pid = task["profile_id"]
        if task["kind"] == "budget_change":
            back = 0
            for cid, b in (st.get("before") or {}).items():
                outs = self._bulk(now, task["id"], pid, "campaign", [cid], "set_budget",
                                  value=b)
                back += sum(1 for o in outs if o.status == "executed")
            return f"Budgets are back to where they were on {back} campaign{'s' if back != 1 else ''}."
        if task["kind"] == "pause":
            outs = self._bulk(now, task["id"], pid, st.get("entity_type", "campaign"),
                              st.get("ids") or [], "set_state", value="ENABLED")
            n = sum(1 for o in outs if o.status == "executed")
            return f"{self._target_name(req)} ads are running again ({n} switched back on)."
        return ""

    # ------------------------------------------------------------- the worker's side
    def run_due(self, now: datetime) -> list[int]:
        """Called every worker cycle: send scheduled reports, end temporary changes, check
        watches and goals, then the morning plan and end-of-day note."""
        t = S.tasks
        with self.db.connect() as cx:
            due = [dict(r._mapping) for r in cx.execute(select(t).where(and_(
                t.c.status.in_(("scheduled", "active")), t.c.next_run_at.is_not(None),
                t.c.next_run_at <= now)).order_by(t.c.next_run_at))]
        posted = []
        for task in due:
            try:
                msg = self._run(task, now)
            except Exception as e:  # noqa: BLE001 - tell the manager, keep the others going
                msg = (f"I couldn't finish \"{task['summary']}\" ({e}). I'll try again in an "
                       "hour.")
                self._update(task["id"], now, next_run_at=now + timedelta(hours=1))
            if msg:
                mid = self.say(now, msg, task["profile_id"], task["conversation"], task["id"],
                               kind="update")
                if mid:
                    posted.append(mid)
        posted += self.daily_notes(now)
        return posted

    def _run(self, task: dict, now: datetime) -> str | None:
        req = Request.from_json(task["request"])
        k = task["kind"]
        who = V.first_name(task["requested_by"])
        if k == "report":
            s = req.sched()
            body = self.report_text(req, now)
            if s and s.every:
                self._update(task["id"], now, next_run_at=s.next_after(now))
                head = f"{self.describe(req).split(',')[0]}, as promised."
            else:
                self._update(task["id"], now, status="done", done_at=now, next_run_at=None)
                head = f"Hi {who}, here's the {self.describe(req)[0].lower()}{self.describe(req)[1:]} you asked for."
            return f"{head}\n\n{body}"
        if k in ("budget_change", "pause"):
            note = self._undo_temporary(now, task)
            self._update(task["id"], now, status="done", done_at=now, next_run_at=None)
            what = "budget change" if k == "budget_change" else "pause"
            return f"Quick update: the {what} for {self._target_name(req)} has ended. {note}"
        if k == "watch":
            hit = self._check_watch(task, now)
            if hit:
                self._update(task["id"], now, status="done", done_at=now, next_run_at=None)
                return f"{who}, heads up: {hit}" if who else f"Heads up: {hit}"
            if task["ends_at"] and now >= task["ends_at"]:
                self._update(task["id"], now, status="done", done_at=now, next_run_at=None)
                return (f"FYI, I stopped watching \"{task['summary']}\": it didn't happen "
                        f"{'today' if task['ends_at'] - task['created_at'] < timedelta(days=2) else 'this week'}."
                        " Want me to keep an eye on it longer?")
            self._update(task["id"], now, next_run_at=now + timedelta(hours=1))
            return None
        if k == "goal":
            return self._goal_update(task, req, now)
        self._update(task["id"], now, status="done", done_at=now, next_run_at=None)
        return None

    def _goal_update(self, task: dict, req: Request, now: datetime) -> str:
        p = req.params
        pid = task["profile_id"]
        metric, target = p["metric"], float(p["value"])
        days = GOAL_CHECK_DAYS
        cur = self._current(pid, metric, days, now.date())
        start = (task["state"] or {}).get("start_value")
        fmt = (lambda v: f"{v:.2f}") if metric == "roas" else _pct
        better = (lambda a, b: a > b) if metric == "roas" else (lambda a, b: a < b)
        reached = cur is not None and (cur >= target if metric == "roas" else cur <= target)
        ended = task["ends_at"] and now >= task["ends_at"]
        on = self._target_name(req)
        if reached or ended:
            self._update(task["id"], now, status="done", done_at=now, next_run_at=None)
        else:
            self._update(task["id"], now, next_run_at=now + timedelta(days=days))
        trend = ("moving the right way" if cur is not None and start is not None and
                 better(cur, start) else "not moving yet")
        if reached:
            return (f"Good news on {on}: {LABEL[metric]} over the last {days} days is "
                    f"{fmt(cur)}, at or better than the {fmt(target)} goal (it was "
                    f"{fmt(start)} when you asked). I'll keep steering to it as usual.")
        if ended:
            return (f"Two-week check on {on}: {LABEL[metric]} is {fmt(cur)} against the "
                    f"{fmt(target)} goal (started at {fmt(start)}). AdPilot keeps steering to "
                    "it; I'll stop sending these updates unless you want them.")
        return (f"Update on {on}: {LABEL[metric]} over the last {days} days is {fmt(cur)} "
                f"against the {fmt(target)} goal (was {fmt(start)} when you asked), "
                f"{trend}. Next check {W.when_text(now + timedelta(days=days), now)}.")

    # ----- morning plan and end of day
    def _working_day(self, now: datetime) -> bool:
        return str(now.weekday()) in self.s.work_days.split(",")

    def daily_notes(self, now: datetime) -> list[int]:
        if not self._working_day(now):
            return []
        out = []
        start, end = V.hm(self.s.work_start), V.hm(self.s.work_end)
        with self.db.connect() as cx:
            convs = [(None, None)] + [(c.id, c.profile_id) for c in cx.execute(
                select(S.conversations).where(S.conversations.c.daily_notes.is_(True)))]
        for conv, pid in convs:
            tag = f":{conv}" if conv else ""
            if start <= now.time() < end:
                ref = f"plan:{now.date()}{tag}"
                if not self._posted(ref):
                    mid = self.say(now, self.morning_plan(now, conv, pid), pid, conv,
                                   kind="plan", ref=ref)
                    if mid:
                        out.append(mid)
            if now.time() >= end:
                ref = f"eod:{now.date()}{tag}"
                if not self._posted(ref):
                    mid = self.say(now, self.end_of_day(now, conv, pid), pid, conv,
                                   kind="eod", ref=ref)
                    if mid:
                        out.append(mid)
        return out

    def _posted(self, ref: str) -> bool:
        c = S.chat_messages
        with self.db.connect() as cx:
            return cx.execute(select(c.c.id).where(c.c.ref == ref)).first() is not None

    def _alerts_since(self, since: datetime) -> pd.DataFrame:
        a = S.monitor_alerts
        names = {p: n for n, p in self._brands().items()}
        with self.db.connect() as cx:
            df = pd.DataFrame(cx.execute(select(a.c.profile_id, a.c.severity, a.c.title,
                                                a.c.opened_at, a.c.resolved_at).where(
                or_(a.c.opened_at >= since, a.c.resolved_at.is_(None)))).all(),
                columns=["profile_id", "severity", "title", "opened_at", "resolved_at"])
        df["brand"] = df.profile_id.map(names)
        return df

    def _actions_between(self, a: datetime, b: datetime, profile_id: int | None = None) -> int:
        au = S.audit_log
        q = select(func.count()).select_from(au).where(and_(
            au.c.at >= a, au.c.at < b, au.c.status == "executed"))
        if profile_id:
            q = q.where(au.c.profile_id == profile_id)
        with self.db.connect() as cx:
            return int(cx.execute(q).scalar() or 0)

    def morning_plan(self, now: datetime, conversation: str | None = None,
                     profile_id: int | None = None) -> str:
        day_end = datetime.combine(now.date() + timedelta(days=1), V.hm("00:00"))
        ts = self.tasks(("scheduled", "active"), conversation if conversation else "*")
        today = [t for t in ts if t["next_run_at"] and t["next_run_at"] < day_end]
        ongoing = [t for t in ts if t not in today]
        since = datetime.combine(now.date() - timedelta(days=1), V.hm(self.s.work_end))
        al = self._alerts_since(since)
        if profile_id:
            al = al[al.profile_id == profile_id]
        crit = al[(al.resolved_at.isna()) & (al.severity.isin(["critical", "warning"]))]
        new = al[al.opened_at >= since]
        acts = self._actions_between(since, now, profile_id)
        brand = f" ({self._brand_of(profile_id)})" if profile_id else ""
        lines = [f"{V.greeting(now)}, team! Plan for today{brand}:"]
        for t in today:
            r = Request.from_json(t["request"])
            at = "" if r.schedule and r.schedule.get("every") else \
                f" ({W.clock(t['next_run_at'].time())})"
            lines.append(f"• {t['summary']}{at}")
        for t in ongoing[:6]:
            lines.append(f"• Ongoing: {t['summary']}")
        lines.append("• Routine: pacing checks every hour, bids and budgets on every brand, "
                     "search-term clean-up, and watching stock and the Buy Box.")
        overnight = f"Overnight I made {acts} change{'s' if acts != 1 else ''}"
        overnight += (f" and {len(new)} new alert{'s' if len(new) != 1 else ''} came up."
                      if len(new) else ", no new alerts.")
        lines.append("")
        lines.append(overnight)
        if len(crit):
            lines.append("Needs your eyes: " + "; ".join(
                f"{r.brand}: {r.title}" for r in crit.head(4).itertuples()) + ".")
        return "\n".join(lines)

    def end_of_day(self, now: datetime, conversation: str | None = None,
                   profile_id: int | None = None) -> str:
        start = datetime.combine(now.date(), V.hm("00:00"))
        t, c = S.tasks, S.chat_messages
        with self.db.connect() as cx:
            q = select(t).where(and_(t.c.done_at >= start, t.c.status == "done"))
            m = select(func.count()).select_from(c).where(and_(
                c.c.at >= start, c.c.kind == "update", c.c.author == "adpilot"))
            if conversation:
                q, m = q.where(t.c.conversation == conversation), m.where(
                    c.c.conversation == conversation)
            done = [dict(r._mapping) for r in cx.execute(q)]
            sent = int(cx.execute(m).scalar() or 0)
        open_ = self.tasks(("scheduled", "active"), conversation if conversation else "*")
        acts = self._actions_between(start, now, profile_id)
        al = self._alerts_since(start)
        if profile_id:
            al = al[al.profile_id == profile_id]
        crit = al[(al.resolved_at.isna()) & (al.severity.isin(["critical", "warning"]))]
        lines = ["Wrapping up for today. Here's where things stand:"]
        if done:
            lines.append("Done: " + "; ".join(d["summary"] for d in done[:6]) + ".")
        lines.append(f"Routine work: {acts} bid, budget and targeting change"
                     f"{'s' if acts != 1 else ''} across the brands"
                     + (f", and {sent} update{'s' if sent != 1 else ''} sent to you." if sent
                        else "."))
        if open_:
            lines.append("Still on it: " + "; ".join(o["summary"] for o in open_[:6]) + ".")
        if len(crit):
            lines.append("Open issues: " + "; ".join(
                f"{r.brand}: {r.title}" for r in crit.head(4).itertuples()) + ".")
        lines.append("I keep monitoring overnight and will message only if something urgent "
                     "comes up.")
        return "\n".join(lines)
