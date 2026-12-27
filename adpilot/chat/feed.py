"""The internal team chat (instead of Slack or Teams for now).

AdPilot posts here on its own:

* after every cycle in which it acted: one message per brand listing each change, with
  a one-tap revert for every executed change;
* when a monitor opens an alert, and again when it clears;
* a morning brief per brand, once a day after ``BRIEF_HOUR``.

People ask questions in plain English (answered by the analyst, with figures from the
data) and revert changes. A revert goes through the executor, so it is sent to Amazon,
written to the audit log and acknowledged in the chat.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import and_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Engine

from adpilot.store import schema as S

BRIEF_HOUR = 9
MAX_LINES = 60  # a cycle with more changes shows the first 60 and a count of the rest


def _money(v) -> str:
    try:
        return f"₹{float(v):,.2f}"
    except (TypeError, ValueError):
        return str(v)


def _what(r: dict) -> str:
    act, b, a, lab = r["action"].removeprefix("revert:"), r["before"], r["after"], r["label"]
    lab = lab or f"{r['entity_type']} {r['entity_id']}"
    if act == "set_bid":
        return f"Bid on {lab} from {_money(b)} to {_money(a)}"
    if act == "set_budget":
        return f"Daily budget of {lab} from {_money(b)} to {_money(a)}"
    if act == "set_placement_top":
        return f"Top-of-search boost on {lab} from {b}% to {a}%"
    if act == "set_state":
        return f"{lab}: {str(b).lower()} to {str(a).lower()}"
    if act == "create_keyword":
        return f"New keyword {lab}"
    if act == "create_negative":
        return f"Blocked search term {lab}"
    if act == "create_target":
        return f"New product target {lab}"
    if act == "create_negative_target":
        return f"Blocked product page {lab}"
    if act == "set_daypart_schedule":
        return f"Hour-of-day bid schedule for {lab}"
    return f"{act} on {lab}"


def describe(r: dict) -> str:
    """One chat line for an audit row."""
    line = _what(r)
    if r["status"] == "shadow":
        return f"Would do: {line}. {(r.get('reason') or '').strip()}".strip()
    if r["status"] == "blocked":
        return f"Blocked: {line}. {r['block_reason']}"
    if r["status"] == "failed":
        return f"Failed: {line}. {r['block_reason'] or 'Amazon returned an error'}"
    why = (r.get("reason") or "").strip()
    return f"{line}. {why}" if why else line


class TeamChat:
    def __init__(self, db: Engine, settings=None, api=None, analyst=None, writer=None,
                 refresh=None):
        """``api`` and ``refresh`` are only needed for reverts (see Executor)."""
        self.db, self.s, self.api, self.refresh = db, settings, api, refresh
        self._analyst, self._writer = analyst, writer

    # ------------------------------------------------------------ storage
    def post(self, at: datetime, profile_id: int | None, author: str, kind: str, text: str,
             items: list | None = None, ref: str | None = None,
             conversation: str | None = None, task_id: int | None = None) -> int | None:
        """Add a message. A message with a ``ref`` already posted is not posted again.
        ``conversation``: None is the in-app team chat; "teams:<id>" a Teams chat."""
        c = S.chat_messages
        vals = {"at": at, "profile_id": profile_id, "author": author, "kind": kind,
                "text": text, "items": items, "ref": ref, "conversation": conversation,
                "task_id": task_id}
        with self.db.begin() as cx:
            if self.db.dialect.name == "postgresql":
                q = pg_insert(c).values(**vals).on_conflict_do_nothing(
                    constraint="uq_chat_ref").returning(c.c.id)
                return cx.execute(q).scalar()
            if ref and cx.execute(select(c.c.id).where(c.c.ref == ref)).first():
                return None
            return cx.execute(c.insert().values(**vals).returning(c.c.id)).scalar()

    def messages(self, profile_ids: list[int] | None = None, limit: int = 200,
                 since: datetime | None = None, conversation: str | None = None
                 ) -> list[dict]:
        """Oldest first. Agency-wide messages (no brand) are always included. By default
        the in-app team chat; pass a conversation for another (e.g. a Teams chat)."""
        c = S.chat_messages
        q = select(c).where(c.c.conversation.is_(None) if conversation is None
                            else c.c.conversation == conversation)
        if profile_ids:
            q = q.where(c.c.profile_id.in_(profile_ids) | c.c.profile_id.is_(None))
        if since:
            q = q.where(c.c.at >= since)
        with self.db.connect() as cx:
            rows = [dict(r._mapping) for r in cx.execute(q.order_by(c.c.id.desc()).limit(limit))]
        return rows[::-1]

    # ----------------------------------------------------- AdPilot's posts
    def post_actions(self, now: datetime, outcomes) -> list[int]:
        """One message per brand for what this cycle executed, blocked or failed."""
        ids = [o.audit_id for o in outcomes if o.audit_id]
        waiting: dict[int, int] = {}
        for o in outcomes:
            if o.status == "deferred":
                waiting[o.profile_id] = waiting.get(o.profile_id, 0) + 1
        if not ids:
            return []
        a = S.audit_log
        with self.db.connect() as cx:
            rows = [dict(r._mapping) for r in cx.execute(
                select(a).where(a.c.id.in_(ids)).order_by(a.c.id))]
        by_pid: dict[int, list[dict]] = {}
        for r in rows:
            by_pid.setdefault(r["profile_id"], []).append(r)
        posted = []
        for pid, rs in by_pid.items():
            n = {s: sum(r["status"] == s for r in rs)
                 for s in ("executed", "blocked", "failed", "shadow")}
            if n["shadow"]:
                s = "s" if n["shadow"] != 1 else ""
                parts = [(f"{n['shadow']} change{s} it would have made "
                          "(shadow mode: nothing was sent to Amazon)")]
            else:
                parts = [f"{n['executed']} change{'s' if n['executed'] != 1 else ''}"]
            if n["blocked"]:
                parts.append(f"{n['blocked']} blocked by your hard limits")
            if n["failed"]:
                parts.append(f"{n['failed']} failed")
            items = [{"audit_id": r["id"], "status": r["status"], "line": describe(r)}
                     for r in rs[:MAX_LINES]]
            more = len(rs) - len(items)
            verb = "AdPilot found" if n["shadow"] else "AdPilot made"
            text = f"{verb} {', '.join(parts)} at {now:%H:%M}."
            if more > 0:
                text += f" The audit log has the other {more}."
            if waiting.get(pid):
                text += (f" {waiting[pid]} more wait for tomorrow: the daily cap on changes "
                         f"is reached.")
            mid = self.post(now, pid, "adpilot", "actions", text, items,
                            ref=f"actions:{pid}:{now.isoformat()}")
            if mid:
                posted.append(mid)
        return posted

    def post_alerts(self, now: datetime) -> list[int]:
        """Post newly opened monitor alerts, and a note when one clears."""
        m = S.monitor_alerts
        since = now - timedelta(days=2)
        with self.db.connect() as cx:
            rows = [dict(r._mapping) for r in cx.execute(select(m).where(
                (m.c.opened_at >= since) | (m.c.resolved_at >= since)))]
        posted = []
        for r in rows:
            sev = {"critical": "Urgent", "warning": "Heads up"}.get(r["severity"], "FYI")
            mid = self.post(r["opened_at"], r["profile_id"], "adpilot", "alert",
                            f"{sev}: {r['title']}. {r['message']}", ref=f"alert:{r['id']}")
            if mid:
                posted.append(mid)
            if r["resolved_at"]:
                mid = self.post(r["resolved_at"], r["profile_id"], "adpilot", "alert",
                                f"Cleared: {r['title']}. Back to normal.",
                                ref=f"alert-cleared:{r['id']}")
                if mid:
                    posted.append(mid)
        return posted

    def post_briefs(self, now: datetime) -> list[int]:
        """The morning brief for each brand, once a day after BRIEF_HOUR."""
        if now.hour < BRIEF_HOUR:
            return []
        from adpilot.ai.writer import Writer
        w = self._writer or Writer(self.s, db=self.db)
        day = now.date() - timedelta(days=1)
        with self.db.connect() as cx:
            pids = [r[0] for r in cx.execute(select(S.accounts.c.profile_id))]
            done = {r[0] for r in cx.execute(select(S.chat_messages.c.ref).where(
                S.chat_messages.c.ref.in_([f"brief:{p}:{day}" for p in pids])))}
        posted = []
        for pid in pids:
            if f"brief:{pid}:{day}" in done:
                continue
            b = w.daily_brief(self.db, pid, day)
            mid = self.post(now, pid, "adpilot", "brief", "Morning brief. " + b["text"],
                            ref=f"brief:{pid}:{day}")
            if mid:
                posted.append(mid)
        return posted

    def after_cycle(self, now: datetime, outcomes) -> list[int]:
        """Everything AdPilot posts after a worker cycle."""
        return self.post_actions(now, outcomes) + self.post_alerts(now) + self.post_briefs(now)

    # ------------------------------------------------------ people's posts
    def ask(self, now: datetime, profile_id: int | None, user: str, question: str,
            brand: str | None = None) -> str:
        from adpilot.ai.analyst import Analyst
        self.post(now, profile_id, f"user:{user}", "question", question)
        an = self._analyst or Analyst(self.db, self.s)
        history = [("user" if m["author"].startswith("user:") else "assistant", m["text"])
                   for m in self.messages([profile_id] if profile_id else None, limit=12)
                   if m["kind"] in ("question", "answer")][:-1]
        q = question
        if brand and brand.lower() not in question.lower():
            q = f"{question} (brand: {brand})"
        try:
            text = an.ask(q, history, profile_id).text
        except Exception as e:  # noqa: BLE001 - the chat must answer something
            text = f"Sorry, I couldn't answer that: {e}"
        self.post(now, profile_id, "adpilot", "answer", text)
        return text

    def revert(self, now: datetime, audit_id: int, user: str) -> str:
        """One-tap revert from the chat."""
        from adpilot.execute.executor import Executor
        a = S.audit_log
        with self.db.connect() as cx:
            r = cx.execute(select(a).where(a.c.id == audit_id)).one()._mapping
            r = dict(r)
        ex = Executor(self.db, self.api, refresh=self.refresh)
        try:
            ex.revert(audit_id, now, actor=f"user:{user}")
        except (ValueError, RuntimeError) as e:
            text = f"Couldn't revert: {e}"
            self.post(now, r["profile_id"], "adpilot", "revert", text)
            return text
        text = (f"{user} reverted: {_what(r)}. It's back to the previous value, and "
                f"AdPilot will leave it alone for 7 days. To make it permanent, choose "
                f"\"Don't do this again\" next to the change.")
        self.post(now, r["profile_id"], "adpilot", "revert", text,
                  [{"audit_id": audit_id, "status": "reverted", "line": _what(r)}])
        from adpilot.engine import preferences as PREF
        for p in PREF.learn_from_undos(self.db, r["profile_id"], now):
            self.post(now, r["profile_id"], "adpilot", "preference", (
                f"I've noticed the team keeps undoing this. From now on: {p.describe()}. "
                f"You can remove this under Settings > Preferences."))
        return text

    def remember(self, now: datetime, audit_id: int, user: str, scope: str,
                 during: str = "always", note: str | None = None) -> str:
        """\"Don't do this again\" on a change: a standing preference from an undo."""
        from adpilot.engine import preferences as PREF
        a = S.audit_log
        with self.db.connect() as cx:
            r = dict(cx.execute(select(a).where(a.c.id == audit_id)).one()._mapping)
        pid, cid = r["profile_id"], r["campaign_id"]
        names = dict(PREF.select_names(self.db, pid))
        if scope == "entity":
            sid, label = r["entity_id"], r["label"] or r["entity_id"]
        elif scope == "campaign":
            sid, label = cid, names.get(str(cid), cid)
        elif scope == "sku":
            skus = sorted(PREF.campaign_skus(self.db, pid).get(str(cid), []))
            if r["entity_type"] == "productAd":
                skus = [r["label"]] if r["label"] else skus
            sid = label = skus[0] if skus else None
        else:
            sid, label = None, None
        if scope != "brand" and not sid:
            scope, sid, label = "campaign", cid, names.get(str(cid), cid)
        change = PREF.change_kind(r["action"], r["before"], r["after"])
        PREF.add(self.db, pid, scope, sid, change, f"user:{user}", now, scope_label=label,
                 during=during, note=note, source="undo", source_audit_id=audit_id)
        p = PREF.load(self.db, pid)[-1]
        text = f"Got it, {user}. From now on: {p.describe()}" + (
            f" ({p.note})." if p.note else ".")
        self.post(now, pid, "adpilot", "preference", text)
        return text

    def reverted_ids(self, audit_ids: list[int]) -> set[int]:
        a = S.audit_log
        if not audit_ids:
            return set()
        with self.db.connect() as cx:
            return {r[0] for r in cx.execute(select(a.c.id).where(and_(
                a.c.id.in_(audit_ids), a.c.status == "reverted")))}
