"""Monitors: watch every account around the clock and act when something breaks.

* Anomalies (from the hourly Marketing Stream): conversion-rate crash, click-through
  drop, CPC jump, spend spike, a campaign that suddenly stops serving, a campaign out
  of budget. A conversion crash also cuts bids (one capped step) until it recovers,
  then restores them.
* Stock-aware: days of cover per SKU from inventory and sales velocity. Bids come down
  when stock is about to run out, ads pause at stock-out and resume after a restock.
* Event mode: budgets ramp up before a big sale using last year's lift for the same
  sale, pacing is watched hourly during it, and budgets cool down afterwards.

Monitors write business alerts (``monitor_alerts``) and decisions. Alerts are raised
even when the kill switch is on; decisions are not.
"""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
from sqlalchemy import and_, func, or_, select, update

from adpilot import sales_calendar as cal
from adpilot.engine import data as D
from adpilot.engine.decisions import Decision
from adpilot.engine.optimise import Context, _inr
from adpilot.engine.share import watch_brand_terms
from adpilot.store import schema as S

MODULE = "monitor"
CRASH_WINDOWS = (3, 6, 9, 12)  # hours
CRASH_MIN_EXPECTED = 4.0  # expected orders in the window before a drop can be judged
CRASH_RATIO = 0.4  # observed below 40% of expected ...
CRASH_P = 0.001  # ... and less than a 0.1% chance of being bad luck (it is checked
# over 4 windows every hour, so a looser bar raises false alarms several times a week)
CRASH_CONFIRM = True  # cut bids only when the crash is still there an hour later
CVR_PRIOR_CLICKS = 50.0  # target-level conversion rate, shrunk toward its campaign's
RECOVER_MIN_EXPECTED = 3.0
RECOVER_RATIO = 0.6
RECOVER_MAX_HOURS = 6
CTR_MIN_EXPECTED = 30.0
CPC_JUMP = 1.5
CPC_MIN_CLICKS = 40
SPEND_SPIKE = 2.0
SPEND_SPIKE_MIN = 1000.0  # INR expected in the window
ZERO_IMP_HOURS = 3
ZERO_IMP_MIN_EXPECTED = 150
CUT_COOLDOWN = timedelta(hours=6)
RESTORE_LOOKBACK = timedelta(days=3)
LOW_COVER_DAYS = 2.0
PAUSE_COVER_DAYS = 0.5
RESUME_COVER_DAYS = 3.0
VELOCITY_DAYS = 7
EVENT_RAMP_DAYS = 3  # start raising budgets this many days before a sale
EVENT_COOL_DAYS = 3
LISTING_STALE = timedelta(hours=3)  # ignore listing data older than this


# ------------------------------------------------------------------ helpers
def poisson_cdf(k: float, mu: float) -> float:
    """P(X <= k) for X ~ Poisson(mu)."""
    k = math.floor(k)
    if k < 0:
        return 0.0
    term = total = math.exp(-mu)
    for i in range(1, k + 1):
        term *= mu / i
        total += term
    return min(total, 1.0)


def _n(k: int, word: str) -> str:
    return f"{k} {word}{'' if k == 1 else 's'}"


class Alert:
    def __init__(self, kind, scope_id, severity, title, message, details=None):
        self.kind, self.scope_id, self.severity = kind, str(scope_id), severity
        self.title, self.message, self.details = title, message, details or {}


def _alerts(ctx: Context) -> list[Alert]:
    if not hasattr(ctx, "alerts"):
        ctx.alerts = []
    return ctx.alerts


def _window(ctx: Context, hours: int) -> pd.DataFrame:
    """Stream rows for the last ``hours`` complete hours, with each hour's settle share."""
    end = ctx.now.replace(minute=0, second=0, microsecond=0)
    df = D.hourly(ctx.db, ctx.p.profile_id, end - timedelta(hours=hours), end)
    if len(df):
        age = (ctx.now - pd.to_datetime(df["hour"])).dt.total_seconds() / 3600 - 0.5
        df["visible"] = [D.visible_share(max(a, 0)) for a in age]
    return df


def _baseline(ctx: Context) -> pd.DataFrame:
    """Per campaign: 14-day lag-corrected daily averages and rates from reports."""
    cd = ctx.cdays
    if not len(cd):
        return pd.DataFrame()
    g = cd.groupby("campaign_id")[["impressions", "clicks", "spend", "orders"]].sum()
    days = max(cd["date"].nunique(), 1)
    g["ctr"] = g.clicks / g.impressions.where(g.impressions > 0)
    g["cvr"] = g.orders / g.clicks.where(g.clicks > 0)
    g["cpc"] = g.spend / g.clicks.where(g.clicks > 0)
    for c in ("impressions", "clicks", "spend", "orders"):
        g[f"{c}_day"] = g[c] / days
    return g


def _hour_index(df: pd.DataFrame) -> np.ndarray:
    return pd.to_datetime(df["hour"]).dt.hour.to_numpy()


def _target_cvr(ctx: Context, base: pd.DataFrame) -> dict[str, float]:
    """Per keyword/target: its own 14-day conversion rate, shrunk toward its campaign's.
    The mix of search terms behind a campaign changes as AdPilot works (new exact
    keywords, negatives), so campaign averages alone drift and fake crashes."""
    tw = D.target_window(ctx.db, ctx.p.profile_id, ctx.today, 14)
    if not len(tw):
        return {}
    camp = base["cvr"].reindex(tw["campaign_id"]).fillna(0).to_numpy()
    k = CVR_PRIOR_CLICKS
    cvr = (tw["orders"].to_numpy() + k * camp) / (tw["clicks"].to_numpy() + k)
    return dict(zip(tw["target_id"].astype(str), cvr))


def _expected_orders(w: pd.DataFrame, base: pd.DataFrame,
                     tcvr: dict[str, float] | None = None) -> tuple[float, float]:
    """Expected visible orders for the window's clicks, and what was observed."""
    w = w[w.campaign_id.isin(base.index)]
    if not len(w):
        return 0.0, 0.0
    cvr = base.loc[w.campaign_id, "cvr"].fillna(0).to_numpy()
    if tcvr:
        own = w["target_id"].astype(str).map(tcvr).to_numpy(dtype=float)
        cvr = np.where(np.isnan(own), cvr, own)
    exp = (w["clicks"].to_numpy() * cvr * D.DEFAULT_HOUR_CVR[_hour_index(w)]
           * w["visible"].to_numpy()).sum()
    return float(exp), float(w["orders"].sum())


def _live_targets(ctx: Context, campaign_ids=None) -> pd.DataFrame:
    rows = []
    for et in ("keyword", "target"):
        e = D.entities_of(ctx.db, ctx.p.profile_id, et)
        if len(e):
            rows.append(e)
    if not rows:
        return pd.DataFrame()
    e = pd.concat(rows, ignore_index=True)
    e = e[(e.state == "ENABLED") & e.bid.notna() & e.campaign_id.map(ctx.live)]
    if campaign_ids is not None:
        e = e[e.campaign_id.isin(set(campaign_ids))]
    e = e.copy()
    e["label"] = [f"{d.get('keywordText')} ({str(d.get('matchType')).lower()})"
                  if d.get("keywordText") else D._expr_label(d.get("expression"))
                  for d in e["data"]]
    return e


def _decisions_since(ctx: Context, since: datetime, statuses=("executed",)) -> pd.DataFrame:
    t = S.decisions
    df = D._df(ctx.db, select(t).where(and_(
        t.c.profile_id == ctx.p.profile_id, t.c.module == MODULE,
        t.c.status.in_(statuses), t.c.created_at >= since)))
    if len(df):
        df["kind"] = [(e or {}).get("kind") for e in df["evidence"]]
    return df


def _reshaped_by_adpilot(ctx: Context) -> set[str]:
    """Campaigns whose traffic AdPilot itself moved: negatives added or search terms
    moved to Exact in the last 7 days, or bids/states changed in the last 48 hours.
    A drop to zero there is expected, not a fault."""
    t = S.decisions
    with ctx.db.connect() as cx:
        rows = cx.execute(select(t.c.campaign_id, t.c.evidence, t.c.action,
                                 t.c.current_value, t.c.proposed_value).where(and_(
            t.c.profile_id == ctx.p.profile_id, t.c.status == "executed", or_(
                and_(t.c.action.in_(["create_negative", "create_keyword", "create_target",
                                     "create_negative_target"]),
                     t.c.created_at >= ctx.now - timedelta(days=7)),
                and_(t.c.action.in_(["set_bid", "set_state", "set_placement_top"]),
                     t.c.created_at >= ctx.now - timedelta(hours=48)))))).all()
    out, pushed = set(), set()
    for cid, ev, action, cur, new in rows:
        out.add(str(cid))
        src = (ev or {}).get("source_campaign_id")
        if src:
            out.add(str(src))
        if action in ("create_keyword", "create_target") or (
                action == "set_bid" and _f(new) > _f(cur)):
            pushed.add(str(cid))
    # campaigns for the same product compete for the same searches: a higher bid in the
    # Exact campaign can take all of the Broad campaign's traffic, as intended
    ads = _sku_ads(ctx)
    if pushed and len(ads):
        live = ads[ads.state == "ENABLED"]
        skus = set(live[live.campaign_id.astype(str).isin(pushed)].sku)
        out |= set(live[live.sku.isin(skus)].campaign_id.astype(str))
    return out


def _last_restore(ctx: Context, kind: str) -> datetime | None:
    d = _decisions_since(ctx, ctx.now - timedelta(hours=24), ("proposed", "executed",
                                                                 "shadow"))
    if not len(d):
        return None
    d = d[d.kind.fillna("").isin([f"{kind}_restore", f"{kind}_rise"])]
    return pd.to_datetime(d["created_at"]).max() if len(d) else None


def _still_cut(ctx: Context, kind: str) -> set[str]:
    """Entities AdPilot cut for ``kind`` that have not been restored since."""
    d = _decisions_since(ctx, ctx.now - RESTORE_LOOKBACK, getattr(ctx, "made", ("executed",)))
    if not len(d):
        return set()
    restored = set(d[d.kind.fillna("").isin([f"{kind}_restore", f"{kind}_rise"])].entity_id)
    return set(d[(d.kind == kind) & (d.action == "set_bid")].entity_id) - restored


def _f(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _same_hours_last_week(ctx: Context, end: datetime, hours: int) -> float | None:
    """Average spend in the same clock hours on each of the previous 7 days. This follows
    the account's own daily rhythm and its current level (after AdPilot's own changes),
    so a spike means something new, not the shape of the day."""
    h = S.stream_hourly
    days = []
    with ctx.db.connect() as cx:
        for d in range(1, 8):
            stop = end - timedelta(days=d)
            v = cx.execute(select(func.count(func.distinct(h.c.hour)),
                                  func.coalesce(func.sum(h.c.cost), 0)).where(and_(
                h.c.profile_id == ctx.p.profile_id, h.c.hour >= stop - timedelta(hours=hours),
                h.c.hour < stop))).one()
            if v[0] >= hours - 1:  # that window is (almost) fully covered
                days.append(float(v[1]))
    return sum(days) / len(days) if len(days) >= 3 else None


def _cut_bids(ctx: Context, targets: pd.DataFrame, kind: str, trigger: str, effect: str,
              evidence: dict, pct: float | None = None) -> list[Decision]:
    """One capped step down on each target (skipping ones cut recently)."""
    out = []
    recent = set(_decisions_since(ctx, ctx.now - CUT_COOLDOWN,
                                  getattr(ctx, "made", ("executed",)))
                 .entity_id) if len(
        targets) else set()
    step = min(pct or ctx.lim.max_bid_change_pct, ctx.lim.max_bid_change_pct)
    for r in targets.itertuples(index=False):
        ok, _ = ctx.p.can_change(r.campaign_id)
        if not ok or r.entity_id in recent:
            continue
        bid = float(r.bid)
        new = round(max(bid * (1 - step), ctx.lim.min_bid), 2)
        if new >= bid - 0.005:
            continue
        out.append(Decision(
            profile_id=ctx.p.profile_id, module=MODULE, entity_type=r.entity_type,
            entity_id=r.entity_id, campaign_id=r.campaign_id, ad_group_id=r.ad_group_id,
            action="set_bid", current_value=bid, proposed_value=new, trigger=trigger,
            evidence={**evidence, "kind": kind, "bid_before": bid,
                      "campaign": ctx.campaign_name(r.campaign_id)},
            expected_effect=effect, confidence=0.7, label=r.label,
            explanation=(f"Lowering the bid for {r.label} from {_inr(bid)} to {_inr(new)} "
                         f"(-{step:.0%}) because {trigger}. Expected effect: {effect}.")))
    return out


# --------------------------------------------------------------- anomalies
def watch_anomalies(ctx: Context) -> list[Decision]:
    out: list[Decision] = []
    alerts = _alerts(ctx)
    base = _baseline(ctx)
    if not len(base):
        return out
    w12 = _window(ctx, max(CRASH_WINDOWS) + 1)  # +1: the confirmation window
    if not len(w12):
        return out
    end = ctx.now.replace(minute=0, second=0, microsecond=0)
    hours = pd.to_datetime(w12["hour"])

    # 1. conversion-rate crash (account-wide), judged over 3, 6 and 12 hours
    crash = None
    # recovered: the latest hours, taken back just far enough to hold enough expected
    # orders, convert near normal again. Bids cut during a crash shrink traffic, so a
    # fixed 3-hour window could stay too thin to ever show the recovery.
    tcvr = _target_cvr(ctx, base)
    recovered = False
    for h in range(3, RECOVER_MAX_HOURS + 1):
        exp_r, obs_r = _expected_orders(w12[hours >= end - timedelta(hours=h)], base, tcvr)
        if exp_r >= RECOVER_MIN_EXPECTED:
            recovered = obs_r >= RECOVER_RATIO * exp_r
            break
    # after a recovery, hours from before it no longer count: they would re-open the
    # crash from old evidence once the long window still covers them
    since_ok = _last_restore(ctx, "cvr_drop")

    def judge(stop):
        for h in CRASH_WINDOWS:
            w = w12[(hours >= stop - timedelta(hours=h)) & (hours < stop)]
            if since_ok is not None:
                w = w[pd.to_datetime(w["hour"]) >= since_ok]
            exp, obs = _expected_orders(w, base, tcvr)
            if exp < CRASH_MIN_EXPECTED:
                continue
            p = poisson_cdf(obs, exp)
            if obs < CRASH_RATIO * exp and p < CRASH_P:
                return {"window_hours": h, "expected_orders": round(exp, 1),
                        "orders": int(obs), "clicks": int(w["clicks"].sum()),
                        "p_value": round(p, 5), "since": str(w["hour"].min())}
        return None
    if not recovered:
        crash = judge(end)
        # one unlucky hour can fake a crash; it must also show without the latest hour
        if crash and CRASH_CONFIRM and not judge(end - timedelta(hours=1)):
            crash = None
    if crash:
        orders = _n(crash["orders"], "order")
        msg = (f"{'Only ' + orders if crash['orders'] else 'No orders'} from {crash['clicks']} clicks in the last "
               f"{crash['window_hours']} hours, against about {crash['expected_orders']:.0f} "
               f"expected at this time of day (chance of bad luck: "
               f"{crash['p_value']:.1%}). Check the listings for a lost Buy Box, price "
               f"change, suppressed listing or bad reviews. AdPilot has lowered bids one step to "
               f"limit wasted spend, and puts them back once conversions recover.")
        alerts.append(Alert("cvr_drop", ctx.p.profile_id, "critical",
                            "Conversion rate crashed", msg, crash))
        w = w12[hours >= end - timedelta(hours=crash["window_hours"])]
        hit = w.groupby("campaign_id")["clicks"].sum()
        # the crash was already confirmed without the latest hour, so act on it now
        tg = _live_targets(ctx, hit[hit > 0].index)
        # one step per keyword per crash: deeper cuts lose top-of-search placements,
        # whose shoppers convert best, which would keep conversions looking crashed
        # after the cause is gone
        held = _still_cut(ctx, "cvr_drop")
        if len(tg) and held:
            tg = tg[~tg.entity_id.isin(held)]
        trig = (f"conversions crashed: {orders} from {crash['clicks']} "
                f"clicks in {crash['window_hours']} hours vs ~{crash['expected_orders']:.0f} "
                f"expected")
        out += _cut_bids(ctx, tg, "cvr_drop", trig, "limits spend on clicks that are not "
                         "converting until the cause is fixed", crash)
    else:
        out += _restore_after(ctx, "cvr_drop", "conversions are back to normal")

    w6 = w12[hours >= end - timedelta(hours=6)]
    if len(w6):
        hs = _hour_index(w6)
        # 2. click-through drop (per account)
        b = base.loc[base.index.intersection(w6.campaign_id.unique())]
        ctr = b["ctr"].reindex(w6.campaign_id).fillna(0).to_numpy()
        exp_clicks = float((w6["impressions"].to_numpy() * ctr).sum())
        clicks = float(w6["clicks"].sum())
        if exp_clicks >= CTR_MIN_EXPECTED and clicks < 0.5 * exp_clicks and poisson_cdf(
                clicks, exp_clicks) < CRASH_P:
            alerts.append(Alert("ctr_drop", ctx.p.profile_id, "warning",
                                "Click-through rate dropped", (
                f"{int(clicks)} clicks from {int(w6['impressions'].sum()):,} impressions in "
                f"6 hours, about half the usual {exp_clicks:.0f}. A competitor may have a "
                f"better offer or the main image or price changed."),
                {"clicks": int(clicks), "expected_clicks": round(exp_clicks, 1)}))
        # 3. CPC jump (per campaign)
        g = w6.groupby("campaign_id")[["clicks", "cost", "impressions"]].sum()
        for cid, r in g.iterrows():
            if cid not in base.index or r.clicks < CPC_MIN_CLICKS:
                continue
            cpc, usual = r.cost / r.clicks, base.loc[cid, "cpc"]
            if usual and cpc > CPC_JUMP * usual:
                alerts.append(Alert("cpc_jump", cid, "warning", "CPC jumped", (
                    f"{ctx.campaign_name(cid)}: cost per click {_inr(cpc)} over 6 hours vs "
                    f"{_inr(usual)} usually (+{cpc / usual - 1:.0%}). Competitors are "
                    f"bidding harder; AdPilot's bid optimiser will hold the ACoS target."),
                    {"cpc": round(cpc, 2), "usual_cpc": round(float(usual), 2)}))
        # 4. spend spike (per account)
        spend_day = base["spend_day"].sum()
        hours6 = sorted(set(hs))
        exp_spend = _same_hours_last_week(ctx, end, 6)
        if exp_spend is None:  # too little hourly history: fall back to the daily reports
            exp_spend = float(spend_day * D.DEFAULT_HOUR_SHARE[hours6].sum())
        spend = float(w6["cost"].sum())
        if exp_spend >= SPEND_SPIKE_MIN and spend > SPEND_SPIKE * exp_spend:
            alerts.append(Alert("spend_spike", ctx.p.profile_id, "warning", "Spend spike", (
                f"{_inr(spend)} spent in 6 hours, {spend / exp_spend:.1f}x the usual "
                f"{_inr(exp_spend)} for these hours. The daily spend ceiling still applies."),
                {"spend": round(spend, 2), "expected_spend": round(exp_spend, 2)}))

    # 5. campaign stopped serving, 6. out of budget
    usage = _budget_usage_today(ctx)
    w3 = w12[hours >= end - timedelta(hours=ZERO_IMP_HOURS)]
    imp3 = w3.groupby("campaign_id")["impressions"].sum() if len(w3) else pd.Series(
        dtype=float)
    last_hours = sorted({end - timedelta(hours=i + 1) for i in range(ZERO_IMP_HOURS)})
    share3 = float(D.DEFAULT_HOUR_SHARE[[h.hour for h in last_hours]].sum())
    oos = _out_of_stock_campaigns(ctx)
    recently_capped = _capped_since(ctx, end - timedelta(hours=ZERO_IMP_HOURS + 1))
    # campaigns AdPilot itself changed in the window, or with no live ad, are explained
    ours = _decisions_since(ctx, end - RESTORE_LOOKBACK)
    explained = set()
    if len(ours):
        recent = ours[ours.created_at >= end - timedelta(hours=ZERO_IMP_HOURS + 1)]
        restored = set(ours[ours.kind.fillna("").str.endswith("_restore")].entity_id)
        held_down = ours[ours.kind.isin(["cvr_drop", "low_stock"])
                         & ~ours.entity_id.isin(restored)]
        explained = set(recent.campaign_id) | set(held_down.campaign_id)
    ads = _sku_ads(ctx)
    if len(ads):
        explained |= set(ads.campaign_id) - set(ads[ads.state == "ENABLED"].campaign_id)
    explained |= _reshaped_by_adpilot(ctx)
    for cid in base.index:
        if not ctx.live(cid):
            continue
        used, ran_out = usage.get(cid, (None, None))
        if used is not None and used >= 99.5:
            if ran_out is not None and ran_out.hour <= 21 and ran_out.hour > 0:
                alerts.append(Alert("out_of_budget", cid, "warning", "Out of budget", (
                    f"{ctx.campaign_name(cid)} used its whole daily budget "
                    f"({_inr(ctx.camps.loc[cid, 'budget'])}) by {ran_out:%H:00} and stopped "
                    f"showing for the rest of the day. The budget optimiser raises it if "
                    f"the campaign meets its goal."), {"usage_pct": used,
                                                       "ran_out_at": str(ran_out)}))
            continue
        if cid in recently_capped or cid in explained:
            continue  # out of budget, ads paused or just changed by AdPilot: not a fault
        exp_imp = float(base.loc[cid, "impressions_day"]) * share3
        if exp_imp >= ZERO_IMP_MIN_EXPECTED and imp3.get(cid, 0) == 0 and cid not in oos:
            alerts.append(Alert("zero_impressions", cid, "critical", "Campaign stopped serving", (
                f"{ctx.campaign_name(cid)} had no impressions for {ZERO_IMP_HOURS} hours "
                f"(about {exp_imp:,.0f} expected) though it is enabled, in budget and in "
                f"stock. Check for a suppressed listing, a policy rejection or lost Buy Box."),
                {"expected_impressions": round(exp_imp)}))
    return out


def _budget_usage_today(ctx: Context) -> dict[str, tuple[float, datetime | None]]:
    """Per campaign: latest budget usage today and when it first hit 100%. Usage
    messages are stamped at the end of the hour they cover, so midnight is yesterday."""
    b = S.budget_usage
    start = datetime.combine(ctx.today, datetime.min.time())
    df = D._df(ctx.db, select(b.c.campaign_id, b.c.observed_at, b.c.usage_pct).where(and_(
        b.c.profile_id == ctx.p.profile_id, b.c.observed_at > start,
        b.c.observed_at <= ctx.now)).order_by(b.c.observed_at))
    out = {}
    for cid, g in df.groupby("campaign_id"):
        full = g[g.usage_pct >= 99.5]
        out[cid] = (float(g.usage_pct.iloc[-1]),
                    full.observed_at.iloc[0] if len(full) else None)
    return out


def _capped_since(ctx: Context, since: datetime) -> set[str]:
    b = S.budget_usage
    with ctx.db.connect() as cx:
        return {r[0] for r in cx.execute(select(b.c.campaign_id).where(and_(
            b.c.profile_id == ctx.p.profile_id, b.c.observed_at >= since,
            b.c.usage_pct >= 99.5)).distinct())}


def _restore_after(ctx: Context, kind: str, why: str) -> list[Decision]:
    """Put bids back once the problem behind an earlier monitor cut has cleared."""
    out = []
    done = _decisions_since(ctx, ctx.now - RESTORE_LOOKBACK)
    if not len(done):
        return out
    restored = set(done[done.kind == f"{kind}_restore"].entity_id)
    cuts = done[(done.kind == kind) & (done.action == "set_bid")].sort_values("created_at")
    tg = _live_targets(ctx)
    cur = dict(zip(tg.entity_id, tg.bid)) if len(tg) else {}
    labels = dict(zip(tg.entity_id, tg.label)) if len(tg) else {}
    first = cuts.groupby("entity_id").first()
    for eid, r in first.iterrows():
        if eid in restored or eid not in cur:
            continue
        before = float(r.evidence.get("bid_before") or r.current_value)
        bid = float(cur[eid])
        if bid >= before - 0.005:
            continue
        new = round(min(before, bid * (1 + ctx.lim.max_bid_change_pct)), 2)
        out.append(Decision(
            profile_id=ctx.p.profile_id, module=MODULE, entity_type=r.entity_type,
            entity_id=eid, campaign_id=r.campaign_id, ad_group_id=r.ad_group_id,
            action="set_bid", current_value=bid, proposed_value=new,
            trigger=f"{why}; restoring the bid AdPilot cut", label=labels.get(eid),
            evidence={"kind": f"{kind}_restore" if new >= before - 0.005 else kind + "_rise",
                      "bid_before": before},
            expected_effect="returns to normal traffic", confidence=0.7,
            explanation=(f"Raising the bid for {labels.get(eid)} from {_inr(bid)} back toward "
                         f"{_inr(before)} (now {_inr(new)}) because {why}.")))
    return out


# -------------------------------------------------------------------- stock
def stock_cover(ctx: Context) -> pd.DataFrame:
    """Per SKU: latest quantity, units sold per day (7 days) and days of cover."""
    inv, sd = S.inventory, S.sales_daily
    with ctx.db.connect() as cx:
        last = cx.execute(select(func.max(inv.c.observed_at)).where(
            inv.c.profile_id == ctx.p.profile_id)).scalar()
        if last is None:
            return pd.DataFrame(columns=["sku", "quantity", "velocity", "cover_days"])
        q = pd.DataFrame(cx.execute(select(inv.c.sku, inv.c.quantity).where(and_(
            inv.c.profile_id == ctx.p.profile_id, inv.c.observed_at == last))).all(),
            columns=["sku", "quantity"])
        v = pd.DataFrame(cx.execute(select(sd.c.sku, func.sum(sd.c.units)).where(and_(
            sd.c.profile_id == ctx.p.profile_id,
            sd.c.date >= ctx.today - timedelta(days=VELOCITY_DAYS),
            sd.c.date < ctx.today)).group_by(sd.c.sku)).all(), columns=["sku", "units"])
    q = q.merge(v, on="sku", how="left").fillna({"units": 0})
    q["velocity"] = q["units"].astype(float) / VELOCITY_DAYS
    q["cover_days"] = [qq / vv if vv > 0 else math.inf for qq, vv in zip(q.quantity,
                                                                          q.velocity)]
    return q.drop(columns=["units"])


def _sku_ads(ctx: Context) -> pd.DataFrame:
    ads = D.entities_of(ctx.db, ctx.p.profile_id, "productAd")
    if not len(ads):
        return ads
    ads["sku"] = ads["name"]
    per_group = ads[ads.state != "ARCHIVED"].groupby("ad_group_id")["sku"].nunique()
    ads["single_sku_group"] = ads.ad_group_id.map(per_group).eq(1)
    return ads


def _out_of_stock_campaigns(ctx: Context) -> set[str]:
    cov = stock_cover(ctx)
    ads = _sku_ads(ctx)
    if not len(cov) or not len(ads):
        return set()
    zero = set(cov[cov.quantity <= 0].sku) | set(listing_problems(ctx))
    camp = ads.groupby("campaign_id")["sku"].agg(set)
    return {c for c, skus in camp.items() if skus <= zero}


# ------------------------------------------------------------------ listings
def product_names(ctx: Context) -> dict[str, str]:
    """SKU -> "Kelvora 750W mixer grinder (KEL-MG1)", for alerts people read."""
    inv = S.inventory
    with ctx.db.connect() as cx:
        rows = cx.execute(select(inv.c.sku, func.max(inv.c.product_name)).where(
            inv.c.profile_id == ctx.p.profile_id).group_by(inv.c.sku)).all()
    return {sku: f"{name} ({sku})" if name else sku for sku, name in rows}


def latest_listings(ctx: Context) -> pd.DataFrame:
    t = S.listing_status
    with ctx.db.connect() as cx:
        last = cx.execute(select(func.max(t.c.observed_at)).where(
            t.c.profile_id == ctx.p.profile_id)).scalar()
        if last is None or ctx.now - last > LISTING_STALE:
            return pd.DataFrame()
        return pd.DataFrame([dict(r._mapping) for r in cx.execute(select(t).where(and_(
            t.c.profile_id == ctx.p.profile_id, t.c.observed_at == last)))])


def listing_problems(ctx: Context) -> dict[str, dict]:
    """SKUs whose ads cannot serve right now because of the listing itself:
    {sku: {"kind": "listing_suppressed" | "buy_box_lost", ...}}. Out of stock is
    handled by the stock monitor."""
    df = latest_listings(ctx)
    out: dict[str, dict] = {}
    for r in df.itertuples(index=False) if len(df) else ():
        if not r.buyable and r.issues:
            out[r.sku] = {"kind": "listing_suppressed", "asin": r.asin,
                          "issues": r.issues}
        elif r.buyable and r.has_buy_box is False:
            out[r.sku] = {"kind": "buy_box_lost", "asin": r.asin,
                          "seller": r.featured_seller,
                          "price": float(r.featured_price) if r.featured_price is not None
                          else None}
    return out


def watch_listings(ctx: Context) -> list[Decision]:
    """Buy Box loss and suppressed listings, straight from the Selling Partner API.

    Amazon shows Sponsored Products ads only for the featured offer, so either one stops
    a product's ads and most of its sales at once. A drop in conversions alone takes many
    hours to tell apart from bad luck on one product; the listing check sees it within the
    hour. Nothing in the ads can fix it, so AdPilot tells a person what to fix."""
    alerts = _alerts(ctx)
    ads = _sku_ads(ctx)
    names = product_names(ctx)
    for sku, p in listing_problems(ctx).items():
        nm = names.get(sku, sku)
        if len(ads) and not len(ads[(ads.sku == sku) & (ads.state == "ENABLED")]):
            continue  # not advertised: not AdPilot's business
        if p["kind"] == "listing_suppressed":
            why = "; ".join(i.get("message") or i.get("code") or "" for i in p["issues"])
            alerts.append(Alert("listing_suppressed", sku, "critical",
                                f"{nm}: listing suppressed", (
                f"Amazon is not showing this product (ASIN {p['asin']}) to shoppers, so its "
                f"ads and "
                f"organic sales have stopped. Amazon says: {why} Fix the listing in Seller "
                f"Central; ads resume on their own once it is live again."), p))
        else:
            price = f" at {_inr(p['price'])}" if p.get("price") else ""
            alerts.append(Alert("buy_box_lost", sku, "critical", f"{nm} lost the Buy Box", (
                f"Another seller ({p['seller']}) holds the Buy Box (ASIN {p['asin']})"
                f"{price}. Amazon only shows ads for the Buy Box offer, so {sku} ads have "
                f"stopped and most of its sales go to that seller. Check your price, stock "
                f"and delivery promise; ads resume on their own when you win it back."), p))
    return []


def watch_stock(ctx: Context) -> list[Decision]:
    out: list[Decision] = []
    alerts = _alerts(ctx)
    cov = stock_cover(ctx)
    ads = _sku_ads(ctx)
    if not len(cov) or not len(ads):
        return out
    paused_by_us = _decisions_since(ctx, ctx.now - timedelta(days=60),
                                    statuses=("executed",))
    paused_by_us = set(paused_by_us[(paused_by_us.kind == "stock_out") & (
        paused_by_us.action == "set_state")].entity_id) if len(paused_by_us) else set()
    names = product_names(ctx)
    for r in cov.itertuples(index=False):
        nm = names.get(r.sku, r.sku)
        sku_ads = ads[ads.sku == r.sku]
        if not len(sku_ads):
            continue
        ev = {"sku": r.sku, "quantity": int(r.quantity), "units_per_day": round(r.velocity, 1),
              "cover_days": None if math.isinf(r.cover_days) else round(r.cover_days, 2)}
        enabled = sku_ads[(sku_ads.state == "ENABLED") & sku_ads.campaign_id.map(ctx.live)]
        if r.quantity <= 0 or r.cover_days <= PAUSE_COVER_DAYS:
            what = "is out of stock" if r.quantity <= 0 else (
                f"has {int(r.quantity)} units left, under {PAUSE_COVER_DAYS * 24:.0f} hours "
                f"of sales")
            alerts.append(Alert("stock_out", r.sku, "critical", f"{nm} {what.split(',')[0]}",
                                ("" if r.quantity <= 0 else f"It {what}. ")
                                + "AdPilot pauses its ads so no money is spent "
                                "sending shoppers to an unavailable product, and resumes them "
                                "after a restock.", ev))
            for a in enabled.itertuples(index=False):
                ok, _ = ctx.p.can_change(a.campaign_id)
                if not ok:
                    continue
                trig = f"{r.sku} {what}"
                out.append(Decision(
                    profile_id=ctx.p.profile_id, module=MODULE, entity_type="productAd",
                    entity_id=a.entity_id, campaign_id=a.campaign_id, ad_group_id=a.ad_group_id,
                    action="set_state", current_value="ENABLED", proposed_value="PAUSED",
                    trigger=trig, evidence={**ev, "kind": "stock_out",
                                            "campaign": ctx.campaign_name(a.campaign_id)},
                    expected_effect="no ad spend on a product shoppers cannot buy",
                    confidence=0.95, label=f"{r.sku} ad in {ctx.campaign_name(a.campaign_id)}",
                    explanation=(f"Pausing the {r.sku} ad in {ctx.campaign_name(a.campaign_id)} "
                                 f"because {trig}. It resumes automatically after a restock.")))
        elif r.cover_days < LOW_COVER_DAYS:
            alerts.append(Alert("low_stock", r.sku, "warning", f"{nm}: stock running low", (
                f"{r.sku} has {int(r.quantity)} units, about {r.cover_days:.1f} days of "
                f"sales at {r.velocity:.0f} a day. AdPilot is lowering its bids to stretch "
                f"the stock until the restock arrives."), ev))
            groups = set(sku_ads[sku_ads.single_sku_group].ad_group_id)
            tg = _live_targets(ctx)
            if len(tg):
                tg = tg[tg.ad_group_id.isin(groups)]
                out += _cut_bids(ctx, tg, "low_stock", f"{r.sku} has only "
                                 f"{r.cover_days:.1f} days of stock left",
                                 "slows sales so the product stays in stock longer", ev)
        elif r.cover_days >= RESUME_COVER_DAYS:
            back = sku_ads[(sku_ads.state == "PAUSED") & sku_ads.entity_id.isin(paused_by_us)]
            if len(back):
                alerts.append(Alert("restocked", r.sku, "info", f"{nm} back in stock", (
                    f"{r.sku} is back in stock ({int(r.quantity)} units, "
                    f"~{r.cover_days:.0f} days). AdPilot is resuming the ads it paused."), ev))
            for a in back.itertuples(index=False):
                out.append(Decision(
                    profile_id=ctx.p.profile_id, module=MODULE, entity_type="productAd",
                    entity_id=a.entity_id, campaign_id=a.campaign_id, ad_group_id=a.ad_group_id,
                    action="set_state", current_value="PAUSED", proposed_value="ENABLED",
                    trigger=f"{r.sku} is back in stock", evidence={**ev, "kind": "restock"},
                    expected_effect="ads serve again", confidence=0.95,
                    label=f"{r.sku} ad in {ctx.campaign_name(a.campaign_id)}",
                    explanation=(f"Resuming the {r.sku} ad in "
                                 f"{ctx.campaign_name(a.campaign_id)}: it is back in stock "
                                 f"with {int(r.quantity)} units (~{r.cover_days:.0f} days).")))
    return out


# -------------------------------------------------------------------- events
def _event_lift(ctx: Context, e: cal.SaleEvent) -> dict[str, float]:
    """Per campaign: spend per day during event ``e`` over the 14 days before it."""
    f = S.fact_placement_daily
    df = D._df(ctx.db, select(f.c.campaign_id, f.c.date, func.sum(f.c.cost).label("cost"))
               .where(and_(f.c.profile_id == ctx.p.profile_id,
                           f.c.date >= e.start - timedelta(days=21), f.c.date <= e.end))
               .group_by(f.c.campaign_id, f.c.date))
    if not len(df):
        return {}
    pre = df[(df.date < e.start - timedelta(days=7))].groupby("campaign_id")["cost"].mean()
    during = df[df.date >= e.start].groupby("campaign_id")["cost"].mean()
    lift = (during / pre).replace([np.inf], np.nan).dropna()
    return {c: float(v) for c, v in lift.items() if v > 0}


def _budget_before(ctx: Context, cid: str, day: date) -> float | None:
    """The campaign's budget as last seen before ``day`` (from entity snapshots)."""
    s = S.entity_snapshots
    with ctx.db.connect() as cx:
        row = cx.execute(select(s.c.data).where(and_(
            s.c.profile_id == ctx.p.profile_id, s.c.entity_type == "campaign",
            s.c.entity_id == str(cid),
            s.c.observed_at < datetime.combine(day, datetime.min.time())))
            .order_by(s.c.observed_at.desc()).limit(1)).scalar()
    if not row:
        return None
    b = row.get("budget")
    return float(b.get("budget") if isinstance(b, dict) else b) if b else None


def watch_events(ctx: Context) -> list[Decision]:
    out: list[Decision] = []
    alerts = _alerts(ctx)
    today = ctx.today
    lim = ctx.lim
    upcoming = next((e for e in cal.EVENTS if 0 < (e.start - today).days <= EVENT_RAMP_DAYS),
                    None)
    live = cal.event_on(today)
    ended = next((e for e in cal.EVENTS if 0 < (today - e.end).days <= EVENT_COOL_DAYS), None)

    if upcoming:
        last = cal.previous_of(upcoming)
        lift = _event_lift(ctx, last) if last else {}
        days_to = (upcoming.start - today).days
        alerts.append(Alert("event_ramp", upcoming.name, "info", f"{upcoming.name} in "
                            f"{days_to} days", (
            f"{upcoming.name} starts {upcoming.start:%d %b}. AdPilot is raising budgets "
            f"step by step toward last year's lift"
            f"{f' ({last.name})' if last else ''} so campaigns don't run dry on day one."),
            {"event": upcoming.name, "last_year": last.name if last else None}))
        for cid, r in ctx.camps.iterrows():
            if r.state != "ENABLED" or not r.budget or cid not in lift:
                continue
            ok, _ = ctx.p.can_change(cid)
            g = ctx.p.goal_for(cid)
            if not ok or (g and g.kind == "spend_cap"):
                continue
            base_budget = _budget_before(ctx, cid, upcoming.start - timedelta(
                days=EVENT_RAMP_DAYS)) or float(r.budget)
            target = base_budget * min(lift[cid], 3.0) if lift[cid] > 1.1 else None
            if not target or target <= r.budget + 1:
                continue
            new = float(math.floor(min(target, r.budget * (1 + lim.max_budget_change_pct))))
            out.append(Decision(
                profile_id=ctx.p.profile_id, module=MODULE, entity_type="campaign",
                entity_id=cid, campaign_id=cid, action="set_budget",
                current_value=float(r.budget), proposed_value=new,
                trigger=f"{upcoming.name} starts in {days_to} days",
                evidence={"kind": "event_ramp", "event": upcoming.name,
                          "last_year": last.name, "last_year_lift": round(lift[cid], 2),
                          "pre_event_budget": base_budget, "ramp_target": round(target)},
                expected_effect="enough budget to keep serving through the sale's peak",
                confidence=0.6, label=ctx.campaign_name(cid),
                explanation=(f"Raising the budget for {ctx.campaign_name(cid)} from "
                             f"{_inr(r.budget)} to {_inr(new)}: {upcoming.name} starts in "
                             f"{days_to} days and this campaign spent {lift[cid]:.1f}x its "
                             f"normal daily amount during {last.name}. Target "
                             f"{_inr(target)}, reached in capped steps of "
                             f"{lim.max_budget_change_pct:.0%}; the spend ceiling still applies.")))
    if live:
        last = cal.previous_of(live)
        day_n = (today - live.start).days
        sp = D.today_spend(ctx.db, ctx.p.profile_id, ctx.now)
        spent = float(sp["cost"].sum()) if len(sp) else 0.0
        budget = float(ctx.camps[ctx.camps.state == "ENABLED"]["budget"].sum())
        frac = float(D.DEFAULT_HOUR_SHARE[:ctx.now.hour].sum()) or 1e-6
        pace = spent / frac if ctx.now.hour >= 6 else None
        msg = (f"{live.name}, day {day_n + 1} of {live.days}: {_inr(spent)} spent so far "
               f"today")
        details = {"event": live.name, "day": day_n + 1, "spent_today": round(spent, 2)}
        if pace:
            msg += f", on pace for {_inr(pace)} against {_inr(budget)} of budgets"
            details["pace"] = round(pace, 2)
        if last:
            ly = _last_year_same_day(ctx, last, day_n)
            if ly:
                msg += (f". Same day of {last.name}: {_inr(ly['spend'])} spend, "
                        f"{_inr(ly['sales'])} ad sales, ROAS {ly['roas']:.1f}")
                details["last_year"] = ly
        alerts.append(Alert("event_live", live.name, "warning" if pace and pace > budget
                            else "info", f"{live.name} is live", msg + ".", details))
    if ended:
        for cid, r in ctx.camps.iterrows():
            if r.state != "ENABLED" or not r.budget:
                continue
            ok, _ = ctx.p.can_change(cid)
            before = _budget_before(ctx, cid, ended.start - timedelta(days=EVENT_RAMP_DAYS))
            if not ok or not before or r.budget <= before * 1.02:
                continue
            new = float(math.ceil(max(before, r.budget * (1 - lim.max_budget_change_pct))))
            out.append(Decision(
                profile_id=ctx.p.profile_id, module=MODULE, entity_type="campaign",
                entity_id=cid, campaign_id=cid, action="set_budget",
                current_value=float(r.budget), proposed_value=new,
                trigger=f"{ended.name} ended {(today - ended.end).days} days ago",
                evidence={"kind": "event_cooldown", "event": ended.name,
                          "pre_event_budget": before},
                expected_effect="spend returns to normal as post-sale demand dips",
                confidence=0.7, label=ctx.campaign_name(cid),
                explanation=(f"Lowering the budget for {ctx.campaign_name(cid)} from "
                             f"{_inr(r.budget)} to {_inr(new)} on the way back to its "
                             f"pre-sale {_inr(before)}: {ended.name} is over and shoppers "
                             f"buy less for a week after a big sale.")))
    return out


def _last_year_same_day(ctx: Context, e: cal.SaleEvent, day_n: int) -> dict | None:
    f = S.fact_placement_daily
    d = e.start + timedelta(days=day_n)
    with ctx.db.connect() as cx:
        r = cx.execute(select(func.sum(f.c.cost), func.sum(f.c.sales)).where(and_(
            f.c.profile_id == ctx.p.profile_id, f.c.date == d))).one()
    if not r[0]:
        return None
    return {"date": d.isoformat(), "spend": float(r[0]), "sales": float(r[1] or 0),
            "roas": float(r[1] or 0) / float(r[0])}


# ----------------------------------------------------------- protected campaigns
PROTECTED_HEADROOM = 0.5  # flag a protected campaign running at under half its ACoS goal
PROTECTED_MIN_ORDERS = 10


def watch_protected(ctx: Context) -> list[Decision]:
    """AdPilot never changes a protected campaign, so when one is far inside its goal it
    tells a person instead: that is usually branded traffic left on the table."""
    cd = ctx.cdays
    if not ctx.lim.protected_campaign_ids or not len(cd):
        return []
    g = cd.groupby("campaign_id")[["spend", "sales", "orders"]].sum()
    names = ctx.camps["name"] if "name" in ctx.camps else pd.Series(dtype=str)
    for cid in ctx.lim.protected_campaign_ids:
        if cid not in g.index or not ctx.live(cid):
            continue
        r = g.loc[cid]
        goal = ctx.p.goal_for(cid)
        tgt = goal.target_acos(ctx.ad_share()) if goal else None
        if not tgt or r.orders < PROTECTED_MIN_ORDERS or not r.sales:
            continue
        acos = float(r.spend / r.sales)
        if acos < PROTECTED_HEADROOM * tgt:
            _alerts(ctx).append(Alert(
                "protected_headroom", cid, "info", "Protected campaign has room to grow", (
                    f"{names.get(cid, cid)} ran at {acos:.1%} ACoS over 14 days against a "
                    f"{tgt:.0%} goal ({_inr(float(r.sales))} sales). It is protected, so "
                    f"AdPilot leaves it alone; raising its bids or budget would likely win "
                    f"more of these sales."),
                {"acos": round(acos, 4), "goal_acos": round(tgt, 4),
                 "sales_14d": float(r.sales)}))
    return []


MONITORS = (watch_anomalies, watch_stock, watch_listings, watch_events, watch_protected,
            watch_brand_terms)


# ------------------------------------------------------------ alert storage
def sync_alerts(db, profile_id: int, now: datetime, alerts: list[Alert]) -> None:
    """Open new alerts, refresh ones still firing, resolve ones that stopped."""
    a = S.monitor_alerts
    seen = {(x.kind, x.scope_id): x for x in alerts}
    with db.begin() as cx:
        open_rows = {(r.kind, r.scope_id): r.id for r in cx.execute(select(
            a.c.id, a.c.kind, a.c.scope_id).where(and_(
            a.c.profile_id == profile_id, a.c.resolved_at.is_(None))))}
        for key, x in seen.items():
            vals = {"severity": x.severity, "title": x.title, "message": x.message,
                    "details": _json(x.details), "last_seen_at": now}
            if key in open_rows:
                cx.execute(update(a).where(a.c.id == open_rows[key]).values(**vals))
            else:
                cx.execute(a.insert().values(profile_id=profile_id, kind=x.kind,
                                             scope_id=x.scope_id, opened_at=now, **vals))
        for key, rid in open_rows.items():
            if key not in seen:
                cx.execute(update(a).where(a.c.id == rid).values(resolved_at=now))


def _json(v):
    from adpilot.engine.decisions import _clean
    return _clean(v)


def open_alerts(db, profile_id: int | None = None) -> list[dict]:
    a = S.monitor_alerts
    q = select(a).where(a.c.resolved_at.is_(None))
    if profile_id is not None:
        q = q.where(a.c.profile_id == profile_id)
    with db.connect() as cx:
        return [dict(r._mapping) for r in cx.execute(q.order_by(a.c.opened_at.desc()))]
