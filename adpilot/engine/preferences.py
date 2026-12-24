"""Team preferences: what people taught AdPilot not to do.

A preference says "don't make this kind of change here", for example "don't cut bids in
the Kelvora air fryer campaign during sale events". They come from three places:

* undo:    after undoing a change in the team chat, a person chooses "don't do this
           again" for that keyword, campaign, product or the whole brand;
* learned: when people undo the same kind of change in the same campaign twice within
           30 days, AdPilot adds the preference itself and says so in the chat;
* manual:  a person writes one on the Preferences page, like a note to a colleague.

The engine checks every proposal against the account's active preferences and skips
the ones that match, logging which preference stopped it. Undoing AdPilot's own earlier
cut (a restore after an incident) is never blocked.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import and_, select, update
from sqlalchemy.engine import Engine

from adpilot.store import schema as S

CHANGES = {  # change kind -> how people read it
    "bid_down": "cut bids", "bid_up": "raise bids", "budget_down": "cut budgets",
    "budget_up": "raise budgets", "pause": "pause ads or keywords",
    "negative": "add negatives", "new_keyword": "add new keywords or targets",
    "placement": "change placement adjustments", "any": "change anything",
}
SCOPES = {"brand": "the whole brand", "campaign": "campaign", "sku": "product",
          "entity": "keyword"}
DURING = {"always": "always", "sale_events": "during sale events", "dates": "between dates"}
LEARN_AFTER = 2  # undos of the same kind of change in one campaign ...
LEARN_WINDOW = timedelta(days=30)  # ... within this window


@dataclass
class Preference:
    id: int
    profile_id: int
    scope: str
    scope_id: str | None
    scope_label: str | None
    change: str
    during: str
    start_date: date | None
    end_date: date | None
    note: str | None
    source: str
    created_by: str
    created_at: datetime

    def describe(self) -> str:
        where = ("anywhere in this brand" if self.scope == "brand"
                 else f"for {self.scope_label or self.scope_id}")
        when = ""
        if self.during == "sale_events":
            when = " during sale events"
        elif self.during == "dates":
            when = f" from {self.start_date:%d %b} to {self.end_date:%d %b %Y}"
        return f"Don't {CHANGES.get(self.change, self.change)} {where}{when}"

    def applies_on(self, day: date) -> bool:
        if self.during == "sale_events":
            from adpilot.sales_calendar import event_on
            return event_on(day) is not None
        if self.during == "dates":
            return bool(self.start_date and self.end_date
                        and self.start_date <= day <= self.end_date)
        return True


def change_kind(action: str, current, proposed) -> str:
    """What kind of change a decision or audit row is, in preference terms."""
    def num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None
    if action in ("set_bid", "set_budget"):
        cur, new = num(current), num(proposed)
        base = "bid" if action == "set_bid" else "budget"
        if cur is None or new is None:
            return "any"
        return f"{base}_{'up' if new > cur else 'down'}"
    if action == "set_state":
        return "pause" if str(proposed).upper() == "PAUSED" else "any"
    return {"create_negative": "negative", "create_keyword": "new_keyword",
            "create_negative_target": "negative", "create_target": "new_keyword",
            "set_placement_top": "placement"}.get(action, "any")


def load(db: Engine, profile_id: int | None = None, active: bool = True) -> list[Preference]:
    t = S.preferences
    q = select(t)
    if active:
        q = q.where(t.c.active.is_(True))
    if profile_id is not None:
        q = q.where(t.c.profile_id == profile_id)
    with db.connect() as cx:
        rows = cx.execute(q.order_by(t.c.id)).all()
    return [Preference(**{k: r._mapping[k] for k in Preference.__dataclass_fields__})
            for r in rows]


def add(db: Engine, profile_id: int, scope: str, scope_id: str | None, change: str,
        created_by: str, now: datetime, *, scope_label: str | None = None,
        during: str = "always", start_date: date | None = None,
        end_date: date | None = None, note: str | None = None, source: str = "manual",
        source_audit_id: int | None = None) -> int:
    if scope not in SCOPES or change not in CHANGES or during not in DURING:
        raise ValueError("unknown scope, change or period")
    if scope != "brand" and not scope_id:
        raise ValueError(f"a {SCOPES[scope]} preference needs one picked")
    if during == "dates" and not (start_date and end_date and start_date <= end_date):
        raise ValueError("pick a start and an end date")
    with db.begin() as cx:
        return cx.execute(S.preferences.insert().values(
            profile_id=profile_id, scope=scope, scope_id=None if scope == "brand" else
            str(scope_id), scope_label=scope_label, change=change, during=during,
            start_date=start_date if during == "dates" else None,
            end_date=end_date if during == "dates" else None, note=(note or "").strip() or None,
            source=source, source_audit_id=source_audit_id, created_by=created_by,
            created_at=now, active=True).returning(S.preferences.c.id)).scalar()


def remove(db: Engine, pref_id: int) -> None:
    with db.begin() as cx:
        cx.execute(update(S.preferences).where(S.preferences.c.id == pref_id).values(
            active=False))


def campaign_skus(db: Engine, profile_id: int) -> dict[str, set[str]]:
    """Campaign id -> SKUs it advertises (from its product ads)."""
    e = S.entities
    with db.connect() as cx:
        rows = cx.execute(select(e.c.campaign_id, e.c.name).where(and_(
            e.c.profile_id == profile_id, e.c.entity_type == "productAd"))).all()
    out: dict[str, set[str]] = {}
    for cid, sku in rows:
        out.setdefault(str(cid), set()).add(sku)
    return out


def matching(prefs: list[Preference], d, day: date,
             skus: dict[str, set[str]]) -> Preference | None:
    """The first preference that rules out decision ``d`` on ``day``, if any."""
    kind = (getattr(d, "evidence", None) or {}).get("kind") or ""
    if kind.endswith(("_restore", "_rise")) or kind == "restock":
        return None  # putting back what AdPilot itself changed is always allowed
    change = change_kind(d.action, d.current_value, d.proposed_value)
    cid = str(d.campaign_id) if d.campaign_id else None
    for p in prefs:
        if p.change not in ("any", change) or not p.applies_on(day):
            continue
        if p.scope == "brand" \
                or (p.scope == "campaign" and cid == p.scope_id) \
                or (p.scope == "entity" and str(d.entity_id) == p.scope_id) \
                or (p.scope == "sku" and cid and p.scope_id in skus.get(cid, ())) \
                or (p.scope == "sku" and d.entity_type == "productAd"
                    and getattr(d, "label", None) == p.scope_id):
            return p
    return None


def respect(ds: list, db: Engine, profile_id: int, now: datetime) -> list:
    """Skip proposals a team preference rules out, saying which one."""
    prefs = load(db, profile_id)
    if not prefs:
        return ds
    skus = campaign_skus(db, profile_id) if any(p.scope == "sku" for p in prefs) else {}
    for d in ds:
        if d.status != "proposed":
            continue
        p = matching(prefs, d, now.date(), skus)
        if p is not None:
            d.status = "skipped"
            d.skip_reason = (f"Team preference: {p.describe()}"
                             + (f" ({p.note})" if p.note else "")
                             + f", set by {p.created_by.removeprefix('user:')} on "
                               f"{p.created_at:%d %b}.")
    return ds


def learn_from_undos(db: Engine, profile_id: int, now: datetime) -> list[Preference]:
    """When people keep undoing the same kind of change in one campaign, stop making it.
    Returns the preferences it added."""
    a = S.audit_log
    with db.connect() as cx:
        undos = cx.execute(select(a.c.reverts_audit_id).where(and_(
            a.c.profile_id == profile_id, a.c.action.like("revert:%"),
            a.c.actor != "agent", a.c.at >= now - LEARN_WINDOW))).scalars().all()
        orig = cx.execute(select(a.c.id, a.c.action, a.c.before, a.c.after, a.c.campaign_id)
                          .where(a.c.id.in_([u for u in undos if u]))).all() if undos else []
    counts: dict[tuple[str, str], int] = {}
    for _, act, before, after, cid in orig:
        if not cid:
            continue
        k = (str(cid), change_kind(act, before, after))
        if k[1] != "any":
            counts[k] = counts.get(k, 0) + 1
    have = {(p.scope_id, p.change) for p in load(db, profile_id)
            if p.scope == "campaign"} | {(None, p.change) for p in load(db, profile_id)
                                          if p.scope == "brand"}
    names = dict(select_names(db, profile_id))
    added = []
    for (cid, change), n in counts.items():
        if n < LEARN_AFTER or (cid, change) in have or (None, change) in have:
            continue
        pid = add(db, profile_id, "campaign", cid, change, "adpilot", now,
                  scope_label=names.get(cid, cid), source="learned",
                  note=f"learned: people undid {n} of these in 30 days")
        added += [p for p in load(db, profile_id) if p.id == pid]
    return added


def select_names(db: Engine, profile_id: int):
    e = S.entities
    with db.connect() as cx:
        return cx.execute(select(e.c.entity_id, e.c.name).where(and_(
            e.c.profile_id == profile_id, e.c.entity_type == "campaign"))).all()


__all__ = ["CHANGES", "DURING", "SCOPES", "Preference", "add", "change_kind",
           "learn_from_undos", "load", "matching", "remove", "respect"]
