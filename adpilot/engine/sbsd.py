"""Sponsored Brands and Sponsored Display: bids and budgets toward the brand's goal.

The same rules as Sponsored Products, on Amazon's daily SB/SD reports (14 days):

* Bids: cut a keyword or target whose ACoS is above the goal, raise one well under it,
  and cut one that spent two orders' worth with no order. One capped step at a time.
* Budgets: raise the budget of a campaign that runs out on most days while meeting the
  goal (not while the brand is heading over its monthly budget).

Sponsored Brands on generic searches mostly finds new-to-brand shoppers, which the
explanation calls out, since that is why brands accept a higher ACoS there.
"""
from __future__ import annotations

from datetime import timedelta

import pandas as pd
from sqlalchemy import and_, func, select

from adpilot.engine.decisions import Decision
from adpilot.engine.optimise import (
    BUDGET_CAPPED_DAYS,
    BUDGET_CAPPED_SHARE,
    DEAD_BAND,
    NO_ORDER_SPEND_MULT,
    Context,
    _bid_decision,
    _inr,
)
from adpilot.store import schema as S

WINDOW = 14
PRODUCT = {"sbKeyword": "Sponsored Brands", "sdTarget": "Sponsored Display",
           "sbCampaign": "Sponsored Brands", "sdCampaign": "Sponsored Display"}


def _entities(db, pid: int) -> pd.DataFrame:
    e = S.entities
    with db.connect() as cx:
        return pd.read_sql(select(e.c.entity_type, e.c.entity_id, e.c.campaign_id,
                                  e.c.ad_group_id, e.c.name, e.c.state, e.c.bid, e.c.budget)
                           .where(and_(e.c.profile_id == pid, e.c.entity_type.in_(
                               list(PRODUCT)))), cx)


def window(db, pid: int, today, days: int = WINDOW) -> pd.DataFrame:
    f = S.fact_sbsd_daily
    with db.connect() as cx:
        return pd.read_sql(select(
            f.c.date, f.c.target_id, f.c.campaign_id, f.c.ad_product,
            f.c.impressions, f.c.clicks, f.c.cost.label("spend"), f.c.orders, f.c.sales,
            f.c.ntb_orders, f.c.ntb_sales).where(and_(
                f.c.profile_id == pid, f.c.date >= today - timedelta(days=days),
                f.c.date < today)), cx)


def optimise_sbsd(ctx: Context) -> list[Decision]:
    pid, lim = ctx.p.profile_id, ctx.lim
    ents = _entities(ctx.db, pid)
    w = window(ctx.db, pid, ctx.today)
    if not len(ents) or not len(w):
        return []
    for c in ("spend", "sales", "ntb_sales"):
        w[c] = w[c].astype(float)
    camps = ents[ents.entity_type.isin(["sbCampaign", "sdCampaign"])].set_index("entity_id")
    live = set(camps.index[camps.state == "ENABLED"])
    out: list[Decision] = []

    # ---- bids
    per = w.groupby("target_id")[["impressions", "clicks", "spend", "orders", "sales",
                                  "ntb_orders"]].sum()
    aov = w.groupby("campaign_id")[["sales", "orders"]].sum()
    for r in ents[ents.entity_type.isin(["sbKeyword", "sdTarget"])].itertuples(index=False):
        if r.state != "ENABLED" or r.campaign_id not in live or not r.bid \
                or r.entity_id not in per.index:
            continue
        ok, _ = ctx.p.can_change(r.campaign_id)
        t, goal_text = ctx.target_acos(r.campaign_id)
        if not ok or t is None:
            continue
        m = per.loc[r.entity_id]
        cname = camps.loc[r.campaign_id, "name"] if r.campaign_id in camps.index else ""
        base = {"profile_id": pid, "module": "bids", "entity_type": r.entity_type,
                "entity_id": r.entity_id, "campaign_id": r.campaign_id,
                "ad_group_id": r.ad_group_id, "action": "set_bid",
                "current_value": float(r.bid), "goal": goal_text,
                "label": f"{r.name} · {PRODUCT[r.entity_type]}"}
        ev = {"window_days": WINDOW, "clicks": int(m.clicks), "impressions": int(m.impressions),
              "spend": round(float(m.spend), 2), "orders": int(m.orders),
              "sales": round(float(m.sales), 2), "campaign": cname,
              "ad_product": PRODUCT[r.entity_type],
              "new_to_brand_share": round(m.ntb_orders / m.orders, 2) if m.orders else None}
        if m.clicks < lim.min_clicks_for_bid_change:
            continue
        bid = float(r.bid)
        if m.orders < 1:
            c = aov.loc[r.campaign_id] if r.campaign_id in aov.index else None
            limit = (NO_ORDER_SPEND_MULT * t * c.sales / c.orders
                     if c is not None and c.orders else None)
            if limit and m.spend >= limit:
                out.append(_bid_decision(
                    base, ev, bid, bid * (1 - lim.max_bid_change_pct), lim,
                    f"spent {_inr(m.spend)} over {WINDOW} days with no orders",
                    conf=min(1.0, m.clicks / 60), effect="cuts spend that is not converting"))
            continue
        acos = m.spend / m.sales
        ev |= {"acos": round(acos, 4), "target_acos": round(t, 4)}
        ratio = t / acos
        if abs(ratio - 1) < DEAD_BAND:
            continue
        if ratio < 1:
            trig = f"ACoS {acos:.0%} over {WINDOW} days is above the {t:.0%} target"
            effect = f"moves ACoS toward {t:.0%}; spend on this {PRODUCT[r.entity_type]} " \
                     "target falls"
        else:
            trig = f"ACoS {acos:.0%} over {WINDOW} days is well under the {t:.0%} target"
            effect = "buys more impressions and sales while staying within the target"
        if ev["new_to_brand_share"] and ev["new_to_brand_share"] >= 0.5:
            effect += f" ({ev['new_to_brand_share']:.0%} of its orders are new-to-brand)"
        conf = float(min(1.0, 0.3 + m.orders / 20 + m.clicks / 300))
        out.append(_bid_decision(base, ev, bid, bid * ratio, lim, trig, conf, effect))

    # ---- budgets
    daily = w.groupby(["campaign_id", "date"])["spend"].sum().reset_index()
    last7 = daily[daily.date >= ctx.today - timedelta(days=7)]
    csum = w.groupby("campaign_id")[["spend", "sales", "ntb_sales"]].sum()
    for cid, c in camps.iterrows():
        if c.state != "ENABLED" or not c.budget or cid not in csum.index:
            continue
        ok, _ = ctx.p.can_change(cid)
        t, goal_text = ctx.target_acos(cid)
        if not ok or t is None:
            continue
        d = last7[last7.campaign_id == cid]
        capped = int((d["spend"] >= BUDGET_CAPPED_SHARE * float(c.budget)).sum())
        s14 = csum.loc[cid]
        acos = s14.spend / s14.sales if s14.sales else None
        if capped < BUDGET_CAPPED_DAYS or acos is None or acos > t:
            continue
        base = {"profile_id": pid, "module": "budgets", "entity_type": c.entity_type,
                "entity_id": cid, "campaign_id": cid, "action": "set_budget",
                "current_value": float(c.budget), "goal": goal_text,
                "label": f"{c['name']} · {PRODUCT[c.entity_type]}"}
        ev = {"capped_days_of_7": capped, "acos_14d": round(acos, 4), "target_acos": round(t, 4),
              "ad_product": PRODUCT[c.entity_type]}
        trig = (f"runs out of budget on {capped} of the last 7 days while its ACoS "
                f"({acos:.0%}) meets the {t:.0%} target")
        if getattr(ctx, "pace_over", False):
            out.append(Decision(**base, trigger=trig, evidence=ev, status="skipped",
                                skip_reason="The brand is on pace to overspend its monthly "
                                            "budget, so budget raises wait."))
            continue
        new = round(float(c.budget) * (1 + lim.max_budget_change_pct), 0)
        out.append(Decision(**base, proposed_value=new, trigger=trig, evidence=ev,
                            expected_effect="keeps the campaign showing all day; more sales "
                                            "at an ACoS inside the target",
                            confidence=0.7))
    return out


def sbsd_summary(db, pids: list[int], start, end) -> pd.DataFrame:
    """Per brand and ad type: spend, sales, orders and new-to-brand, for the dashboard."""
    f = S.fact_sbsd_daily
    with db.connect() as cx:
        return pd.read_sql(select(
            f.c.profile_id, f.c.ad_product, func.sum(f.c.impressions).label("impressions"),
            func.sum(f.c.clicks).label("clicks"), func.sum(f.c.cost).label("spend"),
            func.sum(f.c.orders).label("orders"), func.sum(f.c.sales).label("ad_sales"),
            func.sum(f.c.ntb_orders).label("ntb_orders"),
            func.sum(f.c.ntb_sales).label("ntb_sales")).where(and_(
                f.c.profile_id.in_([int(p) for p in pids]), f.c.date >= start,
                f.c.date <= end)).group_by(f.c.profile_id, f.c.ad_product), cx)
