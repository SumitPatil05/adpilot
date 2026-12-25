"""Execution: AdPilot applies its own decisions through the Amazon Ads API.

Every open proposal is checked against the hard limits one last time, in code, just
before it is sent. A change that would break a limit is blocked and logged, never sent.
Each write, block, failure and revert gets one row in the audit log with the before
and after values, the trigger and reason, and Amazon's request id.

The write path is ``AmazonAdsClient``: it talks to the simulator now and to the real
Ads API later by configuration, so this module does not change when access lands.

Revert sends the reverse call. A person's revert also tells AdPilot to leave that
entity alone for a week (see ``recently_reverted``).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import and_, func, select, update
from sqlalchemy.engine import Engine

from adpilot.config import HardLimits, get_settings
from adpilot.engine.goals import AccountPolicy, load_account_policies
from adpilot.store import schema as S

EPS = 1e-6
SBSD_TYPES = ("sbCampaign", "sbKeyword", "sdCampaign", "sdTarget")
PLACEMENT_MAX_STEP = 50  # percentage points per step
REVERT_HOLD = timedelta(days=7)

API_ENTITY = {"keyword": ("keywords", "keywordId"), "target": ("targets", "targetId"),
              "campaign": ("campaigns", "campaignId"), "productAd": ("productAds", "adId"),
              "negativeKeyword": ("negativeKeywords", "keywordId"),
              "negativeTarget": ("negativeTargets", "targetId")}
CREATES = {  # action: (API entity, id field of the new entity)
    "create_keyword": ("keywords", "keywordId"),
    "create_negative": ("negativeKeywords", "keywordId"),
    "create_target": ("targets", "targetId"),
    "create_negative_target": ("negativeTargets", "targetId"),
}


@dataclass
class Outcome:
    decision_id: int
    status: str  # executed | blocked | failed | deferred | reverted
    reason: str | None = None
    audit_id: int | None = None
    profile_id: int | None = None


def _num(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


class Executor:
    def __init__(self, db: Engine, api, refresh=None, global_limits: HardLimits | None = None,
                 writes: bool | None = None):
        """``api``: an AmazonAdsClient. ``refresh(profile_id)``: re-sync entity state
        after writes (the pipeline's ``sync_entities``). ``writes``: send changes to
        Amazon (default from settings: on with the mock, off with the real API). With
        writes off AdPilot runs in shadow mode: every check runs and every change is
        logged as what it *would* have done, but nothing is sent."""
        self.db, self.api, self.refresh = db, api, refresh
        self.g = global_limits or get_settings().limits
        api_settings = getattr(api, "s", None)
        self.writes = writes if writes is not None else (
            api_settings.writes_allowed if api_settings is not None else True)

    # ----------------------------------------------------------- execute
    def execute_open(self, now: datetime, actor: str = "agent",
                     only_ids: list[int] | None = None) -> list[Outcome]:
        out: list[Outcome] = []
        policies = load_account_policies(self.db, self.g)
        t = S.decisions
        with self.db.connect() as cx:
            q = select(t).where(t.c.status == "proposed")
            if only_ids is not None:
                q = q.where(t.c.id.in_(only_ids))
            rows = [dict(r._mapping) for r in cx.execute(q.order_by(t.c.profile_id, t.c.id))]
        by_pid: dict[int, list[dict]] = {}
        for r in rows:
            by_pid.setdefault(r["profile_id"], []).append(r)
        for pid, ds in by_pid.items():
            policy = policies.get(pid)
            if policy is None:
                continue
            self._baseline(pid, now.date())
            touched = False
            # incidents first, then the changes AdPilot is most sure about, so the daily
            # cap (if reached) holds back the least important ones
            ds.sort(key=lambda d: (d["module"] != "monitor", -(d["confidence"] or 0), d["id"]))
            for d in ds:
                o = self._execute_one(d, policy, now, actor)
                out.append(o)
                touched |= o.status == "executed"
            if touched and self.refresh:
                self.refresh(pid)
        return out

    def check(self, d: dict, policy: AccountPolicy, now: datetime) -> str | None:
        """The hard-limit check. Returns why a change is blocked, or None if it may run."""
        lim = policy.limits
        if self.g.kill_switch:
            return "the global kill switch is on"
        if lim.kill_switch:
            return "this account's kill switch is on"
        if d["campaign_id"] and str(d["campaign_id"]) in lim.protected_campaign_ids:
            return "the campaign is protected by the brand's policy"
        if self._executed_today(d["profile_id"], now.date()) >= lim.max_actions_per_day:
            return f"the daily cap of {lim.max_actions_per_day} changes is reached"
        a, cur, new = d["action"], _num(d["current_value"]), _num(d["proposed_value"])
        if a == "set_bid":
            if new is None or cur is None:
                return "bid values are missing"
            if not lim.min_bid - EPS <= new <= lim.max_bid + EPS:
                return (f"bid ₹{new:.2f} is outside the allowed ₹{lim.min_bid:.2f} to "
                        f"₹{lim.max_bid:.2f}")
            if abs(new - cur) > cur * lim.max_bid_change_pct + 0.011:
                return (f"a {abs(new - cur) / cur:.0%} bid change is above the "
                        f"{lim.max_bid_change_pct:.0%} step limit")
            live = self._live(d["entity_type"], d["entity_id"])
            if live is not None and live.get("bid") is not None and abs(
                    float(live["bid"]) - cur) > 0.005:
                return f"the bid changed to ₹{float(live['bid']):.2f} since AdPilot decided"
            if new > cur and self._at_spend_ceiling(d["profile_id"], policy, now):
                return "today's spend has reached the daily spend ceiling"
        elif a == "set_budget":
            if new is None or cur is None:
                return "budget values are missing"
            if abs(new - cur) > cur * lim.max_budget_change_pct + 1:
                return (f"a {abs(new - cur) / cur:.0%} budget change is above the "
                        f"{lim.max_budget_change_pct:.0%} step limit")
            if new > cur:
                base = self._baseline(d["profile_id"], now.date())
                total = self._total_budget(d["profile_id"]) - cur + new
                if base and total > base * lim.daily_spend_ceiling_pct + 1:
                    return (f"total daily budgets would be ₹{total:,.0f}, above the "
                            f"{lim.daily_spend_ceiling_pct:.0%} ceiling of ₹"
                            f"{base * lim.daily_spend_ceiling_pct:,.0f}")
                if self._at_spend_ceiling(d["profile_id"], policy, now):
                    return "today's spend has reached the daily spend ceiling"
        elif a == "set_placement_top":
            if new is None or cur is None or not 0 <= new <= 900:
                return "placement adjustment must be 0% to 900%"
            if abs(new - cur) > PLACEMENT_MAX_STEP:
                return f"placement changes are limited to {PLACEMENT_MAX_STEP} points a step"
        elif a in ("create_keyword", "create_target"):
            bid = _num((d["proposed_value"] or {}).get("bid"))
            if bid is None or not lim.min_bid <= bid <= lim.max_bid:
                return "the new keyword's bid is outside the allowed range"
        return None

    def _execute_one(self, d: dict, policy: AccountPolicy, now: datetime,
                     actor: str) -> Outcome:
        if self._executed_today(d["profile_id"], now.date()) >= \
                policy.limits.max_actions_per_day:
            why = (f"Waiting: today's cap of {policy.limits.max_actions_per_day} changes is "
                   f"used up. AdPilot looks at it again tomorrow.")
            with self.db.begin() as cx:
                cx.execute(update(S.decisions).where(S.decisions.c.id == d["id"]).values(
                    status="skipped", skip_reason=why, updated_at=now))
            return Outcome(d["id"], "deferred", why, None, d["profile_id"])
        why = self.check(d, policy, now)
        if why:
            aid = self._audit(d, now, "blocked", actor, block_reason=why)
            self._set_status(d["id"], "blocked", now, why)
            return Outcome(d["id"], "blocked", why, aid, d["profile_id"])
        if not self.writes and actor == "agent":
            why = ("Shadow mode: AdPilot would make this change, but sending changes to "
                   "Amazon is switched off.")
            aid = self._audit(d, now, "shadow", actor, after=d["proposed_value"],
                              block_reason=why)
            self._set_status(d["id"], "shadow", now)
            return Outcome(d["id"], "shadow", why, aid, d["profile_id"])
        try:
            res, after = self._apply(d)
        except Exception as e:  # noqa: BLE001  (API errors are logged, never raised)
            aid = self._audit(d, now, "failed", actor, block_reason=str(e)[:500])
            self._set_status(d["id"], "failed", now, str(e)[:500])
            return Outcome(d["id"], "failed", str(e), aid, d["profile_id"])
        if res is not None and res.errors:
            msg = str(res.errors[0].get("errors", res.errors[0]))[:500]
            aid = self._audit(d, now, "failed", actor, block_reason=msg,
                              request_id=res.request_id)
            self._set_status(d["id"], "failed", now, msg)
            return Outcome(d["id"], "failed", msg, aid, d["profile_id"])
        aid = self._audit(d, now, "executed", actor, after=after,
                          request_id=res.request_id if res is not None else None)
        self._set_status(d["id"], "executed", now)
        return Outcome(d["id"], "executed", None, aid, d["profile_id"])

    def _apply(self, d: dict):
        """Send one decision to Amazon. Returns (WriteResult or None, value after)."""
        pid, a, new = d["profile_id"], d["action"], d["proposed_value"]
        et, eid = d["entity_type"], str(d["entity_id"])
        if et in SBSD_TYPES:
            return self._apply_sbsd(pid, a, et, eid, new), new
        if a == "set_bid":
            ent, idf = API_ENTITY[et]
            return self.api.update_entities(pid, ent, [{idf: eid, "bid": round(float(new),
                                                                                2)}]), new
        if a == "set_budget":
            return self.api.update_entities(pid, "campaigns", [{
                "campaignId": eid, "budget": {"budgetType": "DAILY",
                                              "budget": round(float(new), 2)}}]), new
        if a == "set_placement_top":
            return self.api.update_entities(pid, "campaigns", [{
                "campaignId": eid, "dynamicBidding": {"placementBidding": [
                    {"placement": "PLACEMENT_TOP", "percentage": int(new)}]}}]), new
        if a == "set_state":
            ent, idf = API_ENTITY[et]
            return self.api.update_entities(pid, ent, [{idf: eid, "state": new}]), new
        if a in CREATES:
            ent, idf = CREATES[a]
            body = {**new, "state": "ENABLED"}
            if a == "create_target":
                body.setdefault("expressionType", "MANUAL")
            r = self.api.create_entities(pid, ent, [body])
            created = r.success[0][idf] if r.success else None
            return r, {**new, idf: created}
        if a == "set_daypart_schedule":
            from sqlalchemy.dialects.postgresql import insert
            stmt = insert(S.daypart_schedules).values(
                profile_id=pid, multipliers=new, evidence=d["evidence"],
                learned_at=d["created_at"])
            with self.db.begin() as cx:
                cx.execute(stmt.on_conflict_do_update(
                    index_elements=["profile_id"],
                    set_={"multipliers": stmt.excluded.multipliers,
                          "evidence": stmt.excluded.evidence,
                          "learned_at": stmt.excluded.learned_at}))
            return None, new
        raise ValueError(f"no executor for action {a}")

    def _apply_sbsd(self, pid: int, a: str, et: str, eid: str, new):
        """Sponsored Brands and Display writes (their APIs differ from Sponsored Products)."""
        e = S.entities
        if a == "set_bid" and et == "sbKeyword":
            live = self._live_data(et, eid)
            r = self.api.update_v3(pid, "/sb/keywords", [{
                "keywordId": int(eid), "adGroupId": int(live["adGroupId"]),
                "campaignId": int(live["campaignId"]), "bid": round(float(new), 2)}])
            vals = {"bid": round(float(new), 2)}
        elif a == "set_bid" and et == "sdTarget":
            r = self.api.update_v3(pid, "/sd/targets", [{"targetId": int(eid),
                                                         "bid": round(float(new), 2)}])
            vals = {"bid": round(float(new), 2)}
        elif a in ("set_budget", "set_state") and et == "sbCampaign":
            item = ({"budget": round(float(new), 2)} if a == "set_budget"
                    else {"state": str(new).upper()})
            r = self.api.update_sb_campaigns(pid, [{"campaignId": eid, **item}])
            vals = item
        elif a in ("set_budget", "set_state") and et == "sdCampaign":
            item = ({"budget": round(float(new), 2)} if a == "set_budget"
                    else {"state": str(new).lower()})
            r = self.api.update_v3(pid, "/sd/campaigns", [{"campaignId": int(eid), **item}])
            vals = item
        else:
            raise ValueError(f"no executor for {a} on {et}")
        if r.ok:  # keep our copy current until the next sync
            if "state" in vals:
                vals = {"state": vals["state"].upper()}
            with self.db.begin() as cx:
                cx.execute(update(e).where(and_(e.c.entity_type == et, e.c.entity_id == eid))
                           .values(**vals))
        return r

    def _live_data(self, et: str, eid: str) -> dict:
        e = S.entities
        with self.db.connect() as cx:
            return cx.execute(select(e.c.data).where(and_(
                e.c.entity_type == et, e.c.entity_id == eid))).scalar() or {}

    # ------------------------------------------------------------ revert
    def revert(self, audit_id: int, now: datetime, actor: str = "user") -> Outcome:
        """Undo an executed change with the reverse API call."""
        a = S.audit_log
        with self.db.connect() as cx:
            row = cx.execute(select(a).where(a.c.id == audit_id)).one_or_none()
        if row is None:
            raise ValueError(f"no audit entry {audit_id}")
        r = dict(row._mapping)
        if r["status"] != "executed":
            raise ValueError(f"only executed changes can be reverted (this one is "
                             f"{r['status']})")
        pid, act, before, after = r["profile_id"], r["action"], r["before"], r["after"]
        et, eid = r["entity_type"], str(r["entity_id"])
        if act in ("set_bid", "set_budget", "set_placement_top", "set_state"):
            rev = {"profile_id": pid, "action": act, "entity_type": et, "entity_id": eid,
                   "proposed_value": before, "created_at": now, "evidence": {}}
            res, _ = self._apply(rev)
        elif act in CREATES:
            ent, idf = CREATES[act]
            res = self.api.update_entities(pid, ent, [{idf: (after or {}).get(idf),
                                                       "state": "ARCHIVED"}])
        elif act == "set_daypart_schedule":
            with self.db.begin() as cx:
                cx.execute(S.daypart_schedules.delete().where(
                    S.daypart_schedules.c.profile_id == pid))
            res = None
        else:
            raise ValueError(f"cannot revert {act}")
        if res is not None and res.errors:
            raise RuntimeError(f"Amazon rejected the revert: {res.errors[0]}")
        with self.db.begin() as cx:
            new_id = cx.execute(a.insert().values(
                at=now, profile_id=pid, decision_id=r["decision_id"], entity_type=et,
                entity_id=eid, campaign_id=r["campaign_id"], label=r["label"],
                action=f"revert:{act}", before=after, after=before, status="executed",
                trigger=f"reverted by {actor}", reason=f"Undo of change #{audit_id}",
                actor=actor, reverts_audit_id=audit_id,
                api_request_id=res.request_id if res is not None else None)
                .returning(a.c.id)).scalar()
            cx.execute(update(a).where(a.c.id == audit_id).values(status="reverted"))
            if r["decision_id"]:
                cx.execute(update(S.decisions).where(S.decisions.c.id == r["decision_id"])
                           .values(status="reverted", updated_at=now))
        if self.refresh:
            self.refresh(pid)
        return Outcome(r["decision_id"] or 0, "reverted", None, new_id)

    # ----------------------------------------------------------- helpers
    def _audit(self, d: dict, now: datetime, status: str, actor: str, after=None,
               block_reason: str | None = None, request_id: str | None = None) -> int:
        ev = d.get("evidence") or {}
        with self.db.begin() as cx:
            return cx.execute(S.audit_log.insert().values(
                at=now, profile_id=d["profile_id"], decision_id=d["id"],
                entity_type=d["entity_type"], entity_id=str(d["entity_id"]),
                campaign_id=d["campaign_id"], label=ev.get("label"), action=d["action"],
                before=d["current_value"], after=after if after is not None else (
                    d["proposed_value"] if status != "executed" else None),
                status=status, trigger=d["trigger"], reason=d["explanation"],
                evidence=ev, block_reason=block_reason, actor=actor,
                api_request_id=request_id).returning(S.audit_log.c.id)).scalar()

    def _set_status(self, did: int, status: str, now: datetime, note: str | None = None):
        vals = {"status": status, "updated_at": now}
        if note and status in ("blocked", "failed"):
            vals["skip_reason"] = note
        with self.db.begin() as cx:
            cx.execute(update(S.decisions).where(S.decisions.c.id == did).values(**vals))

    def _live(self, entity_type: str, entity_id: str) -> dict | None:
        e = S.entities
        with self.db.connect() as cx:
            r = cx.execute(select(e.c.bid, e.c.budget, e.c.state).where(and_(
                e.c.entity_type == entity_type, e.c.entity_id == str(entity_id)))).first()
        return dict(r._mapping) if r else None

    def _executed_today(self, pid: int, day: date) -> int:
        a = S.audit_log
        start = datetime.combine(day, datetime.min.time())
        with self.db.connect() as cx:
            return cx.execute(select(func.count()).where(and_(
                a.c.profile_id == pid, a.c.status.in_(["executed", "reverted", "shadow"]),
                a.c.actor == "agent", a.c.at >= start))).scalar() or 0

    def _total_budget(self, pid: int) -> float:
        e = S.entities
        with self.db.connect() as cx:
            return float(cx.execute(select(func.coalesce(func.sum(e.c.budget), 0)).where(and_(
                e.c.profile_id == pid, e.c.entity_type.in_(["campaign", "sbCampaign",
                                                             "sdCampaign"]),
                e.c.state == "ENABLED"))).scalar())

    def _baseline(self, pid: int, day: date) -> float:
        """Total enabled budget at the start of the day: the base for the spend ceiling."""
        b = S.budget_baselines
        with self.db.connect() as cx:
            v = cx.execute(select(b.c.total_budget).where(and_(
                b.c.profile_id == pid, b.c.date == day))).scalar()
        if v is not None:
            return float(v)
        total = self._total_budget(pid)
        if total > 0:
            from sqlalchemy.dialects.postgresql import insert
            with self.db.begin() as cx:
                cx.execute(insert(b).values(profile_id=pid, date=day, total_budget=total)
                           .on_conflict_do_nothing())
        return total

    def _at_spend_ceiling(self, pid: int, policy: AccountPolicy, now: datetime) -> bool:
        h = S.stream_hourly
        start = datetime.combine(now.date(), datetime.min.time())
        with self.db.connect() as cx:
            spent = float(cx.execute(select(func.coalesce(func.sum(h.c.cost), 0)).where(and_(
                h.c.profile_id == pid, h.c.hour >= start))).scalar())
        base = self._baseline(pid, now.date())
        return bool(base) and spent >= base * policy.limits.daily_spend_ceiling_pct


def recently_reverted(db: Engine, profile_id: int, now: datetime) -> dict[tuple[str, str],
                                                                           datetime]:
    """(entity_id, action) a person reverted or changed in the last week, and when."""
    a = S.audit_log
    with db.connect() as cx:
        rows = cx.execute(select(a.c.entity_id, a.c.action, a.c.at).where(and_(
            a.c.profile_id == profile_id, a.c.status.in_(["executed", "reverted"]),
            a.c.actor != "agent", a.c.at >= now - REVERT_HOLD))).all()
    return {(eid, act.removeprefix("revert:")): at for eid, act, at in rows}


def audit_rows(db: Engine, profile_ids: list[int] | None = None, limit: int | None = 200,
               since: datetime | None = None) -> list[dict]:
    a = S.audit_log
    q = select(a)
    if profile_ids:
        q = q.where(a.c.profile_id.in_(profile_ids))
    if since:
        q = q.where(a.c.at >= since)
    with db.connect() as cx:
        q = q.order_by(a.c.id.desc())
        if limit:
            q = q.limit(limit)
        return [dict(r._mapping) for r in cx.execute(q)]


__all__ = ["Executor", "Outcome", "audit_rows", "recently_reverted"]
