"""Optimisers: bids, budget pacing and reallocation, placements, dayparting.

Every optimiser:
* works toward the campaign's goal (ACoS / ROAS / TACoS / spend cap / growth),
* waits for enough data (minimum clicks) and says so when it doesn't act,
* moves at most one capped step at a time (the brand's hard limits),
* skips protected campaigns and stops entirely under the kill switch.
"""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from adpilot.engine import data as D
from adpilot.engine.decisions import Decision
from adpilot.engine.goals import AccountPolicy, EffectiveLimits
from adpilot.engine.pacing import pace_monthly, run_flights

DEAD_BAND = 0.10  # no bid change if ACoS is within 10% of target
NO_ORDER_SPEND_MULT = 2.0  # cut a no-order target after spending 2 target-orders' worth
BUDGET_CAPPED_SHARE = 0.95
BUDGET_CAPPED_DAYS = 3  # of the last 7
DONOR_UTILISATION = 0.5
PLACEMENT_MIN_CLICKS = 30
PLACEMENT_STEP = 25  # percentage points
DAYPART_MIN_DAYS = 5
DAYPART_MIN_CLICKS = 25  # per hour of day, over the window
SKIP_NOTE_MIN_CLICKS = 5
UNDERBID_SHARE = 1.0  # bid below Amazon's low suggestion = starved of traffic


def _inr(v: float) -> str:
    return f"₹{v:,.2f}" if v < 100 else f"₹{v:,.0f}"


class Context:
    """Everything the optimisers share for one account and one run."""

    def __init__(self, engine, policy: AccountPolicy, now: datetime):
        self.db, self.p, self.now = engine, policy, now
        self.today: date = now.date()
        self.lim: EffectiveLimits = policy.limits
        self.camps = D.campaigns(engine, policy.profile_id).set_index("campaign_id")
        self.cdays = D.campaign_days(engine, policy.profile_id, self.today, 14)
        self._ad_share = None

    def ad_share(self):
        if self._ad_share is None:
            self._ad_share = D.account_ad_share(self.db, self.p.profile_id, self.today) or 0.0
        return self._ad_share or None

    def target_acos(self, campaign_id: str) -> tuple[float | None, str]:
        g = self.p.goal_for(campaign_id)
        if g is None:
            return None, "no goal set"
        if g.kind == "spend_cap":
            base = self.p.default_goal
            t = base.target_acos(self.ad_share()) if base and base.kind != "spend_cap" else None
            return t, g.describe()
        return g.target_acos(self.ad_share()), g.describe()

    def campaign_name(self, cid: str) -> str:
        return self.camps.loc[cid, "name"] if cid in self.camps.index else cid

    def live(self, cid: str) -> bool:
        return cid in self.camps.index and self.camps.loc[cid, "state"] == "ENABLED"


# --------------------------------------------------------------------- bids
def optimise_bids(ctx: Context) -> list[Decision]:
    out = []
    tw = D.target_window(ctx.db, ctx.p.profile_id, ctx.today, 14)
    if not len(tw):
        return out
    camp_aov = (ctx.cdays.groupby("campaign_id")[["sales", "orders"]].sum()
                if len(ctx.cdays) else pd.DataFrame())
    spend_cap_status = _spend_cap_status(ctx)
    lim = ctx.lim
    for r in tw.itertuples(index=False):
        if r.state != "ENABLED" or not ctx.live(r.campaign_id) or not r.bid:
            continue
        ok, _why = ctx.p.can_change(r.campaign_id)
        label = (f"{r.name} ({str(r.match_type).lower()})" if r.entity_type == "keyword"
                 else r.name)
        t, goal_text = ctx.target_acos(r.campaign_id)
        base = {"profile_id": ctx.p.profile_id, "module": "bids", "entity_type": r.entity_type,
                    "entity_id": r.target_id, "campaign_id": r.campaign_id, "ad_group_id": r.ad_group_id,
                    "action": "set_bid", "current_value": float(r.bid), "goal": goal_text, "label": label}
        ev = {"window_days": 14, "clicks": int(r.clicks), "impressions": int(r.impressions),
              "spend": round(r.spend, 2), "orders": round(r.orders, 1),
              "sales": round(r.sales, 2), "campaign": ctx.campaign_name(r.campaign_id)}
        if not ok:
            continue
        if t is None:
            continue
        rec_low = float(r.low) if r.low is not None and not pd.isna(r.low) else None
        aov = (camp_aov.loc[r.campaign_id, "sales"] / camp_aov.loc[r.campaign_id, "orders"]
               if r.campaign_id in camp_aov.index and camp_aov.loc[r.campaign_id, "orders"]
               else None)
        no_order_limit = NO_ORDER_SPEND_MULT * t * aov if aov else None
        starved = rec_low and float(r.bid) < UNDERBID_SHARE * rec_low and (
            (r.orders < 0.5 and (no_order_limit is None or r.spend < no_order_limit))
            or (r.sales > 0 and r.spend / r.sales < t))
        if starved and r.clicks < 4 * lim.min_clicks_for_bid_change:
            ev |= {"suggested_low": rec_low, "suggested_median": float(r.median)}
            trig = (f"gets little traffic ({int(r.clicks)} clicks in 14 days) with a bid "
                    f"below Amazon's suggested range ({_inr(rec_low)} to "
                    f"{_inr(float(r.median))})")
            out.append(_bid_decision(base, ev, float(r.bid), float(r.median), lim, trig,
                                     conf=0.5, effect="tests whether more traffic converts "
                                     "at the target; reassessed once there is enough data"))
            continue
        if r.clicks < lim.min_clicks_for_bid_change:
            if r.clicks >= SKIP_NOTE_MIN_CLICKS:
                out.append(Decision(**base, trigger="not enough data", evidence=ev,
                                    status="skipped", skip_reason=(
                    f"Only {int(r.clicks)} clicks in 14 days; AdPilot waits for "
                    f"{lim.min_clicks_for_bid_change} before changing a bid on performance.")))
            continue
        bid = float(r.bid)
        cap_mode = spend_cap_status.get(r.campaign_id)
        acos = r.spend / r.sales if r.sales > 0 else None
        ev["acos"] = round(acos, 4) if acos else None
        ev["target_acos"] = round(t, 4)
        if acos is None or r.orders < 0.5:
            if cap_mode == "under":
                continue
            threshold = no_order_limit
            if threshold and r.spend >= threshold:
                ideal = bid * (1 - lim.max_bid_change_pct)
                trig = (f"spent {_inr(r.spend)} over 14 days with no orders "
                        f"(more than {_inr(threshold)}, two orders' worth at the target)")
                out.append(_bid_decision(base, ev, bid, ideal, lim, trig, conf=min(
                    1.0, r.clicks / 60), effect="cuts spend that is not converting"))
            continue
        ratio = t / acos
        if cap_mode == "over":
            ratio = min(ratio, 0.9)
        elif cap_mode == "under":
            ratio = max(ratio, 1.0)
        if abs(ratio - 1) < DEAD_BAND:
            continue
        ideal = bid * ratio
        if ratio < 1:
            trig = f"ACoS {acos:.0%} over 14 days is above the {t:.0%} target"
            effect = f"moves ACoS toward {t:.0%}; spend on this target falls"
        else:
            trig = f"ACoS {acos:.0%} over 14 days is well under the {t:.0%} target"
            effect = "buys more impressions and sales while staying within the target"
        if cap_mode:
            trig += f" (campaign is {cap_mode} its daily spend cap)"
        conf = float(min(1.0, 0.3 + r.orders / 20 + r.clicks / 300))
        out.append(_bid_decision(base, ev, bid, ideal, lim, trig, conf, effect))
    return out


def _bid_decision(base, ev, bid, ideal, lim: EffectiveLimits, trig, conf, effect) -> Decision:
    lo, hi = bid * (1 - lim.max_bid_change_pct), bid * (1 + lim.max_bid_change_pct)
    new = min(max(ideal, lo), hi)
    capped_step = abs(new - ideal) > 0.005
    new = round(min(max(new, lim.min_bid), lim.max_bid), 2)
    ev = {**ev, "ideal_bid": round(ideal, 2), "step_capped": capped_step,
          "max_step_pct": lim.max_bid_change_pct}
    if abs(new - bid) < 0.01:
        return Decision(**base, trigger=trig, evidence=ev, status="skipped",
                        skip_reason=f"Bid is already at the limit ({_inr(bid)}).")
    return Decision(**base, proposed_value=new, trigger=trig, evidence=ev,
                    expected_effect=effect, confidence=round(conf, 2))


def _spend_cap_status(ctx: Context) -> dict[str, str]:
    """For spend-cap goals: is the campaign spending under or over its cap?"""
    out = {}
    for cid, g in ctx.p.campaign_goals.items():
        if g.kind != "spend_cap" or not len(ctx.cdays):
            continue
        d = ctx.cdays[ctx.cdays.campaign_id == cid]
        last7 = d[d.date >= ctx.today - timedelta(days=7)]
        if not len(last7):
            continue
        avg = last7["spend"].sum() / 7
        out[cid] = "over" if avg > g.value * 1.05 else ("under" if avg < g.value * 0.8 else "")
    return {k: v for k, v in out.items() if v}


# ------------------------------------------------------------------- budget
def optimise_budgets(ctx: Context) -> list[Decision]:
    """Raise budgets of campaigns that run out while meeting their goal; fund the
    increase from under-used campaigns when the account's spend ceiling binds."""
    out: list[Decision] = []
    if not len(ctx.cdays):
        return out
    lim = ctx.lim
    today_sp = D.today_spend(ctx.db, ctx.p.profile_id, ctx.now).set_index("campaign_id")
    frac_elapsed = _day_fraction_elapsed(ctx)
    last7 = ctx.cdays[ctx.cdays.date >= ctx.today - timedelta(days=7)]
    rows = []
    for cid, c in ctx.camps.iterrows():
        if c.state != "ENABLED" or not c.budget:
            continue
        d = last7[last7.campaign_id == cid]
        d14 = ctx.cdays[ctx.cdays.campaign_id == cid]
        capped = int((d["spend"] >= BUDGET_CAPPED_SHARE * c.budget).sum())
        util = float(d["spend"].sum() / (7 * c.budget)) if c.budget else 0
        spend14, sales14 = float(d14["spend"].sum()), float(d14["sales"].sum())
        acos14 = spend14 / sales14 if sales14 else None
        so_far = float(today_sp.loc[cid, "cost"]) if cid in today_sp.index else 0.0
        projected = so_far / frac_elapsed if frac_elapsed > 0.05 else None
        rows.append({"cid": cid, "budget": float(c.budget), "capped": capped, "util": util,
                         "acos14": acos14, "spend14": spend14, "so_far": so_far, "projected": projected,
                         "max_day": float(d["spend"].max()) if len(d) else 0.0})
    if not rows:
        return out
    df = pd.DataFrame(rows).set_index("cid")
    baseline = df["budget"].sum()
    ceiling_total = baseline * lim.daily_spend_ceiling_pct
    headroom = ceiling_total - baseline
    raises, donors = [], []
    paced = getattr(ctx, "paced_campaigns", set())
    for cid, r in df.iterrows():
        if cid in paced:
            continue  # its own monthly budget sets its daily budget
        ok, _ = ctx.p.can_change(cid)
        t, goal_text = ctx.target_acos(cid)
        g = ctx.p.goal_for(cid)
        runs_out = r.capped >= BUDGET_CAPPED_DAYS or (
            r.projected is not None and r.projected >= r.budget)
        meets_goal = r.acos14 is not None and t is not None and r.acos14 <= t
        if g is not None and g.kind == "spend_cap":
            meets_goal = meets_goal and r.budget < g.value
        if ok and runs_out and meets_goal and getattr(ctx, "pace_over", False):
            out.append(Decision(
                profile_id=ctx.p.profile_id, module="budget", entity_type="campaign",
                entity_id=cid, campaign_id=cid, action="set_budget", current_value=r.budget,
                trigger="budget runs out while meeting the goal", goal=goal_text,
                label=ctx.campaign_name(cid), status="skipped", skip_reason=(
                    "The brand is on pace to overspend its monthly budget, so budget "
                    "raises wait."), evidence={"capped_days_7": int(r.capped)}))
        elif ok and runs_out and meets_goal:
            raises.append((cid, r, t, goal_text))
        elif ok and r.util < DONOR_UTILISATION and r.capped == 0:
            donors.append((cid, r))
    donors.sort(key=lambda x: x[1].util)
    for cid, r, t, goal_text in raises:
        want = r.budget * lim.max_budget_change_pct
        g = ctx.p.goal_for(cid)
        if g is not None and g.kind == "spend_cap":
            want = min(want, g.value - r.budget)
        give = min(want, max(headroom, 0))
        headroom -= give
        funded_from = []
        while give < want - 1 and donors:
            dcid, dr = donors[0]
            floor = max(dr.max_day * 1.2, 50.0)
            can = min(dr.budget * lim.max_budget_change_pct, dr.budget - floor)
            take = min(can, want - give)
            if take < 10:
                donors.pop(0)
                continue
            give += take
            funded_from.append((dcid, dr, take))
            donors.pop(0)
        if give < 10:
            out.append(Decision(
                profile_id=ctx.p.profile_id, module="budget", entity_type="campaign",
                entity_id=cid, campaign_id=cid, action="set_budget", current_value=r.budget,
                trigger="budget runs out while meeting the goal", goal=goal_text,
                label=ctx.campaign_name(cid), status="skipped", skip_reason=(
                    f"The account is at its daily spend ceiling "
                    f"({lim.daily_spend_ceiling_pct:.0%} of budget) and no campaign has "
                    f"unused budget to move."), evidence={"capped_days_7": int(r.capped)}))
            continue
        new = float(math.floor(r.budget + give))
        ev = {"capped_days_7": int(r.capped), "utilisation_7": round(r.util, 3),
              "acos_14": round(r.acos14, 4), "target_acos": round(t, 4),
              "spend_today": round(r.so_far, 2),
              "projected_today": round(r.projected, 2) if r.projected else None,
              "account_budget": round(baseline, 0), "ceiling": round(ceiling_total, 0),
              "funded_from": [ctx.campaign_name(d) for d, _, _ in funded_from]}
        trig = (f"hit its budget on {int(r.capped)} of the last 7 days" if r.capped
                >= BUDGET_CAPPED_DAYS else "is on pace to run out of budget today")
        trig += f" with ACoS {r.acos14:.0%} against a {t:.0%} target"
        out.append(Decision(
            profile_id=ctx.p.profile_id, module="budget", entity_type="campaign",
            entity_id=cid, campaign_id=cid, action="set_budget", current_value=r.budget,
            proposed_value=new, trigger=trig, evidence=ev, goal=goal_text,
            label=ctx.campaign_name(cid), confidence=round(min(1.0, 0.5 + r.capped / 10), 2),
            expected_effect="keeps a campaign that meets its goal live for the rest of the day"))
        for dcid, dr, take in funded_from:
            out.append(Decision(
                profile_id=ctx.p.profile_id, module="budget", entity_type="campaign",
                entity_id=dcid, campaign_id=dcid, action="set_budget", current_value=dr.budget,
                proposed_value=float(math.ceil(dr.budget - take)),
                trigger=(f"used only {dr.util:.0%} of its budget over 7 days; moving "
                         f"{_inr(take)} to {ctx.campaign_name(cid)}"),
                evidence={"utilisation_7": round(dr.util, 3), "max_day_spend_7":
                          round(dr.max_day, 2)}, goal=goal_text, label=ctx.campaign_name(dcid),
                confidence=0.8, expected_effect="no lost sales: it never spends this much"))
    return out


def _day_fraction_elapsed(ctx: Context) -> float:
    """Share of a typical day's spend that has happened by now, learned from the stream."""
    start = datetime.combine(ctx.today - timedelta(days=14), datetime.min.time())
    h = D.hourly(ctx.db, ctx.p.profile_id, start, datetime.combine(ctx.today,
                                                                   datetime.min.time()))
    if len(h) and h["hour"].nunique() >= 48:
        by = h.groupby("hour_of_day")["cost"].sum().reindex(range(24), fill_value=0)
        shape = (by / by.sum()).to_numpy()
    else:
        shape = D.DEFAULT_HOUR_SHARE
    hours_done = ctx.now.hour + ctx.now.minute / 60
    return float(shape[:int(hours_done)].sum())


# --------------------------------------------------------------- placements
def optimise_placements(ctx: Context) -> list[Decision]:
    out = []
    pl = D.placements(ctx.db, ctx.p.profile_id, ctx.today, 28)
    if not len(pl):
        return out
    for cid, grp in pl.groupby("campaign_id"):
        if not ctx.live(cid) or not ctx.p.can_change(cid)[0]:
            continue
        g = grp.set_index("placement")
        if "TOP_OF_SEARCH" not in g.index or "REST_OF_SEARCH" not in g.index:
            continue
        top, rest = g.loc["TOP_OF_SEARCH"], g.loc["REST_OF_SEARCH"]
        if top.clicks < PLACEMENT_MIN_CLICKS or rest.clicks < PLACEMENT_MIN_CLICKS:
            continue
        if not top.sales or not rest.sales:
            continue
        a_top, a_rest = top.spend / top.sales, rest.spend / rest.sales
        t, goal_text = ctx.target_acos(cid)
        if t is None:
            continue
        cur = int(ctx.camps.loc[cid, "top_pct"])
        new = None
        if a_top <= 0.8 * a_rest and a_top <= t:
            new = min(cur + PLACEMENT_STEP, 900)
            trig = (f"top of search ACoS {a_top:.0%} beats the rest of search "
                    f"({a_rest:.0%}) and the {t:.0%} target")
            effect = "wins more top-of-search placements, where this campaign converts best"
        elif a_top >= 1.3 * a_rest and cur > 0:
            new = max(cur - PLACEMENT_STEP, 0)
            trig = f"top of search ACoS {a_top:.0%} is far worse than elsewhere ({a_rest:.0%})"
            effect = "stops paying a premium for top of search"
        if new is None or new == cur:
            continue
        out.append(Decision(
            profile_id=ctx.p.profile_id, module="placement", entity_type="campaign",
            entity_id=cid, campaign_id=cid, action="set_placement_top", current_value=cur,
            proposed_value=new, trigger=trig, goal=goal_text, label=ctx.campaign_name(cid),
            evidence={"window_days": 28, "top": {"clicks": int(top.clicks),
                      "spend": round(top.spend, 2), "acos": round(a_top, 4)},
                      "rest": {"clicks": int(rest.clicks), "spend": round(rest.spend, 2),
                               "acos": round(a_rest, 4)}},
            confidence=round(min(1.0, (top.clicks + rest.clicks) / 400), 2),
            expected_effect=effect))
    return out


# --------------------------------------------------------------- dayparting
def learn_daypart(ctx: Context) -> list[Decision]:
    """Learn hour-of-day bid multipliers from the hourly stream (settled hours only)."""
    end = datetime.combine(ctx.today - timedelta(days=3), datetime.min.time())
    start = end - timedelta(days=21)
    h = D.hourly(ctx.db, ctx.p.profile_id, start, end)
    days = h["hour"].dt.date.nunique() if len(h) else 0
    if days < DAYPART_MIN_DAYS:
        return [Decision(
            profile_id=ctx.p.profile_id, module="daypart", entity_type="account",
            entity_id=str(ctx.p.profile_id), action="set_daypart_schedule",
            trigger="learning hour-of-day performance", status="skipped",
            skip_reason=(f"Needs {DAYPART_MIN_DAYS} days of settled hourly data; has {days}. "
                         "Bids stay the same at every hour until then."),
            evidence={"days": int(days)})]
    t, goal_text = ctx.target_acos("__account__")
    if t is None:
        return []
    by = h.groupby("hour_of_day")[["cost", "sales", "clicks"]].sum().reindex(
        range(24), fill_value=0)
    mult, acos_h = [], []
    for hr, r in by.iterrows():
        if r.clicks < DAYPART_MIN_CLICKS:
            mult.append(1.0)
            acos_h.append(None)
            continue
        a = r.cost / r.sales if r.sales else None
        acos_h.append(round(a, 4) if a else None)
        m = 0.7 if a is None else float(np.clip((t / a) ** 0.5, 0.7, 1.2))
        mult.append(round(m, 2))
    if all(abs(m - 1) < 0.05 for m in mult):
        return []
    from sqlalchemy import select

    from adpilot.store import schema as S
    with ctx.db.connect() as cx:
        cur = cx.execute(select(S.daypart_schedules.c.multipliers).where(
            S.daypart_schedules.c.profile_id == ctx.p.profile_id)).scalar()
    if cur and max(abs(a - b) for a, b in zip(cur, mult)) < 0.05:
        return []
    low = [i for i, m in enumerate(mult) if m < 0.95]
    high = [i for i, m in enumerate(mult) if m > 1.05]
    return [Decision(
        profile_id=ctx.p.profile_id, module="daypart", entity_type="account",
        entity_id=str(ctx.p.profile_id), action="set_daypart_schedule", current_value=cur,
        proposed_value=mult, goal=goal_text,
        trigger=(f"over {days} days, ACoS is worst at {_hours(low)} and best at {_hours(high)}"),
        evidence={"days": int(days), "acos_by_hour": acos_h, "target_acos": round(t, 4)},
        confidence=round(min(1.0, days / 14), 2),
        expected_effect="shifts spend from low-converting hours to the evening peak")]


def _hours(hs: list[int]) -> str:
    if not hs:
        return "no hour"
    return ", ".join(f"{h:02d}:00" for h in hs[:6]) + ("…" if len(hs) > 6 else "")


# pacing runs first: it tells the budget optimiser whether the month is over pace
OPTIMISERS = (pace_monthly, run_flights, optimise_bids, optimise_budgets, optimise_placements,
              learn_daypart)
