"""Share of voice: how much of the shelf a brand holds, and defending its own brand terms.

Two of Amazon's own measures, both through the official APIs:

* Top-of-search impression share (Ads reporting, per keyword per day): of the top-of-
  search slots an ad was eligible for, the share it won.
* Search Query Performance (Brand Analytics, Selling Partner API, weekly per ASIN): for
  each search query, the brand's share of all impressions, clicks and purchases, ads and
  organic together.

The monitor here watches the brand's own brand-name keywords. When a rival starts bidding
on them, the brand's top-of-search share falls; AdPilot raises those bids (one capped step
a day) and alerts the team. Protected campaigns are alerted on only.
"""
from __future__ import annotations

from datetime import date, timedelta

import pandas as pd
from sqlalchemy import and_, func, select
from sqlalchemy.engine import Engine

from adpilot.engine.decisions import Decision
from adpilot.store import schema as S

RECENT_DAYS = 2
BASELINE_DAYS = 14
DROP = 0.75  # recent share below this x baseline = a rival is taking the term
MIN_BASELINE = 0.25
MIN_IMPRESSIONS = 200
RAISE_EVERY = timedelta(hours=24)
MODULE = "monitor"


def brand_word(name: str) -> str:
    return str(name).split()[0].lower()


def branded_keywords(db: Engine, profile_id: int, brand: str) -> pd.DataFrame:
    e = S.entities
    with db.connect() as cx:
        rows = cx.execute(select(e.c.entity_id, e.c.campaign_id, e.c.ad_group_id, e.c.name,
                                 e.c.bid, e.c.data, e.c.state).where(and_(
            e.c.profile_id == profile_id, e.c.entity_type == "keyword",
            e.c.state == "ENABLED"))).all()
    w = brand_word(brand)
    out = [{"target_id": r.entity_id, "campaign_id": r.campaign_id, "ad_group_id": r.ad_group_id,
            "keyword": r.name, "match": (r.data or {}).get("matchType"), "bid": float(r.bid or 0)}
           for r in rows if w in str(r.name).lower().split()]
    return pd.DataFrame(out, columns=["target_id", "campaign_id", "ad_group_id", "keyword",
                                      "match", "bid"])


def top_share_daily(db: Engine, profile_ids: list[int], start: date, end: date,
                    target_ids: list[str] | None = None) -> pd.DataFrame:
    """Top-of-search impression share per keyword per day (impression-weighted when
    rolled up)."""
    t = S.fact_target_daily
    q = select(t.c.profile_id, t.c.date, t.c.target_id, t.c.campaign_id, t.c.targeting,
               t.c.impressions, t.c.clicks, t.c.cost, t.c.sales, t.c.top_is).where(and_(
        t.c.profile_id.in_(profile_ids), t.c.date >= start, t.c.date <= end,
        t.c.top_is.isnot(None)))
    if target_ids is not None:
        q = q.where(t.c.target_id.in_(target_ids))
    with db.connect() as cx:
        df = pd.DataFrame(cx.execute(q).mappings().all())
    if not len(df):
        return pd.DataFrame(columns=["profile_id", "date", "target_id", "campaign_id",
                                     "targeting", "impressions", "clicks", "cost", "sales",
                                     "top_is"])
    for c in ("cost", "sales", "top_is"):
        df[c] = df[c].astype(float)
    return df


def weighted_share(df: pd.DataFrame) -> float | None:
    w = df["impressions"].clip(lower=1)
    return float((df["top_is"] * w).sum() / w.sum()) if len(df) else None


def watch_brand_terms(ctx) -> list[Decision]:
    """Alert, and raise bids, when a rival takes the brand's own brand-name searches."""
    from adpilot.engine.monitors import Alert, _alerts
    from adpilot.engine.optimise import _bid_decision, _inr
    out: list[Decision] = []
    name = ctx.p.name if hasattr(ctx.p, "name") else None
    if not name:
        from adpilot import analytics as A
        name = dict(zip(*A.accounts(ctx.db)[["profile_id", "name"]].T.values)).get(
            ctx.p.profile_id)
    if not name:
        return out
    kws = branded_keywords(ctx.db, ctx.p.profile_id, name)
    if not len(kws):
        return out
    last = ctx.today - timedelta(days=1)
    df = top_share_daily(ctx.db, [ctx.p.profile_id], last - timedelta(
        days=RECENT_DAYS + BASELINE_DAYS - 1), last, kws["target_id"].tolist())
    if not len(df):
        return out
    cut = last - timedelta(days=RECENT_DAYS - 1)
    recent, base = df[df["date"] >= cut], df[df["date"] < cut]
    if recent["impressions"].sum() < MIN_IMPRESSIONS / 4 or base["impressions"].sum() < \
            MIN_IMPRESSIONS:
        return out
    r_share, b_share = weighted_share(recent), weighted_share(base)
    if b_share is None or b_share < MIN_BASELINE or r_share >= b_share * DROP:
        return out
    protected = [cid for cid in kws["campaign_id"].unique()
                 if not ctx.p.can_change(cid)[0]]
    raised = _recent_raises(ctx)
    changes = 0
    for k in kws.itertuples():
        if not ctx.live(k.campaign_id) or not ctx.p.can_change(k.campaign_id)[0]:
            continue
        kr = recent[recent["target_id"] == k.target_id]
        kb = base[base["target_id"] == k.target_id]
        if not len(kr) or not len(kb):
            continue
        ks_r, ks_b = weighted_share(kr), weighted_share(kb)
        if ks_r >= ks_b * DROP or str(k.target_id) in raised or not k.bid:
            continue
        _, goal_text = ctx.target_acos(k.campaign_id)
        base_d = {"profile_id": ctx.p.profile_id, "module": MODULE, "entity_type": "keyword",
                  "entity_id": k.target_id, "campaign_id": k.campaign_id,
                  "ad_group_id": k.ad_group_id, "action": "set_bid",
                  "current_value": k.bid, "goal": goal_text,
                  "label": f"{k.keyword} ({str(k.match).lower()})"}
        ev = {"kind": "brand_defence", "top_is_recent": round(ks_r, 4),
              "top_is_before": round(ks_b, 4), "recent_days": RECENT_DAYS,
              "baseline_days": BASELINE_DAYS, "campaign": ctx.campaign_name(k.campaign_id)}
        d = _bid_decision(
            base_d, ev, k.bid, k.bid * (1 + ctx.lim.max_bid_change_pct), ctx.lim,
            (f"its top-of-search share fell from {ks_b:.0%} to {ks_r:.0%}: a rival is "
             f"bidding on your brand name"), 0.85,
            "wins back the top slot on searches for your own brand")
        d.explanation = (f"Raising the bid on {base_d['label']} from {_inr(k.bid)} to "
                         f"{_inr(d.proposed_value or k.bid)} because its top-of-search share "
                         f"fell from {ks_b:.0%} to {ks_r:.0%} in the last {RECENT_DAYS} days. "
                         f"Another brand is likely bidding on your brand name.")
        out.append(d)
        changes += d.status == "proposed"
    msg = (f"Top-of-search share on {name}'s own brand searches fell from {b_share:.0%} to "
           f"{r_share:.0%} over the last {RECENT_DAYS} days. Another brand is likely bidding "
           f"on your brand name. ")
    if changes:
        msg += f"AdPilot is raising {changes} brand keyword bid{'s' if changes != 1 else ''}, "\
               f"one capped step a day, until the share recovers."
    if protected:
        msg += (" Some brand keywords are in protected campaigns, which AdPilot does not "
                "change: raise those bids by hand.")
    _alerts(ctx).append(Alert("brand_defence", ctx.p.profile_id, "warning",
                              "A rival is bidding on your brand name", msg,
                              {"top_is_recent": round(r_share, 4),
                               "top_is_before": round(b_share, 4)}))
    return out


def _recent_raises(ctx) -> set[str]:
    t = S.decisions
    with ctx.db.connect() as cx:
        rows = cx.execute(select(t.c.entity_id, t.c.evidence).where(and_(
            t.c.profile_id == ctx.p.profile_id, t.c.action == "set_bid",
            t.c.status.in_(["executed", "shadow", "proposed"]),
            t.c.created_at >= ctx.now - RAISE_EVERY))).all()
    return {str(e) for e, ev in rows if (ev or {}).get("kind") == "brand_defence"}


# ---------------------------------------------------------- Search Query Performance
def week_bounds(d: date) -> tuple[date, date]:
    """The last complete Sunday-to-Saturday week before ``d``."""
    end = d - timedelta(days=(d.weekday() + 2) % 7 or 7)  # last Saturday before d
    return end - timedelta(days=6), end


def query_share(db: Engine, profile_ids: list[int], weeks: int = 8,
                today: date | None = None) -> pd.DataFrame:
    """Brand-level share per search query per week (summed over the brand's ASINs)."""
    t = S.search_query_share
    with db.connect() as cx:
        last = cx.execute(select(func.max(t.c.week_start)).where(
            t.c.profile_id.in_(profile_ids))).scalar()
        if last is None:
            return pd.DataFrame()
        df = pd.DataFrame(cx.execute(select(t).where(and_(
            t.c.profile_id.in_(profile_ids),
            t.c.week_start > last - timedelta(weeks=weeks)))).mappings().all())
    num = ["query_volume", "total_impressions", "asin_impressions", "total_clicks",
           "asin_clicks", "total_purchases", "asin_purchases"]
    for c in num:
        df[c] = df[c].astype(float)
    # totals are per query (the same on each ASIN's row); brand counts add up
    g = df.groupby(["profile_id", "week_start", "search_query"]).agg(
        query_volume=("query_volume", "max"), total_impressions=("total_impressions", "max"),
        asin_impressions=("asin_impressions", "sum"), total_clicks=("total_clicks", "max"),
        asin_clicks=("asin_clicks", "sum"), total_purchases=("total_purchases", "max"),
        asin_purchases=("asin_purchases", "sum")).reset_index()
    g["impression_share"] = g["asin_impressions"] / g["total_impressions"].where(
        g["total_impressions"] > 0)
    g["click_share"] = g["asin_clicks"] / g["total_clicks"].where(g["total_clicks"] > 0)
    g["purchase_share"] = g["asin_purchases"] / g["total_purchases"].where(
        g["total_purchases"] > 0)
    return g


__all__ = ["branded_keywords", "query_share", "top_share_daily", "watch_brand_terms",
           "week_bounds", "weighted_share"]
