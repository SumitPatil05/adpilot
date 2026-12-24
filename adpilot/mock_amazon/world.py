"""The simulated world behind the mock Amazon Ads API.

Three fictional brands sell on Amazon India. Each has products, a Sponsored
Products account (campaigns, ad groups, keywords, targets, negatives, product
ads) shaped exactly like Amazon Ads API v3 entities, plus *hidden* market
parameters per shopper query (search volume, competitor bids, CTR, CVR) that
the API never exposes. The market model in ``market.py`` uses those hidden
parameters so every bid, budget or targeting change has a realistic effect.

Planted problems (for the decision engine to find) are created here and listed
in ``PLANTED_PROBLEMS``. All brands, products and numbers are invented.
"""
from __future__ import annotations

import itertools
import zlib
from dataclasses import dataclass, field

import numpy as np

MARKETPLACE_ID = "A21TJRUUN4KGV"  # Amazon.in
CURRENCY = "INR"
TIMEZONE = "Asia/Kolkata"


@dataclass
class Product:
    sku: str
    asin: str
    title: str
    price: float
    base_organic_units: float  # organic units per day at normal season
    stock: int
    restock_qty: int
    restock_every_days: int
    restock_paused: bool = False


@dataclass
class Brand:
    brand_id: str
    name: str
    category: str
    profile_id: int
    seller_id: str
    sp_refresh_token: str
    products: dict[str, Product] = field(default_factory=dict)


@dataclass
class Campaign:
    campaignId: str
    profile_id: int
    name: str
    targetingType: str  # MANUAL | AUTO
    state: str
    budget: float
    startDate: str
    top_pct: int = 0  # placement bid adjustment, top of search
    pp_pct: int = 0  # placement bid adjustment, product pages

    def to_api(self) -> dict:
        return {
            "campaignId": self.campaignId,
            "name": self.name,
            "targetingType": self.targetingType,
            "state": self.state,
            "startDate": self.startDate,
            "budget": {"budgetType": "DAILY", "budget": round(self.budget, 2)},
            "dynamicBidding": {
                "strategy": "LEGACY_FOR_SALES",
                "placementBidding": [
                    {"placement": "PLACEMENT_TOP", "percentage": self.top_pct},
                    {"placement": "PLACEMENT_PRODUCT_PAGE", "percentage": self.pp_pct},
                ],
            },
        }


@dataclass
class AdGroup:
    adGroupId: str
    campaignId: str
    name: str
    state: str
    defaultBid: float

    def to_api(self) -> dict:
        return {"adGroupId": self.adGroupId, "campaignId": self.campaignId, "name": self.name,
                "state": self.state, "defaultBid": round(self.defaultBid, 2)}


@dataclass
class ProductAd:
    adId: str
    campaignId: str
    adGroupId: str
    sku: str
    asin: str
    state: str = "ENABLED"

    def to_api(self) -> dict:
        return {"adId": self.adId, "campaignId": self.campaignId, "adGroupId": self.adGroupId,
                "sku": self.sku, "asin": self.asin, "state": self.state}


@dataclass
class Keyword:
    keywordId: str
    campaignId: str
    adGroupId: str
    keywordText: str
    matchType: str  # EXACT | PHRASE | BROAD
    bid: float
    state: str = "ENABLED"

    def to_api(self) -> dict:
        return {"keywordId": self.keywordId, "campaignId": self.campaignId,
                "adGroupId": self.adGroupId, "keywordText": self.keywordText,
                "matchType": self.matchType, "bid": round(self.bid, 2), "state": self.state}


@dataclass
class Target:
    targetId: str
    campaignId: str
    adGroupId: str
    expressionType: str  # AUTO | MANUAL
    expression: list[dict]
    bid: float
    state: str = "ENABLED"

    def to_api(self) -> dict:
        return {"targetId": self.targetId, "campaignId": self.campaignId,
                "adGroupId": self.adGroupId, "expressionType": self.expressionType,
                "expression": self.expression, "resolvedExpression": self.expression,
                "bid": round(self.bid, 2), "state": self.state}


@dataclass
class NegativeKeyword:
    keywordId: str
    campaignId: str
    adGroupId: str | None  # None = campaign-level negative
    keywordText: str
    matchType: str  # NEGATIVE_EXACT | NEGATIVE_PHRASE
    state: str = "ENABLED"

    def to_api(self) -> dict:
        d = {"keywordId": self.keywordId, "campaignId": self.campaignId,
             "keywordText": self.keywordText, "matchType": self.matchType, "state": self.state}
        if self.adGroupId:
            d["adGroupId"] = self.adGroupId
        return d


@dataclass
class NegativeTarget:
    """A negative product target: stops the ad group's ads showing on that product page."""
    targetId: str
    campaignId: str
    adGroupId: str
    expression: list[dict]  # [{"type": "ASIN_SAME_AS", "value": "B0..."}]
    state: str = "ENABLED"

    def to_api(self) -> dict:
        return {"targetId": self.targetId, "campaignId": self.campaignId,
                "adGroupId": self.adGroupId, "expression": self.expression,
                "resolvedExpression": self.expression, "state": self.state}


@dataclass
class Query:
    """A shopper query (or a product page, for product targeting). Hidden from the API."""

    qid: int
    profile_id: int
    sku: str  # the brand's product this query is relevant to
    text: str  # search term, or "asin:B0..." for a product page
    kind: str  # generic | longtail | branded | junk | pt
    daily_searches: float
    comp_bid: float  # typical competitor bid (INR)
    ctr: float  # base click-through rate below top of search
    cvr: float  # base conversion rate
    tos_lift: float  # CVR multiplier at top of search


# Scales search volume, budgets, stock and organic sales together, so each brand sells
# enough per hour (~100-150 orders a day) for monitors to tell a real drop from noise.
VOLUME = 10.0


# ---------------------------------------------------------------------------
# Catalogue. Invented brands; prices are plausible Amazon.in prices.
# ---------------------------------------------------------------------------
CATALOGUE = {
    "voltra": ("Voltra", "Consumer electronics", 3_100_000_001, [
        ("VOL-EB1", "Voltra Pulse wireless earbuds with ANC", 1999, "wireless earbuds",
         ["bluetooth earbuds", "tws earbuds", "earbuds with anc under 2000", "earbuds for gym",
          "wireless earphones"], ["earbuds case", "earbuds cover", "wired earphones"]),
        ("VOL-NB1", "Voltra Loop neckband earphones", 1299, "neckband",
         ["bluetooth neckband", "neckband earphones", "neckband with mic"], ["neckband holder"]),
        ("VOL-PB1", "Voltra Charge 20000mAh power bank", 1799, "power bank",
         ["power bank 20000mah", "fast charging power bank", "power bank for iphone"],
         ["power bank cover"]),
        ("VOL-SW1", "Voltra Fit smartwatch", 2999, "smartwatch",
         ["smartwatch for men", "smart watch with calling", "fitness band"],
         ["smartwatch strap"]),
        ("VOL-SP1", "Voltra Boom portable speaker", 2499, "bluetooth speaker",
         ["portable speaker", "waterproof speaker", "party speaker"], ["speaker stand"]),
    ]),
    "kelvora": ("Kelvora Kitchen", "Kitchen appliances", 3_100_000_002, [
        ("KEL-MG1", "Kelvora 750W mixer grinder", 3499, "mixer grinder",
         ["mixer grinder 750 watt", "juicer mixer grinder", "mixer for kitchen"],
         ["mixer jar"]),
        ("KEL-KT1", "Kelvora 1.5L electric kettle", 999, "electric kettle",
         ["kettle electric", "steel kettle 1.5 litre", "travel kettle"], ["kettle descaler"]),
        ("KEL-AF1", "Kelvora 4.2L air fryer", 5999, "air fryer",
         ["air fryer 4 litre", "digital air fryer", "air fryer for home"], ["air fryer paper"]),
        ("KEL-IC1", "Kelvora induction cooktop", 2799, "induction cooktop",
         ["induction stove", "induction chulha", "induction cooker 2000w"],
         ["induction base vessel"]),
    ]),
    "mirevo": ("Mirevo Grooming", "Personal care appliances", 3_100_000_003, [
        ("MIR-TR1", "Mirevo beard trimmer", 1499, "trimmer",
         ["beard trimmer for men", "trimmer for men", "cordless trimmer"], ["trimmer blade"]),
        ("MIR-HD1", "Mirevo 1200W hair dryer", 1199, "hair dryer",
         ["hair dryer for women", "foldable hair dryer", "hair dryer 1200w"],
         ["hair dryer stand"]),
        ("MIR-HS1", "Mirevo ceramic hair straightener", 1699, "hair straightener",
         ["straightener for women", "ceramic straightener", "hair straightener brush"],
         ["straightener pouch"]),
        ("MIR-GK1", "Mirevo 8-in-1 grooming kit", 2199, "grooming kit",
         ["grooming kit for men", "multi grooming kit", "body groomer"], ["grooming kit bag"]),
    ]),
}

# Planted problems at simulation start, by brand. The engine should find these.
PLANTED_PROBLEMS = {
    "voltra": [
        ("VOL-EB1 auto campaign wastes spend on 'earbuds case', 'earbuds cover', "
         "'wired earphones' (clicks, almost no orders)"),
        ("'earbuds with anc under 2000' converts strongly in the auto campaign but is "
         "not yet an exact keyword"),
        "VOL-SW1 exact 'smartwatch for men' is bid far above the market (ACoS well over target)",
        "VOL-PB1 exact 'power bank 20000mah' is under-bid (low impression share, very low ACoS)",
        "VOL-EB1 exact campaign budget runs out by early afternoon despite strong ROAS",
    ],
    "kelvora": [
        "KEL-AF1 air fryer stock runs out in about 3 days and restock is late",
        "Top-of-search converts far better but every placement adjustment is 0%",
    ],
    "mirevo": [
        "MIR-TR1 'trimmer' keywords are over-bid on a low-CVR head term (ACoS far above the 25% target)",
    ],
}

# Default goals per brand (used by later steps; exposed so tests can reference them).
DEFAULT_TARGET_ACOS = {"voltra": 0.25, "kelvora": 0.20, "mirevo": 0.25}


class World:
    """All mutable state of the simulated accounts and the hidden market."""

    def __init__(self, seed: int = 7):
        self.seed = seed
        rng = np.random.default_rng(seed)
        self.brands: dict[str, Brand] = {}
        self.campaigns: dict[str, Campaign] = {}
        self.ad_groups: dict[str, AdGroup] = {}
        self.product_ads: dict[str, ProductAd] = {}
        self.keywords: dict[str, Keyword] = {}
        self.targets: dict[str, Target] = {}
        self.negatives: dict[str, NegativeKeyword] = {}
        self.negative_targets: dict[str, NegativeTarget] = {}
        self.queries: list[Query] = []
        self._ids = itertools.count(410_000_000_000)
        self.version = 0  # bumped on every entity change (invalidates match cache)
        for key, (name, category, profile_id, products) in CATALOGUE.items():
            self._build_brand(rng, key, name, category, profile_id, products)
        self._plant_problems()

    # ------------------------------------------------------------------ build
    def new_id(self) -> str:
        return str(next(self._ids))

    def _build_brand(self, rng, key, name, category, profile_id, products):
        brand = Brand(key, name, category, profile_id, f"A{profile_id % 10**9:013d}",
                      f"mock-sp-refresh-{key}")
        self.brands[key] = brand
        brand_word = name.split()[0].lower()
        for i, (sku, title, price, head, longtail, junk) in enumerate(products):
            asin = f"B0{key[:2].upper()}{i:02d}{zlib.crc32(f'{key}{sku}{self.seed}'.encode()) % 10**4:04d}"
            # Product launch quantities are sized to sell for a few weeks.
            p = Product(sku, asin, title, float(price), base_organic_units=float(
                VOLUME * rng.uniform(3, 9) * (1800 / price) ** 0.5),
                stock=int(VOLUME * rng.integers(900, 2000)),
                restock_qty=int(VOLUME * 1500), restock_every_days=14)
            brand.products[sku] = p
            # price-tier competitor CPC level in INR
            cpc_level = float(np.clip(price / 160, 5, 40)) * rng.uniform(0.8, 1.2)
            self._add_queries(rng, profile_id, sku, head, longtail, junk, brand_word, cpc_level)
            self._build_campaigns(rng, brand, p, head, longtail, cpc_level, i)
        # one brand-defence campaign (exact branded terms) per brand
        start = "2024-06-01"
        c = self._campaign(profile_id, f"{name} | SP | Brand defence | Exact", "MANUAL",
                           1200, start)
        ag = self._ad_group(c, "Brand terms", 6.0)
        for sku, p in brand.products.items():
            self._product_ad(ag, p)
        for q in self.queries:
            if q.profile_id == profile_id and q.kind == "branded":
                self._keyword(ag, q.text, "EXACT", round(q.comp_bid * 1.6, 2))  # wins the top slot
        # one product-targeting campaign per brand: own hero ASIN pages defended
        c = self._campaign(profile_id, f"{name} | SP | Product targeting", "MANUAL", 800, start)
        ag = self._ad_group(c, "Competitor and own ASINs", 8.0)
        hero = next(iter(brand.products.values()))
        self._product_ad(ag, hero)
        for q in self.queries:
            if q.profile_id == profile_id and q.kind == "pt":
                bid = round(q.comp_bid * rng.uniform(0.9, 1.2), 2)
                if q.text.endswith("0"):  # the second page is left for auto to find
                    self._target(ag, "MANUAL", [{"type": "ASIN_SAME_AS",
                                                 "value": q.text[5:]}], bid)

    def _add_queries(self, rng, profile_id, sku, head, longtail, junk, brand_word, cpc):
        def add(text, kind, searches, cbid, ctr, cvr, lift):
            self.queries.append(Query(len(self.queries), profile_id, sku, text, kind,
                                      float(searches) * VOLUME, float(cbid), float(ctr), float(cvr),
                                      float(lift)))

        add(head, "generic", rng.uniform(5000, 12000), cpc * 1.15, rng.uniform(0.004, 0.006),
            rng.uniform(0.022, 0.035), rng.uniform(1.3, 1.6))
        for t in longtail:
            add(t, "longtail", rng.uniform(600, 3000), cpc * rng.uniform(0.8, 1.1),
                rng.uniform(0.004, 0.007), rng.uniform(0.025, 0.045), rng.uniform(1.2, 1.5))
            add(f"{t} {rng.choice(['best', 'under 3000', 'with warranty', 'online'])}",
                "longtail", rng.uniform(100, 400), cpc * rng.uniform(0.7, 1.0),
                rng.uniform(0.004, 0.007), rng.uniform(0.025, 0.04), rng.uniform(1.2, 1.5))
        for t in junk:
            add(t, "junk", rng.uniform(800, 2500), cpc * rng.uniform(0.5, 0.8),
                rng.uniform(0.004, 0.006), rng.uniform(0.0005, 0.0015), 1.0)
        add(f"{brand_word} {head}", "branded", rng.uniform(150, 500), cpc * 0.4,
            rng.uniform(0.02, 0.04), rng.uniform(0.08, 0.12), 1.1)
        for j in range(2):  # product pages of (invented) competitor ASINs
            add(f"asin:B0C{profile_id % 10}{len(self.queries):05d}{j}", "pt",
                rng.uniform(1500, 4000), cpc * 0.8, rng.uniform(0.002, 0.004),
                rng.uniform(0.015, 0.025), 1.0)

    def _build_campaigns(self, rng, brand, p, head, longtail, cpc, i):
        name = brand.name
        start = "2024-06-01"
        # Auto
        c = self._campaign(brand.profile_id, f"{name} | {p.sku} | SP | Auto", "AUTO",
                           round(rng.uniform(300, 600), -1), start)
        ag = self._ad_group(c, f"{p.sku} auto", round(cpc * 0.8, 2))
        self._product_ad(ag, p)
        for t in ("QUERY_HIGH_REL_MATCHES", "QUERY_BROAD_REL_MATCHES",
                  "ASIN_SUBSTITUTE_RELATED", "ASIN_ACCESSORY_RELATED"):
            self._target(ag, "AUTO", [{"type": t}], round(cpc * rng.uniform(0.7, 0.9), 2))
        # Broad / phrase
        c = self._campaign(brand.profile_id, f"{name} | {p.sku} | SP | Broad", "MANUAL",
                           round(rng.uniform(400, 900), -1), start)
        ag = self._ad_group(c, f"{p.sku} broad", round(cpc, 2))
        self._product_ad(ag, p)
        self._keyword(ag, head, "BROAD", round(cpc * rng.uniform(0.9, 1.1), 2))
        self._keyword(ag, longtail[0], "PHRASE", round(cpc * rng.uniform(0.9, 1.1), 2))
        # Exact (head + first two long-tail terms)
        c = self._campaign(brand.profile_id, f"{name} | {p.sku} | SP | Exact", "MANUAL",
                           round(rng.uniform(900, 1800), -1), start)
        ag = self._ad_group(c, f"{p.sku} exact", round(cpc, 2))
        self._product_ad(ag, p)
        for t in [head, *longtail[:2]]:
            self._keyword(ag, t, "EXACT", round(cpc * rng.uniform(1.0, 1.2), 2))

    def _campaign(self, profile_id, name, ttype, budget, start) -> Campaign:
        c = Campaign(self.new_id(), profile_id, name, ttype, "ENABLED",
                     float(budget) * VOLUME, start)
        self.campaigns[c.campaignId] = c
        return c

    def _ad_group(self, c: Campaign, name, default_bid) -> AdGroup:
        ag = AdGroup(self.new_id(), c.campaignId, name, "ENABLED", float(default_bid))
        self.ad_groups[ag.adGroupId] = ag
        return ag

    def _product_ad(self, ag: AdGroup, p: Product) -> ProductAd:
        ad = ProductAd(self.new_id(), ag.campaignId, ag.adGroupId, p.sku, p.asin)
        self.product_ads[ad.adId] = ad
        return ad

    def _keyword(self, ag: AdGroup, text, match, bid) -> Keyword:
        k = Keyword(self.new_id(), ag.campaignId, ag.adGroupId, text, match, float(bid))
        self.keywords[k.keywordId] = k
        return k

    def _target(self, ag: AdGroup, etype, expr, bid) -> Target:
        t = Target(self.new_id(), ag.campaignId, ag.adGroupId, etype, expr, float(bid))
        self.targets[t.targetId] = t
        return t

    # ----------------------------------------------------------- planted state
    def _plant_problems(self):
        def q(text):
            return next(x for x in self.queries if x.text == text)

        def kw(text, match):
            return next(k for k in self.keywords.values()
                        if k.keywordText == text and k.matchType == match)

        def camp(name_part):
            return next(c for c in self.campaigns.values() if name_part in c.name)

        # Voltra: junk terms get lots of searches; the ANC long-tail converts very well.
        for t in ("earbuds case", "earbuds cover", "wired earphones"):
            q(t).daily_searches *= 2.5
            q(t).ctr = 0.008
        anc = q("earbuds with anc under 2000")
        anc.cvr, anc.daily_searches = 0.08, 4500 * VOLUME
        # Voltra: smartwatch exact keyword bid ~2.4x market, so ACoS runs far above target.
        sw = kw("smartwatch for men", "EXACT")
        sw.bid = round(q("smartwatch for men").comp_bid * 2.4, 2)
        q("smartwatch for men").cvr = 0.014
        # Voltra: power bank exact keyword under-bid at ~50% of market.
        pb = kw("power bank 20000mah", "EXACT")
        pb.bid = round(q("power bank 20000mah").comp_bid * 0.5, 2)
        q("power bank 20000mah").cvr = 0.07
        # Voltra: exact earbuds campaign budget far too small for its demand.
        camp("VOL-EB1 | SP | Exact").budget = 300.0 * VOLUME
        q("wireless earbuds").cvr = 0.08
        # Kelvora: air fryer stock low, restock paused (will run out in ~3 days).
        af = self.brands["kelvora"].products["KEL-AF1"]
        af.stock, af.restock_paused = int(90 * VOLUME), True
        # Kelvora: top-of-search converts far better than elsewhere (all adjustments 0%).
        for x in self.queries:
            if x.profile_id == self.brands["kelvora"].profile_id and x.kind != "pt":
                x.tos_lift = 2.0
        # Mirevo: trimmer broad keywords over-bid on a low-CVR head term.
        tr = q("trimmer")
        tr.cvr = 0.012
        for k in self.keywords.values():
            if k.campaignId == camp("MIR-TR1 | SP | Broad").campaignId or (
                    k.keywordText == "trimmer" and k.matchType == "EXACT"):
                k.bid = round(tr.comp_bid * 1.8, 2)
        # Competitor product pages that only auto campaigns reach: Voltra's convert very
        # well (worth their own product target); Kelvora's waste spend (worth a negative).
        for x in self.queries:
            if x.kind == "pt" and x.text.endswith("1"):
                if x.profile_id == self.brands["voltra"].profile_id:
                    x.cvr, x.daily_searches = 0.06, x.daily_searches * 1.5
                elif x.profile_id == self.brands["kelvora"].profile_id:
                    x.cvr, x.ctr = 0.0008, 0.008

    # ---------------------------------------------------------------- lookups
    def brand_by_profile(self, profile_id: int) -> Brand:
        for b in self.brands.values():
            if b.profile_id == int(profile_id):
                return b
        raise KeyError(profile_id)

    def profile_of_campaign(self, campaign_id: str) -> int:
        return self.campaigns[campaign_id].profile_id

    def product(self, sku: str) -> Product:
        for b in self.brands.values():
            if sku in b.products:
                return b.products[sku]
        raise KeyError(sku)

    def touch(self):
        self.version += 1
