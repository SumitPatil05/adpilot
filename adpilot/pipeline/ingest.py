"""The data pipeline: pulls everything through the API, validates it, stores it.

One ``run_cycle()`` (every 15 minutes in production; one simulated hour per cycle
in accelerated mock runs) does, per account:

1. sync entity state (campaigns, ad groups, keywords, targets, negatives, product ads),
   keeping a snapshot on every change,
2. drain Marketing Stream messages into hourly facts (de-duplicated, validated),
3. a few times a day, re-pull Reporting v3 daily reports for the last few days
   (conversions settle over days, so recent days are pulled again and replaced),
4. pull total sales and inventory from the Selling Partner API,
5. run health checks and open, refresh or resolve alerts in plain English.

Every pull is recorded in ``pull_runs``. Bad rows are rejected, counted and
alerted on, never stored.
"""
from __future__ import annotations

import gzip
import json
import logging
import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import and_, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Engine

from adpilot.amazon.client import AmazonAdsClient, AmazonAPIError, StreamConsumer
from adpilot.config import Settings, get_settings
from adpilot.store import schema as S

log = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

STREAM_DATASETS = ("sp-traffic", "sp-conversion", "budget-usage")
ENTITY_TYPES = {  # API entity -> (stored type, id field)
    "campaigns": ("campaign", "campaignId"),
    "adGroups": ("adGroup", "adGroupId"),
    "keywords": ("keyword", "keywordId"),
    "targets": ("target", "targetId"),
    "negativeKeywords": ("negativeKeyword", "keywordId"),
    "negativeTargets": ("negativeTarget", "targetId"),
    "productAds": ("productAd", "adId"),
}
METRICS = ["impressions", "clicks", "cost", "purchases7d", "unitsSoldClicks7d", "sales7d"]
REPORTS = {
    # reportTypeId: (groupBy, extra columns)
    "spTargeting": (["targeting"], ["campaignId", "adGroupId", "keywordId", "keywordType",
                                    "targeting", "matchType", "topOfSearchImpressionShare"]),
    "spSearchTerm": (["searchTerm"], ["campaignId", "adGroupId", "keywordId", "searchTerm"]),
    "spCampaigns": (["campaign", "campaignPlacement"], ["campaignId",
                                                         "placementClassification"]),
    "spAdvertisedProduct": (["advertiser"], ["campaignId", "adGroupId", "advertisedSku",
                                             "advertisedAsin"]),
}
PLACEMENT_KEYS = {"Top of Search on-Amazon": "TOP_OF_SEARCH",
                  "Other on-Amazon": "REST_OF_SEARCH",
                  "Detail Page on-Amazon": "PRODUCT_PAGE"}

STREAM_STALE_AFTER = timedelta(hours=2)
REPORT_STALE_AFTER_DAYS = 2
REPORT_EVERY = timedelta(hours=6)
RECONCILE_TOLERANCE = 0.03


def _term(q: str) -> str:
    """Simulator history names product pages "asin:B0..."; reports show the ASIN in lower case."""
    return q[5:].lower() if q.startswith("asin:") else q


# ------------------------------------------------------------------- clocks
class SystemClock:
    """Real time in India (account-local)."""

    def now(self) -> datetime:
        return datetime.now(IST).replace(tzinfo=None, microsecond=0)


class MockClock:
    """The simulator's clock: lets the pipeline run against accelerated simulated time."""

    def __init__(self, http: httpx.Client):
        self.http = http

    def now(self) -> datetime:
        return datetime.fromisoformat(self.http.get("/_mock/state").json()["simNow"])

    def advance(self, hours: int) -> None:
        self.http.post("/_mock/clock/advance", json={"hours": hours}).raise_for_status()


# --------------------------------------------------------------- validation
@dataclass
class Batch:
    good: list[dict] = field(default_factory=list)
    bad: list[tuple[dict, str]] = field(default_factory=list)


def _num(v) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(x) or math.isinf(x) else x


def validate_report_rows(rows: Iterable[dict], keys: list[str], start: date,
                         end: date) -> Batch:
    """Reject rows with missing keys, missing/negative/non-numeric metrics, impossible
    ratios, or dates outside the requested window."""
    b = Batch()
    for r in rows:
        problem = None
        missing = [k for k in [*keys, *METRICS, "date"] if r.get(k) in (None, "")]
        if missing:
            problem = f"missing {', '.join(missing)}"
        else:
            vals = {m: _num(r[m]) for m in METRICS}
            bad = [m for m, v in vals.items() if v is None or v < 0]
            if bad:
                problem = f"invalid {', '.join(bad)}"
            elif vals["clicks"] > vals["impressions"]:
                problem = "more clicks than impressions"
            else:
                try:
                    d = date.fromisoformat(str(r["date"]))
                except ValueError:
                    problem = "bad date"
                else:
                    if not start <= d <= end:
                        problem = f"date {d} outside {start}..{end}"
        if problem:
            b.bad.append((r, problem))
        else:
            b.good.append(r)
    return b


def validate_stream_message(m: dict) -> str | None:
    ds = m.get("dataset_id")
    need = {"sp-traffic": ["profile_id", "campaign_id", "keyword_id", "placement",
                           "time_window_start", "impressions", "clicks", "cost"],
            "sp-conversion": ["profile_id", "campaign_id", "keyword_id", "placement",
                              "time_window_start", "attributed_conversions_7d",
                              "attributed_units_ordered_7d", "attributed_sales_7d"],
            "budget-usage": ["profile_id", "campaign_id", "budget_usage_percentage",
                             "usage_updated_timestamp"]}.get(ds)
    if need is None:
        return f"unknown dataset {ds!r}"
    missing = [k for k in need if m.get(k) is None]
    if missing:
        return f"missing {', '.join(missing)}"
    for k in need:
        if k in ("impressions", "clicks", "cost") or k.startswith("attributed"):
            v = _num(m[k])
            if v is None or v < 0:
                return f"invalid {k}"
    return None


def plain_error(feed: str, e: Exception) -> str:
    """Turn an API failure into a sentence a marketer understands."""
    what = {"entities": "campaign settings", "stream": "the hourly Marketing Stream feed",
            "sales": "total sales from Seller Central", "inventory": "stock levels",
            "listings": "listing status and Buy Box"}.get(
        feed, f"the {feed.split(':')[-1]} report")
    if isinstance(e, AmazonAPIError):
        if e.status in (401, 403):
            return (f"Amazon refused AdPilot's login while fetching {what}. The account's "
                    "authorisation may have expired or been revoked; reconnect it.")
        if e.status == 429:
            return (f"Amazon is rate-limiting AdPilot while fetching {what}. AdPilot backed "
                    "off and retried; it will try again next cycle.")
        if e.status >= 500:
            return (f"Amazon's API kept returning server errors while fetching {what}, "
                    "even after retries. It will be retried next cycle.")
        return f"Amazon rejected the request for {what} ({e.status}): {e.body[:200]}"
    if isinstance(e, TimeoutError):
        return f"Amazon took too long to produce {what}; it will be requested again."
    if isinstance(e, httpx.TransportError):
        return f"AdPilot could not reach Amazon while fetching {what} (network error)."
    return f"Unexpected error while fetching {what}: {e}"


MOCK_STREAM_DESTINATION = "arn:aws:sqs:eu-west-1:000000000000:adpilot-stream"


# ----------------------------------------------------------------- pipeline
class Pipeline:
    def __init__(self, engine: Engine, client: AmazonAdsClient, clock,
                 consumer: StreamConsumer | None = None, settings: Settings | None = None,
                 lookback_days: int = 3):
        self.db, self.api, self.clock = engine, client, clock
        self.consumer = consumer
        self.s = settings or get_settings()
        self.lookback_days = lookback_days
        self._cycle_failures: list[tuple[int | None, str, str, dict]] = []

    # ----------------------------------------------------------- helpers
    def _upsert(self, table, rows: list[dict], conflict_cols: list[str],
                update_cols: list[str] | None = None, chunk: int = 5000) -> int:
        if not rows:
            return 0
        # Postgres allows at most 65,535 bind parameters per statement
        chunk = max(1, min(chunk, 60000 // max(len(rows[0]), 1)))
        with self.db.begin() as cx:
            for i in range(0, len(rows), chunk):
                stmt = insert(table).values(rows[i:i + chunk])
                cols = update_cols or [c.name for c in table.columns
                                       if c.name not in conflict_cols]
                stmt = stmt.on_conflict_do_update(
                    index_elements=conflict_cols,
                    set_={c: getattr(stmt.excluded, c) for c in cols})
                cx.execute(stmt)
        return len(rows)

    def _run(self, profile_id, feed, window, fn):
        """Run one pull, record it in pull_runs, and convert failures into alerts."""
        started = self.clock_now
        with self.db.begin() as cx:
            run_id = cx.execute(S.pull_runs.insert().values(
                profile_id=profile_id, feed=feed, window=window, started_at=started,
                status="running").returning(S.pull_runs.c.id)).scalar_one()
        status, rows, rejected, err = "ok", 0, 0, None
        try:
            rows, rejected = fn() or (0, 0)
            if rejected:
                status = "rejected_rows"
        except Exception as e:  # noqa: BLE001 - every failure becomes an alert
            log.warning("pull %s %s failed: %s", profile_id, feed, e)
            status, err = "failed", plain_error(feed, e)
            self._cycle_failures.append((profile_id, feed, err, {"error": str(e)[:500]}))
        with self.db.begin() as cx:
            cx.execute(update(S.pull_runs).where(S.pull_runs.c.id == run_id).values(
                finished_at=self.clock_now, status=status, rows=rows, rejected=rejected,
                error=err))
        return status

    # ---------------------------------------------------------- accounts
    def discover_accounts(self) -> list[dict]:
        profiles = self.api.list_profiles()
        rows = [{
            "profile_id": p["profileId"], "name": p["accountInfo"]["name"],
            "seller_id": p["accountInfo"].get("id"),
            "marketplace_id": p["accountInfo"].get("marketplaceStringId"),
            "currency": p.get("currencyCode"), "timezone": p.get("timezone"),
            "sp_refresh_token_ref": self._sp_ref(p),
            "active": True, "created_at": self.clock_now,
        } for p in profiles if p.get("countryCode") == "IN"]
        self._upsert(S.accounts, rows, ["profile_id"],
                     ["name", "seller_id", "marketplace_id", "currency", "timezone"])
        return rows

    def _sp_ref(self, profile: dict) -> str | None:
        """Where this account's Selling Partner token comes from. The database never holds
        the real token: in real mode it says "settings" and the token stays in .env."""
        if self.s.amazon_mode == "mock":
            return f"mock-sp-refresh-{profile['accountInfo']['name'].split()[0].lower()}"
        return "settings" if self.s.amazon_sp_refresh_token else None

    def _sp_token(self, account: dict) -> str | None:
        ref = account.get("sp_refresh_token_ref")
        if ref == "settings":
            t = self.s.amazon_sp_refresh_token
            return t.get_secret_value() if t else None
        return ref

    def accounts(self) -> list[dict]:
        with self.db.connect() as cx:
            return [dict(r._mapping) for r in cx.execute(
                select(S.accounts).where(S.accounts.c.active))]

    def ensure_stream_subscriptions(self, profile_id: int, destination: str):
        have = {s["dataSetId"] for s in self.api.list_stream_subscriptions(profile_id)}
        for ds in STREAM_DATASETS:
            if ds not in have:
                self.api.subscribe_stream(profile_id, ds, destination)

    # ---------------------------------------------------------- entities
    def sync_entities(self, profile_id: int):
        now = self.clock_now
        rows = []
        for api_name, (etype, id_field) in ENTITY_TYPES.items():
            for e in self.api.list_entities(profile_id, api_name):
                rows.append({
                    "profile_id": profile_id, "entity_type": etype,
                    "entity_id": str(e[id_field]), "campaign_id": e.get("campaignId"),
                    "ad_group_id": e.get("adGroupId"),
                    "name": e.get("name") or e.get("keywordText") or (
                        json.dumps(e.get("expression")) if e.get("expression") else e.get("sku")),
                    "state": e.get("state"), "bid": e.get("bid") or e.get("defaultBid"),
                    "budget": (e.get("budget") or {}).get("budget"), "data": e,
                    "synced_at": now})
        with self.db.connect() as cx:
            old = {(r.entity_type, r.entity_id): r.data for r in cx.execute(
                select(S.entities.c.entity_type, S.entities.c.entity_id, S.entities.c.data)
                .where(S.entities.c.profile_id == profile_id))}
        snaps = [{"profile_id": profile_id, "entity_type": r["entity_type"],
                  "entity_id": r["entity_id"], "data": r["data"], "observed_at": now}
                 for r in rows if old.get((r["entity_type"], r["entity_id"])) != r["data"]]
        self._upsert(S.entities, rows, ["entity_type", "entity_id"])
        if snaps:
            with self.db.begin() as cx:
                cx.execute(S.entity_snapshots.insert(), snaps)
        return len(rows), 0

    def sync_sbsd(self, profile_id: int):
        """Sponsored Brands and Display entities (their own feed, so a brand without them
        does not hold up Sponsored Products)."""
        from adpilot.pipeline.sbsd import entity_rows
        rows = entity_rows(self.api, profile_id, self.clock_now)
        self._upsert(S.entities, rows, ["entity_type", "entity_id"])
        return len(rows), 0

    def pull_sbsd(self, profile_id: int, start: date, end: date):
        from adpilot.pipeline.sbsd import report_rows
        rows = report_rows(self.api, profile_id, start, end, self.clock_now)
        self._upsert(S.fact_sbsd_daily, rows, ["profile_id", "date", "target_id"])
        return len(rows), 0

    # ------------------------------------------------------------ stream
    def consume_stream(self) -> tuple[int, int]:
        if self.consumer is None:
            return 0, 0
        total, rejected = 0, 0
        while True:
            msgs = self.consumer.receive(1000, visibility_s=120)
            if not msgs:
                break
            ids = [m.get("idempotency_id") for _, m in msgs]
            with self.db.connect() as cx:
                seen = set(cx.execute(select(S.stream_seen.c.idempotency_id).where(
                    S.stream_seen.c.idempotency_id.in_([i for i in ids if i]))).scalars())
            traffic, conv, budget, bad = {}, {}, [], []
            for _, m in msgs:
                if m.get("idempotency_id") in seen:
                    continue
                seen.add(m.get("idempotency_id"))
                problem = validate_stream_message(m)
                if problem:
                    bad.append((m, problem))
                    continue
                if m["dataset_id"] == "budget-usage":
                    budget.append({"profile_id": int(m["profile_id"]),
                                   "campaign_id": str(m["campaign_id"]),
                                   "observed_at": _local(m["usage_updated_timestamp"]),
                                   "budget": _num(m.get("budget")),
                                   "usage_pct": _num(m["budget_usage_percentage"])})
                    continue
                key = (int(m["profile_id"]), _local(m["time_window_start"]),
                       str(m["keyword_id"]), m["placement"])
                agg = (traffic if m["dataset_id"] == "sp-traffic" else conv).setdefault(
                    key, {"campaign_id": str(m["campaign_id"]),
                          "ad_group_id": str(m.get("ad_group_id")), "a": 0, "b": 0, "c": 0.0})
                if m["dataset_id"] == "sp-traffic":
                    agg["a"] += int(m["impressions"])
                    agg["b"] += int(m["clicks"])
                    agg["c"] += float(m["cost"])
                else:
                    agg["a"] += int(m["attributed_conversions_7d"])
                    agg["b"] += int(m["attributed_units_ordered_7d"])
                    agg["c"] += float(m["attributed_sales_7d"])
            self._apply_stream(traffic, conv, budget)
            with self.db.begin() as cx:
                fresh = [{"idempotency_id": i, "received_at": self.clock_now}
                         for i in set(ids) if i]
                if fresh:
                    cx.execute(insert(S.stream_seen).values(fresh).on_conflict_do_nothing())
            self.consumer.ack([h for h, _ in msgs])
            total += len(msgs) - len(bad)
            rejected += len(bad)
            if bad:
                self._cycle_failures.append((
                    None, "stream", (f"{len(bad)} Marketing Stream messages were malformed and "
                    f"were not stored (for example: {bad[0][1]})."),
                    {"examples": [p for _, p in bad[:5]], "kind": "invalid_rows"}))
        return total, rejected

    def _apply_stream(self, traffic, conv, budget):
        now = self.clock_now
        t = S.stream_hourly
        with self.db.begin() as cx:
            for rows, cols in ((traffic, ("impressions", "clicks", "cost")),
                               (conv, ("orders", "units", "sales"))):
                if not rows:
                    continue
                vals = [{"profile_id": k[0], "hour": k[1], "target_id": k[2], "placement": k[3],
                         "campaign_id": v["campaign_id"], "ad_group_id": v["ad_group_id"],
                         "impressions": 0, "clicks": 0, "cost": 0, "orders": 0, "units": 0,
                         "sales": 0, cols[0]: v["a"], cols[1]: v["b"], cols[2]: round(v["c"], 2),
                         "updated_at": now} for k, v in rows.items()]
                stmt = insert(t).values(vals)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["profile_id", "hour", "target_id", "placement"],
                    set_={c: getattr(t.c, c) + getattr(stmt.excluded, c) for c in cols}
                    | {"updated_at": stmt.excluded.updated_at})
                cx.execute(stmt)
            if budget:
                cx.execute(insert(S.budget_usage).values(budget).on_conflict_do_nothing())

    # ----------------------------------------------------------- reports
    def pull_reports(self, profile_id: int, start: date, end: date,
                     types: Iterable[str] = REPORTS) -> None:
        window = f"{start}..{end}"
        pending = {}
        for rtype in types:
            group_by, extra = REPORTS[rtype]

            def request(rtype=rtype, group_by=group_by, extra=extra):
                pending[rtype] = self.api.request_report(
                    profile_id, rtype, start, end, ["date", *extra, *METRICS], group_by)
                return 0, 0
            self._run(profile_id, f"report:{rtype}:request", window, request)
        for rtype, rid in pending.items():
            def fetch(rtype=rtype, rid=rid):
                rows = self.api.wait_report(profile_id, rid)
                return self._store_report(profile_id, rtype, rows, start, end, "report")
            self._run(profile_id, f"report:{rtype}", window, fetch)

    def _store_report(self, profile_id, rtype, rows, start, end, source) -> tuple[int, int]:
        keys = {"spTargeting": ["campaignId", "keywordId"],
                "spSearchTerm": ["campaignId", "keywordId", "searchTerm"],
                "spCampaigns": ["campaignId", "placementClassification"],
                "spAdvertisedProduct": ["campaignId", "adGroupId", "advertisedSku"]}[rtype]
        batch = validate_report_rows(rows, keys, start, end)
        now = self.clock_now
        out = []
        for r in batch.good:
            m = {"impressions": int(r["impressions"]), "clicks": int(r["clicks"]),
                 "cost": round(float(r["cost"]), 2), "orders": int(r["purchases7d"]),
                 "units": int(r["unitsSoldClicks7d"]), "sales": round(float(r["sales7d"]), 2)}
            base = {"profile_id": profile_id, "date": date.fromisoformat(str(r["date"])),
                    "campaign_id": str(r["campaignId"]), "source": source, "pulled_at": now, **m}
            if rtype == "spTargeting":
                tis = _num(r.get("topOfSearchImpressionShare"))
                base |= {"target_id": str(r["keywordId"]), "ad_group_id": str(r.get("adGroupId")),
                         "target_kind": r.get("keywordType"), "targeting": r.get("targeting"),
                         "match_type": r.get("matchType"),
                         "top_is": None if tis is None else round(min(max(tis, 0.0), 1.0), 4)}
            elif rtype == "spSearchTerm":
                base |= {"target_id": str(r["keywordId"]), "search_term": r["searchTerm"],
                         "ad_group_id": str(r.get("adGroupId"))}
            elif rtype == "spCampaigns":
                base |= {"placement": PLACEMENT_KEYS.get(r["placementClassification"],
                                                         r["placementClassification"])}
            else:
                base |= {"ad_group_id": str(r["adGroupId"]), "sku": r["advertisedSku"],
                         "asin": r.get("advertisedAsin")}
            out.append(base)
        table = S.FACT_TABLES[rtype]
        pk = [c.name for c in table.primary_key.columns]
        out = list({tuple(o[k] for k in pk): o for o in out}.values())
        self._upsert(table, out, pk)
        if batch.bad:
            self._cycle_failures.append((
                profile_id, f"report:{rtype}",
                (f"{len(batch.bad)} of {len(rows)} rows in the {rtype} report for {start}..{end} "
                f"were malformed ({batch.bad[0][1]}) and were not stored."),
                {"kind": "invalid_rows", "examples": [p for _, p in batch.bad[:5]]}))
        return len(out), len(batch.bad)

    def backfill(self, profile_id: int, days: int = 730) -> None:
        """First connection: load history. Reports give the last 95 days; in mock mode the
        simulator also hands over older history (standing in for two years of past pulls)."""
        today = self.clock_now.date()
        if self.s.amazon_mode == "mock" and days > 95:
            def history():
                r = self.api.http.get("/_mock/history", params={
                    "profileId": profile_id, "startDate": str(today - timedelta(days=days)),
                    "endDate": str(today - timedelta(days=95))})
                r.raise_for_status()
                rows = json.loads(gzip.decompress(r.content))
                return self._store_history(profile_id, rows), 0
            self._run(profile_id, "backfill:history", f"{days}d", history)
        acct = next((a for a in self.accounts() if a["profile_id"] == profile_id), None)
        if acct:
            first = today - timedelta(days=days)
            self._run(profile_id, "sales", f"{first}..{today}",
                      lambda: self.pull_sales(acct, first, today))
        start = today - timedelta(days=min(days, 94))
        while start < today:
            end = min(start + timedelta(days=30), today - timedelta(days=1))
            self.pull_reports(profile_id, start, end)
            start = end + timedelta(days=1)

    def _store_history(self, profile_id, rows) -> int:
        """Aggregate simulator history rows into the four daily fact tables."""
        now = self.clock_now
        acc: dict[str, dict] = {k: {} for k in S.FACT_TABLES}
        for r in rows:
            d = date.fromisoformat(r["date"])
            m = (r["impressions"], r["clicks"], r["cost"], r["orders"], r["units"], r["sales"])
            kind = "KEYWORD" if r["target_kind"] == "KEYWORD" else "TARGETING_EXPRESSION"
            keys = {
                "spTargeting": ((d, r["target_id"]), {"campaign_id": r["campaign_id"],
                                "ad_group_id": r["ad_group_id"], "target_kind": kind}),
                "spSearchTerm": ((d, r["target_id"], _term(r["query"])), {
                    "campaign_id": r["campaign_id"], "ad_group_id": r["ad_group_id"]}),
                "spCampaigns": ((d, r["campaign_id"], r["placement"]), {}),
                "spAdvertisedProduct": ((d, r["ad_group_id"], r["sku"]), {
                    "campaign_id": r["campaign_id"], "asin": r["asin"]}),
            }
            for rtype, (k, extra) in keys.items():
                cur = acc[rtype].setdefault(k, [extra, [0, 0, 0.0, 0, 0, 0.0], [0.0, 0.0]])
                cur[1] = [a + b for a, b in zip(cur[1], m)]
                cur[2][0] += r.get("tos_imps", 0) or 0
                cur[2][1] += r.get("tos_avail", 0) or 0
        names = ["impressions", "clicks", "cost", "orders", "units", "sales"]
        n = 0
        for rtype, data in acc.items():
            table = S.FACT_TABLES[rtype]
            pk = [c.name for c in table.primary_key.columns][1:]  # without profile_id
            out = [{"profile_id": profile_id, **dict(zip(pk, k)), **extra,
                    **{c: (round(v, 2) if c in ("cost", "sales") else int(v))
                       for c, v in zip(names, ms)}, "source": "backfill", "pulled_at": now}
                   | ({"top_is": round(min(tos[0] / tos[1], 1.0), 4) if tos[1] > 0 else None}
                      if rtype == "spTargeting" else {})
                   for k, (extra, ms, tos) in data.items()]
            if rtype == "spCampaigns":
                for o in out:
                    o["campaign_id"] = o["campaign_id"]
            n += self._upsert(table, out, ["profile_id", *pk])
        return n

    # ------------------------------------------------- bid recommendations
    def pull_bid_recommendations(self, profile_id: int):
        """Fetch Amazon's suggested bids for every enabled keyword and target."""
        with self.db.connect() as cx:
            ents = cx.execute(select(S.entities.c.entity_id, S.entities.c.entity_type,
                                     S.entities.c.campaign_id, S.entities.c.ad_group_id,
                                     S.entities.c.data).where(and_(
                S.entities.c.profile_id == profile_id, S.entities.c.state == "ENABLED",
                S.entities.c.entity_type.in_(["keyword", "target"])))).all()
        by_ag: dict[tuple, list] = {}
        for e in ents:
            d = e.data
            if e.entity_type == "keyword":
                expr = {"type": f"KEYWORD_{d['matchType']}_MATCH", "value": d["keywordText"]}
            else:
                x = d["expression"][0]
                expr = ({"type": "ASIN_SAME_AS", "value": x["value"]} if x["type"] ==
                        "ASIN_SAME_AS" else {"type": x["type"]})
            by_ag.setdefault((e.campaign_id, e.ad_group_id), []).append((e.entity_id, expr))
        rows, now = [], self.clock_now
        for (cid, agid), items in by_ag.items():
            recs = self.api.bid_recommendations(profile_id, cid, agid, [x for _, x in items])
            key = {json.dumps(r["targetingExpression"], sort_keys=True): r for r in recs}
            for tid, expr in items:
                r = key.get(json.dumps(expr, sort_keys=True))
                if r:
                    lo, med, hi = (v["suggestedBid"] for v in r["bidValues"][:3])
                    rows.append({"profile_id": profile_id, "target_id": tid, "low": lo,
                                 "median": med, "high": hi, "fetched_at": now})
        return self._upsert(S.bid_recommendations, rows, ["profile_id", "target_id"]), 0

    # ------------------------------------------------- selling partner
    def pull_sales(self, account: dict, start: date, end: date):
        token = self._sp_token(account)
        if not token:
            return 0, 0
        rows = []
        for sku in self._skus(account["profile_id"]):
            for d in self.api.order_metrics(token, datetime.combine(start, datetime.min.time()),
                                            datetime.combine(end, datetime.min.time())
                                            + timedelta(days=1), "Day", sku=sku):
                rows.append({"profile_id": account["profile_id"],
                             "date": date.fromisoformat(d["interval"][:10]), "sku": sku,
                             "units": int(d["unitCount"]),
                             "sales": round(float(d["totalSales"]["amount"]), 2),
                             "pulled_at": self.clock_now})
        return self._upsert(S.sales_daily, rows, ["profile_id", "date", "sku"]), 0

    def pull_inventory(self, account: dict):
        token = self._sp_token(account)
        if not token:
            return 0, 0
        now = self.clock_now
        rows = [{"profile_id": account["profile_id"], "observed_at": now,
                 "sku": i["sellerSku"], "asin": i.get("asin"),
                 "product_name": i.get("productName"),
                 "quantity": int(i["totalQuantity"])} for i in self.api.inventory(token)]
        return self._upsert(S.inventory, rows, ["profile_id", "observed_at", "sku"]), 0

    def pull_listings(self, account: dict):
        """Listing health and Buy Box for every product, from the Selling Partner API."""
        token = self._sp_token(account)
        if not token or not account.get("seller_id"):
            return 0, 0
        items = self.api.listings(token, account["seller_id"])
        asins = {}
        for it in items:
            sm = next((x for x in it.get("summaries", [])
                       if x.get("marketplaceId") == "A21TJRUUN4KGV"), None)
            if sm and sm.get("asin"):
                asins[it["sku"]] = sm["asin"]
        offers = self.api.featured_offers(token, sorted(set(asins.values()))) if asins else {}
        now, rows = self.clock_now, []
        for it in items:
            sm = next((x for x in it.get("summaries", [])
                       if x.get("marketplaceId") == "A21TJRUUN4KGV"), {})
            asin = asins.get(it["sku"])
            off = offers.get(asin) if asin else None
            errors = [{"code": i.get("code"), "message": i.get("message")}
                      for i in it.get("issues", []) if i.get("severity") == "ERROR"]
            rows.append({"profile_id": account["profile_id"], "observed_at": now,
                         "sku": it["sku"], "asin": asin,
                         "buyable": "BUYABLE" in (sm.get("status") or []), "issues": errors,
                         "has_buy_box": (off["seller_id"] == account["seller_id"]) if off
                         else None,
                         "featured_seller": off["seller_id"] if off else None,
                         "featured_price": off["price"] if off else None})
        return self._upsert(S.listing_status, rows, ["profile_id", "observed_at", "sku"]), 0

    # Amazon offers the Customer Feedback API in these marketplaces only (not India yet)
    REVIEW_MARKETPLACES = frozenset({"ATVPDKIKX0DER", "A1F83G8C2ARO7P", "A13V1IB3VIYZZH", "APJ6JRA9NG5V4",
                           "A1PA6795UKMFR9", "A1RKKUPIHCS9HS", "A1VC38T7YXB528"})

    def pull_reviews(self, account: dict):
        """Review topics per advertised ASIN, at most once a day (Amazon refreshes weekly)."""
        token = self._sp_token(account)
        mkt = account.get("marketplace_id") or "A21TJRUUN4KGV"
        if not token or (self.s.amazon_mode != "mock" and mkt not in self.REVIEW_MARKETPLACES):
            return 0, 0
        t = S.review_topics
        with self.db.connect() as cx:
            last = cx.execute(select(func.max(t.c.pulled_at)).where(
                t.c.profile_id == account["profile_id"])).scalar()
            asins = [r[0] for r in cx.execute(select(S.listing_status.c.asin).where(
                S.listing_status.c.profile_id == account["profile_id"],
                S.listing_status.c.asin.is_not(None)).distinct())]
        if last and self.clock_now - last < timedelta(hours=24):
            return 0, 0
        rows = []
        for asin in asins:
            r = self.api.review_topics(token, asin, mkt)
            week = date.fromisoformat((r.get("dateRange") or {}).get("startDate")
                                      or self.clock_now.date().isoformat())
            for sentiment, key in (("positive", "positiveTopics"), ("negative",
                                                                    "negativeTopics")):
                for x in (r.get("topics") or {}).get(key, []):
                    m = x.get("metrics") or {}
                    rows.append({"profile_id": account["profile_id"], "asin": asin,
                                 "week": week, "topic": x["topic"], "sentiment": sentiment,
                                 "mentions_pct": m.get("occurrencePercentage"),
                                 "star_impact": m.get("starRatingImpact"),
                                 "pulled_at": self.clock_now})
        return self._upsert(t, rows, ["profile_id", "asin", "week", "topic"]), 0

    SQP_WEEKS = 8  # weeks of Search Query Performance kept filled

    def pull_search_queries(self, account: dict):
        """Brand Analytics Search Query Performance, weekly: fills any of the last
        SQP_WEEKS complete weeks not stored yet."""
        from adpilot.engine.share import week_bounds
        token = self._sp_token(account)
        if not token:
            return 0, 0
        pid = account["profile_id"]
        with self.db.connect() as cx:
            have = set(cx.execute(select(func.distinct(S.search_query_share.c.week_start))
                                  .where(S.search_query_share.c.profile_id == pid)).scalars())
            asins = sorted(set(cx.execute(select(S.entities.c.data["asin"].as_string()).where(
                and_(S.entities.c.profile_id == pid,
                     S.entities.c.entity_type == "productAd"))).scalars()) - {None})
        if not asins:
            return 0, 0
        last_start, _ = week_bounds(self.clock_now.date())
        n = 0
        for i in range(self.SQP_WEEKS):
            ws = last_start - timedelta(weeks=i)
            if ws in have:
                continue
            try:
                data = self.api.search_query_performance(token, asins, ws)
            except AmazonAPIError as e:
                if e.status == 403:  # no Brand Analytics role (brand not registered)
                    return n, 0
                raise
            rows = [{"profile_id": pid, "week_start": ws, "asin": r["asin"],
                     "search_query": r["searchQueryData"]["searchQuery"],
                     "query_volume": r["searchQueryData"]["searchQueryVolume"],
                     "total_impressions": r["impressionData"]["totalQueryImpressionCount"],
                     "asin_impressions": r["impressionData"]["asinImpressionCount"],
                     "total_clicks": r["clickData"]["totalClickCount"],
                     "asin_clicks": r["clickData"]["asinClickCount"],
                     "total_purchases": r["purchaseData"]["totalPurchaseCount"],
                     "asin_purchases": r["purchaseData"]["asinPurchaseCount"],
                     "pulled_at": self.clock_now}
                    for r in data]
            n += self._upsert(S.search_query_share, rows,
                              ["profile_id", "week_start", "asin", "search_query"]) if rows else 0
        return n, 0

    def _skus(self, profile_id: int) -> list[str]:
        with self.db.connect() as cx:
            return sorted(set(cx.execute(select(S.entities.c.name).where(and_(
                S.entities.c.profile_id == profile_id,
                S.entities.c.entity_type == "productAd"))).scalars()))

    # -------------------------------------------------------------- cycle
    @property
    def clock_now(self) -> datetime:
        return self._now if getattr(self, "_now", None) else self.clock.now()

    def setup(self, destination: str | None = None, backfill_days: int = 730) -> None:
        """First run: discover accounts, subscribe to Marketing Stream, load history."""
        if destination is None:
            destination = (MOCK_STREAM_DESTINATION if self.s.amazon_mode == "mock"
                           else self.s.amazon_stream_destination_arn)
        self._now = self.clock.now()
        self._cycle_failures = []
        for a in self.discover_accounts():
            pid = a["profile_id"]
            self._run(pid, "entities", None, lambda pid=pid: self.sync_entities(pid))
            if destination:
                self._run(pid, "stream:subscribe", None,
                          lambda pid=pid: self.ensure_stream_subscriptions(pid, destination))
            if backfill_days:
                self.backfill(pid, backfill_days)
            self._sbsd(pid, min(backfill_days, 90) or 3)
            self._run(pid, "bid_recommendations", None,
                      lambda pid=pid: self.pull_bid_recommendations(pid))
        self.health_check()
        self._now = None

    def run_cycle(self) -> dict:
        self._now = self.clock.now()
        self._cycle_failures = []
        today = self._now.date()
        self._run(None, "stream", None, self.consume_stream)
        for a in self.accounts():
            pid = a["profile_id"]
            self._run(pid, "entities", None, lambda pid=pid: self.sync_entities(pid))
            if self._report_due(pid):
                start = today - timedelta(days=self.lookback_days)
                self.pull_reports(pid, start, today - timedelta(days=1))
                self._run(pid, "sales", f"{start}..{today}",
                          lambda a=a, start=start: self.pull_sales(a, start, today))
                self._run(pid, "bid_recommendations", None,
                          lambda pid=pid: self.pull_bid_recommendations(pid))
                self._sbsd(pid, self.lookback_days)
            else:
                self._run(pid, "entities:sbsd", None, lambda pid=pid: self.sync_sbsd(pid))
            self._run(pid, "inventory", None, lambda a=a: self.pull_inventory(a))
            self._run(pid, "listings", None, lambda a=a: self.pull_listings(a))
            self._run(pid, "search_queries", None, lambda a=a: self.pull_search_queries(a))
            self._run(pid, "reviews", None, lambda a=a: self.pull_reviews(a))
        alerts = self.health_check()
        self._now = None
        return {"at": today.isoformat(), "alerts_open": alerts}

    def _sbsd(self, pid: int, days: int) -> None:
        today = self.clock_now.date()
        start = today - timedelta(days=days)
        if self._run(pid, "entities:sbsd", None, lambda: self.sync_sbsd(pid)) == "ok":
            self._run(pid, "report:sbsd", f"{start}..{today}",
                      lambda: self.pull_sbsd(pid, start, today - timedelta(days=1)))

    def _report_due(self, profile_id: int) -> bool:
        with self.db.connect() as cx:
            last = cx.execute(select(func.max(S.pull_runs.c.started_at)).where(and_(
                S.pull_runs.c.profile_id == profile_id,
                S.pull_runs.c.feed == "report:spTargeting",
                S.pull_runs.c.status != "failed"))).scalar()
        return last is None or self.clock_now - last >= REPORT_EVERY or (
            last.date() < self.clock_now.date())

    # ------------------------------------------------------------- health
    def health_check(self) -> int:
        """Open, refresh or resolve alerts. Returns the number of open alerts."""
        now = self.clock_now
        found: dict[tuple, tuple[str, str, dict]] = {}
        for pid, feed, msg, details in self._cycle_failures:
            kind = details.get("kind", "failed")
            found[(pid, feed.split(":request")[0], kind)] = (
                "critical" if kind == "failed" else "warning", msg, details)
        with self.db.connect() as cx:
            accts = {a.profile_id: a for a in cx.execute(select(S.accounts))}
            last_hour = dict(cx.execute(select(S.stream_hourly.c.profile_id,
                                               func.max(S.stream_hourly.c.hour))
                                        .group_by(S.stream_hourly.c.profile_id)).all())
            last_day = dict(cx.execute(select(S.fact_target_daily.c.profile_id,
                                              func.max(S.fact_target_daily.c.date))
                                       .where(S.fact_target_daily.c.source == "report")
                                       .group_by(S.fact_target_daily.c.profile_id)).all())
        for pid, a in accts.items():
            if not a.active:
                continue
            since = (last_hour[pid] + timedelta(hours=1)) if pid in last_hour else a.created_at
            # without a Marketing Stream queue (real API, reports only) there is no feed to watch
            if self.consumer is not None and since and now - since > STREAM_STALE_AFTER:
                hrs = (now - since).total_seconds() / 3600
                found[(pid, "stream", "stale")] = (
                    "critical",
                    (f"No hourly data from Amazon Marketing Stream for {a.name} for "
                    f"{hrs:.0f} hours (last data for the hour ending {since:%d %b %H:%M}). "
                    "Decisions are paused on stale data until the feed recovers."),
                    {"last_hour_end": since.isoformat()})
            ld = last_day.get(pid)
            if ld is None or (now.date() - ld).days > REPORT_STALE_AFTER_DAYS:
                found[(pid, "reports", "stale")] = (
                    "warning",
                    (f"Daily reports for {a.name} are out of date (latest day stored: "
                    f"{ld or 'none'}). Trends and search-term decisions use older data."),
                    {"latest": str(ld)})
            mism = self._reconcile(pid, now.date() - timedelta(days=1))
            if mism:
                found[(pid, "reconcile", "mismatch")] = ("warning", mism[0], mism[1])
        self._write_alerts(found, now)
        with self.db.connect() as cx:
            return cx.execute(select(func.count()).select_from(S.health_alerts).where(
                S.health_alerts.c.resolved_at.is_(None))).scalar_one()

    def _reconcile(self, pid: int, day: date):
        """Compare yesterday's spend in the hourly stream with the daily report."""
        start = datetime.combine(day, datetime.min.time())
        with self.db.connect() as cx:
            hours, stream_cost = cx.execute(select(
                func.count(func.distinct(S.stream_hourly.c.hour)),
                func.coalesce(func.sum(S.stream_hourly.c.cost), 0)).where(and_(
                    S.stream_hourly.c.profile_id == pid, S.stream_hourly.c.hour >= start,
                    S.stream_hourly.c.hour < start + timedelta(days=1)))).one()
            report_cost = cx.execute(select(func.sum(S.fact_target_daily.c.cost)).where(and_(
                S.fact_target_daily.c.profile_id == pid, S.fact_target_daily.c.date == day,
                S.fact_target_daily.c.source == "report"))).scalar()
        if hours < 20 or report_cost is None or float(report_cost) == 0:
            return None
        diff = abs(float(stream_cost) - float(report_cost)) / float(report_cost)
        if diff <= RECONCILE_TOLERANCE:
            return None
        return ((f"Spend for {day:%d %b} differs by {diff:.0%} between the hourly stream "
                f"(₹{float(stream_cost):,.0f}) and the daily report (₹{float(report_cost):,.0f})."),
                {"day": str(day), "stream": float(stream_cost), "report": float(report_cost)})

    def _write_alerts(self, found: dict, now: datetime):
        a = S.health_alerts
        with self.db.begin() as cx:
            open_rows = {(r.profile_id, r.feed, r.kind): r.id for r in cx.execute(
                select(a.c.id, a.c.profile_id, a.c.feed, a.c.kind).where(
                    a.c.resolved_at.is_(None)))}
            for key, (sev, msg, details) in found.items():
                if key in open_rows:
                    cx.execute(update(a).where(a.c.id == open_rows[key]).values(
                        last_seen_at=now, message=msg, details=details, severity=sev))
                else:
                    cx.execute(a.insert().values(profile_id=key[0], feed=key[1], kind=key[2],
                                                 severity=sev, message=msg, details=details,
                                                 opened_at=now, last_seen_at=now))
            # resolve conditions that are gone; a failed pull resolves once that feed succeeds
            for key, aid in open_rows.items():
                if key not in found:
                    cx.execute(update(a).where(a.c.id == aid).values(resolved_at=now))

    def open_alerts(self) -> list[dict]:
        with self.db.connect() as cx:
            return [dict(r._mapping) for r in cx.execute(
                select(S.health_alerts).where(S.health_alerts.c.resolved_at.is_(None))
                .order_by(S.health_alerts.c.opened_at))]


def _local(ts: str) -> datetime:
    """Parse an ISO timestamp with offset into naive India local time."""
    d = datetime.fromisoformat(ts)
    if d.tzinfo:
        d = d.astimezone(IST).replace(tzinfo=None)
    return d
