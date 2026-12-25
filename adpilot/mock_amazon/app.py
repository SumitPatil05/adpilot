"""Mock Amazon Ads API (plus a minimal Selling Partner API), backed by the market simulator.

Paths, headers, content types, request and response bodies follow the real APIs:

* Login with Amazon     POST /auth/o2/token
* Profiles              GET  /v2/profiles
* Sponsored Products v3 POST /sp/{entity}/list, PUT /sp/{entity}, POST /sp/{entity}
* Reporting v3          POST /reporting/reports, GET /reporting/reports/{id}
* Marketing Stream      POST/GET /streams/subscriptions (delivery is an SQS-like queue
                        under /_mock/stream, standing in for Amazon's push to SQS)
* Selling Partner API   GET /sales/v1/orderMetrics, GET /fba/inventory/v1/summaries,
                        GET /listings/2021-08-01/items/{sellerId} (searchListingsItems),
                        POST /batches/products/pricing/2022-05-01/items/competitiveSummary

Anything under ``/_mock`` exists only in the simulator (clock, scenarios, fault
injection, history backfill) and is never called by AdPilot's production code
paths except the stream queue, which replaces SQS.

Run it:  uvicorn adpilot.mock_amazon.app:from_env --factory --port 8100
"""
from __future__ import annotations

import gzip
import json
import os
import random
import secrets
import threading
import time
import uuid
from datetime import UTC, date, datetime, timedelta

import pandas as pd
from fastapi import Body, FastAPI, Form, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from .market import SIM_START, Market, Scenario
from .world import CURRENCY, MARKETPLACE_ID, PLANTED_PROBLEMS, TIMEZONE, World

ADS_CLIENT_ID = "adpilot-mock-client"
ADS_CLIENT_SECRET = "mock-secret"
ADS_REFRESH_TOKEN = "mock-refresh-token"

# ------------------------------------------------------------------ reports
REPORT_TYPES = {
    # reportTypeId: (allowed groupBy values, entity columns available)
    "spCampaigns": ({"campaign", "adGroup", "campaignPlacement"},
                    ["campaignId", "campaignName", "campaignStatus", "campaignBudgetAmount",
                     "campaignBudgetType", "campaignBudgetCurrencyCode", "adGroupId",
                     "adGroupName", "placementClassification"]),
    "spTargeting": ({"targeting"},
                    ["campaignId", "campaignName", "adGroupId", "adGroupName", "keywordId",
                     "keyword", "keywordType", "matchType", "targeting", "keywordBid"]),
    "spSearchTerm": ({"searchTerm"},
                     ["campaignId", "campaignName", "adGroupId", "adGroupName", "keywordId",
                      "keyword", "keywordType", "matchType", "targeting", "searchTerm",
                      "keywordBid"]),
    "spAdvertisedProduct": ({"advertiser"},
                            ["campaignId", "campaignName", "adGroupId", "adGroupName", "adId",
                             "advertisedAsin", "advertisedSku"]),
    "spPurchasedProduct": ({"asin"},
                           ["campaignId", "campaignName", "adGroupId", "adGroupName",
                            "advertisedAsin", "advertisedSku", "purchasedAsin"]),
}
SBSD_REPORTS = {
    # adProduct: {reportTypeId: allowed groupBy}
    "SPONSORED_BRANDS": {"sbTargeting": {"targeting"}, "sbCampaigns": {"campaign"}},
    "SPONSORED_DISPLAY": {"sdTargeting": {"targeting"}, "sdCampaigns": {"campaign"}},
}
SBSD_COLUMNS = {"date", "startDate", "endDate", "campaignId", "campaignName",
                "campaignStatus", "campaignBudgetAmount", "keywordId", "keywordText",
                "matchType", "targetingId", "targetingExpression", "targetingText",
                "impressions", "clicks", "cost", "purchases", "sales", "unitsSold",
                "newToBrandPurchases", "newToBrandSales", "impressionsViews"}
METRIC_COLUMNS = {
    "impressions": "impressions", "clicks": "clicks", "cost": "cost",
    "purchases7d": "orders", "purchases1d": "orders", "purchases14d": "orders",
    "purchases30d": "orders", "unitsSoldClicks7d": "units", "unitsSoldClicks14d": "units",
    "sales7d": "sales", "sales1d": "sales", "sales14d": "sales", "sales30d": "sales",
}
DERIVED = {"clickThroughRate", "costPerClick", "acosClicks7d", "roasClicks7d",
           "topOfSearchImpressionShare"}
PLACEMENT_NAMES = {"TOP_OF_SEARCH": "Top of Search on-Amazon",
                   "REST_OF_SEARCH": "Other on-Amazon",
                   "PRODUCT_PAGE": "Detail Page on-Amazon"}
MAX_REPORT_DAYS = 31
RETENTION_DAYS = 95

SP_ENTITIES = {
    # path segment: (store attr, id field, response key, content type entity)
    "campaigns": ("campaigns", "campaignId", "campaigns", "spCampaign"),
    "adGroups": ("ad_groups", "adGroupId", "adGroups", "spAdGroup"),
    "keywords": ("keywords", "keywordId", "keywords", "spKeyword"),
    "targets": ("targets", "targetId", "targetingClauses", "spTargetingClause"),
    "negativeKeywords": ("negatives", "keywordId", "negativeKeywords", "spNegativeKeyword"),
    "negativeTargets": ("negative_targets", "targetId", "negativeTargetingClauses",
                        "spNegativeTargetingClause"),
    "productAds": ("product_ads", "adId", "productAds", "spProductAd"),
}


SUCCESS_KEY = {"targets": "targetingClause", "negativeTargets": "negativeTargetingClause"}


def _err(status: int, code: str, details: str, headers: dict | None = None):
    return JSONResponse({"code": code, "details": details}, status_code=status, headers=headers)


class MockState:
    def __init__(self, seed: int = 7, history_days: int = 730, error_rate: float = 0.0,
                 throttle_rps: float | None = None, report_delay_s: float = 0.0,
                 token_ttl_s: int = 3600):
        self.lock = threading.RLock()
        self.seed = seed
        self.history_days = history_days
        self.world = World(seed)
        self.market = Market(self.world, seed, history_days)
        self.tokens: dict[str, dict] = {}
        self.reports: dict[str, dict] = {}
        self.config = {"error_rate": error_rate, "throttle_rps": throttle_rps,
                       "report_delay_s": report_delay_s, "token_ttl_s": token_ttl_s,
                       "stream_paused": False, "corrupt_reports": False}
        self.buckets: dict[str, list[float]] = {}
        self.in_flight: dict[str, tuple[float, dict]] = {}
        self.random = random.Random(seed)

    def throttled(self, key: str) -> bool:
        rps = self.config["throttle_rps"]
        if not rps:
            return False
        now = time.monotonic()
        tokens, last = self.buckets.get(key, [rps * 2, now])
        tokens = min(rps * 2, tokens + (now - last) * rps)
        if tokens < 1:
            self.buckets[key] = [tokens, now]
            return True
        self.buckets[key] = [tokens - 1, now]
        return False


def create_app(**kwargs) -> FastAPI:
    st = MockState(**kwargs)
    app = FastAPI(title="Mock Amazon Ads API (AdPilot simulator)")
    app.state.mock = st

    # ------------------------------------------------------------ middleware
    @app.middleware("http")
    async def faults(request: Request, call_next):
        path = request.url.path
        if (not path.startswith(("/_mock", "/auth")) and st.config["error_rate"]
                and st.random.random() < st.config["error_rate"]):
            return _err(st.random.choice([500, 503]), "INTERNAL_ERROR",
                        "Simulated server error")
        resp = await call_next(request)
        resp.headers["x-amz-request-id"] = uuid.uuid4().hex.upper()[:20]
        return resp

    def ads_auth(request: Request, need_scope: bool = True) -> int | None:
        h = request.headers
        auth = h.get("authorization", "")
        if not auth.startswith("Bearer "):
            raise HTTPException(401, "Missing Authorization bearer token")
        tok = st.tokens.get(auth[7:])
        if not tok or tok["kind"] != "ads":
            raise HTTPException(401, "Invalid access token")
        if tok["expires"] < time.time():
            raise HTTPException(401, "Access token has expired")
        if h.get("amazon-advertising-api-clientid") != ADS_CLIENT_ID:
            raise HTTPException(401, "Missing or wrong Amazon-Advertising-API-ClientId")
        scope = h.get("amazon-advertising-api-scope")
        if need_scope:
            if not scope:
                raise HTTPException(400, "Missing Amazon-Advertising-API-Scope header")
            try:
                st.world.brand_by_profile(int(scope))
            except (KeyError, ValueError):
                raise HTTPException(401, "Profile is not accessible with this token") from None
        if st.throttled(f"ads:{scope}"):
            raise HTTPException(429, "Too Many Requests")
        return int(scope) if scope else None

    @app.exception_handler(HTTPException)
    async def http_exc(request: Request, exc: HTTPException):
        code = {400: "BAD_REQUEST", 401: "UNAUTHORIZED", 404: "NOT_FOUND",
                415: "UNSUPPORTED_MEDIA_TYPE", 422: "INVALID_ARGUMENT",
                429: "THROTTLED"}.get(exc.status_code, "ERROR")
        headers = {"Retry-After": "1"} if exc.status_code == 429 else None
        return _err(exc.status_code, code, str(exc.detail), headers)

    # ---------------------------------------------------------------- LWA
    @app.post("/auth/o2/token")
    def token(grant_type: str = Form(...), refresh_token: str = Form(...),
              client_id: str = Form(...), client_secret: str = Form(...)):
        if grant_type != "refresh_token":
            return JSONResponse({"error": "unsupported_grant_type"}, 400)
        if client_id != ADS_CLIENT_ID or client_secret != ADS_CLIENT_SECRET:
            return JSONResponse({"error": "invalid_client"}, 401)
        if refresh_token == ADS_REFRESH_TOKEN:
            kind, seller = "ads", None
        else:
            seller = next((b for b in st.world.brands.values()
                           if b.sp_refresh_token == refresh_token), None)
            if seller is None:
                return JSONResponse({"error": "invalid_grant"}, 400)
            kind = "sp"
        access = "Atza|" + secrets.token_urlsafe(24)
        ttl = st.config["token_ttl_s"]
        st.tokens[access] = {"kind": kind, "seller": seller, "expires": time.time() + ttl}
        return {"access_token": access, "refresh_token": refresh_token,
                "token_type": "bearer", "expires_in": ttl}

    # ------------------------------------------------------------ profiles
    @app.get("/v2/profiles")
    def profiles(request: Request):
        ads_auth(request, need_scope=False)
        return [{
            "profileId": b.profile_id, "countryCode": "IN", "currencyCode": CURRENCY,
            "dailyBudget": 999999999.0, "timezone": TIMEZONE,
            "accountInfo": {"marketplaceStringId": MARKETPLACE_ID, "id": b.seller_id,
                            "type": "seller", "name": b.name, "validPaymentMethod": True},
        } for b in st.world.brands.values()]

    # ------------------------------------------------- Sponsored Products v3
    def check_media(request: Request, ctype: str, write: bool):
        want = f"application/vnd.{ctype}.v3+json"
        if write and want not in request.headers.get("content-type", ""):
            raise HTTPException(415, f"Content-Type must be {want}")
        if want not in request.headers.get("accept", ""):
            raise HTTPException(415, f"Accept must be {want}")

    def owned(entity, profile_id: int) -> bool:
        return st.world.campaigns[entity.campaignId].profile_id == profile_id

    @app.post("/sp/{entity}/list")
    def sp_list(entity: str, request: Request, body: dict = Body(default={})):
        if entity not in SP_ENTITIES:
            raise HTTPException(404, f"Unknown entity {entity}")
        attr, id_field, key, ctype = SP_ENTITIES[entity]
        pid = ads_auth(request)
        check_media(request, ctype, write=False)
        with st.lock:
            items = [e for e in getattr(st.world, attr).values() if owned(e, pid)]
        states = (body.get("stateFilter") or {}).get("include")
        if states:
            items = [e for e in items if e.state in states]
        for f_name, field_name in (("campaignIdFilter", "campaignId"),
                                   ("adGroupIdFilter", "adGroupId"),
                                   (f"{id_field}Filter", id_field)):
            inc = (body.get(f_name) or {}).get("include")
            if inc:
                items = [e for e in items if getattr(e, field_name, None) in set(inc)]
        start = int(body.get("nextToken") or 0)
        size = min(int(body.get("maxResults") or 100), 5000)
        page = items[start:start + size]
        out = {key: [e.to_api() for e in page], "totalResults": len(items)}
        if start + size < len(items):
            out["nextToken"] = str(start + size)
        return JSONResponse(out, media_type=f"application/vnd.{ctype}.v3+json")

    @app.put("/sp/{entity}")
    def sp_update(entity: str, request: Request, body: dict = Body(...)):
        return _write(entity, request, body, create=False)

    @app.post("/sp/{entity}")
    def sp_create(entity: str, request: Request, body: dict = Body(...)):
        return _write(entity, request, body, create=True)

    def _write(entity: str, request: Request, body: dict, create: bool):
        if entity not in SP_ENTITIES:
            raise HTTPException(404, f"Unknown entity {entity}")
        _, id_field, key, ctype = SP_ENTITIES[entity]
        pid = ads_auth(request)
        check_media(request, ctype, write=True)
        items = body.get(key)
        if not isinstance(items, list) or not items:
            raise HTTPException(400, f"Body must contain a non-empty '{key}' list")
        if len(items) > 1000:
            raise HTTPException(400, "At most 1000 items per request")
        success, errors = [], []
        with st.lock:
            for i, item in enumerate(items):
                try:
                    ent = (_create(entity, item, pid) if create else _update(entity, item, pid))
                    success.append({"index": i, id_field: getattr(ent, id_field),
                                    SUCCESS_KEY.get(entity, entity[:-1]): ent.to_api()})
                except ValueError as e:
                    errors.append({"index": i, "errors": [{"errorType": "INVALID_ARGUMENT",
                                                           "errorValue": {"message": str(e)}}]})
            st.world.touch()
        return JSONResponse({key: {"success": success, "error": errors}}, status_code=207,
                            media_type=f"application/vnd.{ctype}.v3+json")

    def _bid(v) -> float:
        v = float(v)
        if not 1.0 <= v <= 1000.0:
            raise ValueError("bid must be between 1.00 and 1000.00 INR")
        return round(v, 2)

    def _state(v) -> str:
        if v not in ("ENABLED", "PAUSED", "ARCHIVED"):
            raise ValueError(f"invalid state {v}")
        return v

    def _update(entity: str, item: dict, pid: int):
        attr, id_field, *_ = SP_ENTITIES[entity]
        ent = getattr(st.world, attr).get(str(item.get(id_field)))
        if ent is None or not owned(ent, pid):
            raise ValueError(f"{id_field} {item.get(id_field)} not found")
        if ent.state == "ARCHIVED":
            raise ValueError("archived entities cannot be changed")
        if "state" in item:
            ent.state = _state(item["state"])
        if entity == "campaigns":
            if "budget" in item:
                b = float(item["budget"].get("budget"))
                if not 50 <= b <= 2_000_000:
                    raise ValueError("daily budget must be between 50 and 2000000 INR")
                ent.budget = round(b, 2)
            if "name" in item:
                ent.name = str(item["name"])
            for pb in (item.get("dynamicBidding") or {}).get("placementBidding", []):
                pct = int(pb["percentage"])
                if not 0 <= pct <= 900:
                    raise ValueError("placement percentage must be 0 to 900")
                if pb["placement"] == "PLACEMENT_TOP":
                    ent.top_pct = pct
                elif pb["placement"] == "PLACEMENT_PRODUCT_PAGE":
                    ent.pp_pct = pct
        elif entity == "adGroups" and "defaultBid" in item:
            ent.defaultBid = _bid(item["defaultBid"])
        elif entity in ("keywords", "targets") and "bid" in item:
            ent.bid = _bid(item["bid"])
        return ent

    def _create(entity: str, item: dict, pid: int):
        from .world import (
            AdGroup,
            Campaign,
            Keyword,
            NegativeKeyword,
            NegativeTarget,
            ProductAd,
            Target,
        )
        w = st.world
        if entity == "campaigns":
            name = str(item.get("name", "")).strip()
            if not name or item.get("targetingType") != "MANUAL":
                raise ValueError("name and targetingType MANUAL are required")
            if any(c.name == name and c.profile_id == pid for c in w.campaigns.values()):
                raise ValueError("a campaign with this name already exists")
            b = float((item.get("budget") or {}).get("budget", 0))
            if not 50 <= b <= 2_000_000:
                raise ValueError("daily budget must be between 50 and 2000000 INR")
            ent = Campaign(w.new_id(), pid, name, "MANUAL", _state(item.get("state", "ENABLED")),
                           b, str(item.get("startDate") or st.market.now.date().isoformat()))
            w.campaigns[ent.campaignId] = ent
            return ent
        cid, agid = str(item.get("campaignId")), item.get("adGroupId")
        camp = w.campaigns.get(cid)
        if camp is None or camp.profile_id != pid:
            raise ValueError(f"campaignId {cid} not found")
        if agid is not None and (str(agid) not in w.ad_groups
                                 or w.ad_groups[str(agid)].campaignId != cid):
            raise ValueError(f"adGroupId {agid} not found in campaign {cid}")
        state = _state(item.get("state", "ENABLED"))
        text = str(item.get("keywordText", "")).strip().lower()
        if entity == "adGroups":
            name = str(item.get("name", "")).strip() or "Ad group"
            ent = AdGroup(w.new_id(), cid, name, state, _bid(item.get("defaultBid", 10)))
            w.ad_groups[ent.adGroupId] = ent
            return ent
        if entity == "productAds":
            sku = str(item.get("sku", ""))
            brand = next((b for b in w.brands.values() if b.profile_id == pid), None)
            prod = brand.products.get(sku) if brand else None
            if not agid or prod is None:
                raise ValueError("adGroupId and a sku of this seller are required")
            ent = ProductAd(w.new_id(), cid, str(agid), sku, prod.asin, state)
            w.product_ads[ent.adId] = ent
            return ent
        if entity == "keywords":
            if not agid or not text:
                raise ValueError("adGroupId and keywordText are required")
            mt = item.get("matchType")
            if mt not in ("EXACT", "PHRASE", "BROAD"):
                raise ValueError("matchType must be EXACT, PHRASE or BROAD")
            dup = [k for k in w.keywords.values() if k.adGroupId == str(agid)
                   and k.keywordText == text and k.matchType == mt and k.state != "ARCHIVED"]
            if dup:
                raise ValueError("duplicate keyword")
            ent = Keyword(w.new_id(), cid, str(agid), text, mt,
                          _bid(item.get("bid", w.ad_groups[str(agid)].defaultBid)), state)
            w.keywords[ent.keywordId] = ent
        elif entity == "negativeKeywords":
            mt = item.get("matchType")
            if mt not in ("NEGATIVE_EXACT", "NEGATIVE_PHRASE") or not text:
                raise ValueError("keywordText and matchType NEGATIVE_EXACT|NEGATIVE_PHRASE needed")
            ent = NegativeKeyword(w.new_id(), cid, str(agid) if agid else None, text, mt, state)
            w.negatives[ent.keywordId] = ent
        elif entity == "targets":
            expr = item.get("expression")
            if not agid or not expr or expr[0].get("type") != "ASIN_SAME_AS":
                raise ValueError("adGroupId and an ASIN_SAME_AS expression are required")
            ent = Target(w.new_id(), cid, str(agid), "MANUAL", expr,
                         _bid(item.get("bid", w.ad_groups[str(agid)].defaultBid)), state)
            w.targets[ent.targetId] = ent
        elif entity == "negativeTargets":
            expr = item.get("expression")
            if not agid or not expr or expr[0].get("type") not in ("ASIN_SAME_AS",
                                                                   "ASIN_BRAND_SAME_AS"):
                raise ValueError("adGroupId and an ASIN_SAME_AS or ASIN_BRAND_SAME_AS "
                                 "expression are required")
            val = str(expr[0].get("value", "")).upper()
            if any(n.adGroupId == str(agid) and n.state != "ARCHIVED"
                   and str(n.expression[0].get("value", "")).upper() == val
                   for n in w.negative_targets.values()):
                raise ValueError("duplicate negative target")
            ent = NegativeTarget(w.new_id(), cid, str(agid),
                                 [{"type": expr[0]["type"], "value": val}], state)
            w.negative_targets[ent.targetId] = ent
        else:
            raise ValueError(f"creating {entity} is not supported by the mock yet")
        return ent

    # ------------------------------------------------- bid recommendations
    # ------------------------------------------- Sponsored Brands and Display
    def _sbsd_owned(e, pid: int) -> bool:
        return st.market.sbsd.profile_of(e.campaignId) == pid

    def _num_bid(v) -> float:
        try:
            b = float(v)
        except (TypeError, ValueError):
            raise ValueError("bid must be a number") from None
        if not 1.0 <= b <= 5000:
            raise ValueError("bid out of range")
        return round(b, 2)

    @app.post("/sb/v4/campaigns/list")
    def sb_campaigns_list(request: Request, body: dict = Body(default={})):
        pid = ads_auth(request)
        mt = "application/vnd.sbcampaignresource.v4+json"
        if mt not in request.headers.get("accept", ""):
            raise HTTPException(415, f"Accept must be {mt}")
        with st.lock:
            items = [c for c in st.market.sbsd.sb_campaigns.values() if c.profile_id == pid]
        inc = (body.get("stateFilter") or {}).get("include")
        if inc:
            items = [c for c in items if c.state in inc]
        start = int(body.get("nextToken") or 0)
        size = min(int(body.get("maxResults") or 100), 100)
        out = {"campaigns": [c.to_api() for c in items[start:start + size]]}
        if start + size < len(items):
            out["nextToken"] = str(start + size)
        return JSONResponse(out, media_type=mt)

    @app.put("/sb/v4/campaigns")
    def sb_campaigns_update(request: Request, body: dict = Body(...)):
        pid = ads_auth(request)
        mt = "application/vnd.sbcampaignresource.v4+json"
        if mt not in request.headers.get("content-type", ""):
            raise HTTPException(415, f"Content-Type must be {mt}")
        ok, err = [], []
        with st.lock:
            for i, it in enumerate(body.get("campaigns") or []):
                c = st.market.sbsd.sb_campaigns.get(str(it.get("campaignId")))
                if c is None or c.profile_id != pid:
                    err.append({"index": i, "errors": [{"errorType": "entityNotFound"}]})
                    continue
                try:
                    if "budget" in it:
                        b = float(it["budget"])
                        if not 100 <= b <= 1_000_000:
                            raise ValueError("budget out of range")
                        c.budget = round(b, 2)
                    if "state" in it:
                        if it["state"] not in ("ENABLED", "PAUSED"):
                            raise ValueError("state must be ENABLED or PAUSED")
                        c.state = it["state"]
                except (TypeError, ValueError) as e:
                    err.append({"index": i, "errors": [{"errorType": "malformedRequest",
                                                        "message": str(e)}]})
                    continue
                ok.append({"index": i, "campaignId": c.campaignId, "campaign": c.to_api()})
        return JSONResponse({"campaigns": {"success": ok, "error": err}},
                            status_code=207, media_type=mt)

    def _v3_list(items, request):
        q = request.query_params
        for name, attr in (("campaignIdFilter", "campaignId"), ("adGroupIdFilter", "adGroupId"),
                           ("keywordIdFilter", "keywordId"), ("targetIdFilter", "targetId")):
            if q.get(name):
                want = set(q[name].split(","))
                items = [e for e in items if str(getattr(e, attr, "")) in want]
        if q.get("stateFilter"):
            want = set(q["stateFilter"].split(","))
            items = [e for e in items if e.state in want]
        start, count = int(q.get("startIndex", 0)), min(int(q.get("count", 5000)), 5000)
        return [e.to_api() for e in items[start:start + count]]

    def _v3_update(store: dict, id_field: str, body: list, pid: int, fields: tuple):
        out = []
        with st.lock:
            for it in body:
                eid = str(it.get(id_field))
                e = store.get(eid)
                if e is None or not _sbsd_owned(e, pid):
                    out.append({"code": "NOT_FOUND", id_field: it.get(id_field),
                                "description": "Not found"})
                    continue
                try:
                    if "bid" in it and "bid" in fields:
                        e.bid = _num_bid(it["bid"])
                    if "budget" in it and "budget" in fields:
                        e.budget = round(float(it["budget"]), 2)
                    if "state" in it:
                        if it["state"] not in ("enabled", "paused"):
                            raise ValueError("state must be enabled or paused")
                        e.state = it["state"]
                except ValueError as ex:
                    out.append({"code": "INVALID_ARGUMENT", id_field: int(eid),
                                "description": str(ex)})
                    continue
                out.append({"code": "SUCCESS", id_field: int(eid)})
        return JSONResponse(out, status_code=207)

    @app.get("/sb/keywords")
    def sb_keywords_list(request: Request):
        pid = ads_auth(request)
        x = st.market.sbsd
        with st.lock:
            items = [k for k in x.sb_keywords.values() if _sbsd_owned(k, pid)]
        return _v3_list(items, request)

    @app.put("/sb/keywords")
    def sb_keywords_update(request: Request, body: list = Body(...)):
        return _v3_update(st.market.sbsd.sb_keywords, "keywordId", body, ads_auth(request),
                          ("bid",))

    @app.get("/sd/campaigns")
    def sd_campaigns_list(request: Request):
        pid = ads_auth(request)
        with st.lock:
            items = [c for c in st.market.sbsd.sd_campaigns.values() if c.profile_id == pid]
        return _v3_list(items, request)

    @app.put("/sd/campaigns")
    def sd_campaigns_update(request: Request, body: list = Body(...)):
        return _v3_update(st.market.sbsd.sd_campaigns, "campaignId", body, ads_auth(request),
                          ("budget",))

    @app.get("/sd/targets")
    def sd_targets_list(request: Request):
        pid = ads_auth(request)
        with st.lock:
            items = [t for t in st.market.sbsd.sd_targets.values() if _sbsd_owned(t, pid)]
        return _v3_list(items, request)

    @app.put("/sd/targets")
    def sd_targets_update(request: Request, body: list = Body(...)):
        return _v3_update(st.market.sbsd.sd_targets, "targetId", body, ads_auth(request),
                          ("bid",))

    @app.post("/sp/targets/bid/recommendations")
    def bid_recommendations(request: Request, body: dict = Body(...)):
        """Theme-based bid recommendations (SP v3) for an existing ad group's targets."""
        pid = ads_auth(request)
        if "application/vnd.spthemebasedbidrecommendation.v4+json" not in request.headers.get(
                "content-type", ""):
            raise HTTPException(415, "Content-Type must be "
                                     "application/vnd.spthemebasedbidrecommendation.v4+json")
        w = st.world
        ag = w.ad_groups.get(str(body.get("adGroupId")))
        if ag is None or w.campaigns[ag.campaignId].profile_id != pid:
            raise HTTPException(400, "adGroupId not found")
        exprs = body.get("targetingExpressions") or []
        if not exprs or len(exprs) > 100:
            raise HTTPException(400, "1 to 100 targetingExpressions are required")
        skus = {a.sku for a in w.product_ads.values() if a.adGroupId == ag.adGroupId}
        qs = [q for q in w.queries if q.profile_id == pid and q.sku in skus]
        out = []
        for e in exprs:
            typ, val = e.get("type", ""), str(e.get("value", "")).lower()
            if typ.startswith("KEYWORD_"):
                words = set(val.split())
                match = [q for q in qs if q.kind != "pt" and (
                    q.text == val if typ.endswith("EXACT_MATCH") else
                    (f" {val} " in f" {q.text} " if typ.endswith("PHRASE_MATCH")
                     else words <= set(q.text.split())))]
            elif typ == "ASIN_SAME_AS":
                match = [q for q in w.queries if q.text.lower() == f"asin:{val}"]
            else:
                match = [q for q in qs if q.kind != "junk"]
            if not match:
                continue
            c = sum(q.comp_bid * q.daily_searches for q in match) / sum(
                q.daily_searches for q in match)
            out.append({"targetingExpression": e, "bidValues": [
                {"suggestedBid": round(c * f, 2)} for f in (0.8, 1.0, 1.3)]})
        return JSONResponse({"bidRecommendations": [{
            "theme": "CONVERSION_OPPORTUNITIES",
            "bidRecommendationsForTargetingExpressions": out}]},
            media_type="application/vnd.spthemebasedbidrecommendation.v4+json")

    # ------------------------------------------------------- Reporting v3
    @app.post("/reporting/reports")
    def create_report(request: Request, body: dict = Body(...)):
        pid = ads_auth(request)
        if "application/vnd.createasyncreportrequest.v3+json" not in request.headers.get(
                "content-type", ""):
            raise HTTPException(415, "Content-Type must be "
                                     "application/vnd.createasyncreportrequest.v3+json")
        cfg = body.get("configuration") or {}
        rtype, product = cfg.get("reportTypeId"), cfg.get("adProduct")
        sbsd = product in SBSD_REPORTS
        if sbsd:
            if rtype not in SBSD_REPORTS[product]:
                raise HTTPException(400, f"Unsupported adProduct/reportTypeId {rtype}")
            groups = SBSD_REPORTS[product][rtype]
        elif product != "SPONSORED_PRODUCTS" or rtype not in REPORT_TYPES:
            raise HTTPException(400, f"Unsupported adProduct/reportTypeId {rtype}")
        else:
            groups = REPORT_TYPES[rtype][0]
        group_by = cfg.get("groupBy") or []
        if not group_by or not set(group_by) <= groups:
            raise HTTPException(400, f"groupBy for {rtype} must be from {sorted(groups)}")
        try:
            start = date.fromisoformat(body["startDate"])
            end = date.fromisoformat(body["endDate"])
        except (KeyError, ValueError):
            raise HTTPException(400, "startDate and endDate (YYYY-MM-DD) are required") from None
        today = st.market.now.date()
        if end < start:
            raise HTTPException(400, "endDate is before startDate")
        if (end - start).days + 1 > MAX_REPORT_DAYS:
            raise HTTPException(400, f"Date range cannot exceed {MAX_REPORT_DAYS} days")
        if start < today - timedelta(days=RETENTION_DAYS):
            raise HTTPException(400, f"startDate is beyond the {RETENTION_DAYS}-day retention")
        if end > today:
            raise HTTPException(400, "endDate cannot be in the future")
        time_unit = cfg.get("timeUnit", "SUMMARY")
        if time_unit not in ("SUMMARY", "DAILY"):
            raise HTTPException(400, "timeUnit must be SUMMARY or DAILY")
        cols = cfg.get("columns") or []
        allowed = SBSD_COLUMNS if sbsd else set(REPORT_TYPES[rtype][1]) | set(
            METRIC_COLUMNS) | DERIVED | {"date", "startDate", "endDate"}
        bad = [c for c in cols if c not in allowed]
        if bad or not cols:
            raise HTTPException(400, f"Invalid columns: {bad or 'none given'}")
        if cfg.get("format", "GZIP_JSON") != "GZIP_JSON":
            raise HTTPException(400, "format must be GZIP_JSON")
        dup = next((r for r in st.reports.values() if r["profile_id"] == pid
                    and r["request"] == body and r["status"] != "FAILED"), None)
        if dup:  # Amazon answers 425 with the existing reportId for duplicate requests
            return _err(425, "DUPLICATE", f"The Request is a duplicate of : {dup['reportId']}")
        rid = str(uuid.uuid4())
        now = datetime.now(UTC).replace(tzinfo=None).isoformat() + "Z"
        st.reports[rid] = {"reportId": rid, "profile_id": pid, "request": body,
                           "status": "PENDING", "created": time.time(), "createdAt": now,
                           "sim_now": st.market.now, "payload": None}
        return {"reportId": rid, "status": "PENDING", "name": body.get("name"),
                "startDate": body["startDate"], "endDate": body["endDate"],
                "configuration": cfg, "createdAt": now, "updatedAt": now, "url": None,
                "fileSize": None, "failureReason": None}

    @app.get("/reporting/reports/{rid}")
    def get_report(rid: str, request: Request):
        pid = ads_auth(request)
        r = st.reports.get(rid)
        if r is None or r["profile_id"] != pid:
            raise HTTPException(404, "Report not found")
        elapsed = time.time() - r["created"]
        delay = st.config["report_delay_s"]
        if r["status"] == "PENDING" and elapsed >= delay / 2:
            r["status"] = "PROCESSING"
        if r["status"] == "PROCESSING" and elapsed >= delay:
            with st.lock:
                rows = _build_report(r)
            r["payload"] = gzip.compress(json.dumps(rows, default=str).encode())
            r["status"] = "COMPLETED"
        base = str(request.base_url).rstrip("/")
        done = r["status"] == "COMPLETED"
        return {"reportId": rid, "status": r["status"], "name": r["request"].get("name"),
                "startDate": r["request"]["startDate"], "endDate": r["request"]["endDate"],
                "configuration": r["request"]["configuration"], "createdAt": r["createdAt"],
                "url": f"{base}/_mock/reports/{rid}/download?sig={rid[:8]}" if done else None,
                "urlExpiresAt": (datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)).isoformat() + "Z"
                if done else None,
                "fileSize": len(r["payload"]) if done else None, "failureReason": None}

    @app.get("/_mock/reports/{rid}/download")
    def download(rid: str):
        """Stands in for the pre-signed S3 URL: no auth headers needed."""
        r = st.reports.get(rid)
        if r is None or r["payload"] is None:
            raise HTTPException(404, "Not found")
        return Response(r["payload"], media_type="application/json",
                        headers={"Content-Encoding": "identity",
                                 "Content-Type": "application/x-gzip"})

    def _build_sbsd_report(r: dict) -> list[dict]:
        body, cfg = r["request"], r["request"]["configuration"]
        x = st.market.sbsd
        product = "SB" if cfg["adProduct"] == "SPONSORED_BRANDS" else "SD"
        f = x.frame()
        if not len(f):
            return []
        start, end = pd.Timestamp(body["startDate"]), pd.Timestamp(body["endDate"])
        f = f[(f.profile_id == r["profile_id"]) & (f.ad_product == product)
              & (f.date >= start) & (f.date <= end)]
        keys = ["campaign_id"] + (["target_id"] if cfg["reportTypeId"].endswith("Targeting")
                                  else [])
        if cfg.get("timeUnit") == "DAILY":
            keys = ["date", *keys]
        g = f.groupby(keys, as_index=False)[["impressions", "clicks", "cost", "orders",
                                             "units", "sales", "ntb_orders",
                                             "ntb_sales"]].sum()
        out = []
        for row in g.to_dict("records"):
            cid = row["campaign_id"]
            camp = x.sb_campaigns.get(cid) or x.sd_campaigns.get(cid)
            tid = row.get("target_id")
            kw, tg = x.sb_keywords.get(tid), x.sd_targets.get(tid)
            rec = {"date": row["date"].strftime("%Y-%m-%d") if "date" in row else None,
                   "startDate": body["startDate"], "endDate": body["endDate"],
                   "campaignId": int(cid), "campaignName": camp.name,
                   "campaignStatus": camp.state.upper(), "campaignBudgetAmount": camp.budget,
                   "keywordId": int(tid) if kw else None,
                   "keywordText": kw.keywordText if kw else None,
                   "matchType": kw.matchType.upper() if kw else None,
                   "targetingId": int(tid) if tid else None,
                   "targetingExpression": json.dumps(tg.expression()) if tg else (
                       kw.keywordText if kw else None),
                   "targetingText": (f'asin="{tg.value}"' if tg and tg.kind == "asin" else
                                     "views=(exact-product lookback=30)" if tg else
                                     kw.keywordText if kw else None),
                   "impressions": int(row["impressions"]), "clicks": int(row["clicks"]),
                   "cost": round(float(row["cost"]), 2), "purchases": int(row["orders"]),
                   "sales": round(float(row["sales"]), 2), "unitsSold": int(row["units"]),
                   "newToBrandPurchases": int(row["ntb_orders"]),
                   "newToBrandSales": round(float(row["ntb_sales"]), 2),
                   "impressionsViews": int(row["impressions"] * 0.7)}
            out.append({c: rec.get(c) for c in cfg["columns"]})
        return out

    def _build_report(r: dict) -> list[dict]:
        if r["request"]["configuration"]["adProduct"] in SBSD_REPORTS:
            return _build_sbsd_report(r)
        w, body = st.world, r["request"]
        cfg = body["configuration"]
        rtype, cols = cfg["reportTypeId"], cfg["columns"]
        group_by = set(cfg["groupBy"])
        f = st.market.facts()
        start, end = pd.Timestamp(body["startDate"]), pd.Timestamp(body["endDate"])
        f = f[(f.profile_id == r["profile_id"]) & (f.date >= start) & (f.date <= end)]
        if rtype == "spCampaigns":
            keys = ["campaign_id"] + (["ad_group_id"] if "adGroup" in group_by else []) + (
                ["placement"] if "campaignPlacement" in group_by else [])
        elif rtype == "spTargeting":
            keys = ["campaign_id", "ad_group_id", "target_kind", "target_id"]
        elif rtype == "spSearchTerm":
            keys = ["campaign_id", "ad_group_id", "target_kind", "target_id", "query"]
        else:
            keys = ["campaign_id", "ad_group_id", "sku", "asin"]
        if cfg.get("timeUnit") == "DAILY":
            keys = ["date", *keys]
        g = f.groupby(keys, as_index=False)[["impressions", "clicks", "cost", "orders",
                                             "units", "sales", "tos_imps", "tos_avail"]].sum()
        if rtype == "spSearchTerm":  # product pages show as the ASIN, in lower case
            g["query"] = [x[5:].lower() if x.startswith("asin:") else x for x in g["query"]]
        out = []
        ads_by_ag = {(a.adGroupId, a.sku): a for a in w.product_ads.values()}
        for row in g.to_dict("records"):
            camp = w.campaigns[row["campaign_id"]]
            ag = w.ad_groups.get(row.get("ad_group_id"))
            ent = None
            if "target_id" in row:
                ent = (w.keywords.get(row["target_id"]) if row["target_kind"] == "KEYWORD"
                       else w.targets.get(row["target_id"]))
            rec = {
                "date": row["date"].strftime("%Y-%m-%d") if "date" in row else None,
                "startDate": body["startDate"], "endDate": body["endDate"],
                "campaignId": int(camp.campaignId), "campaignName": camp.name,
                "campaignStatus": camp.state, "campaignBudgetAmount": camp.budget,
                "campaignBudgetType": "DAILY_BUDGET", "campaignBudgetCurrencyCode": CURRENCY,
                "adGroupId": int(ag.adGroupId) if ag else None,
                "adGroupName": ag.name if ag else None,
                "placementClassification": PLACEMENT_NAMES.get(row.get("placement")),
                "keywordId": int(row["target_id"]) if "target_id" in row else None,
                "keyword": getattr(ent, "keywordText", None),
                "keywordType": None if ent is None else (
                    "KEYWORD" if row["target_kind"] == "KEYWORD" else "TARGETING_EXPRESSION"),
                "matchType": getattr(ent, "matchType", None) or (
                    "TARGETING_EXPRESSION" if ent is not None else None),
                "targeting": getattr(ent, "keywordText", None) or (
                    _expr_text(ent.expression) if ent is not None else None),
                "keywordBid": getattr(ent, "bid", None),
                "searchTerm": row.get("query"),
                "advertisedSku": row.get("sku"), "advertisedAsin": row.get("asin"),
                "purchasedAsin": row.get("asin"),
                "adId": int(ads_by_ag[(row["ad_group_id"], row["sku"])].adId)
                if "sku" in row and (row["ad_group_id"], row["sku"]) in ads_by_ag else None,
                "impressions": int(row["impressions"]), "clicks": int(row["clicks"]),
                "cost": round(float(row["cost"]), 2),
            }
            for c, src in METRIC_COLUMNS.items():
                if c not in ("impressions", "clicks", "cost"):
                    v = row[src]
                    rec[c] = round(float(v), 2) if src == "sales" else int(v)
            clicks, cost, sales = row["clicks"], row["cost"], row["sales"]
            rec["clickThroughRate"] = round(clicks / row["impressions"], 4) if row[
                "impressions"] else 0.0
            rec["costPerClick"] = round(cost / clicks, 2) if clicks else 0.0
            rec["acosClicks7d"] = round(100 * cost / sales, 2) if sales else None
            rec["roasClicks7d"] = round(sales / cost, 2) if cost else None
            rec["topOfSearchImpressionShare"] = (
                round(min(row["tos_imps"] / row["tos_avail"], 1.0), 4)
                if rtype == "spTargeting" and row["tos_avail"] > 0 else None)
            out.append({c: rec.get(c) for c in cols})
        if st.config["corrupt_reports"] and out:  # fault injection: malformed rows
            for i in range(0, len(out), 3):
                out[i] = {**out[i], "clicks": -5}
                out[i].pop("cost", None)
        return out

    def _expr_text(expr: list[dict]) -> str:
        e = expr[0]
        names = {"QUERY_HIGH_REL_MATCHES": "close-match", "QUERY_BROAD_REL_MATCHES":
                 "loose-match", "ASIN_SUBSTITUTE_RELATED": "substitutes",
                 "ASIN_ACCESSORY_RELATED": "complements"}
        return names.get(e["type"]) or f'asin="{e.get("value")}"'

    # ---------------------------------------------------- Marketing Stream
    DATASETS = {"sp-traffic", "sp-conversion", "budget-usage"}

    @app.post("/streams/subscriptions")
    def subscribe(request: Request, body: dict = Body(...)):
        pid = ads_auth(request)
        ds = body.get("dataSetId")
        if ds not in DATASETS:
            raise HTTPException(400, f"dataSetId must be one of {sorted(DATASETS)}")
        if not body.get("destinationArn"):
            raise HTTPException(400, "destinationArn is required")
        sid = f"amzn1.fead.cs1.{uuid.uuid4().hex}"
        st.market.subscriptions[sid] = {"subscriptionId": sid, "dataSetId": ds,
                                        "destinationArn": body["destinationArn"],
                                        "profile_id": pid, "status": "ACTIVE",
                                        "clientRequestToken": body.get("clientRequestToken")}
        return {"subscriptionId": sid, "clientRequestToken": body.get("clientRequestToken")}

    @app.get("/streams/subscriptions")
    def list_subscriptions(request: Request):
        pid = ads_auth(request)
        subs = [{k: v for k, v in s.items() if k != "profile_id"}
                for s in st.market.subscriptions.values() if s["profile_id"] == pid]
        return {"subscriptions": subs}

    @app.post("/_mock/stream/receive")
    def stream_receive(body: dict = Body(default={})):
        """SQS ReceiveMessage stand-in. Unacknowledged messages reappear after the timeout."""
        n = min(int(body.get("maxNumberOfMessages", 10)), 1000)
        vis = float(body.get("visibilityTimeout", 30))
        now = time.time()
        with st.lock:
            for h, (deadline, msg) in list(st.in_flight.items()):
                if deadline < now:
                    del st.in_flight[h]
                    st.market.stream_ready.insert(0, msg)
            batch, st.market.stream_ready = (st.market.stream_ready[:n],
                                             st.market.stream_ready[n:])
            out = []
            for msg in batch:
                h = uuid.uuid4().hex
                st.in_flight[h] = (now + vis, msg)
                out.append({"receiptHandle": h, "body": json.dumps(msg)})
        return {"messages": out}

    @app.post("/_mock/stream/delete")
    def stream_delete(body: dict = Body(...)):
        with st.lock:
            n = sum(1 for h in body.get("receiptHandles", []) if st.in_flight.pop(h, None))
        return {"deleted": n}

    # -------------------------------------------------- Selling Partner API
    def sp_auth(request: Request):
        tok = st.tokens.get(request.headers.get("x-amz-access-token", ""))
        if not tok or tok["kind"] != "sp":
            raise HTTPException(403, "Access to requested resource is denied.")
        if tok["expires"] < time.time():
            raise HTTPException(403, "The access token you provided has expired.")
        return tok["seller"]

    @app.get("/sales/v1/orderMetrics")
    def order_metrics(request: Request, marketplaceIds: str, interval: str,
                      granularity: str = "Day", asin: str | None = None,
                      sku: str | None = None):
        brand = sp_auth(request)
        if MARKETPLACE_ID not in marketplaceIds.split(","):
            raise HTTPException(400, "Unsupported marketplace")
        try:
            a, b = interval.split("--")
            start = datetime.fromisoformat(a).replace(tzinfo=None)
            end = datetime.fromisoformat(b).replace(tzinfo=None)
        except ValueError:
            raise HTTPException(400, "interval must be ISO8601 start--end") from None
        if granularity not in ("Hour", "Day", "Total"):
            raise HTTPException(400, "granularity must be Hour, Day or Total")
        s = st.market.sales()
        s = s[(s.profile_id == brand.profile_id) & (s.ts >= start) & (s.ts < end)]
        if asin:
            s = s[s.asin == asin]
        if sku:
            s = s[s.sku == sku]
        if granularity == "Hour":
            s = s[s.granularity == "HOUR"]
            key = s.ts
        elif granularity == "Day":
            key = s.date
        else:
            key = pd.Series(pd.Timestamp(start), index=s.index)
        g = s.groupby(key)[["units", "sales"]].sum()
        step = {"Hour": timedelta(hours=1), "Day": timedelta(days=1)}.get(granularity)
        out = []
        for t, row in g.iterrows():
            t_end = (t + step) if step else end
            out.append({"interval": f"{t:%Y-%m-%dT%H:%M}+05:30--{t_end:%Y-%m-%dT%H:%M}+05:30",
                        "unitCount": int(row.units), "orderItemCount": int(row.units),
                        "orderCount": int(row.units),
                        "averageUnitPrice": {"amount": round(row.sales / row.units, 2)
                                             if row.units else 0, "currencyCode": CURRENCY},
                        "totalSales": {"amount": round(float(row.sales), 2),
                                       "currencyCode": CURRENCY}})
        return {"payload": out}

    @app.get("/fba/inventory/v1/summaries")
    def inventory(request: Request, marketplaceIds: str, granularityType: str = "Marketplace",
                  granularityId: str = MARKETPLACE_ID, details: bool = False):
        brand = sp_auth(request)
        summaries = [{"asin": p.asin, "fnSku": f"X00{p.asin[-7:]}", "sellerSku": p.sku,
                      "productName": p.title, "condition": "NewItem",
                      "lastUpdatedTime": st.market.now.strftime("%Y-%m-%dT%H:%M:%S+05:30"),
                      "totalQuantity": max(p.stock, 0),
                      **({"inventoryDetails": {"fulfillableQuantity": max(p.stock, 0)}}
                         if details else {})}
                     for p in brand.products.values()]
        return {"payload": {"granularity": {"granularityType": granularityType,
                                            "granularityId": granularityId},
                            "inventorySummaries": summaries}}

    @app.get("/listings/2021-08-01/items/{seller_id}")
    def search_listings(request: Request, seller_id: str, marketplaceIds: str,
                        includedData: str = "summaries", pageSize: int = 10,
                        pageToken: str | None = None):
        brand = sp_auth(request)
        if seller_id != brand.seller_id:
            raise HTTPException(403, "Access to requested resource is denied.")
        if MARKETPLACE_ID not in marketplaceIds.split(","):
            raise HTTPException(400, "Unsupported marketplace")
        if not 1 <= pageSize <= 20:
            raise HTTPException(400, "pageSize must be between 1 and 20")
        inc = set(includedData.split(","))
        prods = sorted(brand.products.values(), key=lambda p: p.sku)
        start = int(pageToken or 0)
        page = prods[start:start + pageSize]
        items = []
        for p in page:
            issue = st.market.listing_issue(p.sku)
            it: dict = {"sku": p.sku}
            if "summaries" in inc:
                status = [] if issue == "listing_suppressed" else ["BUYABLE", "DISCOVERABLE"]
                if p.stock <= 0 and status:
                    status = ["DISCOVERABLE"]
                it["summaries"] = [{
                    "marketplaceId": MARKETPLACE_ID, "asin": p.asin, "productType": "PRODUCT",
                    "conditionType": "new_new", "status": status, "itemName": p.title,
                    "createdDate": "2024-01-01T00:00:00Z",
                    "lastUpdatedDate": st.market.now.strftime("%Y-%m-%dT%H:%M:%SZ")}]
            if "issues" in inc:
                it["issues"] = ([{
                    "code": "18027", "severity": "ERROR", "categories": ["INVALID_IMAGE"],
                    "message": "The main image does not meet image requirements, so the "
                               "listing is not shown to customers.",
                    "enforcements": {"actions": [{"action": "SEARCH_SUPPRESSED"}],
                                     "exemption": {"status": "NOT_EXEMPT"}},
                    "marketplaceIds": [MARKETPLACE_ID]}]
                    if issue == "listing_suppressed" else [])
            items.append(it)
        out = {"numberOfResults": len(prods), "items": items}
        if start + pageSize < len(prods):
            out["pagination"] = {"nextToken": str(start + pageSize)}
        return out

    @app.post("/batches/products/pricing/2022-05-01/items/competitiveSummary")
    def competitive_summary(request: Request, body: dict = Body(...)):
        sp_auth(request)
        reqs = body.get("requests") or []
        if not 1 <= len(reqs) <= 20:
            raise HTTPException(400, "requests must hold 1 to 20 items")
        by_asin = {p.asin: p for b in st.world.brands.values() for p in b.products.values()}
        out = []
        for r in reqs:
            p = by_asin.get(r.get("asin"))
            if p is None or r.get("marketplaceId") != MARKETPLACE_ID:
                out.append({"status": {"statusCode": 404}, "body": {"errors": [{
                    "code": "NOT_FOUND", "message": "Item not found"}]}})
                continue
            owner = next(b for b in st.world.brands.values() if p.sku in b.products)
            issue = st.market.listing_issue(p.sku)
            if issue == "listing_suppressed" or p.stock <= 0:
                featured = []
            else:
                winner = (owner.seller_id if issue != "buy_box_lost"
                          else "A2K7QX9RVM3TZB")
                price = p.price if winner == owner.seller_id else round(p.price * 0.93)
                featured = [{"buyingOptionType": "New", "segmentedFeaturedOffers": [{
                    "sellerId": winner, "condition": "New", "fulfillmentType": "AFN",
                    "listingPrice": {"amount": price, "currencyCode": CURRENCY},
                    "featuredOfferSegments": [{"customerMembership": m, "segmentDetails": {
                        "glanceViewWeightPercentage": w}} for m, w in (("PRIME", 70),
                                                                        ("NON_PRIME", 30))]}]}]
            out.append({"status": {"statusCode": 200}, "body": {
                "asin": p.asin, "marketplaceId": MARKETPLACE_ID,
                "featuredBuyingOptions": featured}})
        return {"responses": out}

    # ------------------------------------------------------ simulator admin
    # ------------------------------------------------- SP-API Reports (Brand Analytics)
    sp_reports: dict[str, dict] = {}

    @app.post("/reports/2021-06-30/reports")
    def sp_create_report(request: Request, body: dict = Body(...)):
        sp_auth(request)
        if body.get("reportType") != "GET_BRAND_ANALYTICS_SEARCH_QUERY_PERFORMANCE_REPORT":
            raise HTTPException(400, "Only the Search Query Performance report is mocked")
        opts = body.get("reportOptions") or {}
        asins = str(opts.get("asin", "")).split()
        if opts.get("reportPeriod") != "WEEK" or not asins or len(" ".join(asins)) > 200:
            raise HTTPException(400, "reportOptions need reportPeriod WEEK and up to 200 "
                                     "characters of space-separated ASINs")
        try:
            start = date.fromisoformat(str(body["dataStartTime"])[:10])
            end = date.fromisoformat(str(body["dataEndTime"])[:10])
        except (KeyError, ValueError):
            raise HTTPException(400, "dataStartTime and dataEndTime are required") from None
        if start.weekday() != 6 or end != start + timedelta(days=6):
            raise HTTPException(400, "A WEEK report runs Sunday to Saturday")
        if end >= st.market.now.date():
            raise HTTPException(400, "That week has not finished yet")
        rid = str(uuid.uuid4().int)[:11]
        with st.lock:
            data = st.market.search_query_performance(asins, start, end)
        sp_reports[rid] = {"spec": body, "data": data}
        return JSONResponse({"reportId": rid}, status_code=202)

    @app.get("/reports/2021-06-30/reports/{rid}")
    def sp_get_report(rid: str, request: Request):
        sp_auth(request)
        if rid not in sp_reports:
            raise HTTPException(404, "Report not found")
        return {"reportId": rid, "reportType": sp_reports[rid]["spec"]["reportType"],
                "processingStatus": "DONE", "reportDocumentId": f"amzn1.doc.{rid}"}

    @app.get("/reports/2021-06-30/documents/{doc}")
    def sp_get_document(doc: str, request: Request):
        sp_auth(request)
        rid = doc.removeprefix("amzn1.doc.")
        if rid not in sp_reports:
            raise HTTPException(404, "Document not found")
        base = str(request.base_url).rstrip("/")
        return {"reportDocumentId": doc, "url": f"{base}/_mock/spdocs/{rid}"}

    @app.get("/_mock/spdocs/{rid}")
    def sp_download(rid: str):
        r = sp_reports.get(rid)
        if r is None:
            raise HTTPException(404, "Document not found")
        return {"reportSpecification": {"reportType": r["spec"]["reportType"],
                                        "reportOptions": r["spec"]["reportOptions"]},
                "dataByAsin": r["data"]}

    # ------------------------------------------------ Customer Feedback API
    @app.get("/customerFeedback/2024-06-01/items/{asin}/reviews/topics")
    def review_topics(asin: str, request: Request, marketplaceId: str,
                      sortBy: str = "MENTIONS"):
        sp_auth(request)
        with st.lock:
            r = st.market.review_topics(asin)

        def topic(name, pct, impact):
            return {"topic": name, "metrics": {
                "numberOfMentions": int(pct * 10), "occurrencePercentage": pct,
                "starRatingImpact": impact}, "reviewSnippets": []}
        key = (lambda x: -x[1]) if sortBy == "MENTIONS" else (lambda x: x[2])
        return {"asin": asin, "marketplaceId": marketplaceId,
                "dateRange": {"startDate": r["week"]},
                "topics": {"positiveTopics": [topic(*x) for x in sorted(r["positive"], key=key)],
                           "negativeTopics": [topic(*x) for x in sorted(r["negative"],
                                                                         key=key)]}}

    @app.get("/_mock/state")
    def state():
        m = st.market
        return {"simNow": m.now.isoformat(), "simStart": SIM_START.isoformat(),
                "historyDays": st.history_days, "config": st.config,
                "scenarios": {k: {"name": v.name, "params": v.params,
                                  "start": v.start and v.start.isoformat(),
                                  "end": v.end and v.end.isoformat()}
                              for k, v in m.scenarios.items()},
                "streamReady": len(m.stream_ready), "streamPending": len(m.stream_pending),
                "plantedProblems": PLANTED_PROBLEMS,
                "event": (e.name if (e := m.event_on(m.now.date())) else None)}

    @app.post("/_mock/clock/advance")
    def advance(body: dict = Body(default={})):
        hours = int(body.get("hours", 1))
        if not 1 <= hours <= 24 * 60:
            raise HTTPException(400, "hours must be 1..1440")
        with st.lock:
            rows = st.market.advance(hours)
        return {"simNow": st.market.now.isoformat(), "factRows": rows}

    @app.post("/_mock/scenarios")
    def scenario(body: dict = Body(...)):
        name = body.get("name")
        if name not in ("cvr_crash", "bid_war", "stock_out", "impressions_drop", "sale_event",
                        "buy_box_lost", "listing_suppressed"):
            raise HTTPException(400, "unknown scenario")
        sid = body.get("id") or f"{name}-{len(st.market.scenarios) + 1}"
        start = body.get("start")
        end = body.get("end")
        with st.lock:
            st.market.scenarios[sid] = Scenario(
                name, body.get("params") or {},
                datetime.fromisoformat(start) if start else st.market.now,
                datetime.fromisoformat(end) if end else None)
        return {"id": sid}

    @app.delete("/_mock/scenarios/{sid}")
    def end_scenario(sid: str):
        with st.lock:
            sc = st.market.scenarios.pop(sid, None)
            if sc and sc.name == "stock_out":
                p = st.world.product(sc.params["sku"])
                p.restock_paused = False
                p.stock += p.restock_qty
        return {"removed": sc is not None}

    @app.post("/_mock/config")
    def set_config(body: dict = Body(...)):
        for k in st.config:
            if k in body:
                st.config[k] = body[k]
        st.market.stream_paused = bool(st.config["stream_paused"])
        return st.config

    @app.get("/_mock/history")
    def history(profileId: int, startDate: str, endDate: str):
        """Simulator-only backfill: daily facts older than Amazon's 95-day report retention.

        Stands in for 'AdPilot has been storing this account's pulls for two years', so
        the demo has multi-year history. Never available from the real API.
        """
        f = st.market.facts()
        f = f[(f.profile_id == profileId) & (f.date >= pd.Timestamp(startDate))
              & (f.date <= pd.Timestamp(endDate))]
        g = f.groupby(["date", "campaign_id", "ad_group_id", "target_kind", "target_id",
                       "query", "sku", "asin", "placement"], as_index=False)[
            ["impressions", "clicks", "cost", "orders", "units", "sales", "tos_imps",
             "tos_avail"]].sum()
        g["date"] = g["date"].dt.strftime("%Y-%m-%d")
        return Response(gzip.compress(g.to_json(orient="records").encode()),
                        media_type="application/x-gzip")

    return app


def from_env() -> FastAPI:
    return create_app(
        seed=int(os.getenv("MOCK_SEED", "7")),
        history_days=int(os.getenv("MOCK_HISTORY_DAYS", "730")),
        error_rate=float(os.getenv("MOCK_ERROR_RATE", "0.01")),
        throttle_rps=float(os.getenv("MOCK_THROTTLE_RPS", "10")) or None,
        report_delay_s=float(os.getenv("MOCK_REPORT_DELAY_S", "5")),
    )

