"""Monthly budget pacing, month-end forecasts and flighting.

Brands and agencies plan in monthly budgets. For each brand (and optionally each
campaign) with a monthly budget, AdPilot forecasts where spend will land at month end
and steers daily budgets so it lands on the number:

* forecast = spend so far this month + the recent daily run rate for the days left,
  with sale-event days weighted by how much more traffic they bring;
* over pace (forecast above budget + 3%): daily budgets come down one capped step,
  and budget raises elsewhere wait, so the month does not overspend;
* under pace (below 90%): an alert, and the budget optimiser stays free to raise
  budgets of campaigns that meet their goal;
* a campaign's own monthly budget sets its daily budget to what is left per day.

Flights: a campaign with a flight runs only between its start and end dates. AdPilot
switches it on when the flight starts and off when it ends.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import and_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Engine

from adpilot.engine.decisions import Decision
from adpilot.store import schema as S

OVER = 1.03  # forecast above budget x this = over pace
UNDER = 0.90
RUN_RATE_DAYS = 7
CAMPAIGN_DEAD_BAND = 0.10
MODULE = "pacing"


def month_start(d: date) -> date:
    return d.replace(day=1)


def month_end(d: date) -> date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def day_weight(d: date) -> float:
    """How much a day is expected to spend relative to a normal day (sale events)."""
    from adpilot.sales_calendar import event_on
    e = event_on(d)
    return float(e.traffic) if e else 1.0


@dataclass
class Forecast:
    budget: float
    spent: float  # month to date, complete days plus today so far
    spent_complete: float  # complete days only
    today_so_far: float
    run_rate: float  # average daily spend over the last complete days
    projected: float
    ideal_daily: float  # what a normal day may spend from today on to land on budget
    days_left: int  # including today
    status: str  # over | under | on

    @property
    def pace(self) -> float:
        return self.projected / self.budget if self.budget else 0.0


def budgets_for(db: Engine, profile_id: int, month: date) -> dict[str, float]:
    """{"": brand budget, campaign_id: campaign budget} for the month."""
    t = S.monthly_budgets
    with db.connect() as cx:
        rows = cx.execute(select(t.c.campaign_id, t.c.amount).where(and_(
            t.c.profile_id == profile_id, t.c.month == month_start(month)))).all()
    return {cid: float(a) for cid, a in rows}


def set_budget(db: Engine, profile_id: int, month: date, amount: float | None,
               campaign_id: str = "", by: str = "Team", now: datetime | None = None) -> None:
    """Set (or with ``amount`` None, clear) a monthly budget."""
    t = S.monthly_budgets
    key = and_(t.c.profile_id == profile_id, t.c.campaign_id == (campaign_id or ""),
               t.c.month == month_start(month))
    with db.begin() as cx:
        if not amount:
            cx.execute(t.delete().where(key))
            return
        stmt = insert(t).values(profile_id=profile_id, campaign_id=campaign_id or "",
                                month=month_start(month), amount=float(amount), updated_by=by,
                                updated_at=now or datetime.now())
        cx.execute(stmt.on_conflict_do_update(
            index_elements=["profile_id", "campaign_id", "month"],
            set_={"amount": stmt.excluded.amount, "updated_by": stmt.excluded.updated_by,
                  "updated_at": stmt.excluded.updated_at}))


def daily_spend(db: Engine, profile_id: int, start: date, end: date):
    """Spend per campaign per day (reports, with the stream filling recent days)."""
    from adpilot import analytics as A
    df = A.campaign_daily(db, [profile_id], start, end)
    if len(df):
        df["date"] = df["date"].dt.date
    return df


def forecast(db: Engine, profile_id: int, budget: float, today: date,
             campaign_id: str | None = None, days=None) -> Forecast:
    start = min(month_start(today), today - timedelta(days=RUN_RATE_DAYS))
    df = days if days is not None else daily_spend(db, profile_id, start, today)
    if campaign_id and len(df):
        df = df[df["campaign_id"] == campaign_id]
    by_day = df.groupby("date")["spend"].sum() if len(df) else {}
    ms = month_start(today)
    spent_complete = float(sum(v for d, v in dict(by_day).items() if ms <= d < today))
    today_so_far = float(dict(by_day).get(today, 0.0))
    recent = [d for d in (today - timedelta(days=i) for i in range(1, RUN_RATE_DAYS + 1))]
    rr_days = [float(dict(by_day).get(d, 0.0)) / day_weight(d) for d in recent]
    run_rate = sum(rr_days) / len(rr_days) if rr_days else 0.0
    left = [today + timedelta(days=i) for i in range((month_end(today) - today).days + 1)]
    w_left = sum(day_weight(d) for d in left)
    projected = spent_complete + run_rate * w_left
    ideal = max(budget - spent_complete, 0.0) / w_left if w_left else 0.0
    status = "over" if projected > budget * OVER else (
        "under" if projected < budget * UNDER else "on")
    return Forecast(budget, spent_complete + today_so_far, spent_complete, today_so_far,
                    run_rate, projected, ideal, len(left), status)


def _inr(v: float) -> str:
    return f"₹{v:,.0f}"


def pace_monthly(ctx) -> list[Decision]:
    """Steer daily budgets so each monthly budget lands on its number."""
    from adpilot.engine.monitors import Alert, _alerts
    out: list[Decision] = []
    ctx.pace_over = False
    ctx.paced_campaigns = set()
    budgets = budgets_for(ctx.db, ctx.p.profile_id, ctx.today)
    if not budgets:
        return out
    lim, pid = ctx.lim, ctx.p.profile_id
    start = min(month_start(ctx.today), ctx.today - timedelta(days=RUN_RATE_DAYS))
    days = daily_spend(ctx.db, pid, start, ctx.today)
    month_name = f"{ctx.today:%B}"

    # campaign monthly budgets: daily budget = what is left per (weighted) day
    for cid, amount in budgets.items():
        if not cid or cid not in ctx.camps.index:
            continue
        ctx.paced_campaigns.add(cid)
        f = forecast(ctx.db, pid, amount, ctx.today, cid, days)
        cur = float(ctx.camps.loc[cid, "budget"] or 0)
        want = round(f.ideal_daily * day_weight(ctx.today), 0)
        if f.status != "on":
            _alerts(ctx).append(Alert(
                "monthly_pace", cid, "warning" if f.status == "over" else "info",
                f"Campaign {'over' if f.status == 'over' else 'under'} its monthly budget",
                f"{ctx.campaign_name(cid)} is on pace to spend {_inr(f.projected)} in "
                f"{month_name} against its {_inr(amount)} monthly budget. AdPilot sets its "
                f"daily budget to what is left per day ({_inr(want)}).",
                {"projected": round(f.projected), "budget": amount}))
        ok, _ = ctx.p.can_change(cid)
        if not ok or not cur or abs(want - cur) <= cur * CAMPAIGN_DEAD_BAND:
            continue
        step = cur * lim.max_budget_change_pct
        new = float(max(min(want, cur + step), cur - step, 1.0))
        out.append(Decision(
            profile_id=pid, module=MODULE, entity_type="campaign", entity_id=cid,
            campaign_id=cid, action="set_budget", current_value=cur, proposed_value=round(new),
            label=ctx.campaign_name(cid), confidence=0.8,
            trigger=(f"monthly budget {_inr(amount)}: {_inr(f.spent)} spent, "
                     f"{f.days_left} days left, about {_inr(want)} a day available"),
            evidence={"kind": "monthly_pace", "monthly_budget": amount,
                      "spent": round(f.spent), "projected": round(f.projected),
                      "days_left": f.days_left, "ideal_daily": round(want)},
            expected_effect=f"lands {month_name} spend on the {_inr(amount)} monthly budget",
            explanation=(f"Setting the daily budget of {ctx.campaign_name(cid)} from "
                         f"{_inr(cur)} to {_inr(new)} because its {month_name} budget is "
                         f"{_inr(amount)}, {_inr(f.spent)} is spent and {f.days_left} days "
                         f"are left.")))

    amount = budgets.get("")
    if not amount:
        return out
    f = forecast(ctx.db, pid, amount, ctx.today, None, days)
    ctx.pace_over = f.status == "over"
    if f.status == "under":
        _alerts(ctx).append(Alert(
            "monthly_pace", pid, "info", "Under the monthly budget",
            f"On pace to spend {_inr(f.projected)} in {month_name} against a "
            f"{_inr(amount)} budget ({f.pace:.0%}). AdPilot raises budgets of campaigns "
            f"that meet their goal and run out, within the daily spend ceiling.",
            {"projected": round(f.projected), "budget": amount}))
        return out
    if f.status != "over":
        return out
    _alerts(ctx).append(Alert(
        "monthly_pace", pid, "warning", "Over the monthly budget",
        f"On pace to spend {_inr(f.projected)} in {month_name} against a {_inr(amount)} "
        f"budget ({f.pace:.0%}). AdPilot is bringing daily budgets down to about "
        f"{_inr(f.ideal_daily)} a day in total, least efficient campaigns first.",
        {"projected": round(f.projected), "budget": amount}))
    # cut daily spend by the gap, worst ACoS first, one capped step per campaign
    need = max(f.run_rate - f.ideal_daily, 0.0)
    recent = days[days["date"] >= ctx.today - timedelta(days=RUN_RATE_DAYS)]
    recent = recent[recent["date"] < ctx.today]
    per = recent.groupby("campaign_id")[["spend", "ad_sales"]].sum()
    per["acos"] = per["spend"] / per["ad_sales"].where(per["ad_sales"] > 0)
    per["avg"] = per["spend"] / RUN_RATE_DAYS
    per = per.sort_values("acos", ascending=False, na_position="first")
    for cid, r in per.iterrows():
        if need <= 1:
            break
        if cid in ctx.paced_campaigns or not ctx.live(cid) or not ctx.p.can_change(cid)[0]:
            continue
        cur = float(ctx.camps.loc[cid, "budget"] or 0)
        if not cur or r.avg <= 0:
            continue
        floor_new = cur * (1 - lim.max_budget_change_pct)
        new = max(floor_new, min(cur, r.avg - need), 1.0)
        if new >= cur - 1:
            continue
        need -= max(min(cur, r.avg) - new, 0.0)
        out.append(Decision(
            profile_id=pid, module=MODULE, entity_type="campaign", entity_id=cid,
            campaign_id=cid, action="set_budget", current_value=cur,
            proposed_value=float(round(new)), label=ctx.campaign_name(cid), confidence=0.75,
            trigger=(f"{month_name} is on pace for {_inr(f.projected)} against a "
                     f"{_inr(amount)} monthly budget"),
            evidence={"kind": "monthly_pace", "monthly_budget": amount,
                      "projected": round(f.projected), "spent": round(f.spent),
                      "acos_7": None if r.acos != r.acos else round(float(r.acos), 4)},
            expected_effect=f"lands {month_name} spend on the {_inr(amount)} budget",
            explanation=(f"Lowering the daily budget of {ctx.campaign_name(cid)} from "
                         f"{_inr(cur)} to {_inr(new)} because {month_name} is on pace to "
                         f"spend {_inr(f.projected)} against a {_inr(amount)} budget; this "
                         f"campaign is among the least efficient.")))
    return out


# ----------------------------------------------------------------- flights
def add_flight(db: Engine, profile_id: int, campaign_id: str, start: date, end: date,
               by: str, now: datetime, note: str | None = None) -> int:
    if end < start:
        raise ValueError("the flight ends before it starts")
    with db.begin() as cx:
        return cx.execute(S.flights.insert().values(
            profile_id=profile_id, campaign_id=str(campaign_id), start_date=start,
            end_date=end, note=note, created_by=by, created_at=now, active=True)
            .returning(S.flights.c.id)).scalar()


def remove_flight(db: Engine, flight_id: int) -> None:
    with db.begin() as cx:
        cx.execute(S.flights.update().where(S.flights.c.id == flight_id).values(active=False))


def flights_for(db: Engine, profile_ids: list[int]) -> list[dict]:
    t = S.flights
    with db.connect() as cx:
        return [dict(r._mapping) for r in cx.execute(select(t).where(and_(
            t.c.profile_id.in_(profile_ids), t.c.active.is_(True))).order_by(t.c.start_date))]


def run_flights(ctx) -> list[Decision]:
    """Switch flighted campaigns on at the start date and off after the end date."""
    out: list[Decision] = []
    for fl in flights_for(ctx.db, [ctx.p.profile_id]):
        cid = fl["campaign_id"]
        if cid not in ctx.camps.index or not ctx.p.can_change(cid)[0]:
            continue
        state = ctx.camps.loc[cid, "state"]
        inside = fl["start_date"] <= ctx.today <= fl["end_date"]
        want = "ENABLED" if inside else "PAUSED"
        if state == want or state == "ARCHIVED":
            continue
        when = (f"its flight runs {fl['start_date']:%d %b} to {fl['end_date']:%d %b}")
        out.append(Decision(
            profile_id=ctx.p.profile_id, module=MODULE, entity_type="campaign",
            entity_id=cid, campaign_id=cid, action="set_state", current_value=state,
            proposed_value=want, label=ctx.campaign_name(cid), confidence=0.95,
            trigger=("flight started: " if inside else "outside its flight: ") + when,
            evidence={"kind": "flight", "start": str(fl["start_date"]),
                      "end": str(fl["end_date"])},
            expected_effect=("runs for the planned dates" if inside
                             else "stops spending outside the planned dates"),
            explanation=(f"{'Switching on' if inside else 'Pausing'} "
                         f"{ctx.campaign_name(cid)} because {when}.")))
    return out


__all__ = ["Forecast", "add_flight", "budgets_for", "flights_for", "forecast",
           "pace_monthly", "remove_flight", "run_flights", "set_budget"]
