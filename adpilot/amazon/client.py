"""The one module through which AdPilot talks to Amazon.

It speaks the real Amazon Ads API (Login with Amazon, profiles, Sponsored Products
v3, Reporting v3, Marketing Stream subscriptions) and a minimal Selling Partner API
(sales and inventory). Whether it reaches the mock or Amazon is configuration only.

Built for an unreliable, rate-limited API:
* access tokens are refreshed before they expire and once more on a 401,
* 429 and 5xx responses are retried with exponential backoff, honouring Retry-After,
* list calls follow nextToken pagination,
* v3 writes return 207 Multi-Status; per-item errors are surfaced, not swallowed.
"""
from __future__ import annotations

import gzip
import json
import logging
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import httpx

from adpilot.config import Settings, get_settings

log = logging.getLogger(__name__)

LWA_PATH = "/auth/o2/token"  # real LWA lives at https://api.amazon.com/auth/o2/token
REAL_LWA_URL = "https://api.amazon.com/auth/o2/token"
REAL_SP_API_EU = "https://sellingpartnerapi-eu.amazon.com"

ENTITY = {
    # entity path: (media type entity, response key)
    "campaigns": ("spCampaign", "campaigns"),
    "adGroups": ("spAdGroup", "adGroups"),
    "keywords": ("spKeyword", "keywords"),
    "targets": ("spTargetingClause", "targetingClauses"),
    "negativeKeywords": ("spNegativeKeyword", "negativeKeywords"),
    "negativeTargets": ("spNegativeTargetingClause", "negativeTargetingClauses"),
    "productAds": ("spProductAd", "productAds"),
}


class ReadOnlyError(RuntimeError):
    """A write was attempted while writes to Amazon are switched off."""


class AmazonAPIError(RuntimeError):
    def __init__(self, status: int, body: str, request_id: str | None = None):
        super().__init__(f"Amazon API error {status}: {body[:300]}")
        self.status, self.body, self.request_id = status, body, request_id


@dataclass
class WriteResult:
    success: list[dict]
    errors: list[dict]
    request_id: str | None

    @property
    def ok(self) -> bool:
        return not self.errors


class _Token:
    def __init__(self):
        self.value: str | None = None
        self.expires_at = 0.0

    def valid(self) -> bool:
        return bool(self.value) and time.time() < self.expires_at - 60


class AmazonAdsClient:
    def __init__(self, settings: Settings | None = None, http: httpx.Client | None = None,
                 max_retries: int = 5, backoff_s: float = 0.5,
                 report_poll_s: float = 2.0, report_timeout_s: float = 900):
        self.s = settings or get_settings()
        self.http = http or httpx.Client(base_url=self.s.amazon_base_url, timeout=60)
        self.max_retries, self.backoff_s = max_retries, backoff_s
        self.report_poll_s, self.report_timeout_s = report_poll_s, report_timeout_s
        self._ads_token = _Token()
        self._sp_tokens: dict[str, _Token] = {}
        self.calls = 0  # for tests and health metrics
        self.retries = 0

    # ------------------------------------------------------------------ auth
    def _lwa_url(self) -> str:
        return REAL_LWA_URL if self.s.amazon_mode == "real" else LWA_PATH

    def _refresh(self, tok: _Token, refresh_token: str, sp: bool = False):
        cid, secret = self.s.amazon_client_id, self.s.amazon_client_secret
        if sp and self.s.amazon_sp_client_id:
            cid, secret = self.s.amazon_sp_client_id, self.s.amazon_sp_client_secret
        r = self.http.post(self._lwa_url(), data={
            "grant_type": "refresh_token", "refresh_token": refresh_token,
            "client_id": cid, "client_secret": secret.get_secret_value()})
        if r.status_code != 200:
            raise AmazonAPIError(r.status_code, r.text)
        body = r.json()
        tok.value = body["access_token"]
        tok.expires_at = time.time() + int(body.get("expires_in", 3600))

    def _ads_headers(self, profile_id: int | None) -> dict:
        if not self._ads_token.valid():
            self._refresh(self._ads_token, self.s.amazon_refresh_token.get_secret_value())
        h = {"Authorization": f"Bearer {self._ads_token.value}",
             "Amazon-Advertising-API-ClientId": self.s.amazon_client_id}
        if profile_id is not None:
            h["Amazon-Advertising-API-Scope"] = str(profile_id)
        return h

    # --------------------------------------------------------------- request
    def _request(self, method: str, path: str, profile_id: int | None = None,
                 headers: dict | None = None, sp_refresh_token: str | None = None,
                 **kw) -> httpx.Response:
        attempt, reauthed = 0, False
        while True:
            if sp_refresh_token:
                tok = self._sp_tokens.setdefault(sp_refresh_token, _Token())
                if not tok.valid():
                    self._refresh(tok, sp_refresh_token, sp=True)
                h = {"x-amz-access-token": tok.value}
            else:
                h = self._ads_headers(profile_id)
            h.update(headers or {})
            self.calls += 1
            try:
                r = self.http.request(method, path, headers=h, **kw)
            except httpx.TransportError as e:
                r = None
                err: Exception | None = e
            else:
                err = None
            if r is not None and r.status_code in (401, 403) and not reauthed:
                # token revoked or expired early: refresh once and retry
                reauthed = True
                if sp_refresh_token:
                    self._sp_tokens[sp_refresh_token] = _Token()
                else:
                    self._ads_token = _Token()
                continue
            retryable = err is not None or r.status_code == 429 or r.status_code >= 500
            if not retryable:
                if r.status_code >= 400:
                    raise AmazonAPIError(r.status_code, r.text,
                                         r.headers.get("x-amz-request-id"))
                return r
            if attempt >= self.max_retries:
                if err:
                    raise err
                raise AmazonAPIError(r.status_code, r.text, r.headers.get("x-amz-request-id"))
            wait = self.backoff_s * 2 ** attempt
            if r is not None and r.headers.get("retry-after"):
                wait = max(wait, float(r.headers["retry-after"]))
            log.info("retrying %s %s after %s (attempt %d)", method, path,
                     err or r.status_code, attempt + 1)
            self.retries += 1
            attempt += 1
            time.sleep(wait)

    # -------------------------------------------------------------- profiles
    def list_profiles(self) -> list[dict]:
        out = self._request("GET", "/v2/profiles").json()
        if self.s.amazon_profile_ids:
            keep = set(self.s.amazon_profile_ids)
            out = [p for p in out if int(p["profileId"]) in keep]
        return out

    # -------------------------------------------------- Sponsored Products v3
    def list_entities(self, profile_id: int, entity: str, filters: dict | None = None,
                      page_size: int = 500) -> list[dict]:
        return list(self.iter_entities(profile_id, entity, filters, page_size))

    def iter_entities(self, profile_id: int, entity: str, filters: dict | None = None,
                      page_size: int = 500) -> Iterator[dict]:
        media, key = ENTITY[entity]
        mt = f"application/vnd.{media}.v3+json"
        body = {**(filters or {}), "maxResults": page_size}
        while True:
            r = self._request("POST", f"/sp/{entity}/list", profile_id,
                              headers={"Content-Type": mt, "Accept": mt}, json=body)
            data = r.json()
            yield from data.get(key, [])
            if not data.get("nextToken"):
                return
            body["nextToken"] = data["nextToken"]

    def _write(self, method: str, profile_id: int, entity: str, items: list[dict]) -> WriteResult:
        if not self.s.writes_allowed:  # second lock, after the executor's own check
            raise ReadOnlyError("writes to Amazon are switched off (ADPILOT_AMAZON_WRITES)")
        media, key = ENTITY[entity]
        mt = f"application/vnd.{media}.v3+json"
        success, errors, rid = [], [], None
        for i in range(0, len(items), 1000):
            chunk = items[i:i + 1000]
            r = self._request(method, f"/sp/{entity}", profile_id,
                              headers={"Content-Type": mt, "Accept": mt}, json={key: chunk})
            rid = r.headers.get("x-amz-request-id") or rid
            res = r.json()[key]
            success += [{**s, "index": s["index"] + i} for s in res.get("success", [])]
            errors += [{**e, "index": e["index"] + i} for e in res.get("error", [])]
        return WriteResult(success, errors, rid)

    def update_entities(self, profile_id: int, entity: str, items: list[dict]) -> WriteResult:
        return self._write("PUT", profile_id, entity, items)

    def create_entities(self, profile_id: int, entity: str, items: list[dict]) -> WriteResult:
        return self._write("POST", profile_id, entity, items)

    # convenience wrappers
    def list_campaigns(self, profile_id: int, states=("ENABLED", "PAUSED")) -> list[dict]:
        return self.list_entities(profile_id, "campaigns",
                                  {"stateFilter": {"include": list(states)}})

    def update_keyword_bids(self, profile_id: int, bids: dict[str, float]) -> WriteResult:
        return self.update_entities(profile_id, "keywords",
                                    [{"keywordId": k, "bid": round(v, 2)} for k, v in bids.items()])

    def bid_recommendations(self, profile_id: int, campaign_id: str, ad_group_id: str,
                            expressions: list[dict]) -> list[dict]:
        """Amazon's suggested bids (low, median, high) for targets in an ad group."""
        mt = "application/vnd.spthemebasedbidrecommendation.v4+json"
        out = []
        for i in range(0, len(expressions), 100):
            r = self._request("POST", "/sp/targets/bid/recommendations", profile_id, headers={
                "Content-Type": mt, "Accept": mt}, json={
                "campaignId": campaign_id, "adGroupId": ad_group_id,
                "recommendationType": "BIDS_FOR_EXISTING_AD_GROUP",
                "targetingExpressions": expressions[i:i + 100]})
            for theme in r.json().get("bidRecommendations", []):
                out += theme.get("bidRecommendationsForTargetingExpressions", [])
        return out

    # ------------------------------------------- Sponsored Brands and Display
    # SB campaigns are on v4 (JSON body, upper-case states); SB keywords and everything SD
    # are on the older v3 shape (query-string filters, arrays, lower-case states).
    SB_V4 = "application/vnd.sbcampaignresource.v4+json"

    def sb_campaigns(self, profile_id: int) -> list[dict]:
        out, body = [], {"stateFilter": {"include": ["ENABLED", "PAUSED"]}, "maxResults": 100}
        while True:
            r = self._request("POST", "/sb/v4/campaigns/list", profile_id, headers={
                "Content-Type": self.SB_V4, "Accept": self.SB_V4}, json=body).json()
            out += r.get("campaigns", [])
            if not r.get("nextToken"):
                return out
            body["nextToken"] = r["nextToken"]

    def _v3_list(self, profile_id: int, path: str) -> list[dict]:
        out, start = [], 0
        while True:
            page = self._request("GET", path, profile_id, params={
                "stateFilter": "enabled,paused", "startIndex": start, "count": 5000}).json()
            out += page
            if len(page) < 5000:
                return out
            start += 5000

    def sb_keywords(self, profile_id: int) -> list[dict]:
        return self._v3_list(profile_id, "/sb/keywords")

    def sd_campaigns(self, profile_id: int) -> list[dict]:
        return self._v3_list(profile_id, "/sd/campaigns")

    def sd_targets(self, profile_id: int) -> list[dict]:
        return self._v3_list(profile_id, "/sd/targets")

    def update_sb_campaigns(self, profile_id: int, items: list[dict]) -> WriteResult:
        if not self.s.writes_allowed:
            raise ReadOnlyError("writes to Amazon are switched off (ADPILOT_AMAZON_WRITES)")
        r = self._request("PUT", "/sb/v4/campaigns", profile_id, headers={
            "Content-Type": self.SB_V4, "Accept": self.SB_V4}, json={"campaigns": items})
        res = r.json()["campaigns"]
        return WriteResult(res.get("success", []), res.get("error", []),
                           r.headers.get("x-amz-request-id"))

    def update_v3(self, profile_id: int, path: str, items: list[dict]) -> WriteResult:
        """PUT /sb/keywords, /sd/campaigns or /sd/targets: one result per item."""
        if not self.s.writes_allowed:
            raise ReadOnlyError("writes to Amazon are switched off (ADPILOT_AMAZON_WRITES)")
        r = self._request("PUT", path, profile_id, json=items)
        ok, err = [], []
        for i, x in enumerate(r.json()):
            (ok if x.get("code") == "SUCCESS" else err).append({**x, "index": i})
        return WriteResult(ok, err, r.headers.get("x-amz-request-id"))

    # ------------------------------------------------------------ Reporting v3
    def request_report(self, profile_id: int, report_type: str, start: date, end: date,
                       columns: list[str], group_by: list[str], time_unit: str = "DAILY",
                       name: str | None = None, ad_product: str = "SPONSORED_PRODUCTS") -> str:
        body = {
            "name": name or f"adpilot {report_type} {start}..{end}",
            "startDate": start.isoformat(), "endDate": end.isoformat(),
            "configuration": {"adProduct": ad_product, "groupBy": group_by,
                              "columns": columns, "reportTypeId": report_type,
                              "timeUnit": time_unit, "format": "GZIP_JSON"},
        }
        try:
            r = self._request("POST", "/reporting/reports", profile_id, headers={
                "Content-Type": "application/vnd.createasyncreportrequest.v3+json"}, json=body)
        except AmazonAPIError as e:
            if e.status == 425 and "duplicate of" in e.body:  # reuse the existing report
                return e.body.rsplit(":", 1)[1].strip().strip('"}').strip()
            raise
        return r.json()["reportId"]

    def report_status(self, profile_id: int, report_id: str) -> dict:
        return self._request("GET", f"/reporting/reports/{report_id}", profile_id).json()

    def wait_report(self, profile_id: int, report_id: str) -> list[dict]:
        deadline = time.time() + self.report_timeout_s
        while True:
            st = self.report_status(profile_id, report_id)
            if st["status"] == "COMPLETED":
                return self.download(st["url"])
            if st["status"] == "FAILED":
                raise AmazonAPIError(500, f"report failed: {st.get('failureReason')}")
            if time.time() > deadline:
                raise TimeoutError(f"report {report_id} not ready after {self.report_timeout_s}s")
            time.sleep(self.report_poll_s)

    def download(self, url: str) -> list[dict]:
        # pre-signed URL: no Amazon auth headers
        r = self.http.get(url) if url.startswith("/") or self.s.amazon_base_url in url else (
            httpx.get(url, timeout=120))
        r.raise_for_status()
        data = r.content
        if data[:2] == b"\x1f\x8b":
            data = gzip.decompress(data)
        return json.loads(data)

    def get_report(self, profile_id: int, report_type: str, start: date, end: date,
                   columns: list[str], group_by: list[str], time_unit: str = "DAILY",
                   ad_product: str = "SPONSORED_PRODUCTS"):
        rid = self.request_report(profile_id, report_type, start, end, columns, group_by,
                                  time_unit, ad_product=ad_product)
        return self.wait_report(profile_id, rid)

    # -------------------------------------------------------- Marketing Stream
    def subscribe_stream(self, profile_id: int, dataset: str, destination: str) -> str:
        r = self._request("POST", "/streams/subscriptions", profile_id, json={
            "dataSetId": dataset, "destinationArn": destination,
            "clientRequestToken": f"adpilot-{profile_id}-{dataset}"})
        return r.json()["subscriptionId"]

    def list_stream_subscriptions(self, profile_id: int) -> list[dict]:
        return self._request("GET", "/streams/subscriptions", profile_id).json()[
            "subscriptions"]

    # ---------------------------------------------------- Selling Partner API
    def _sp_base(self) -> str:
        return "" if self.s.amazon_mode == "mock" else REAL_SP_API_EU

    def order_metrics(self, sp_refresh_token: str, start: datetime, end: datetime,
                      granularity: str = "Day", sku: str | None = None) -> list[dict]:
        params = {"marketplaceIds": "A21TJRUUN4KGV", "granularity": granularity,
                  "interval": f"{start:%Y-%m-%dT%H:%M:%S}+05:30--{end:%Y-%m-%dT%H:%M:%S}+05:30"}
        if sku:
            params["sku"] = sku
        r = self._request("GET", f"{self._sp_base()}/sales/v1/orderMetrics",
                          sp_refresh_token=sp_refresh_token, params=params)
        return r.json()["payload"]

    def inventory(self, sp_refresh_token: str) -> list[dict]:
        r = self._request("GET", f"{self._sp_base()}/fba/inventory/v1/summaries",
                          sp_refresh_token=sp_refresh_token,
                          params={"marketplaceIds": "A21TJRUUN4KGV", "details": "true",
                                  "granularityType": "Marketplace",
                                  "granularityId": "A21TJRUUN4KGV"})
        return r.json()["payload"]["inventorySummaries"]

    def listings(self, sp_refresh_token: str, seller_id: str) -> list[dict]:
        """searchListingsItems: every listing's status (BUYABLE etc.) and issues."""
        out, token = [], None
        while True:
            params = {"marketplaceIds": "A21TJRUUN4KGV", "includedData": "summaries,issues",
                      "pageSize": 20}
            if token:
                params["pageToken"] = token
            r = self._request("GET", f"{self._sp_base()}/listings/2021-08-01/items/{seller_id}",
                              sp_refresh_token=sp_refresh_token, params=params).json()
            out += r.get("items", [])
            token = (r.get("pagination") or {}).get("nextToken")
            if not token:
                return out

    def search_query_performance(self, sp_refresh_token: str, asins: list[str],
                                 week_start: date, poll_s: float = 15,
                                 max_polls: int = 40) -> list[dict]:
        """Brand Analytics Search Query Performance for one Sunday-Saturday week
        (createReport, poll, getReportDocument, download). Needs the Brand Analytics role.
        ASINs go in batches that fit Amazon's 200-character limit."""
        out = []
        batches, cur = [], []
        for a in asins:
            if len(" ".join([*cur, a])) > 200:
                batches.append(cur)
                cur = []
            cur.append(a)
        if cur:
            batches.append(cur)
        base = f"{self._sp_base()}/reports/2021-06-30"
        for batch in batches:
            body = {"reportType": "GET_BRAND_ANALYTICS_SEARCH_QUERY_PERFORMANCE_REPORT",
                    "marketplaceIds": ["A21TJRUUN4KGV"],
                    "dataStartTime": week_start.isoformat(),
                    "dataEndTime": (week_start + timedelta(days=6)).isoformat(),
                    "reportOptions": {"reportPeriod": "WEEK", "asin": " ".join(batch)}}
            rid = self._request("POST", f"{base}/reports", sp_refresh_token=sp_refresh_token,
                                json=body).json()["reportId"]
            for _ in range(max_polls):
                st = self._request("GET", f"{base}/reports/{rid}",
                                   sp_refresh_token=sp_refresh_token).json()
                if st["processingStatus"] in ("DONE", "CANCELLED", "FATAL"):
                    break
                time.sleep(poll_s)
            if st["processingStatus"] != "DONE":
                continue  # CANCELLED = no data for that week; FATAL = nothing to download
            doc = self._request("GET", f"{base}/documents/{st['reportDocumentId']}",
                                sp_refresh_token=sp_refresh_token).json()
            raw = self.http.get(doc["url"]).content
            if doc.get("compressionAlgorithm") == "GZIP":
                raw = gzip.decompress(raw)
            out += json.loads(raw).get("dataByAsin", [])
        return out

    def featured_offers(self, sp_refresh_token: str, asins: list[str]) -> dict[str, dict]:
        """getCompetitiveSummary (batches of 20): who holds the featured offer (Buy Box)
        for each ASIN. Returns {asin: {"seller_id", "price"}} with None when nobody does."""
        out: dict[str, dict] = {}
        for i in range(0, len(asins), 20):
            body = {"requests": [{
                "asin": a, "marketplaceId": "A21TJRUUN4KGV", "method": "GET",
                "uri": "/products/pricing/2022-05-01/items/competitiveSummary",
                "includedData": ["featuredBuyingOptions"]} for a in asins[i:i + 20]]}
            r = self._request(
                "POST", f"{self._sp_base()}/batches/products/pricing/2022-05-01/items/"
                "competitiveSummary", sp_refresh_token=sp_refresh_token, json=body).json()
            for req, res in zip(body["requests"], r.get("responses", [])):
                if (res.get("status") or {}).get("statusCode") != 200:
                    continue
                offer = None
                for opt in res["body"].get("featuredBuyingOptions", []):
                    if opt.get("buyingOptionType") == "New" and opt.get(
                            "segmentedFeaturedOffers"):
                        f = opt["segmentedFeaturedOffers"][0]
                        offer = {"seller_id": f.get("sellerId"),
                                 "price": (f.get("listingPrice") or {}).get("amount")}
                        break
                out[req["asin"]] = offer
        return out

    def review_topics(self, sp_refresh_token: str, asin: str, marketplace_id: str
                      ) -> dict:
        """Customer Feedback API getItemReviewTopics: the most mentioned positive and
        negative review topics for an ASIN (weekly data; not offered for Amazon.in)."""
        return self._request(
            "GET", f"{self._sp_base()}/customerFeedback/2024-06-01/items/{asin}/reviews/topics",
            sp_refresh_token=sp_refresh_token,
            params={"marketplaceId": marketplace_id, "sortBy": "MENTIONS"}).json()


class SqsStreamConsumer:
    """Reads Marketing Stream from the Amazon SQS queue the subscriptions deliver to.

    Needs ``boto3`` and AWS credentials for the queue (the usual AWS environment
    variables or profile). The first message for each subscription is a confirmation;
    it is confirmed by opening its SubscribeURL, as Amazon's guide says."""

    def __init__(self, queue_url: str, region: str, sqs=None, http: httpx.Client | None = None):
        if sqs is None:
            import boto3
            sqs = boto3.client("sqs", region_name=region)
        self.sqs, self.queue_url = sqs, queue_url
        self.http = http or httpx.Client(timeout=30)
        self.confirmed = 0

    def receive(self, max_messages: int = 500, visibility_s: float = 60) -> list[tuple[str, dict]]:
        out: list[tuple[str, dict]] = []
        while len(out) < max_messages:
            r = self.sqs.receive_message(QueueUrl=self.queue_url, MaxNumberOfMessages=10,
                                         VisibilityTimeout=int(visibility_s),
                                         WaitTimeSeconds=1 if not out else 0)
            msgs = r.get("Messages", [])
            if not msgs:
                break
            for m in msgs:
                raw = json.loads(m["Body"])
                inner = json.loads(raw["Message"]) if raw.get("Type") == "Notification" \
                    else raw
                if inner.get("Type") == "SubscriptionConfirmation" or \
                        raw.get("Type") == "SubscriptionConfirmation":
                    url = inner.get("SubscribeURL") or raw.get("SubscribeURL")
                    if url and url.startswith("https://"):
                        self.http.get(url).raise_for_status()
                        self.confirmed += 1
                    self.ack([m["ReceiptHandle"]])
                    continue
                out.append((m["ReceiptHandle"], inner))
        return out

    def ack(self, handles: list[str]) -> int:
        n = 0
        for i in range(0, len(handles), 10):
            batch = [{"Id": str(j), "ReceiptHandle": h} for j, h in enumerate(handles[i:i + 10])]
            r = self.sqs.delete_message_batch(QueueUrl=self.queue_url, Entries=batch)
            n += len(r.get("Successful", []))
        return n


class StreamConsumer:
    """Reads Marketing Stream messages from the mock's queue (``SqsStreamConsumer`` for
    the real API)."""

    def __init__(self, http: httpx.Client):
        self.http = http

    def receive(self, max_messages: int = 500, visibility_s: float = 60) -> list[tuple[str, dict]]:
        r = self.http.post("/_mock/stream/receive", json={
            "maxNumberOfMessages": max_messages, "visibilityTimeout": visibility_s})
        r.raise_for_status()
        return [(m["receiptHandle"], json.loads(m["body"])) for m in r.json()["messages"]]

    def ack(self, handles: list[str]) -> int:
        if not handles:
            return 0
        r = self.http.post("/_mock/stream/delete", json={"receiptHandles": handles})
        r.raise_for_status()
        return r.json()["deleted"]
