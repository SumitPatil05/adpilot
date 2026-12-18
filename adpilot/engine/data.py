"""Inputs for the decision engine, loaded from what the pipeline stored.

Recent days are corrected for conversion lag: Amazon attributes some orders days
after the click, so a report pulled soon after a day ends under-counts its sales.
We scale those days up by the share of conversions expected to be visible at the
time of the pull, which stops the engine from cutting bids on keywords whose
sales simply haven't arrived yet.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
from sqlalchemy import and_, func, select
from sqlalchemy.engine import Engine

from adpilot.store import schema as S

# Typical share of a day's Amazon.in ad spend by local hour, used until an account has
# two days of its own hourly data.
_SHAPE = np.array([1.2, 0.7, 0.4, 0.3, 0.3, 0.5, 1.2, 2.5, 3.6, 4.4, 4.9, 5.1,
                   5.3, 5.2, 5.0, 5.0, 5.2, 5.6, 6.0, 6.6, 7.3, 7.6, 6.6, 3.9])
DEFAULT_HOUR_SHARE = _SHAPE / _SHAPE.sum()

# Typical conversion rate by local hour relative to the day's average (late night buys
# less, evenings more). A prior for monitors until an account has its own hourly history.
_CVR = np.array([0.6, 0.5, 0.5, 0.5, 0.5, 0.6, 0.7, 0.85, 0.95, 1.0, 1.0, 1.0,
                 1.0, 1.0, 1.0, 1.0, 1.05, 1.1, 1.15, 1.2, 1.2, 1.15, 1.0, 0.8])
DEFAULT_HOUR_CVR = _CVR / float((_CVR * DEFAULT_HOUR_SHARE).sum())

# Share of a click's conversions Amazon reports by age (hours since the click).
SETTLE_STEPS = ((24, 0.6), (72, 0.9))


def visible_share(age_hours: float) -> float:
    for limit, share in SETTLE_STEPS:
        if age_hours < limit:
            return share
    return 1.0


def day_visible_share(day: date, pulled_at: datetime) -> float:
    """Average visible share over the 24 hours of ``day`` as of ``pulled_at``."""
    end = datetime.combine(day + timedelta(days=1), datetime.min.time())
    ages = [(pulled_at - end).total_seconds() / 3600 + 23.5 - h for h in range(24)]
    return sum(visible_share(max(a, 0)) for a in ages) / 24


def _df(engine: Engine, stmt) -> pd.DataFrame:
    with engine.connect() as cx:
        res = cx.execute(stmt)
        df = pd.DataFrame(res.fetchall(), columns=list(res.keys()))
    for c in ("cost", "sales"):
        if c in df:
            df[c] = df[c].astype(float)
    return df


def _lag_correct(df: pd.DataFrame) -> pd.DataFrame:
    if not len(df):
        return df
    share = [day_visible_share(d, p) for d, p in zip(df["date"], df["pulled_at"])]
    df = df.copy()
    df["settle"] = share
    for c in ("orders", "units", "sales"):
        df[c] = df[c] / df["settle"]
    return df


def target_window(engine: Engine, profile_id: int, today: date, days: int = 14) -> pd.DataFrame:
    """Per keyword/target: lag-corrected performance over the last ``days`` complete days,
    joined with its current bid and state."""
    t = S.fact_target_daily
    df = _df(engine, select(t).where(and_(
        t.c.profile_id == profile_id, t.c.date >= today - timedelta(days=days),
        t.c.date < today)))
    cols = ["target_id", "campaign_id", "ad_group_id", "impressions", "clicks", "spend",
            "orders", "sales"]
    if not len(df):
        return pd.DataFrame(columns=cols)
    df = _lag_correct(df)
    g = df.groupby(["target_id", "campaign_id"], as_index=False).agg(
        ad_group_id=("ad_group_id", "last"), impressions=("impressions", "sum"),
        clicks=("clicks", "sum"), spend=("cost", "sum"), orders=("orders", "sum"),
        sales=("sales", "sum"), days=("date", "nunique"))
    ent = _df(engine, select(S.entities.c.entity_id, S.entities.c.entity_type,
                             S.entities.c.name, S.entities.c.state, S.entities.c.bid,
                             S.entities.c.data).where(and_(
        S.entities.c.profile_id == profile_id,
        S.entities.c.entity_type.in_(["keyword", "target"]))))
    ent = ent.rename(columns={"entity_id": "target_id"})
    ent["match_type"] = [d.get("matchType") or d.get("expressionType") for d in ent["data"]]
    ent["name"] = [d.get("keywordText") or _expr_label(d.get("expression")) for d in ent["data"]]
    g = g.merge(ent.drop(columns=["data"]), on="target_id", how="inner")
    rec = _df(engine, select(S.bid_recommendations.c.target_id, S.bid_recommendations.c.low,
                             S.bid_recommendations.c.median).where(
        S.bid_recommendations.c.profile_id == profile_id))
    g = g.merge(rec, on="target_id", how="left") if len(rec) else g.assign(low=None,
                                                                           median=None)
    return g


def _expr_label(expr) -> str:
    if not expr:
        return "target"
    e = expr[0]
    names = {"QUERY_HIGH_REL_MATCHES": "auto close-match", "QUERY_BROAD_REL_MATCHES":
             "auto loose-match", "ASIN_SUBSTITUTE_RELATED": "auto substitutes",
             "ASIN_ACCESSORY_RELATED": "auto complements"}
    return names.get(e["type"]) or f"product page {e.get('value')}"


def campaigns(engine: Engine, profile_id: int) -> pd.DataFrame:
    df = _df(engine, select(S.entities.c.entity_id, S.entities.c.name, S.entities.c.state,
                            S.entities.c.budget, S.entities.c.data).where(and_(
        S.entities.c.profile_id == profile_id, S.entities.c.entity_type == "campaign")))
    df = df.rename(columns={"entity_id": "campaign_id"})
    pb = [{p["placement"]: p["percentage"] for p in (d.get("dynamicBidding") or {}).get(
        "placementBidding", [])} for d in df["data"]]
    df["top_pct"] = [x.get("PLACEMENT_TOP", 0) for x in pb]
    df["pp_pct"] = [x.get("PLACEMENT_PRODUCT_PAGE", 0) for x in pb]
    df["targeting_type"] = [d.get("targetingType") for d in df["data"]]
    return df.drop(columns=["data"])


def campaign_days(engine: Engine, profile_id: int, today: date, days: int = 14) -> pd.DataFrame:
    """Per campaign per day (placements summed), lag-corrected."""
    t = S.fact_placement_daily
    df = _df(engine, select(t).where(and_(
        t.c.profile_id == profile_id, t.c.date >= today - timedelta(days=days),
        t.c.date < today)))
    if not len(df):
        return pd.DataFrame(columns=["campaign_id", "date", "spend", "orders", "sales",
                                     "clicks"])
    df = _lag_correct(df)
    return df.groupby(["campaign_id", "date"], as_index=False).agg(
        spend=("cost", "sum"), orders=("orders", "sum"), sales=("sales", "sum"),
        clicks=("clicks", "sum"), impressions=("impressions", "sum"))


def placements(engine: Engine, profile_id: int, today: date, days: int = 28) -> pd.DataFrame:
    t = S.fact_placement_daily
    df = _df(engine, select(t).where(and_(
        t.c.profile_id == profile_id, t.c.date >= today - timedelta(days=days),
        t.c.date < today)))
    if not len(df):
        return df
    df = _lag_correct(df)
    return df.groupby(["campaign_id", "placement"], as_index=False).agg(
        spend=("cost", "sum"), orders=("orders", "sum"), sales=("sales", "sum"),
        clicks=("clicks", "sum"), impressions=("impressions", "sum"))


def today_spend(engine: Engine, profile_id: int, now: datetime) -> pd.DataFrame:
    """Spend so far today per campaign, from the hourly stream."""
    h = S.stream_hourly
    start = datetime.combine(now.date(), datetime.min.time())
    return _df(engine, select(h.c.campaign_id, func.sum(h.c.cost).label("cost"),
                              func.max(h.c.hour).label("last_hour")).where(and_(
        h.c.profile_id == profile_id, h.c.hour >= start)).group_by(h.c.campaign_id))


def hourly(engine: Engine, profile_id: int, start: datetime, end: datetime) -> pd.DataFrame:
    h = S.stream_hourly
    df = _df(engine, select(h).where(and_(h.c.profile_id == profile_id, h.c.hour >= start,
                                          h.c.hour < end)))
    if len(df):
        df["hour_of_day"] = pd.to_datetime(df["hour"]).dt.hour
    return df


def account_ad_share(engine: Engine, profile_id: int, today: date, days: int = 14) -> float | None:
    """Ad sales as a share of total sales (for converting a TACoS goal to ACoS)."""
    s = S.sales_daily
    f = S.fact_placement_daily
    with engine.connect() as cx:
        total = cx.execute(select(func.sum(s.c.sales)).where(and_(
            s.c.profile_id == profile_id, s.c.date >= today - timedelta(days=days),
            s.c.date < today))).scalar()
        ad = cx.execute(select(func.sum(f.c.sales)).where(and_(
            f.c.profile_id == profile_id, f.c.date >= today - timedelta(days=days),
            f.c.date < today))).scalar()
    if not total or not ad:
        return None
    return float(ad) / float(total)


def search_term_window(engine: Engine, profile_id: int, today: date,
                       days: int = 30) -> pd.DataFrame:
    """Per search term and the keyword/target that matched it, lag-corrected."""
    t = S.fact_search_term_daily
    df = _df(engine, select(t).where(and_(
        t.c.profile_id == profile_id, t.c.date >= today - timedelta(days=days),
        t.c.date < today)))
    if not len(df):
        return pd.DataFrame(columns=["search_term", "campaign_id", "ad_group_id", "target_id",
                                     "clicks", "spend", "orders", "sales", "impressions"])
    df = _lag_correct(df)
    return df.groupby(["search_term", "campaign_id", "ad_group_id", "target_id"],
                      as_index=False).agg(
        impressions=("impressions", "sum"), clicks=("clicks", "sum"), spend=("cost", "sum"),
        orders=("orders", "sum"), sales=("sales", "sum"))


def entities_of(engine: Engine, profile_id: int, entity_type: str) -> pd.DataFrame:
    df = _df(engine, select(S.entities).where(and_(
        S.entities.c.profile_id == profile_id, S.entities.c.entity_type == entity_type)))
    return df
