"""Words around the numbers: action explanations and the daily brief.

Decisions and every figure come from code. Claude (when enabled) only rewrites the
explanation text and writes the brief, and a rewrite is kept only if it still contains
every number from the template, so the model can never change a figure. Offline, the
templates are used as they are.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta

from sqlalchemy import and_, func, select
from sqlalchemy.engine import Engine

from adpilot.config import Settings, get_settings
from adpilot.store import schema as S

_NUM = re.compile(r"₹?\d[\d,]*(?:\.\d+)?%?x?")


def numbers(text: str) -> set[str]:
    return {m.group(0).rstrip(".,") for m in _NUM.finditer(text or "")}


def keeps_numbers(original: str, rewrite: str) -> bool:
    return bool(rewrite) and numbers(original) <= numbers(rewrite)


class Writer:
    def __init__(self, settings: Settings | None = None, client=None, db=None):
        """``db``: needed to send anything (the gateway checks and logs each call)."""
        self.s = settings or get_settings()
        self._client = client
        self.db = db

    @property
    def enabled(self) -> bool:
        return (self.s.ai_enabled or self._client is not None) and self.db is not None

    def _client_or_new(self):
        if self._client is None:
            from adpilot.ai.gateway import new_client
            self._client = new_client(self.s)  # API key, or the `ant auth login` profile
        return self._client

    def _json_call(self, system: str, payload: dict, schema: dict, profile_id: int,
                   purpose: str = "writer") -> dict | None:
        from adpilot.ai import gateway
        try:
            r = self._json_send(system, payload, schema, profile_id, purpose)
        except gateway.Blocked:
            return None
        if r.stop_reason == "refusal":
            return None
        text = next((b.text for b in r.content if b.type == "text"), "")
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return None

    def _json_send(self, system, payload, schema, profile_id, purpose):
        from adpilot.ai import gateway
        return gateway.call(
            self.db, self._client_or_new(), profile_id=profile_id, purpose=purpose,
            model=self.s.ai_model, max_tokens=16000, system=system,
            messages=[{"role": "user", "content": json.dumps(payload, default=str)}],
            output_config={"effort": "low", "format": {"type": "json_schema",
                                                        "schema": schema}},
            betas=["server-side-fallback-2026-07-01"], fallbacks="default")

    def polish(self, decisions: list) -> int:
        """Rewrite explanations in plain English (Claude mode). Returns how many changed."""
        todo = [d for d in decisions if d.status == "proposed" and d.explanation]
        if not self.enabled or not todo:
            return 0
        n = 0
        for pid in sorted({d.profile_id for d in todo}):  # one brand per model call
            n += self._polish_brand(pid, [d for d in todo if d.profile_id == pid])
        return n

    def _polish_brand(self, pid: int, todo: list) -> int:
        items = [{"id": i, "text": d.explanation} for i, d in enumerate(todo[:50])]
        out = self._json_call(
            "Rewrite each explanation of an automatic Amazon ads change so a brand manager "
            "understands it at a glance: one or two short sentences, the action first, then "
            "why. Keep every number exactly as written (same digits, ₹ and % signs); add "
            "no new numbers or claims.",
            {"explanations": items},
            {"type": "object", "additionalProperties": False, "required": ["items"],
             "properties": {"items": {"type": "array", "items": {
                 "type": "object", "additionalProperties": False, "required": ["id", "text"],
                 "properties": {"id": {"type": "integer"}, "text": {"type": "string"}}}}}},
            pid, "explanations")
        n = 0
        for it in (out or {}).get("items", []):
            i = it.get("id")
            if isinstance(i, int) and 0 <= i < len(items) and keeps_numbers(
                    items[i]["text"], it.get("text", "")):
                todo[i].explanation = it["text"].strip()
                n += 1
        return n

    # --------------------------------------------------------------- brief
    def daily_brief(self, db: Engine, profile_id: int, day: date) -> dict:
        """Yesterday in numbers, what AdPilot did, and what needs attention."""
        facts = brief_facts(db, profile_id, day)
        text = template_brief(facts)
        if self.enabled:
            out = self._json_call(
                "Write a short morning brief for a brand's ad team from these facts: three "
                "to five bullet points, most important first, plain English. Use only the "
                "numbers given, exactly as written.",
                {"facts": facts, "draft": text},
                {"type": "object", "additionalProperties": False, "required": ["brief"],
                 "properties": {"brief": {"type": "string"}}}, profile_id, "morning brief")
            if out and keeps_numbers(_key_numbers(text), out.get("brief", "")):
                text = out["brief"]
        return {"facts": facts, "text": text}


def brief_facts(db: Engine, profile_id: int, day: date) -> dict:
    from adpilot.ai.tools import Tools
    t = Tools(db)
    name = t._acc.set_index("profile_id").loc[profile_id, "name"]
    k = t.compare(day, day, "previous", name)
    d = S.decisions
    start = datetime.combine(day, datetime.min.time())
    end = start + timedelta(days=1)
    with db.connect() as cx:
        counts = dict(cx.execute(select(d.c.status, func.count()).where(and_(
            d.c.profile_id == profile_id, d.c.updated_at >= start, d.c.updated_at < end,
            d.c.status.in_(["executed", "blocked", "reverted"]))).group_by(d.c.status)).all())
    alerts = t.alerts(name)["alerts"]
    return {"brand": name, "day": day.isoformat(), "kpis": k["current"],
            "day_before": k["reference"], "change_pct": k["change_pct"],
            "actions": counts, "open_alerts": [f"{a['title']}: {a['message']}"
                                               for a in alerts][:5]}


def _fmt_inr(v):
    return "n/a" if v is None else f"₹{v:,.0f}"


def template_brief(f: dict) -> str:
    k, ch = f["kpis"], f["change_pct"]

    def delta(m):
        return f" ({ch[m]:+.0%} on the day before)" if m in ch else ""
    acos = f"{k['acos'] * 100:.1f}%" if k.get("acos") is not None else "n/a"
    day = f["day"]
    try:
        from datetime import date as _date
        day = f"{_date.fromisoformat(str(day)):%d %b}"
    except ValueError:
        pass
    head = (f"{f['brand']}, {day}: spend {_fmt_inr(k.get('spend'))}{delta('spend')}, "
            f"ad sales {_fmt_inr(k.get('ad_sales'))}{delta('ad_sales')}, ACoS {acos}. "
            "Late orders are still arriving for that day, so its sales will rise a little.")
    lines = [head]
    a = f["actions"]
    if a:
        n = a.get("executed", 0) + a.get("reverted", 0)
        extra = []
        if a.get("reverted"):
            extra.append(f"people reverted {a['reverted']}")
        if a.get("blocked"):
            extra.append(f"hard limits blocked {a['blocked']} more")
        lines.append(f"AdPilot made {n} change{'s' * (n != 1)}"
                     + (f" ({', '.join(extra)})" if extra else "") + ".")
    else:
        lines.append("AdPilot made no changes.")
    if f["open_alerts"]:
        lines.append("Needs attention: " + " | ".join(f["open_alerts"][:3]))
    return "\n".join(lines)


def _key_numbers(text: str) -> str:
    return text.splitlines()[0] if text else ""
