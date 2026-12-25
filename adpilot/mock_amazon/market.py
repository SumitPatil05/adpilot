"""Market simulator: turns account settings plus hidden demand into ad performance.

Each shopper query has hidden search volume, competitor bid, CTR and CVR. For each
query the account's best eligible keyword or target (after negatives, budgets,
stock and states) enters the auction:

* impression share follows a logistic curve in log(bid / competitor bid), so a
  higher bid buys more impressions with diminishing returns,
* CPC rises with share but never exceeds the bid,
* top of search needs a higher bid (placement adjustment helps), has higher CTR
  and, per query, higher CVR,
* a campaign stops serving for the rest of the day once its budget is spent,
* an out-of-stock product stops serving and stops selling.

Two years of daily history are generated at start-up (vectorised). After that the
simulated clock advances hour by hour, producing hourly facts, organic sales,
inventory changes and Amazon Marketing Stream style messages. Conversions settle
over three days (60% at once, 30% after 24 h, 10% after 72 h), as on Amazon.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from adpilot.sales_calendar import EVENTS, SaleEvent

from .world import CURRENCY, MARKETPLACE_ID, World

SIM_START = datetime(2026, 12, 18, 0, 0)  # local time (IST), naive
HISTORY_DAYS = 730

# Share of a day's searches in each local hour (India: evening peak, quiet small hours).
_HOUR_SHAPE = np.array([1.2, 0.7, 0.4, 0.3, 0.3, 0.5, 1.2, 2.5, 3.6, 4.4, 4.9, 5.1,
                        5.3, 5.2, 5.0, 5.0, 5.2, 5.6, 6.0, 6.6, 7.3, 7.6, 6.6, 3.9])
HOUR_WEIGHTS = _HOUR_SHAPE / _HOUR_SHAPE.sum()
# Late-night shoppers browse more and buy less; evenings convert best (drives dayparting).
HOUR_CVR = np.array([0.6, 0.5, 0.45, 0.45, 0.5, 0.55, 0.7, 0.85, 0.95, 1.0, 1.0, 1.0,
                     1.0, 1.0, 1.0, 1.0, 1.05, 1.1, 1.15, 1.2, 1.2, 1.15, 1.0, 0.8])


SETTLE = (0.6, 0.3, 0.1)  # conversion share reported at +0 h, +24 h, +72 h


@dataclass
class Scenario:
    name: str  # cvr_crash | bid_war | stock_out | impressions_drop | sale_event
    #            | buy_box_lost | listing_suppressed (both per SKU)
    params: dict = field(default_factory=dict)
    start: datetime | None = None
    end: datetime | None = None

    def active(self, t: datetime) -> bool:
        return (self.start is None or t >= self.start) and (self.end is None or t < self.end)


BUY_BOX_LOST_SHARE = 0.15  # share of sales the seller keeps after losing the Buy Box


# share of a query's searches that show the product in organic results (Brand Analytics)
ORGANIC_SHARE = {"branded": 0.9, "generic": 0.04, "longtail": 0.08, "junk": 0.005}


def _sig(x):
    return 1.0 / (1.0 + np.exp(-x))


BASE_TOPICS = {  # positive and negative review topics every product has
    "positive": [("good value for money", 18.0, 0.21), ("easy to use", 12.0, 0.15),
                 ("good build quality", 9.0, 0.12)],
    "negative": [("delivery packaging damaged", 3.0, -0.05),
                 ("stopped working after a month", 2.5, -0.09)],
}


class Market:
    def __init__(self, world: World, seed: int = 7, history_days: int = HISTORY_DAYS):
        self.world = world
        self.rng = np.random.default_rng(seed + 1)
        self.now = SIM_START
        self.scenarios: dict[str, Scenario] = {}
        self._cand_version = -1
        self._spent_today: dict[str, float] = {}
        self._hour_facts: list[pd.DataFrame] = []
        self._hour_sales: list[pd.DataFrame] = []
        self.stream_pending: list[dict] = []  # messages not yet due (settling conversions)
        self.stream_ready: list[dict] = []  # due messages, waiting for the consumer
        self.subscriptions: dict[str, dict] = {}  # subscriptionId -> {profile_id, dataSetId}
        self.stream_paused = False  # fault injection: the feed silently stops
        self.history = self._generate_history(history_days)
        from adpilot.mock_amazon.sbsd import HISTORY_DAYS as SBSD_DAYS
        from adpilot.mock_amazon.sbsd import SBSD
        self.sbsd = SBSD(world, np.random.default_rng(seed + 5))
        self.sbsd.history(SIM_START.date(), min(history_days, SBSD_DAYS), self._season)
        self.history_sales = self._history_sales
        self._facts_cache: pd.DataFrame | None = None
        self._sales_cache: pd.DataFrame | None = None

    # ------------------------------------------------------------- seasonality
    @staticmethod
    def event_on(d: date) -> SaleEvent | None:
        return next((e for e in EVENTS if e.start <= d <= e.end), None)

    def _season(self, d: date) -> tuple[float, float]:
        """Traffic and CVR multipliers for a day (trend, weekday, sale events)."""
        years = (d - SIM_START.date()).days / 365.0
        traffic = 1.25 ** years * (1.1 if d.weekday() >= 5 else 1.0)
        cvr = 1.0
        ev = self.event_on(d)
        if ev:
            traffic, cvr = traffic * ev.traffic, ev.cvr
        else:
            for e in EVENTS:  # shoppers wait before a big sale, then go quiet after it
                if 0 < (e.start - d).days <= 7:
                    traffic *= 0.85
                if 0 < (d - e.end).days <= 7:
                    traffic *= 0.9
        return traffic, cvr

    # ------------------------------------------------------- matching queries
    def _candidates(self):
        """For each query, the entity that serves it now (or None). Cached per world version."""
        w = self.world
        if self._cand_version == w.version:
            return self._cands
        ag_skus: dict[str, list[str]] = {}
        for ad in w.product_ads.values():
            if ad.state == "ENABLED":
                ag_skus.setdefault(ad.adGroupId, []).append(ad.sku)
        negs = [n for n in w.negatives.values() if n.state == "ENABLED"]
        neg_asins = {(n.adGroupId, str(n.expression[0].get("value", "")).upper())
                     for n in w.negative_targets.values() if n.state == "ENABLED"}

        def live(campaign_id, ad_group_id):
            c, ag = w.campaigns[campaign_id], w.ad_groups[ad_group_id]
            return c.state == "ENABLED" and ag.state == "ENABLED" and ad_group_id in ag_skus

        def negated(q, campaign_id, ad_group_id):
            if q.kind == "pt":
                return (ad_group_id, q.text[5:].upper()) in neg_asins
            for n in negs:
                if n.campaignId != campaign_id or (n.adGroupId and n.adGroupId != ad_group_id):
                    continue
                t = n.keywordText.lower()
                if n.matchType == "NEGATIVE_EXACT" and q.text == t:
                    return True
                if n.matchType == "NEGATIVE_PHRASE" and f" {t} " in f" {q.text} ":
                    return True
            return False

        auto_kinds = {
            "QUERY_HIGH_REL_MATCHES": {"generic", "longtail", "branded", "junk"},
            "QUERY_BROAD_REL_MATCHES": {"generic", "longtail", "junk"},
            "ASIN_SUBSTITUTE_RELATED": {"pt"},
            "ASIN_ACCESSORY_RELATED": {"junk"},
        }
        cands = []
        for q in w.queries:
            best = None  # (rank, -bid, kind, entity)
            qwords = set(q.text.split())
            for k in w.keywords.values():
                if k.state != "ENABLED" or q.kind == "pt" or not live(k.campaignId, k.adGroupId):
                    continue
                if w.campaigns[k.campaignId].profile_id != q.profile_id:
                    continue
                if q.sku not in ag_skus[k.adGroupId]:
                    continue
                t = k.keywordText.lower()
                ok = (k.matchType == "EXACT" and q.text == t) or (
                    k.matchType == "PHRASE" and f" {t} " in f" {q.text} ") or (
                    k.matchType == "BROAD" and set(t.split()) <= qwords)
                if not ok or negated(q, k.campaignId, k.adGroupId):
                    continue
                rank = 0 if k.matchType == "EXACT" else 1
                cand = (rank, -k.bid, "KEYWORD", k)
                best = cand if best is None or cand[:2] < best[:2] else best
            for t in w.targets.values():
                if t.state != "ENABLED" or not live(t.campaignId, t.adGroupId):
                    continue
                if w.campaigns[t.campaignId].profile_id != q.profile_id:
                    continue
                ex = t.expression[0]
                if ex["type"] == "ASIN_SAME_AS":
                    ok = q.kind == "pt" and q.text == f"asin:{ex['value']}"
                else:
                    ok = q.kind in auto_kinds.get(ex["type"], set()) and (
                        q.kind == "pt" or q.sku in ag_skus[t.adGroupId])
                    if q.kind == "pt":  # substitutes: product pages of the ad group's category
                        ok = ok and q.sku in ag_skus[t.adGroupId]
                if not ok or negated(q, t.campaignId, t.adGroupId):
                    continue
                cand = (1, -t.bid, "TARGET", t)
                best = cand if best is None or cand[:2] < best[:2] else best
            cands.append(None if best is None else (best[2], best[3]))
        self._cands, self._cand_version = cands, w.version
        return cands

    def _serving_arrays(self):
        """Arrays (one entry per query) describing who serves each query right now."""
        w = self.world
        cands = self._candidates()
        n = len(w.queries)
        out = {
            "served": np.zeros(n, bool), "bid": np.ones(n), "top": np.zeros(n),
            "pp": np.zeros(n), "campaign": np.empty(n, object), "ad_group": np.empty(n, object),
            "target_kind": np.empty(n, object), "target_id": np.empty(n, object),
            "sku": np.empty(n, object), "asin": np.empty(n, object), "price": np.zeros(n),
        }
        ag_first_sku = {}
        for ad in w.product_ads.values():
            if ad.state == "ENABLED":
                ag_first_sku.setdefault(ad.adGroupId, ad.sku)
        for i, (q, c) in enumerate(zip(w.queries, cands)):
            if c is None:
                continue
            kind, ent = c
            camp = w.campaigns[ent.campaignId]
            sku = q.sku if q.kind != "pt" else (
                q.sku if q.sku in [a.sku for a in w.product_ads.values()
                                   if a.adGroupId == ent.adGroupId] else
                ag_first_sku[ent.adGroupId])
            prod = w.product(sku)
            out["served"][i] = True
            out["bid"][i] = ent.bid
            out["top"][i], out["pp"][i] = camp.top_pct, camp.pp_pct
            out["campaign"][i], out["ad_group"][i] = camp.campaignId, ent.adGroupId
            out["target_kind"][i] = kind
            out["target_id"][i] = ent.keywordId if kind == "KEYWORD" else ent.targetId
            out["sku"][i], out["asin"][i], out["price"][i] = sku, prod.asin, prod.price
        return out

    # ------------------------------------------------------------ the auction
    def _serve(self, S, comp, ctr, cvr, lift, ispt, arr, budget_left):
        """Vectorised auction. S, comp, ctr, cvr: arrays [T, Q]. budget_left: dict per step.

        Returns dict of arrays [T, Q, 2] for placements (0 = top of search or product
        page, 1 = rest of search).
        """
        rng = self.rng
        bid = arr["bid"][None, :]
        b_top = bid * (1 + arr["top"][None, :] / 100)
        b_pp = bid * (1 + arr["pp"][None, :] / 100)
        s_top = _sig((np.log(b_top) - np.log(1.3 * comp)) / 0.2)
        s_rest = _sig((np.log(bid) - np.log(comp)) / 0.25)
        s_pp = _sig((np.log(b_pp) - np.log(comp)) / 0.25)
        pt = ispt[None, :]
        imp0 = np.where(pt, S * 0.8 * s_pp, S * 0.3 * s_top)
        imp1 = np.where(pt, 0.0, S * 0.9 * s_rest)
        cpc0 = np.where(pt, np.minimum(b_pp, comp * (0.65 + 0.45 * s_pp)),
                        np.minimum(b_top, 1.3 * comp * (0.65 + 0.45 * s_top)))
        cpc1 = np.minimum(bid, comp * (0.65 + 0.45 * s_rest))
        ctr0 = np.where(pt, ctr, ctr * 2.2)
        cvr0 = np.where(pt, cvr, cvr * lift[None, :])
        served = arr["served"][None, :]
        imp = np.stack([imp0, imp1], -1) * served[..., None]
        imp = rng.poisson(np.maximum(imp, 0))
        clicks = rng.binomial(imp, np.clip(np.stack([ctr0, ctr], -1), 0, 1))
        cpc = np.stack([cpc0, cpc1], -1) * rng.lognormal(0, 0.05, clicks.shape)
        cost = clicks * cpc
        # Budget cap per campaign and step: scale everything down once the budget is spent.
        camps = arr["campaign"]
        for c_id in {c for c in camps if c is not None}:
            mask = camps == c_id
            spend = cost[:, mask, :].sum(axis=(1, 2))
            left = budget_left(c_id)
            f = np.where(spend > left, np.clip(left / np.maximum(spend, 1e-9), 0, 1), 1.0)
            if (f < 1).any():
                # Amazon stops serving once the budget is spent: the day's spend lands on
                # the budget, with traffic cut proportionally.
                fm = f[:, None, None]
                imp[:, mask, :] = np.round(imp[:, mask, :] * fm)
                clicks[:, mask, :] = np.round(clicks[:, mask, :] * fm)
                cost[:, mask, :] = cost[:, mask, :] * fm
        orders = rng.binomial(clicks.astype(int), np.clip(np.stack([cvr0, cvr], -1), 0, 0.9))
        units = orders + rng.binomial(orders, 0.08)
        sales = units * arr["price"][None, :, None]
        # top-of-search slots this ad was eligible for (first page of results): what
        # Amazon's "top-of-search impression share" divides by
        tos_avail = np.where(pt, 0.0, S * 0.3) * served
        return {"impressions": imp.astype(int), "clicks": clicks.astype(int),
                "cost": np.round(cost, 2), "orders": orders, "units": units, "sales": sales,
                "tos_avail": tos_avail}

    def _query_arrays(self):
        qs = self.world.queries
        return (np.array([q.daily_searches for q in qs]), np.array([q.comp_bid for q in qs]),
                np.array([q.ctr for q in qs]), np.array([q.cvr for q in qs]),
                np.array([q.tos_lift for q in qs]), np.array([q.kind == "pt" for q in qs]))

    def _facts_frame(self, res, times, arr, granularity):
        """Flatten serve() output into fact rows (only rows with impressions)."""
        ti, qi, pi = np.nonzero(res["impressions"])
        qs = self.world.queries
        df = pd.DataFrame({
            "ts": np.asarray(times)[ti],
            "profile_id": [qs[i].profile_id for i in qi],
            "campaign_id": arr["campaign"][qi], "ad_group_id": arr["ad_group"][qi],
            "target_kind": arr["target_kind"][qi], "target_id": arr["target_id"][qi],
            "query": [qs[i].text for i in qi], "sku": arr["sku"][qi], "asin": arr["asin"][qi],
            "placement": np.where(
                pi == 1, "REST_OF_SEARCH",
                np.where([qs[i].kind == "pt" for i in qi], "PRODUCT_PAGE", "TOP_OF_SEARCH")),
        })
        for k in ("impressions", "clicks", "cost", "orders", "units", "sales"):
            df[k] = res[k][ti, qi, pi]
        # eligible top-of-search slots, counted once per query and time
        first = ~pd.Series(list(zip(ti, qi))).duplicated().to_numpy()
        df["tos_avail"] = np.where(first, res["tos_avail"][ti, qi], 0.0)
        df["tos_imps"] = np.where(df["placement"] == "TOP_OF_SEARCH", df["impressions"], 0)
        df["granularity"] = granularity
        # Settlement tranches: part of each conversion only shows up after 24 h / 72 h.
        for col in ("orders", "units"):
            total = df[col].to_numpy()
            d3 = self.rng.binomial(total, SETTLE[2])
            d1 = self.rng.binomial(total - d3, SETTLE[1] / (SETTLE[0] + SETTLE[1]))
            df[f"{col}_d1"], df[f"{col}_d3"] = d1, d3
        price = df["sales"] / df["units"].where(df["units"] > 0, 1)
        df["sales_d1"] = df["units_d1"] * price
        df["sales_d3"] = df["units_d3"] * price
        df["date"] = pd.to_datetime(df["ts"]).dt.normalize()
        return df

    # ---------------------------------------------------------------- history
    def _generate_history(self, days: int) -> pd.DataFrame:
        w = self.world
        searches, comp, ctr, cvr, lift, ispt = self._query_arrays()
        arr = self._serving_arrays()
        dates = [SIM_START.date() - timedelta(days=d) for d in range(days, 0, -1)]
        if not dates:
            self._history_sales = pd.DataFrame()
            return pd.DataFrame()
        seas = np.array([self._season(d) for d in dates])
        noise = self.rng.lognormal(0, 0.12, (len(dates), len(searches)))
        S = searches[None, :] * seas[:, :1] * noise
        CVR = cvr[None, :] * seas[:, 1:2]
        COMP = comp[None, :] * (1 + 0.15 * (seas[:, :1] > 1.5))  # sale days are pricier
        budgets = {c.campaignId: c.budget for c in w.campaigns.values()}
        res = self._serve(S, COMP, ctr[None, :], CVR, lift, ispt, arr,
                          lambda c: budgets[c])
        times = [datetime(d.year, d.month, d.day) for d in dates]
        facts = self._facts_frame(res, times, arr, "DAY")
        # organic + ad sales per SKU per day (Selling Partner API view)
        rows = []
        ad_units = facts.groupby(["date", "sku"])["units"].sum()
        for b in w.brands.values():
            for p in b.products.values():
                base = p.base_organic_units * seas[:, 0] * seas[:, 1]
                org = self.rng.poisson(base)
                ads = np.array([ad_units.get((pd.Timestamp(t), p.sku), 0) for t in times])
                rows.append(pd.DataFrame({
                    "ts": times, "profile_id": b.profile_id, "sku": p.sku, "asin": p.asin,
                    "units": org + ads, "sales": (org + ads) * p.price, "granularity": "DAY"}))
        self._history_sales = pd.concat(rows, ignore_index=True)
        return facts

    # ------------------------------------------------------------- live clock
    def advance(self, hours: int = 1) -> int:
        """Advance the simulated clock hour by hour. Returns number of fact rows produced."""
        produced = 0
        for _ in range(int(hours)):
            produced += self._step_hour()
        self._facts_cache = self._sales_cache = None
        return produced

    def _listing_scenario(self, sku: str, t: datetime | None = None) -> Scenario | None:
        t = t or self.now
        for sc in self.scenarios.values():
            if sc.name in ("buy_box_lost", "listing_suppressed") and sc.active(t) \
                    and sc.params.get("sku") == sku:
                return sc
        return None

    def listing_issue(self, sku: str, t: datetime | None = None) -> str | None:
        """'buy_box_lost', 'listing_suppressed' or None (Selling Partner API view)."""
        sc = self._listing_scenario(sku, t)
        return sc.name if sc else None

    def buy_box_share(self, sku: str, t: datetime | None = None) -> float:
        sc = self._listing_scenario(sku, t)
        if sc and sc.name == "buy_box_lost":
            return sc.params.get("factor", BUY_BOX_LOST_SHARE)
        return 1.0

    def sku_cvr_factor(self, sku: str, t: datetime | None = None) -> float:
        """A product-level conversion drop (e.g. a wave of bad reviews) hits organic
        shoppers too, not only ad clicks."""
        t = t or self.now
        f = 1.0
        for sc in self.scenarios.values():
            if sc.name == "cvr_crash" and sc.active(t) and sc.params.get("sku") == sku:
                f *= sc.params.get("factor", 0.25)
        return f

    def review_topics(self, asin: str, t: datetime | None = None) -> dict:
        """Customer Feedback API view: review topics for an ASIN, refreshed weekly."""
        t = t or self.now
        week = t - timedelta(days=t.weekday())
        sku = next((p.sku for b in self.world.brands.values() for p in b.products.values()
                    if p.asin == asin), None)
        neg = [list(x) for x in BASE_TOPICS["negative"]]
        for sc in self.scenarios.values():
            if sc.name == "cvr_crash" and sc.params.get("sku") == sku and \
                    sc.params.get("review_topic") and sc.start and sc.start <= week + \
                    timedelta(days=7) and (sc.end is None or sc.end > week - timedelta(days=28)):
                neg.insert(0, [sc.params["review_topic"], 24.0, -0.45])
        return {"positive": [list(x) for x in BASE_TOPICS["positive"]], "negative": neg,
                "week": week.date().isoformat()}

    def _scenario_effects(self, t: datetime):
        """Per-query multipliers for traffic, CVR and competitor bids from active scenarios."""
        qs = self.world.queries
        n = len(qs)
        traffic, cvr, comp = np.ones(n), np.ones(n), np.ones(n)
        for sc in self.scenarios.values():
            if not sc.active(t):
                continue
            p = sc.params
            mask = np.array([
                (p.get("profile_id") in (None, q.profile_id)) and (p.get("sku") in (None, q.sku))
                and (not p.get("queries") or q.text in p["queries"]) for q in qs])
            if sc.name == "cvr_crash":
                cvr[mask] *= p.get("factor", 0.25)
            elif sc.name == "bid_war":
                comp[mask] *= p.get("factor", 1.8)
            elif sc.name == "impressions_drop":
                traffic[mask] *= p.get("factor", 0.02)
            elif sc.name == "sale_event":
                traffic[mask] *= p.get("traffic", 3.5)
                cvr[mask] *= p.get("cvr", 1.4)
        return traffic, cvr, comp

    def _step_hour(self) -> int:
        w, t = self.world, self.now
        if t.hour == 0:
            self._new_day(t.date())
        for sc in self.scenarios.values():
            if sc.name == "stock_out" and sc.active(t):
                p = w.product(sc.params["sku"])
                p.stock, p.restock_paused = 0, True
        searches, comp, ctr, cvr, lift, ispt = self._query_arrays()
        arr = self._serving_arrays()
        # products out of stock, with a suppressed listing or without the Buy Box do not
        # serve: Amazon shows Sponsored Products only for the featured offer
        for i, sku in enumerate(arr["sku"]):
            if sku is not None and (w.product(sku).stock <= 0 or self.listing_issue(sku, t)):
                arr["served"][i] = False
        seas_t, seas_c = self._season(t.date())
        sc_t, sc_c, sc_comp = self._scenario_effects(t)
        noise = self.rng.lognormal(0, 0.2, len(searches))
        S = (searches * seas_t * HOUR_WEIGHTS[t.hour] * sc_t * noise)[None, :]
        res = self._serve(S, (comp * sc_comp * (1 + 0.15 * (seas_t > 1.5)))[None, :],
                          ctr[None, :], (cvr * seas_c * sc_c * HOUR_CVR[t.hour])[None, :], lift, ispt, arr,
                          lambda c: max(w.campaigns[c].budget - self._spent_today.get(c, 0), 0))
        facts = self._facts_frame(res, [t], arr, "HOUR")
        for c_id, spend in facts.groupby("campaign_id")["cost"].sum().items():
            self._spent_today[c_id] = self._spent_today.get(c_id, 0) + spend
        self._hour_facts.append(facts)
        sbsd_units = self.sbsd.step(
            t, HOUR_WEIGHTS[t.hour], seas_t * sc_t.mean(), seas_c * HOUR_CVR[t.hour],
            lambda sku: w.product(sku).stock > 0 and not self.listing_issue(sku, t))
        self._record_sales(t, facts, seas_t * sc_t.mean(), seas_c, sbsd_units)
        self._emit_stream(t, facts)
        self.now = t + timedelta(hours=1)
        self._release_stream()
        return len(facts)

    def _new_day(self, d: date):
        self._spent_today = {}
        day_index = (d - SIM_START.date()).days
        for b in self.world.brands.values():
            for p in b.products.values():
                if not p.restock_paused and day_index > 0 and day_index % p.restock_every_days == 0:
                    p.stock += p.restock_qty

    def _record_sales(self, t, facts, traffic, cvr_mult, extra_units=None):
        rows = []
        ad_units = facts.groupby("sku")["units"].sum()
        for b in self.world.brands.values():
            for p in b.products.values():
                issue = self.listing_issue(p.sku, t)
                if p.stock <= 0 or issue == "listing_suppressed":
                    org = 0
                else:
                    share = self.buy_box_share(p.sku, t) * self.sku_cvr_factor(p.sku, t)
                    org = int(self.rng.poisson(p.base_organic_units * traffic * cvr_mult
                                               * HOUR_WEIGHTS[t.hour] * share))
                ads = int(ad_units.get(p.sku, 0)) + int((extra_units or {}).get(p.sku, 0))
                units = min(org + ads, max(p.stock, 0))
                p.stock -= units
                rows.append({"ts": t, "profile_id": b.profile_id, "sku": p.sku, "asin": p.asin,
                             "units": units, "sales": units * p.price, "granularity": "HOUR"})
        self._hour_sales.append(pd.DataFrame(rows))

    # -------------------------------------------------------- marketing stream
    def _subscribed(self, profile_id: int, dataset: str) -> bool:
        return any(s["profile_id"] == profile_id and s["dataSetId"] == dataset
                   and s.get("status", "ACTIVE") == "ACTIVE" for s in self.subscriptions.values())

    def _emit_stream(self, t: datetime, facts: pd.DataFrame):
        w = self.world
        window = t.strftime("%Y-%m-%dT%H:%M:%S+05:30")
        g = facts.groupby(["profile_id", "campaign_id", "ad_group_id", "target_kind",
                           "target_id", "placement"], as_index=False).sum(numeric_only=True)
        for r in g.itertuples(index=False):
            pid = int(r.profile_id)
            ent = (w.keywords.get(r.target_id) if r.target_kind == "KEYWORD"
                   else w.targets.get(r.target_id))
            base = {"marketplace_id": MARKETPLACE_ID, "currency": CURRENCY,
                    "advertiser_id": w.brand_by_profile(pid).seller_id, "profile_id": pid,
                    "campaign_id": r.campaign_id, "ad_group_id": r.ad_group_id,
                    "keyword_id": r.target_id,
                    "keyword_text": getattr(ent, "keywordText", None),
                    "match_type": getattr(ent, "matchType", "TARGETING_EXPRESSION"),
                    "placement": r.placement, "time_window_start": window}
            if self._subscribed(pid, "sp-traffic"):
                self._queue(t, {**base, "dataset_id": "sp-traffic", "impressions":
                                int(r.impressions), "clicks": int(r.clicks),
                                "cost": round(float(r.cost), 2)})
            if self._subscribed(pid, "sp-conversion") and (r.orders > 0 or r.units > 0):
                parts = [(0, r.orders - r.orders_d1 - r.orders_d3, r.units - r.units_d1
                          - r.units_d3, r.sales - r.sales_d1 - r.sales_d3),
                         (24, r.orders_d1, r.units_d1, r.sales_d1),
                         (72, r.orders_d3, r.units_d3, r.sales_d3)]
                for delay, o, u, s in parts:
                    if o > 0 or u > 0 or s > 0:
                        self._queue(t + timedelta(hours=delay + 1), {
                            **base, "dataset_id": "sp-conversion",
                            "attributed_conversions_7d": int(o),
                            "attributed_units_ordered_7d": int(u),
                            "attributed_sales_7d": round(float(s), 2)})
        for c_id, spend in self._spent_today.items():
            c = w.campaigns[c_id]
            if self._subscribed(c.profile_id, "budget-usage"):
                self._queue(t, {"dataset_id": "budget-usage", "profile_id": c.profile_id,
                                "advertiser_id": w.brand_by_profile(c.profile_id).seller_id,
                                "campaign_id": c_id, "budget": c.budget,
                                "budget_usage_percentage": round(100 * spend / c.budget, 2),
                                "usage_updated_timestamp":
                                    (t + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S+05:30")})

    def _queue(self, due: datetime, body: dict):
        if self.stream_paused:
            return
        self.stream_pending.append({"due": due, "body": {"idempotency_id": str(uuid.uuid4()),
                                                         **body}})

    def _release_stream(self):
        due = [m for m in self.stream_pending if m["due"] < self.now]
        self.stream_pending = [m for m in self.stream_pending if m["due"] >= self.now]
        self.stream_ready.extend(m["body"] for m in due)

    # ------------------------------------------------------------- read views
    def facts(self) -> pd.DataFrame:
        """All fact rows (daily history + hourly live), with settled conversions only."""
        if self._facts_cache is None:
            parts = [self.history, *self._hour_facts]
            self._facts_cache = pd.concat([p for p in parts if len(p)], ignore_index=True)
        df = self._facts_cache.copy()
        end = pd.to_datetime(df["ts"]) + pd.to_timedelta(
            np.where(df["granularity"] == "DAY", 24, 1), unit="h")
        age = pd.Timestamp(self.now) - end
        hide_d1 = age < pd.Timedelta(hours=24)
        hide_d3 = age < pd.Timedelta(hours=72)
        for col in ("orders", "units", "sales"):
            df[col] = (df[col] - np.where(hide_d1, df[f"{col}_d1"], 0)
                       - np.where(hide_d3, df[f"{col}_d3"], 0))
        return df

    # ------------------------------------------- Brand Analytics (Search Query Perf.)

    def search_query_performance(self, asins: list[str], start: date, end: date) -> list[dict]:
        """dataByAsin rows for a Sunday-Saturday week: per query, the market's totals and
        this ASIN's impressions, clicks and purchases (its ads plus organic results)."""
        w = self.world
        by_asin = {p.asin: (b, p) for b in w.brands.values() for p in b.products.values()}
        days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
        seas = sum(self._season(d)[0] for d in days)
        f = self.facts()
        f = f[(f["date"] >= pd.Timestamp(start)) & (f["date"] <= pd.Timestamp(end))]
        ads = f.groupby(["asin", "query"])[["impressions", "clicks", "orders"]].sum()
        out = []
        for asin in asins:
            if asin not in by_asin:
                continue
            b, p = by_asin[asin]
            for q in w.queries:
                if q.profile_id != b.profile_id or q.sku != p.sku or q.kind == "pt":
                    continue
                vol = q.daily_searches * seas
                if vol < 1:
                    continue
                a = ads.loc[(asin, q.text)] if (asin, q.text) in ads.index else None
                org_imp = vol * ORGANIC_SHARE.get(q.kind, 0.05) * (
                    0 if p.stock <= 0 else self.buy_box_share(p.sku))
                # a brand-name search shows few other products; a generic one many
                per_search = 3 if q.kind == "branded" else 12
                org_clk = org_imp * 0.9 / per_search  # the average click rate on the page
                imp = int(org_imp + (a["impressions"] if a is not None else 0))
                clk = int(org_clk + (a["clicks"] if a is not None else 0))
                buy = int(org_clk * q.cvr + (a["orders"] if a is not None else 0))
                tot_imp, tot_clk, tot_buy = int(vol * per_search), int(vol * 0.9), int(
                    vol * 0.06)
                out.append({
                    "startDate": start.isoformat(), "endDate": end.isoformat(), "asin": asin,
                    "searchQueryData": {"searchQuery": q.text, "searchQueryScore": 0,
                                        "searchQueryVolume": int(vol)},
                    "impressionData": {"totalQueryImpressionCount": tot_imp,
                                       "asinImpressionCount": imp,
                                       "asinImpressionShare": round(imp / tot_imp, 4)},
                    "clickData": {"totalClickCount": tot_clk, "asinClickCount": clk,
                                  "asinClickShare": round(clk / tot_clk, 4) if tot_clk else 0},
                    "purchaseData": {"totalPurchaseCount": tot_buy, "asinPurchaseCount": buy,
                                     "asinPurchaseShare": round(buy / tot_buy, 4)
                                     if tot_buy else 0}})
        return out

    def sales(self) -> pd.DataFrame:
        if self._sales_cache is None:
            parts = [self._history_sales, *self._hour_sales]
            self._sales_cache = pd.concat([p for p in parts if len(p)], ignore_index=True)
            self._sales_cache["date"] = pd.to_datetime(self._sales_cache["ts"]).dt.normalize()
        return self._sales_cache
