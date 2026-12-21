"""24x7 proof run: AdPilot against a once-a-day human, on the same simulated month.

Both arms start from the same simulated accounts (same seed, same history, same goals)
and face the same events: a conversion crash that starts at 2 am, a competitor bid war,
a three-day sale and a stock-out. Results come from the simulator's own ground truth
(every click and order, fully settled), not from either arm's reports.

* AdPilot: every hour it pulls data, runs the optimisers, rules and monitors, and
  executes within the hard limits.
* Human baseline: a performance executive who reviews the accounts once a day at
  10 am from yesterday's reports, the way most teams work: bid steps of 10% toward the
  target ACoS on keywords with enough clicks, budget raises for efficient campaigns that
  ran out, and every Monday negatives for search terms that spend without selling and
  new exact keywords for terms that sell. Bounded by the same hard limits.

    python -m adpilot.proof --days 30 --arm adpilot   # one arm per process
    python -m adpilot.proof --days 30 --arm human
    python -m adpilot.proof --report                    # compare and chart
"""
from __future__ import annotations

import argparse
import json
import logging
import time as _time
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
from fastapi.testclient import TestClient
from sqlalchemy import and_, create_engine, func, select, text

from adpilot.amazon.client import AmazonAdsClient, StreamConsumer
from adpilot.config import HardLimits, Settings
from adpilot.engine.goals import load_account_policies, seed_demo_goals
from adpilot.engine.run import run_engine
from adpilot.execute.executor import Executor
from adpilot.mock_amazon.app import create_app
from adpilot.pipeline.ingest import MockClock, Pipeline
from adpilot.store import schema as S

log = logging.getLogger("adpilot.proof")
OUT = Path("proof-results")
HISTORY_DAYS = 120
REVIEW_HOUR = 10


def scenarios(start: datetime) -> list[dict]:
    def d(n, h=0):
        return (start + timedelta(days=n, hours=h)).isoformat()
    return [
        {"id": "crash", "name": "cvr_crash", "start": d(5, 2), "end": d(6, 8),
         "params": {"sku": "VOL-SW1", "factor": 0.2}},
        {"id": "war", "name": "bid_war", "start": d(11), "end": d(15),
         "params": {"profile_id": 3_100_000_002, "factor": 1.8}},
        {"id": "sale", "name": "sale_event", "start": d(18), "end": d(21),
         "params": {"traffic": 3.0, "cvr": 1.3}},
        {"id": "stock", "name": "stock_out", "start": d(24, 3), "end": d(26, 12),
         "params": {"sku": "MIR-TR1"}},
    ]


def fresh_db(base_url: str, name: str):
    admin = create_engine(base_url.rsplit("/", 1)[0] + "/postgres", isolation_level="AUTOCOMMIT")
    with admin.connect() as cx:
        cx.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        cx.execute(text(f'CREATE DATABASE "{name}"'))
    eng = S.make_engine(base_url.rsplit("/", 1)[0] + "/" + name)
    S.create_all(eng)
    return eng


class Arm:
    def __init__(self, name: str, db_url: str, seed: int = 7):
        self.name = name
        self.human_log: list = []
        self.db = fresh_db(db_url, f"adpilot_proof_{name}")
        self.app = create_app(seed=seed, history_days=HISTORY_DAYS, error_rate=0.0)
        self.http = TestClient(self.app, base_url="http://testserver")
        s = Settings(_env_file=None, amazon_base_url="http://testserver")
        self.api = AmazonAdsClient(s, http=self.http, backoff_s=0, report_poll_s=0)
        self.clock = MockClock(self.http)
        self.pipe = Pipeline(self.db, self.api, self.clock, StreamConsumer(self.http), s)
        self.pipe.setup(backfill_days=HISTORY_DAYS)
        seed_demo_goals(self.db)
        self.limits = HardLimits(_env_file=None)
        self.start = self.clock.now()
        for sc in scenarios(self.start):
            self.http.post("/_mock/scenarios", json=sc).raise_for_status()

    @property
    def market(self):
        return self.app.state.mock.market

    def run(self, days: int):
        end = self.start + timedelta(days=days)
        t0 = _time.time()
        while self.clock.now() < end:
            if self.name == "adpilot":
                self.clock.advance(1)
                self.pipe.run_cycle()
                now = self.clock.now()
                run_engine(self.db, now, self.limits)
                Executor(self.db, self.api, refresh=self.pipe.sync_entities,
                         global_limits=self.limits).execute_open(now)
            else:
                now = self.clock.now()
                nxt = now.replace(hour=REVIEW_HOUR, minute=0, second=0, microsecond=0)
                if nxt <= now:
                    nxt += timedelta(days=1)
                nxt = min(nxt, end)
                self.clock.advance(max(1, int((nxt - now) / timedelta(hours=1))))
                self.pipe.run_cycle()
                if self.clock.now().hour == REVIEW_HOUR:
                    human_review(self, self.clock.now())
            if self.clock.now().hour == 0:
                log.info("%s: %s done (%.0fs)", self.name, self.clock.now().date(),
                         _time.time() - t0)
        self.save()

    def save(self):
        OUT.mkdir(parents=True, exist_ok=True)
        hf = pd.concat(self.market._hour_facts, ignore_index=True)
        kinds = {q.text: q.kind for q in self.market.world.queries}
        hf["query_kind"] = hf["query"].map(kinds)
        hf = hf[pd.to_datetime(hf["ts"]) >= pd.Timestamp(self.start)]
        cols = ["ts", "profile_id", "campaign_id", "target_id", "query", "query_kind", "sku",
                "impressions", "clicks", "cost", "orders", "units", "sales"]
        hf[cols].to_parquet(OUT / f"{self.name}_facts.parquet")
        sl = pd.concat(self.market._hour_sales, ignore_index=True)
        sl = sl[pd.to_datetime(sl["ts"]) >= pd.Timestamp(self.start)]
        sl[["ts", "profile_id", "sku", "units", "sales"]].to_parquet(
            OUT / f"{self.name}_sales.parquet")
        with self.db.connect() as cx:
            n = cx.execute(select(func.count()).select_from(S.audit_log)).scalar() \
                if self.name == "adpilot" else len(self.human_log)
        (OUT / f"{self.name}_meta.json").write_text(json.dumps({
            "start": self.start.isoformat(), "end": self.clock.now().isoformat(),
            "changes": int(n)}))


# ------------------------------------------------------------------ human baseline
def _target(policy, campaign_id: str) -> float:
    g = policy.goal_for(campaign_id) if policy else None
    t = g.target_acos(0.4) if g else None
    if t is None and policy and policy.default_goal:
        t = policy.default_goal.target_acos(0.4)
    return t or 0.3


def _protected(policy, campaign_id) -> bool:
    """The executive follows the same brand policy as AdPilot: hands off protected
    campaigns."""
    return bool(policy) and str(campaign_id) in policy.limits.protected_campaign_ids


def human_review(arm: Arm, now: datetime):
    """What a diligent executive does in the morning review, from reports."""
    db, api, lim = arm.db, arm.api, arm.limits
    pols = load_account_policies(db, lim)
    end = now.date()  # reports up to yesterday
    start = end - timedelta(days=14)
    f, st, e = S.fact_target_daily, S.fact_search_term_daily, S.entities
    with db.connect() as cx:
        perf = pd.DataFrame(cx.execute(select(
            f.c.profile_id, f.c.target_id, f.c.campaign_id, func.sum(f.c.clicks).label("clicks"),
            func.sum(f.c.cost).label("cost"), func.sum(f.c.sales).label("sales"),
            func.sum(f.c.orders).label("orders")).where(and_(
                f.c.date >= start, f.c.date < end)).group_by(
            f.c.profile_id, f.c.target_id, f.c.campaign_id)).all())
        ents = pd.DataFrame(cx.execute(select(
            e.c.profile_id, e.c.entity_type, e.c.entity_id, e.c.campaign_id, e.c.ad_group_id,
            e.c.name, e.c.state, e.c.bid, e.c.budget)).all())
    if not len(perf) or not len(ents):
        return
    for c in ("clicks", "cost", "sales", "orders"):
        perf[c] = perf[c].astype(float)
    live = ents[(ents["state"] == "ENABLED") & ents["entity_type"].isin(["keyword", "target"])]
    m = perf.merge(live, left_on=["profile_id", "target_id"],
                   right_on=["profile_id", "entity_id"], suffixes=("", "_e"))
    step = lim.max_bid_change_pct / 2  # a person moves in modest steps: 10%
    by: dict[tuple[int, str], dict] = {}
    for r in m.itertuples():
        if r.clicks < 15 or r.bid is None:
            continue
        pol = pols.get(r.profile_id)
        if _protected(pol, r.campaign_id):
            continue
        tgt = _target(pol, r.campaign_id)
        acos = r.cost / r.sales if r.sales else float("inf")
        new = None
        if (r.orders == 0 and r.clicks >= 25) or acos > tgt * 1.2:
            new = r.bid * (1 - step)
        elif acos < tgt * 0.8 and r.orders >= 2:
            new = r.bid * (1 + step)
        if new is None:
            continue
        hi = pol.limits.max_bid if pol else lim.max_bid
        new = round(min(max(new, lim.min_bid), hi), 2)
        if abs(new - r.bid) >= 0.01:
            kind = "keywords" if r.entity_type == "keyword" else "targets"
            idf = "keywordId" if kind == "keywords" else "targetId"
            by.setdefault((r.profile_id, kind), {})[r.entity_id] = {idf: r.entity_id, "bid": new}
    for (pid, kind), items in by.items():
        api.update_entities(pid, kind, list(items.values()))
        arm.human_log += [(now, kind, i) for i in items]
    # budgets: efficient campaigns that ran out yesterday get 10% more, within the ceiling
    bu = S.budget_usage
    y0 = datetime.combine(end - timedelta(days=1), datetime.min.time())
    with db.connect() as cx:
        capped = {r[0] for r in cx.execute(select(bu.c.campaign_id).where(and_(
            bu.c.observed_at >= y0, bu.c.observed_at < y0 + timedelta(days=1),
            bu.c.usage_pct >= 98)).distinct())}
    camps = ents[(ents["entity_type"] == "campaign") & (ents["state"] == "ENABLED")]
    cperf = perf.groupby("campaign_id")[["cost", "sales"]].sum()
    for pid, grp in camps.groupby("profile_id"):
        pol = pols.get(pid)
        total0 = float(grp["budget"].sum())
        room = total0 * (lim.daily_spend_ceiling_pct - 1.0)
        ups = []
        for r in grp.itertuples():
            if (r.entity_id not in capped or r.entity_id not in cperf.index
                    or _protected(pol, r.entity_id)):
                continue
            c = cperf.loc[r.entity_id]
            if c["sales"] and c["cost"] / c["sales"] < _target(pol, r.entity_id):
                add = round(r.budget * 0.10, 2)
                if add <= room:
                    room -= add
                    ups.append({"campaignId": r.entity_id, "budget": {
                        "budgetType": "DAILY", "budget": round(r.budget + add, 2)}})
        if ups:
            api.update_entities(pid, "campaigns", ups)
            arm.human_log += [(now, "budget", u["campaignId"]) for u in ups]
    # Mondays: search-term housekeeping
    if now.weekday() == 0:
        with db.connect() as cx:
            terms = pd.DataFrame(cx.execute(select(
                st.c.profile_id, st.c.campaign_id, st.c.ad_group_id, st.c.search_term,
                func.sum(st.c.clicks).label("clicks"), func.sum(st.c.cost).label("cost"),
                func.sum(st.c.sales).label("sales"), func.sum(st.c.orders).label("orders")
            ).where(and_(st.c.date >= start, st.c.date < end)).group_by(
                st.c.profile_id, st.c.campaign_id, st.c.ad_group_id, st.c.search_term)).all())
        if len(terms):
            for c in ("clicks", "cost", "sales", "orders"):
                terms[c] = terms[c].astype(float)
            junk = terms[(terms["orders"] == 0) & (terms["clicks"] >= 20)
                         & ~terms["search_term"].str.startswith("b0")]
            junk = junk[[not _protected(pols.get(r.profile_id), r.campaign_id)
                         for r in junk.itertuples()]]
            for pid, g in junk.groupby("profile_id"):
                api.create_entities(int(pid), "negativeKeywords", [{
                    "campaignId": r.campaign_id, "adGroupId": r.ad_group_id,
                    "keywordText": r.search_term, "matchType": "NEGATIVE_EXACT",
                    "state": "ENABLED"} for r in g.itertuples()])
                arm.human_log += [(now, "negative", t) for t in g["search_term"]]
            _human_harvest(arm, terms, ents, pols, now)
    for pid in ents["profile_id"].unique():
        arm.pipe.sync_entities(int(pid))


def _human_harvest(arm, terms, ents, pols, now):
    """Terms with 3+ orders under target ACoS become exact keywords in the product's
    Exact campaign, if they aren't keywords there already."""
    kw = ents[ents["entity_type"] == "keyword"]
    camps = ents[ents["entity_type"] == "campaign"].set_index("entity_id")["name"]
    win = terms[(terms["orders"] >= 3)]
    for r in win.itertuples():
        pol = pols.get(r.profile_id)
        if r.sales == 0 or r.cost / r.sales >= _target(pol, r.campaign_id):
            continue
        name = camps.get(r.campaign_id, "")
        parts = name.split(" | ")
        if len(parts) < 3:
            continue
        exact = f"{parts[0]} | {parts[1]} | SP | Exact"
        ex_id = next((i for i, n in camps.items() if n == exact), None)
        if ex_id is None or _protected(pol, ex_id):
            continue
        exist = kw[(kw["campaign_id"] == ex_id) & (kw["name"] == r.search_term)]
        ag = kw[kw["campaign_id"] == ex_id]["ad_group_id"]
        if len(exist) or not len(ag):
            continue
        bid = round(max(r.cost / max(r.clicks, 1), arm.limits.min_bid), 2)
        res = arm.api.create_entities(int(r.profile_id), "keywords", [{
            "campaignId": ex_id, "adGroupId": ag.iloc[0], "keywordText": r.search_term,
            "matchType": "EXACT", "bid": bid, "state": "ENABLED"}])
        if res.success:
            arm.human_log.append((now, "harvest", r.search_term))


# ------------------------------------------------------------------ report
def summarise(facts: pd.DataFrame) -> dict:
    f = facts
    spend, sales = float(f["cost"].sum()), float(f["sales"].sum())
    by_term = f.groupby(["campaign_id", "query"])[["cost", "orders"]].sum()
    wasted = float(by_term.loc[by_term["orders"] == 0, "cost"].sum())
    junk = float(f.loc[f["query_kind"] == "junk", "cost"].sum())
    return {"spend": spend, "ad_sales": sales, "orders": int(f["orders"].sum()),
            "acos": spend / sales if sales else None, "roas": sales / spend if spend else None,
            "wasted_spend": wasted, "wasted_share": wasted / spend if spend else None,
            "junk_query_spend": junk}


def report():
    out = {}
    daily = []
    for arm in ("adpilot", "human"):
        f = pd.read_parquet(OUT / f"{arm}_facts.parquet")
        meta = json.loads((OUT / f"{arm}_meta.json").read_text())
        out[arm] = {**summarise(f), "changes": meta["changes"]}
        sp = OUT / f"{arm}_sales.parquet"
        if sp.exists():
            tot = pd.read_parquet(sp)
            out[arm]["total_sales"] = float(tot["sales"].sum())
            out[arm]["tacos"] = out[arm]["spend"] / out[arm]["total_sales"]
        out[arm]["by_brand"] = {int(p): summarise(g) for p, g in f.groupby("profile_id")}
        d = f.assign(date=pd.to_datetime(f["ts"]).dt.date).groupby("date")[
            ["cost", "sales", "orders"]].sum().reset_index()
        d["arm"] = arm
        daily.append(d)
    pd.concat(daily).to_csv(OUT / "daily.csv", index=False)
    (OUT / "summary.json").write_text(json.dumps(out, indent=2, default=float))
    return out


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--arm", choices=["adpilot", "human"])
    p.add_argument("--report", action="store_true")
    p.add_argument("--db", default="postgresql+psycopg://adpilot:adpilot@localhost:5432/adpilot")
    p.add_argument("--out", default="proof-results")
    a = p.parse_args(argv)
    global OUT
    OUT = Path(a.out)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    for h in logging.getLogger().handlers:
        h.addFilter(lambda r: not r.getMessage().startswith("HTTP Request"))
    if a.arm:
        Arm(a.arm, a.db).run(a.days)
    if a.report:
        print(json.dumps(report(), indent=2, default=float))


if __name__ == "__main__":
    main()
