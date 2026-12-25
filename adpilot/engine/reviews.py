"""Product-level sales drops that nothing on the listing explains, such as bad reviews.

A lost Buy Box, a suppressed listing or a stock-out stop a product's ads within the hour
(see the listing and stock monitors). A wave of bad reviews is quieter: shoppers still
see the product and still click, they just buy less. On one product that takes about a
day of data to tell apart from bad luck, so this monitor works on complete days:

* units sold (Selling Partner API, ads and organic) over the last 2 days fall well below
  the product's usual level, after allowing for how the rest of the brand moved
  (a sale day or a slow week moves every product);
* shoppers are still clicking its ads (so this is conversion, not traffic);
* no stock-out or listing problem explains it.

Where Amazon's Customer Feedback API is available (US, UK, EU and Japan; not India yet)
the alert names the negative review topics that grew. Elsewhere it lists the usual causes
to check. AdPilot does not change bids for this itself: the bid optimiser already reacts
to the higher ACoS, and the fix (reviews, price, content) is a person's.
"""
from __future__ import annotations

import math
from datetime import timedelta

import pandas as pd
from sqlalchemy import and_, func, select

from adpilot.engine.decisions import Decision
from adpilot.engine.monitors import (
    Alert,
    _alerts,
    _sku_ads,
    listing_problems,
    product_names,
    stock_cover,
)
from adpilot.engine.optimise import Context
from adpilot.store import schema as S

RECENT_DAYS = 2
BASE_DAYS = 14
MIN_EXPECTED = 20.0  # units expected over the recent days before a drop can be judged
DROP = 0.6  # observed below 60% of expected ...
P_VALUE = 0.001  # ... and under a 0.1% chance of being bad luck
CLICKS_HELD = 0.7  # ad clicks at least 70% of usual: shoppers still come
RECOVERED = 0.8  # an open alert stays until sales are back above 80% of expected
TOPIC_IMPACT = -0.2  # a negative topic that costs at least 0.2 stars


def _p_low(k: float, mu: float) -> float:
    """P(X <= k), X ~ Poisson(mu), with a normal approximation for big mu."""
    if mu > 400:
        z = (k + 0.5 - mu) / math.sqrt(mu)
        return 0.5 * math.erfc(-z / math.sqrt(2))
    k = math.floor(k)
    term = total = math.exp(-mu)
    for i in range(1, k + 1):
        term *= mu / i
        total += term
    return min(total, 1.0)


def _daily(ctx: Context, table, value) -> pd.DataFrame:
    start = ctx.today - timedelta(days=RECENT_DAYS + BASE_DAYS)
    with ctx.db.connect() as cx:
        return pd.DataFrame(cx.execute(select(table.c.date, table.c.sku,
                                              func.sum(value).label("v")).where(and_(
            table.c.profile_id == ctx.p.profile_id, table.c.date >= start,
            table.c.date < ctx.today)).group_by(table.c.date, table.c.sku)).all(),
            columns=["date", "sku", "v"])


def _open_slumps(ctx: Context) -> set[str]:
    a = S.monitor_alerts
    with ctx.db.connect() as cx:
        return set(cx.execute(select(a.c.scope_id).where(and_(
            a.c.profile_id == ctx.p.profile_id, a.c.kind == "conversion_slump",
            a.c.resolved_at.is_(None)))).scalars())


def slumps(ctx: Context) -> list[dict]:
    """Products selling far below normal while their ads still get clicks.

    Opening an alert takes strong evidence. Once open, it stays until sales recover:
    AdPilot trims the product's bids as its ACoS rises, so its clicks fall, and that must
    not make the problem look solved."""
    still_open = _open_slumps(ctx)
    units = _daily(ctx, S.sales_daily, S.sales_daily.c.units)
    if not len(units):
        return []
    cut = ctx.today - timedelta(days=RECENT_DAYS)
    units["recent"] = units.date >= cut
    g = units.groupby(["sku", "recent"])["v"].sum().unstack(fill_value=0)
    if True not in g or False not in g:
        return []
    base_days = units[~units.recent].date.nunique()
    if base_days < 7:
        return []
    g["base_rate"] = g[False] / base_days
    clicks = _daily(ctx, S.fact_product_daily, S.fact_product_daily.c.clicks)
    clicks["recent"] = clicks.date >= cut
    c = clicks.groupby(["sku", "recent"])["v"].sum().unstack(fill_value=0) if len(clicks) \
        else pd.DataFrame()
    out = []
    for sku, r in g.iterrows():
        others = g.drop(index=sku)
        brand_ratio = (others[True].sum() / (others["base_rate"].sum() * RECENT_DAYS)
                       if others["base_rate"].sum() else 1.0)
        expected = r["base_rate"] * RECENT_DAYS * brand_ratio
        observed = float(r[True])
        p = _p_low(observed, expected) if expected else 1.0
        if sku in still_open:
            if expected and observed < RECOVERED * expected:
                out.append({"sku": sku, "observed": int(observed),
                            "expected": round(expected, 1),
                            "ratio": round(observed / expected, 2), "p": p,
                            "clicks_vs_usual": None})
            continue
        if expected < MIN_EXPECTED or observed >= DROP * expected or p >= P_VALUE:
            continue
        held = None
        if len(c) and sku in c.index and True in c and False in c:
            usual = c.loc[sku, False] / base_days * RECENT_DAYS
            held = float(c.loc[sku, True] / usual) if usual else None
        if held is not None and held < CLICKS_HELD:
            continue  # traffic fell (ads paused, bids cut): not a conversion problem
        out.append({"sku": sku, "observed": int(observed), "expected": round(expected, 1),
                    "ratio": round(observed / expected, 2), "p": p,
                    "clicks_vs_usual": round(held, 2) if held is not None else None})
    return out


def rising_complaints(ctx: Context, asin: str) -> list[dict]:
    """Negative review topics in the latest week that are new or grew a lot."""
    t = S.review_topics
    with ctx.db.connect() as cx:
        df = pd.DataFrame(cx.execute(select(t.c.week, t.c.topic, t.c.mentions_pct,
                                            t.c.star_impact).where(and_(
            t.c.profile_id == ctx.p.profile_id, t.c.asin == asin,
            t.c.sentiment == "negative"))).all(),
            columns=["week", "topic", "mentions_pct", "star_impact"])
    if not len(df):
        return []
    latest = df.week.max()
    now = df[df.week == latest]
    before = df[df.week < latest - timedelta(days=21)].groupby("topic")["mentions_pct"].max()
    out = []
    for r in now.itertuples(index=False):
        was = float(before.get(r.topic, 0.0))
        if (r.star_impact or 0) <= TOPIC_IMPACT and (r.mentions_pct or 0) >= max(2 * was, 5):
            out.append({"topic": r.topic, "mentions_pct": r.mentions_pct, "was_pct": was,
                        "star_impact": r.star_impact})
    return out


def watch_product_conversion(ctx: Context) -> list[Decision]:
    alerts = _alerts(ctx)
    found = slumps(ctx)
    if not found:
        return []
    names = product_names(ctx)
    listing = listing_problems(ctx)
    cov = stock_cover(ctx)
    out_of_stock = set(cov[cov.quantity <= 0].sku) if len(cov) else set()
    ads = _sku_ads(ctx)
    advertised = set(ads[ads.state == "ENABLED"].sku) if len(ads) else set()
    with ctx.db.connect() as cx:
        asins = dict(cx.execute(select(S.listing_status.c.sku, S.listing_status.c.asin).where(
            S.listing_status.c.profile_id == ctx.p.profile_id).distinct()).all())
    for f in found:
        sku = f["sku"]
        if sku in listing or sku in out_of_stock or sku not in advertised:
            continue
        nm = names.get(sku, sku)
        drop = 1 - f["ratio"]
        clicks = (f" Ad clicks are at {f['clicks_vs_usual']:.0%} of usual, so shoppers still "
                  "come but buy less." if f["clicks_vs_usual"] is not None else "")
        topics = rising_complaints(ctx, asins.get(sku)) if asins.get(sku) else []
        if topics:
            why = "Customer reviews point to: " + "; ".join(
                f"\"{x['topic']}\" (now in {x['mentions_pct']:.0f}% of reviews, about "
                f"{abs(x['star_impact']):.1f} stars off the rating)" for x in topics) + "."
        else:
            why = ("Nothing on the listing explains it: it is in stock, buyable and holds the "
                   "Buy Box. Check recent reviews and the star rating, a price change, a "
                   "competitor deal, and whether images or the title changed.")
        alerts.append(Alert("conversion_slump", sku, "warning",
                            f"{nm} sales are down {drop:.0%}", (
            f"It sold {f['observed']} units in the last {RECENT_DAYS} days against about "
            f"{f['expected']:.0f} expected from its usual level and how the rest of the brand "
            f"did.{clicks} {why} AdPilot's bid optimiser trims its bids as ACoS rises; "
            "fixing the cause is the way back."), {**f, "topics": topics}))
    return []
