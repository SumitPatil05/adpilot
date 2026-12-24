"""Impact tracking: did AdPilot's changes work?

For every executed change, compare the entity's KPIs over equal windows before and
after it, from the hourly Marketing Stream (so results show within a day, not after
reports settle). Windows are whole days when at least a day has passed; before that,
the same clock hours a day earlier, so hour-of-day patterns don't fake an effect.
Sales take up to three days to be reported, so a change is judged only on hours that
have settled: the first verdicts come about four days after a change.

Also tracked: how often people undo AdPilot (revert rate) and how often they change a
value AdPilot set (edit rate), and the weekly impact report for each brand.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pandas as pd
from sqlalchemy import and_, func, select
from sqlalchemy.engine import Engine

from adpilot.store import schema as S

MAX_WINDOW = timedelta(days=7)
SETTLE = timedelta(hours=73)  # late conversions arrive up to 72 h after the click
MIN_CLICKS = 20  # below this in either window the verdict is "too early"
MEASURED = ("set_bid", "set_budget", "set_placement_top", "set_state", "create_keyword",
            "create_negative", "create_target", "create_negative_target")


def windows(at: datetime, now: datetime) -> tuple[tuple, tuple] | None:
    """(before, after) as (start, end) pairs, equal length, or None if nothing yet.
    The after window only counts hours whose sales have settled (``SETTLE``), so a
    change is never judged on sales that haven't been reported yet."""
    span = min(now - SETTLE - at, MAX_WINDOW)
    if span < timedelta(hours=1):
        return None
    if span >= timedelta(days=1):
        span = timedelta(days=span.days)
        return (at - span, at), (at, at + span)
    return (at - timedelta(days=1), at - timedelta(days=1) + span), (at, at + span)


def _kpis(cx, pid: int, col, ids: list[str], start: datetime, end: datetime) -> dict:
    h = S.stream_hourly
    r = cx.execute(select(func.coalesce(func.sum(h.c.impressions), 0),
                          func.coalesce(func.sum(h.c.clicks), 0),
                          func.coalesce(func.sum(h.c.cost), 0),
                          func.coalesce(func.sum(h.c.orders), 0),
                          func.coalesce(func.sum(h.c.sales), 0)).where(and_(
        h.c.profile_id == pid, col.in_(ids), h.c.hour >= start, h.c.hour < end))).one()
    imp, clk, cost, orders, sales = (float(x) for x in r)
    return {"impressions": imp, "clicks": clk, "spend": cost, "orders": orders,
            "sales": sales, "acos": cost / sales if sales else None,
            "roas": sales / cost if cost else None, "cpc": cost / clk if clk else None}


def _daily_kpis(cx, pid: int, entity: str, ids: list[str], start: date, end: date) -> dict:
    """Same KPIs from daily reports, for windows before the hourly stream began."""
    f = S.fact_placement_daily if entity == "campaign" else S.fact_target_daily
    col = f.c.campaign_id if entity == "campaign" else f.c.target_id
    r = cx.execute(select(func.coalesce(func.sum(f.c.impressions), 0),
                          func.coalesce(func.sum(f.c.clicks), 0),
                          func.coalesce(func.sum(f.c.cost), 0),
                          func.coalesce(func.sum(f.c.orders), 0),
                          func.coalesce(func.sum(f.c.sales), 0)).where(and_(
        f.c.profile_id == pid, col.in_(ids), f.c.date >= start, f.c.date < end))).one()
    imp, clk, cost, orders, sales = (float(x) for x in r)
    return {"impressions": imp, "clicks": clk, "spend": cost, "orders": orders,
            "sales": sales, "acos": cost / sales if sales else None,
            "roas": sales / cost if cost else None, "cpc": cost / clk if clk else None}


def _search_term_spend(cx, pid: int, campaign_id: str, term: str, start: date,
                       end: date) -> tuple[float, float]:
    f = S.fact_search_term_daily
    r = cx.execute(select(func.coalesce(func.sum(f.c.cost), 0),
                          func.coalesce(func.sum(f.c.sales), 0)).where(and_(
        f.c.profile_id == pid, f.c.campaign_id == str(campaign_id), f.c.search_term == term,
        f.c.date >= start, f.c.date < end))).one()
    return float(r[0]), float(r[1])


def _verdict(r: dict, b: dict, a: dict) -> str:
    act = r["action"]
    if act in ("create_negative", "create_negative_target"):
        return "helped" if r.get("blocked_spend_per_day", 0) > 0 else "neutral"
    if act in ("create_keyword", "create_target"):
        if a["clicks"] < MIN_CLICKS:
            return "too early"
        return "helped" if a["orders"] > 0 else "hurt"
    if min(b["clicks"], a["clicks"]) < MIN_CLICKS:
        return "too early"
    try:
        up = float(r["after"]) > float(r["before"])
    except (TypeError, ValueError):
        up = str(r["after"]).upper() == "ENABLED"
    ba, aa = b["acos"], a["acos"]
    if not up:  # a cut aims at efficiency: ACoS should fall without losing most sales
        if ba is None or aa is None:
            return "helped" if a["spend"] < b["spend"] and a["sales"] >= 0.5 * b["sales"] \
                else "neutral"
        if aa < ba * 0.95 and a["sales"] >= 0.5 * b["sales"]:
            return "helped"
        return "hurt" if aa > ba * 1.05 else "neutral"
    # a raise aims at growth: sales should rise without ACoS running away
    if a["sales"] > b["sales"] * 1.05 and (aa is None or ba is None or aa <= ba * 1.25):
        return "helped"
    return "hurt" if a["sales"] < b["sales"] * 0.95 else "neutral"


def action_impact(db: Engine, now: datetime, profile_ids: list[int] | None = None,
                  start: datetime | None = None, end: datetime | None = None) -> pd.DataFrame:
    """One row per executed (or later reverted) change with before/after KPIs."""
    a = S.audit_log
    q = select(a).where(a.c.action.in_(MEASURED), a.c.status.in_(["executed", "reverted"]),
                        a.c.actor == "agent")
    if profile_ids:
        q = q.where(a.c.profile_id.in_(profile_ids))
    if start:
        q = q.where(a.c.at >= start)
    if end:
        q = q.where(a.c.at < end)
    out = []
    h = S.stream_hourly
    with db.connect() as cx:
        audit = [dict(x._mapping) for x in cx.execute(q.order_by(a.c.id))]
        dids = [r["decision_id"] for r in audit if r["decision_id"]]
        modules = dict(cx.execute(select(S.decisions.c.id, S.decisions.c.module).where(
            S.decisions.c.id.in_(dids))).all()) if dids else {}
        first_hour = {p: h for p, h in cx.execute(select(
            S.stream_hourly.c.profile_id, func.min(S.stream_hourly.c.hour)).group_by(
            S.stream_hourly.c.profile_id))}
        for r in audit:
            w = windows(r["at"], now)
            row = {k: r[k] for k in ("id", "at", "profile_id", "label", "action", "before",
                                      "after", "status", "trigger")}
            row["module"] = modules.get(r["decision_id"], "")
            if w is None:
                out.append({**row, "verdict": "too early"})
                continue
            (bs, be), (as_, ae) = w
            if r["action"] in ("create_negative", "create_negative_target"):
                term = (r["label"] or "").split("'")[1] if "'" in (r["label"] or "") else \
                    r["label"]
                if r["action"] == "create_negative_target":
                    term = str((r["after"] or {}).get("expression", [{}])[0].get(
                        "value", term)).lower()
                d0 = r["at"].date()
                cost_b, sales_b = _search_term_spend(cx, r["profile_id"], r["campaign_id"],
                                                     term, d0 - timedelta(days=14), d0)
                row.update(blocked_spend_per_day=round(cost_b / 14, 2),
                           blocked_sales_per_day=round(sales_b / 14, 2),
                           window_days=round((ae - as_) / timedelta(days=1), 2))
                row["verdict"] = _verdict(r, {}, {})
                out.append(row)
                continue
            if r["entity_type"] == "campaign":
                col, ids = h.c.campaign_id, [str(r["campaign_id"] or r["entity_id"])]
            elif r["action"] == "create_keyword":
                col, ids = h.c.target_id, [str((r["after"] or {}).get("keywordId"))]
            elif r["action"] == "create_target":
                col, ids = h.c.target_id, [str((r["after"] or {}).get("targetId"))]
            else:
                col, ids = h.c.target_id, [str(r["entity_id"])]
            fh = first_hour.get(r["profile_id"])
            if fh is not None and fh <= bs:
                b = _kpis(cx, r["profile_id"], col, ids, bs, be)
            elif ae - as_ >= timedelta(days=1):  # stream began later: use daily reports
                n = (ae - as_).days
                d0 = r["at"].date()
                b = _daily_kpis(cx, r["profile_id"], "campaign" if col is h.c.campaign_id
                                else "target", ids, d0 - timedelta(days=n), d0)
            else:
                out.append({**row, "verdict": "too early"})
                continue
            af = _kpis(cx, r["profile_id"], col, ids, as_, ae)
            row.update({f"{k}_before": v for k, v in b.items()})
            row.update({f"{k}_after": v for k, v in af.items()})
            row["window_days"] = round((ae - as_) / timedelta(days=1), 2)
            row["verdict"] = _verdict(r, b, af)
            out.append(row)
    return pd.DataFrame(out)


def people_overrides(db: Engine, profile_ids: list[int] | None = None,
                     since: datetime | None = None) -> pd.DataFrame:
    """Per brand: AdPilot's executed changes, how many people reverted, and how many
    values people changed afterwards themselves (in the dashboard or in Amazon)."""
    a, e = S.audit_log, S.entities
    q = select(a).where(a.c.actor == "agent", a.c.status.in_(["executed", "reverted"]))
    if profile_ids:
        q = q.where(a.c.profile_id.in_(profile_ids))
    if since:
        q = q.where(a.c.at >= since)
    with db.connect() as cx:
        rows = [dict(r._mapping) for r in cx.execute(q.order_by(a.c.id))]
        live = {(r.entity_type, r.entity_id): (r.bid, r.budget) for r in cx.execute(
            select(e.c.entity_type, e.c.entity_id, e.c.bid, e.c.budget))}
    last: dict = {}
    for r in rows:  # the latest AdPilot change per entity decides "edited"
        last[(r["entity_type"], str(r["entity_id"]), r["action"])] = r
    edited = set()
    for (et, eid, act), r in last.items():
        if r["status"] != "executed" or act not in ("set_bid", "set_budget"):
            continue
        bid, budget = live.get((et, eid), (None, None))
        cur = bid if act == "set_bid" else budget
        try:
            if cur is not None and abs(float(cur) - float(r["after"])) > 0.011:
                edited.add(r["id"])
        except (TypeError, ValueError):
            pass
    df = pd.DataFrame([{"profile_id": r["profile_id"], "reverted": r["status"] == "reverted",
                        "edited": r["id"] in edited} for r in rows])
    if not len(df):
        return pd.DataFrame(columns=["profile_id", "changes", "reverted", "edited",
                                     "revert_rate", "edit_rate"])
    g = df.groupby("profile_id").agg(changes=("reverted", "size"), reverted=("reverted", "sum"),
                                     edited=("edited", "sum")).reset_index()
    g["revert_rate"] = g["reverted"] / g["changes"]
    g["edit_rate"] = g["edited"] / g["changes"]
    return g


def weekly_report(db: Engine, profile_id: int, week_end: date, now: datetime) -> dict:
    """The weekly impact report for one brand: the 7 days ending ``week_end``."""
    from adpilot.ai.tools import Tools
    t = Tools(db)
    name = t.brand_name([profile_id])
    start = week_end - timedelta(days=6)
    k = t.compare(start.isoformat(), week_end.isoformat(), "previous", name)
    s0 = datetime.combine(start, time())
    s1 = datetime.combine(week_end + timedelta(days=1), time())
    imp = action_impact(db, now, [profile_id], s0, s1)
    ov = people_overrides(db, [profile_id], s0)
    a = S.audit_log
    with db.connect() as cx:
        status = dict(cx.execute(select(a.c.status, func.count()).where(and_(
            a.c.profile_id == profile_id, a.c.at >= s0, a.c.at < s1,
            ~a.c.action.like("revert:%"))).group_by(a.c.status)).all())
    verdicts = imp["verdict"].value_counts().to_dict() if len(imp) else {}
    by_action = (imp.groupby("action")["verdict"].value_counts().unstack(fill_value=0)
                 .to_dict("index") if len(imp) else {})
    neg = imp[imp["action"].isin(["create_negative", "create_negative_target"])] if len(
        imp) else imp
    blocked = float(neg["blocked_spend_per_day"].sum()) if len(neg) and \
        "blocked_spend_per_day" in neg else 0.0
    judged = verdicts.get("helped", 0) + verdicts.get("hurt", 0) + verdicts.get("neutral", 0)
    o = ov.iloc[0].to_dict() if len(ov) else {"changes": 0, "reverted": 0, "edited": 0,
                                               "revert_rate": 0.0, "edit_rate": 0.0}
    top = []
    if len(imp) and "sales_after" in imp:
        m = imp[imp["verdict"].isin(["helped", "hurt"])].copy()
        if len(m):
            m["delta_profit"] = ((m["sales_after"] - m["spend_after"])
                                 - (m["sales_before"] - m["spend_before"]))
            for r in m.sort_values("delta_profit", ascending=False).head(5).itertuples():
                top.append({"label": r.label, "action": r.action, "verdict": r.verdict,
                            "acos_before": r.acos_before, "acos_after": r.acos_after,
                            "sales_before": r.sales_before, "sales_after": r.sales_after})
    rep = {"brand": name, "profile_id": profile_id, "week": [start.isoformat(),
                                                             week_end.isoformat()],
           "kpis": k["current"], "previous_week": k["reference"], "change_pct": k["change_pct"],
           "changes": {s: int(n) for s, n in status.items()}, "verdicts": verdicts,
           "by_action": by_action, "helped_share": verdicts.get("helped", 0) / judged
           if judged else None,
           "wasted_spend_blocked_per_day": round(blocked, 2),
           "reverted": int(o["reverted"]), "edited": int(o["edited"]),
           "revert_rate": float(o["revert_rate"]), "edit_rate": float(o["edit_rate"]),
           "top_changes": top}
    rep["text"] = report_text(rep)
    return rep


def _inr(v) -> str:
    return "n/a" if v is None else f"₹{v:,.0f}"


def _pct(v) -> str:
    return "n/a" if v is None else f"{v * 100:.1f}%"


def report_text(r: dict) -> str:
    k, p, ch = r["kpis"], r["previous_week"], r["change_pct"]

    def d(m):
        return f" ({ch[m]:+.0%} on the week before)" if ch.get(m) is not None else ""
    lines = [f"{r['brand']}, week {r['week'][0]} to {r['week'][1]}",
             (f"Spend {_inr(k.get('spend'))}{d('spend')}, ad sales "
              f"{_inr(k.get('ad_sales'))}{d('ad_sales')}, ACoS {_pct(k.get('acos'))} (was "
              f"{_pct(p.get('acos'))}), ROAS {k.get('roas') or 0:.2f}.")]
    c = r["changes"]
    lines.append(f"AdPilot made {c.get('executed', 0) + c.get('reverted', 0)} changes; "
                 f"{c.get('blocked', 0)} more were blocked by hard limits.")
    v = r["verdicts"]
    if v:
        lines.append(f"Of the changes with enough data so far, {v.get('helped', 0)} helped, "
                     f"{v.get('neutral', 0)} made no clear difference and {v.get('hurt', 0)} "
                     f"hurt; {v.get('too early', 0)} are too early to judge.")
    if r["wasted_spend_blocked_per_day"]:
        lines.append(f"Blocked search terms had been costing about "
                     f"{_inr(r['wasted_spend_blocked_per_day'])} a day.")
    lines.append(f"People reverted {r['reverted']} ({_pct(r['revert_rate'])}) and edited "
                 f"{r['edited']} ({_pct(r['edit_rate'])}) of AdPilot's changes.")
    return "\n".join(lines)
