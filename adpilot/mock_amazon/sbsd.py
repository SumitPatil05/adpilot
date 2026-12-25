"""Sponsored Brands and Sponsored Display in the simulated market.

Simpler than the Sponsored Products auction, but with the same idea: a higher bid wins
more of the available impressions at a higher cost, and each brand has planted problems.

* Sponsored Brands: headline ads on searches, bought per keyword (CPC). Generic searches
  bring many new-to-brand buyers; brand searches bring few.
* Sponsored Display: product-page targeting on competitor ASINs, and "views" remarketing
  to shoppers who looked at the brand's own products (CPC).

Planted, per brand:
* Voltra: the SB keyword "wireless earbuds" is bid far over the market and converts
  poorly (ACoS far above goal).
* Kelvora Kitchen: the SD views-remarketing campaign is very efficient but its budget runs
  out around midday.
* Mirevo Grooming: SD competitor product targets are over-bid and waste spend.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

SB_CTR, SB_CVR_MULT = 0.012, 0.8
SD_VIEWS_IMPS_PER_UNIT, SD_VIEWS_CTR, SD_VIEWS_CVR = 400.0, 0.006, 0.045
SD_ASIN_CTR, SD_ASIN_CVR_MULT = 0.004, 0.7
HISTORY_DAYS = 90


@dataclass
class SBCampaign:
    campaignId: str
    profile_id: int
    name: str
    state: str  # ENABLED | PAUSED (v4 is upper case)
    budget: float
    adFormat: str = "productCollection"
    brandEntityId: str = ""

    def to_api(self) -> dict:
        return {"campaignId": self.campaignId, "name": self.name, "state": self.state,
                "budget": self.budget, "budgetType": "DAILY", "brandEntityId": self.brandEntityId,
                "costType": "CPC", "bidding": {"bidOptimization": True},
                "adFormat": self.adFormat, "startDate": "2024-06-01"}


@dataclass
class SBKeyword:
    keywordId: str
    campaignId: str
    adGroupId: str
    keywordText: str
    matchType: str  # exact | phrase | broad (v3 is lower case)
    state: str  # enabled | paused
    bid: float
    qid: int = -1

    def to_api(self) -> dict:
        return {"keywordId": int(self.keywordId), "adGroupId": int(self.adGroupId),
                "campaignId": int(self.campaignId), "keywordText": self.keywordText,
                "matchType": self.matchType, "state": self.state, "bid": self.bid}


@dataclass
class SDCampaign:
    campaignId: str
    profile_id: int
    name: str
    state: str  # enabled | paused
    budget: float
    tactic: str = "T00020"  # contextual (product) targeting; T00030 = audiences

    def to_api(self) -> dict:
        return {"campaignId": int(self.campaignId), "name": self.name, "tactic": self.tactic,
                "state": self.state, "budget": self.budget, "budgetType": "daily",
                "costType": "cpc", "startDate": "20240601"}


@dataclass
class SDTarget:
    targetId: str
    campaignId: str
    adGroupId: str
    state: str
    bid: float
    kind: str  # asin | views
    value: str  # competitor ASIN, or the own SKU for views remarketing
    sku: str
    qid: int = -1

    def expression(self) -> list[dict]:
        if self.kind == "asin":
            return [{"type": "asinSameAs", "value": self.value}]
        return [{"type": "views", "value": [{"type": "exactProduct"},
                                            {"type": "lookback", "value": "30"}]}]

    def to_api(self) -> dict:
        return {"targetId": int(self.targetId), "adGroupId": int(self.adGroupId),
                "campaignId": int(self.campaignId), "state": self.state, "bid": self.bid,
                "expressionType": "manual", "expression": self.expression()}


@dataclass
class SBSD:
    """All Sponsored Brands and Display state, plus the daily/hourly facts."""

    world: object
    rng: np.random.Generator
    sb_campaigns: dict[str, SBCampaign] = field(default_factory=dict)
    sb_keywords: dict[str, SBKeyword] = field(default_factory=dict)
    sd_campaigns: dict[str, SDCampaign] = field(default_factory=dict)
    sd_targets: dict[str, SDTarget] = field(default_factory=dict)
    facts: list[pd.DataFrame] = field(default_factory=list)
    spent: dict[str, float] = field(default_factory=dict)

    def __post_init__(self):
        self._ids = itertools.count(520_000_000_000)
        for b in self.world.brands.values():
            self._build(b)

    def _id(self) -> str:
        return str(next(self._ids))

    # ------------------------------------------------------------------ build
    def _build(self, b):
        w, pid = self.world, b.profile_id
        qs = [q for q in w.queries if q.profile_id == pid]
        # SB: headline ads on each product's generic head terms, and on the brand's name
        c = SBCampaign(self._id(), pid, f"{b.name} | SB | Headline | Generic", "ENABLED",
                       12000.0, brandEntityId=f"ENTITY{pid % 10**6}")
        self.sb_campaigns[c.campaignId] = c
        ag = self._id()
        for q in qs:
            if q.kind == "generic":
                bid = round(q.comp_bid * self.rng.uniform(0.9, 1.15), 2)
                if b.brand_id == "voltra" and q.text == "wireless earbuds":
                    bid = round(q.comp_bid * 2.6, 2)  # planted: far over the market
                k = SBKeyword(self._id(), c.campaignId, ag, q.text, "exact", "enabled", bid,
                              q.qid)
                self.sb_keywords[k.keywordId] = k
        c = SBCampaign(self._id(), pid, f"{b.name} | SB | Video | Brand", "ENABLED", 2500.0,
                       adFormat="video", brandEntityId=f"ENTITY{pid % 10**6}")
        self.sb_campaigns[c.campaignId] = c
        ag = self._id()
        for q in qs:
            if q.kind == "branded":
                k = SBKeyword(self._id(), c.campaignId, ag, q.text, "exact", "enabled",
                              round(q.comp_bid * 1.1, 2), q.qid)
                self.sb_keywords[k.keywordId] = k
        # SD: views remarketing per own product, and competitor product pages
        views_budget = 1500.0 if b.brand_id == "kelvora" else 7000.0  # planted: Kelvora too small
        c = SDCampaign(self._id(), pid, f"{b.name} | SD | Remarketing | Views 30d", "enabled",
                       views_budget, tactic="T00030")
        self.sd_campaigns[c.campaignId] = c
        ag = self._id()
        for sku in b.products:
            t = SDTarget(self._id(), c.campaignId, ag, "enabled",
                         round(self.rng.uniform(5, 8), 2), "views", sku, sku)
            self.sd_targets[t.targetId] = t
        c = SDCampaign(self._id(), pid, f"{b.name} | SD | Competitor product pages", "enabled",
                       9000.0)
        self.sd_campaigns[c.campaignId] = c
        ag = self._id()
        for q in qs:
            if q.kind == "pt":
                mult = 2.4 if b.brand_id == "mirevo" else self.rng.uniform(0.85, 1.1)
                t = SDTarget(self._id(), c.campaignId, ag, "enabled",
                             round(q.comp_bid * mult, 2), "asin", q.text[5:].upper(), q.sku,
                             q.qid)
                self.sd_targets[t.targetId] = t

    def profile_of(self, campaign_id: str) -> int:
        c = self.sb_campaigns.get(campaign_id) or self.sd_campaigns.get(campaign_id)
        return c.profile_id

    # ----------------------------------------------------------- simulation
    @staticmethod
    def _win(bid, comp):
        """Share of the slot won and the price paid, for a bid against the market."""
        share = 1 / (1 + np.exp(-(bid - comp * 1.05) / (0.25 * comp)))
        cpc = np.minimum(bid, comp * (0.75 + 0.3 * share))
        return share, cpc

    def _rows(self, t: datetime, weight: float, traffic: float, cvr_mult: float,
              stock_ok, granularity: str, budget_left) -> pd.DataFrame:
        w, rng = self.world, self.rng
        qby = {q.qid: q for q in w.queries}
        rows = []
        for k in self.sb_keywords.values():
            c = self.sb_campaigns[k.campaignId]
            q = qby.get(k.qid)
            if q is None or k.state != "enabled" or c.state != "ENABLED" or not stock_ok(q.sku):
                continue
            share, cpc = self._win(k.bid, q.comp_bid)
            imps = rng.poisson(q.daily_searches * weight * traffic * 0.15 * share)
            clicks = rng.binomial(imps, min(SB_CTR * (1.3 if q.kind == "branded" else 1), 1))
            cvr = q.cvr * SB_CVR_MULT * cvr_mult * (0.2 if k.keywordText == "wireless earbuds"
                                                    else 1)
            rows.append(self._row(t, c.profile_id, "SB", c.campaignId, k.keywordId,
                                  f"{k.keywordText} ({k.matchType})", "keyword", imps, clicks,
                                  cpc, cvr, q.sku, 0.15 if q.kind == "branded" else 0.65))
        for tg in self.sd_targets.values():
            c = self.sd_campaigns[tg.campaignId]
            if tg.state != "enabled" or c.state != "enabled" or not stock_ok(tg.sku):
                continue
            p = w.product(tg.sku)
            if tg.kind == "views":
                share, cpc = self._win(tg.bid, 5.5)
                imps = rng.poisson(p.base_organic_units * SD_VIEWS_IMPS_PER_UNIT * weight
                                   * traffic * share)
                clicks = rng.binomial(imps, SD_VIEWS_CTR)
                cvr, ntb, label = SD_VIEWS_CVR * cvr_mult, 0.05, "views remarketing (30 days)"
            else:
                q = qby.get(tg.qid)
                share, cpc = self._win(tg.bid, q.comp_bid)
                imps = rng.poisson(q.daily_searches * weight * traffic * 0.8 * share)
                clicks = rng.binomial(imps, SD_ASIN_CTR)
                cvr = q.cvr * SD_ASIN_CVR_MULT * cvr_mult * (0.3 if tg.bid > q.comp_bid * 2
                                                             else 1)
                ntb, label = 0.8, f'asin="{tg.value}"'
            rows.append(self._row(t, c.profile_id, "SD", c.campaignId, tg.targetId, label,
                                  tg.kind, imps, clicks, cpc, cvr, tg.sku, ntb))
        df = pd.DataFrame(rows)
        if not len(df):
            return df
        # daily budgets: once a campaign's budget is gone it stops for the rest of the day
        keep = []
        for cid, g in df.groupby("campaign_id", sort=False):
            left = budget_left(cid)
            if left <= 0:
                continue
            if g["cost"].sum() > left:
                g = g.copy()
                f = left / g["cost"].sum()
                for col in ("impressions", "clicks", "orders", "units", "ntb_orders"):
                    g[col] = np.floor(g[col] * f)
                g["cost"] *= f
                g["sales"] *= f
                g["ntb_sales"] *= f
            keep.append(g)
        df = pd.concat(keep, ignore_index=True) if keep else df.iloc[0:0]
        df["granularity"] = granularity
        return df

    def _row(self, t, pid, product, cid, tid, label, kind, imps, clicks, cpc, cvr, sku, ntb):
        price = self.world.product(sku).price
        orders = int(self.rng.binomial(clicks, min(max(cvr, 0), 1))) if clicks else 0
        n_ntb = int(self.rng.binomial(orders, ntb)) if orders else 0
        return {"ts": t, "date": pd.Timestamp(t.date()), "profile_id": pid,
                "ad_product": product, "campaign_id": cid, "target_id": tid,
                "targeting": label, "target_kind": kind, "impressions": int(imps),
                "clicks": int(clicks), "cost": round(float(clicks * cpc), 2),
                "orders": orders, "units": orders, "sales": orders * price,
                "ntb_orders": n_ntb, "ntb_sales": n_ntb * price, "sku": sku}

    def history(self, start: date, days: int, season) -> None:
        """Daily facts before the simulation starts (season(d) -> (traffic, cvr))."""
        for i in range(days, 0, -1):
            d = start - timedelta(days=i)
            tr, cv = season(d)
            budgets = {**{c.campaignId: c.budget for c in self.sb_campaigns.values()},
                       **{c.campaignId: c.budget for c in self.sd_campaigns.values()}}
            self.facts.append(self._rows(datetime(d.year, d.month, d.day), 1.0, tr, cv,
                                         lambda s: True, "DAY", budgets.get))

    def step(self, t: datetime, weight: float, traffic: float, cvr_mult: float, stock_ok
             ) -> dict[str, int]:
        """One simulated hour. Returns units sold per SKU (they count in total sales)."""
        if t.hour == 0:
            self.spent = {}

        def left(cid):
            c = self.sb_campaigns.get(cid) or self.sd_campaigns.get(cid)
            return c.budget - self.spent.get(cid, 0.0)

        df = self._rows(t, weight, traffic, cvr_mult, stock_ok, "HOUR", left)
        if not len(df):
            return {}
        for cid, cost in df.groupby("campaign_id")["cost"].sum().items():
            self.spent[cid] = self.spent.get(cid, 0.0) + cost
        self.facts.append(df)
        return df.groupby("sku")["units"].sum().astype(int).to_dict()

    def frame(self) -> pd.DataFrame:
        parts = [f for f in self.facts if len(f)]
        return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
