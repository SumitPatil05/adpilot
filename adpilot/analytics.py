"""Read side for dashboards and (later) the decision engine.

Loads stored facts for any accounts and any date range, then computes every KPI
through ``adpilot.metrics`` so dashboards, the agent and tests share one formula.

Daily numbers come from Reporting v3 (and the history backfill). Days that have no
report yet (today) are filled from the hourly Marketing Stream, so "today so far"
is always on screen.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import pandas as pd
from sqlalchemy import and_, select
from sqlalchemy.engine import Engine

from adpilot import metrics as M
from adpilot.store import schema as S

RENAME = {"cost": "spend", "sales": "ad_sales"}
MEASURES = ["impressions", "clicks", "cost", "orders", "units", "sales"]


def _df(engine: Engine, stmt) -> pd.DataFrame:
    with engine.connect() as cx:
        res = cx.execute(stmt)
        df = pd.DataFrame(res.fetchall(), columns=list(res.keys()))
    for c in ("cost", "sales"):
        if c in df:
            df[c] = df[c].astype(float)
    return df


def accounts(engine: Engine) -> pd.DataFrame:
    return _df(engine, select(S.accounts.c.profile_id, S.accounts.c.name)
               .where(S.accounts.c.active).order_by(S.accounts.c.name))


def entity_names(engine: Engine, entity_type: str) -> dict[str, str]:
    with engine.connect() as cx:
        return dict(cx.execute(select(S.entities.c.entity_id, S.entities.c.name).where(
            S.entities.c.entity_type == entity_type)).all())


def campaign_daily(engine: Engine, profile_ids: list[int], start: date, end: date,
                   by_placement: bool = False) -> pd.DataFrame:
    """One row per day x campaign (x placement), reports first, stream for missing days."""
    t = S.fact_placement_daily
    rep = _df(engine, select(t.c.profile_id, t.c.date, t.c.campaign_id, t.c.placement,
                             *[t.c[m] for m in MEASURES]).where(and_(
        t.c.profile_id.in_(profile_ids), t.c.date >= start, t.c.date <= end)))
    covered = set(zip(rep["profile_id"], rep["date"])) if len(rep) else set()
    h = S.stream_hourly
    live = _df(engine, select(h.c.profile_id, h.c.hour, h.c.campaign_id, h.c.placement,
                              *[h.c[m] for m in MEASURES]).where(and_(
        h.c.profile_id.in_(profile_ids), h.c.hour >= datetime.combine(start, datetime.min.time()),
        h.c.hour < datetime.combine(end + timedelta(days=1), datetime.min.time()))))
    if len(live):
        live["date"] = pd.to_datetime(live.pop("hour")).dt.date
        live = live[[(p, d) not in covered for p, d in zip(live.profile_id, live.date)]]
        live = live.groupby(["profile_id", "date", "campaign_id", "placement"],
                            as_index=False)[MEASURES].sum()
    df = pd.concat([x for x in (rep, live) if len(x)], ignore_index=True) if (
        len(rep) or len(live)) else rep
    if not len(df):
        return pd.DataFrame(columns=["profile_id", "date", "campaign_id", "placement",
                                     *M.SUMS])
    keys = ["profile_id", "date", "campaign_id"] + (["placement"] if by_placement else [])
    df = df.groupby(keys, as_index=False)[MEASURES].sum().rename(columns=RENAME)
    df["date"] = pd.to_datetime(df["date"])
    names = entity_names(engine, "campaign")
    df["campaign"] = df["campaign_id"].map(names).fillna(df["campaign_id"])
    acc = accounts(engine).set_index("profile_id")["name"]
    df["account"] = df["profile_id"].map(acc)
    return df


def sku_daily(engine: Engine, profile_ids: list[int], start: date, end: date) -> pd.DataFrame:
    """Ad facts per SKU per day joined with total sales (Selling Partner API)."""
    t = S.fact_product_daily
    ads = _df(engine, select(t.c.profile_id, t.c.date, t.c.sku, *[t.c[m] for m in MEASURES])
              .where(and_(t.c.profile_id.in_(profile_ids), t.c.date >= start, t.c.date <= end)))
    ads = ads.groupby(["profile_id", "date", "sku"], as_index=False)[MEASURES].sum().rename(
        columns=RENAME) if len(ads) else pd.DataFrame(
        columns=["profile_id", "date", "sku", *M.SUMS])
    s = S.sales_daily
    tot = _df(engine, select(s.c.profile_id, s.c.date, s.c.sku, s.c.units.label("total_units"),
                             s.c.sales.label("total_sales")).where(and_(
        s.c.profile_id.in_(profile_ids), s.c.date >= start, s.c.date <= end)))
    if len(tot):
        tot["total_sales"] = tot["total_sales"].astype(float)
    for d in (ads, tot):
        if len(d):
            d["date"] = pd.to_datetime(d["date"])
    return ads, tot


def total_sales_by_account(tot: pd.DataFrame) -> pd.DataFrame:
    return tot.groupby(["profile_id", "date"], as_index=False)["total_sales"].sum() if len(
        tot) else pd.DataFrame(columns=["profile_id", "date", "total_sales"])


def search_terms(engine: Engine, profile_ids: list[int], start: date, end: date) -> pd.DataFrame:
    t = S.fact_search_term_daily
    df = _df(engine, select(t.c.profile_id, t.c.campaign_id, t.c.target_id, t.c.search_term,
                            *[t.c[m] for m in MEASURES]).where(and_(
        t.c.profile_id.in_(profile_ids), t.c.date >= start, t.c.date <= end)))
    if not len(df):
        return df
    df = df.groupby(["profile_id", "campaign_id", "search_term"], as_index=False)[
        MEASURES].sum().rename(columns=RENAME)
    df["campaign"] = df["campaign_id"].map(entity_names(engine, "campaign"))
    return M.add_ratios(df)


def sku_costs(engine: Engine, profile_ids: list[int]) -> pd.DataFrame:
    t = S.sku_costs
    return _df(engine, select(t).where(t.c.profile_id.in_(profile_ids)))


def save_sku_costs(engine: Engine, rows: list[dict]) -> None:
    from sqlalchemy.dialects.postgresql import insert
    if not rows:
        return
    stmt = insert(S.sku_costs).values(rows)
    cols = [c for c in rows[0] if c not in ("profile_id", "sku")]
    stmt = stmt.on_conflict_do_update(index_elements=["profile_id", "sku"],
                                      set_={c: getattr(stmt.excluded, c) for c in cols})
    with engine.begin() as cx:
        cx.execute(stmt)


def period_kpis(engine: Engine, profile_ids: list[int], start: date, end: date) -> dict:
    """Headline KPIs for a period, including TACoS and organic sales."""
    camp = campaign_daily(engine, profile_ids, start, end)
    _, tot = sku_daily(engine, profile_ids, start, end)
    total = float(tot["total_sales"].sum()) if len(tot) else None
    return M.kpis(camp, total_sales=total) if len(camp) else {}


def compare_periods(start: date, end: date) -> dict[str, tuple[date, date]]:
    n = (end - start).days + 1
    prev_end = start - timedelta(days=1)
    return {"previous period": (prev_end - timedelta(days=n - 1), prev_end),
            "same period last year": (start - timedelta(days=364), end - timedelta(days=364))}


def campaigns_meta(engine: Engine, profile_ids: list[int]) -> pd.DataFrame:
    """Current state, daily budget and targeting type per campaign."""
    e = S.entities
    df = _df(engine, select(e.c.profile_id, e.c.entity_id.label("campaign_id"), e.c.name,
                            e.c.state, e.c.budget, e.c.data).where(and_(
        e.c.profile_id.in_(profile_ids), e.c.entity_type == "campaign")))
    if not len(df):
        return pd.DataFrame(columns=["profile_id", "campaign_id", "name", "state", "budget",
                                     "targeting"])
    df["targeting"] = [str((d or {}).get("targetingType", "")).title() for d in df.pop("data")]
    df["state"] = df["state"].str.title()
    return df


def target_perf(engine: Engine, profile_ids: list[int], start: date, end: date,
                campaign_id: str | None = None) -> pd.DataFrame:
    """Per keyword / product target over the range, with its current bid and state."""
    t = S.fact_target_daily
    q = select(t.c.profile_id, t.c.target_id, t.c.campaign_id, *[t.c[m] for m in MEASURES]
               ).where(and_(t.c.profile_id.in_(profile_ids), t.c.date >= start,
                            t.c.date <= end))
    if campaign_id:
        q = q.where(t.c.campaign_id == str(campaign_id))
    df = _df(engine, q)
    e = S.entities
    ent = _df(engine, select(e.c.entity_id.label("target_id"), e.c.entity_type, e.c.state,
                             e.c.bid, e.c.data).where(and_(
        e.c.profile_id.in_(profile_ids), e.c.entity_type.in_(["keyword", "target"]))))
    if not len(df) or not len(ent):
        return pd.DataFrame()
    df = df.groupby(["profile_id", "target_id", "campaign_id"], as_index=False)[
        MEASURES].sum().rename(columns=RENAME)
    ent["target"] = [d.get("keywordText") or _expr_text(d.get("expression"))
                     for d in ent["data"]]
    ent["match"] = [str(d.get("matchType") or d.get("expressionType") or "").title()
                    for d in ent.pop("data")]
    ent["kind"] = ent.pop("entity_type").map({"keyword": "Keyword", "target": "Product target"})
    ent["state"] = ent["state"].str.title()
    df = df.merge(ent, on="target_id", how="inner")
    rec = _df(engine, select(S.bid_recommendations.c.target_id,
                             S.bid_recommendations.c.low, S.bid_recommendations.c.median,
                             S.bid_recommendations.c.high))
    if len(rec):
        df = df.merge(rec, on="target_id", how="left")
    df["campaign"] = df["campaign_id"].map(entity_names(engine, "campaign"))
    df["account"] = df["profile_id"].map(accounts(engine).set_index("profile_id")["name"])
    return M.add_ratios(df)


def _expr_text(expr) -> str:
    if not expr:
        return ""
    parts = []
    for x in expr:
        v = x.get("value")
        t = str(x.get("type", "")).replace("_", " ").lower()
        parts.append(f"{t} {v}" if v else t)
    return ", ".join(parts)
