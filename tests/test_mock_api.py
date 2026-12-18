"""Step A2 check: AdPilot's API client against the mock Amazon Ads API.

The plan's check: the client lists campaigns, pulls a search-term report and changes
a bid against the mock, and the bid change shows up in later performance.
"""
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from adpilot.amazon.client import AmazonAdsClient, AmazonAPIError, StreamConsumer
from adpilot.config import Settings
from adpilot.mock_amazon.app import create_app

BASE = "http://testserver"
SIM_TODAY = date(2026, 12, 18)
VOLTRA = 3_100_000_001
KELVORA = 3_100_000_002


def make(**kw):
    app = create_app(history_days=kw.pop("history_days", 100), **kw)
    http = TestClient(app, base_url=BASE)
    client = AmazonAdsClient(Settings(_env_file=None, amazon_base_url=BASE), http=http,
                             backoff_s=0.01, report_poll_s=0)
    return app, http, client


@pytest.fixture(scope="module")
def env():
    return make()


def advance(http, hours):
    r = http.post("/_mock/clock/advance", json={"hours": hours})
    assert r.status_code == 200, r.text
    return r.json()


def kw_by_text(client, pid, text, match="EXACT"):
    return next(k for k in client.list_entities(pid, "keywords")
                if k["keywordText"] == text and k["matchType"] == match)


# --------------------------------------------------------------------- auth
def test_rejects_missing_or_bad_auth(env):
    _, http, _ = env
    assert http.get("/v2/profiles").status_code == 401
    tok = http.post("/auth/o2/token", data={
        "grant_type": "refresh_token", "refresh_token": "mock-refresh-token",
        "client_id": "adpilot-mock-client", "client_secret": "mock-secret"}).json()
    h = {"Authorization": f"Bearer {tok['access_token']}"}
    assert http.get("/v2/profiles", headers=h).status_code == 401  # no ClientId header
    h["Amazon-Advertising-API-ClientId"] = "adpilot-mock-client"
    assert http.get("/v2/profiles", headers=h).status_code == 200
    # v3 calls need a profile scope and the versioned media type
    r = http.post("/sp/campaigns/list", headers=h, json={})
    assert r.status_code == 400 and "Scope" in r.json()["details"]
    h["Amazon-Advertising-API-Scope"] = str(VOLTRA)
    assert http.post("/sp/campaigns/list", headers=h, json={}).status_code == 415
    bad = http.post("/auth/o2/token", data={
        "grant_type": "refresh_token", "refresh_token": "nope",
        "client_id": "adpilot-mock-client", "client_secret": "mock-secret"})
    assert bad.status_code == 400


def test_client_refreshes_revoked_token(env):
    app, _, client = env
    client.list_profiles()
    app.state.mock.tokens.clear()  # every issued token is now invalid
    assert len(client.list_profiles()) == 3


# ------------------------------------------------------------- the A2 check
def test_profiles_are_three_india_brands(env):
    _, _, client = env
    profiles = client.list_profiles()
    assert {p["accountInfo"]["name"] for p in profiles} == {
        "Voltra", "Kelvora Kitchen", "Mirevo Grooming"}
    assert all(p["countryCode"] == "IN" and p["currencyCode"] == "INR" for p in profiles)


def test_lists_campaigns_with_pagination(env):
    _, _, client = env
    all_c = client.list_campaigns(VOLTRA)
    paged = client.list_entities(VOLTRA, "campaigns", page_size=4)
    assert len(all_c) == len(paged) >= 15
    assert {c["campaignId"] for c in all_c} == {c["campaignId"] for c in paged}
    c = all_c[0]
    assert c["budget"]["budgetType"] == "DAILY" and c["targetingType"] in ("AUTO", "MANUAL")
    # profile isolation: Kelvora's token scope never sees Voltra's campaigns
    kel = {c["campaignId"] for c in client.list_campaigns(KELVORA)}
    assert not kel & {c["campaignId"] for c in all_c}


def test_search_term_report_shows_planted_waste(env):
    _, _, client = env
    rows = client.get_report(
        VOLTRA, "spSearchTerm", SIM_TODAY - timedelta(days=30), SIM_TODAY - timedelta(days=1),
        ["searchTerm", "campaignName", "keyword", "matchType", "impressions", "clicks", "cost",
         "purchases7d", "sales7d"], ["searchTerm"], time_unit="SUMMARY")
    by_term: dict[str, dict] = {}
    for r in rows:
        t = by_term.setdefault(r["searchTerm"], {"clicks": 0, "cost": 0.0, "orders": 0})
        t["clicks"] += r["clicks"]
        t["cost"] += r["cost"]
        t["orders"] += r["purchases7d"]
    case = by_term["earbuds case"]
    assert case["clicks"] > 100 and case["orders"] / case["clicks"] < 0.005  # planted waste
    anc = by_term["earbuds with anc under 2000"]
    assert anc["orders"] / anc["clicks"] > 0.04  # planted converting term
    assert set(rows[0]) == {"searchTerm", "campaignName", "keyword", "matchType",
                            "impressions", "clicks", "cost", "purchases7d", "sales7d"}


def test_report_limits_match_amazon(env):
    _, _, client = env
    with pytest.raises(AmazonAPIError) as e:
        client.request_report(VOLTRA, "spCampaigns", SIM_TODAY - timedelta(days=40),
                              SIM_TODAY - timedelta(days=1), ["campaignId", "cost"],
                              ["campaign"])
    assert e.value.status == 400 and "31 days" in e.value.body
    with pytest.raises(AmazonAPIError) as e:
        client.request_report(VOLTRA, "spCampaigns", SIM_TODAY - timedelta(days=99),
                              SIM_TODAY - timedelta(days=90), ["campaignId", "cost"],
                              ["campaign"])
    assert "retention" in e.value.body


def test_bid_change_shows_up_in_later_performance():
    """Same seed, two worlds: raising the under-bid keyword buys far more traffic."""
    results = {}
    for label, multiplier in (("baseline", None), ("raised", 2.2)):
        _, http, client = make(history_days=0)
        kw = kw_by_text(client, VOLTRA, "power bank 20000mah")
        if multiplier:
            res = client.update_keyword_bids(VOLTRA, {kw["keywordId"]: kw["bid"] * multiplier})
            assert res.ok and res.success[0]["keyword"]["bid"] == round(kw["bid"] * multiplier, 2)
            assert kw_by_text(client, VOLTRA, "power bank 20000mah")["bid"] == round(
                kw["bid"] * multiplier, 2)
        advance(http, 24 * 5)
        rows = client.get_report(VOLTRA, "spTargeting", SIM_TODAY, SIM_TODAY + timedelta(days=4),
                                 ["keywordId", "impressions", "clicks", "cost"], ["targeting"],
                                 time_unit="SUMMARY")
        results[label] = next(r for r in rows if str(r["keywordId"]) == kw["keywordId"])
    base, raised = results["baseline"], results["raised"]
    assert raised["impressions"] > 3 * base["impressions"]
    assert raised["clicks"] > base["clicks"] and raised["cost"] > base["cost"]


def test_invalid_writes_return_207_item_errors(env):
    _, _, client = env
    kw = kw_by_text(client, VOLTRA, "smartwatch for men")
    res = client.update_entities(VOLTRA, "keywords", [
        {"keywordId": kw["keywordId"], "bid": 0.2},  # below Amazon's minimum
        {"keywordId": "999", "bid": 5},
    ])
    assert not res.ok and len(res.errors) == 2 and not res.success


def test_create_negative_keyword_stops_serving_the_term():
    _, http, client = make(history_days=0)
    auto = next(c for c in client.list_campaigns(VOLTRA) if c["name"].endswith("VOL-EB1 | SP | Auto"))
    res = client.create_entities(VOLTRA, "negativeKeywords", [
        {"campaignId": auto["campaignId"],
         "adGroupId": client.list_entities(VOLTRA, "adGroups", {
             "campaignIdFilter": {"include": [auto["campaignId"]]}})[0]["adGroupId"],
         "keywordText": "earbuds case", "matchType": "NEGATIVE_EXACT", "state": "ENABLED"}])
    assert res.ok
    advance(http, 48)
    rows = client.get_report(VOLTRA, "spSearchTerm", SIM_TODAY, SIM_TODAY + timedelta(days=1),
                             ["searchTerm", "clicks"], ["searchTerm"], time_unit="SUMMARY")
    assert not [r for r in rows if r["searchTerm"] == "earbuds case"]


# ------------------------------------------------------ resilience features
def test_client_survives_throttling_and_server_errors():
    _, _, client = make(history_days=0, error_rate=0.3, throttle_rps=5)
    for _ in range(15):
        assert len(client.list_campaigns(VOLTRA)) >= 15
    assert client.retries > 0


def test_marketing_stream_hourly_traffic_and_settling_conversions():
    app, http, client = make(history_days=0)
    for ds in ("sp-traffic", "sp-conversion", "budget-usage"):
        client.subscribe_stream(VOLTRA, ds, "arn:aws:sqs:eu-west-1:000000000000:adpilot")
    assert len(client.list_stream_subscriptions(VOLTRA)) == 3
    consumer = StreamConsumer(http)
    advance(http, 24)
    msgs = drain(consumer)
    traffic = [b for _, b in msgs if b["dataset_id"] == "sp-traffic"]
    assert traffic and all(b["profile_id"] == VOLTRA for b in traffic)
    assert len({b["time_window_start"] for b in traffic}) == 24
    facts = app.state.mock.market.facts()
    v = facts[facts.profile_id == VOLTRA]
    assert sum(b["cost"] for b in traffic) == pytest.approx(v["cost"].sum(), abs=0.05)
    assert any(b["dataset_id"] == "budget-usage" for _, b in msgs)
    consumer.ack([h for h, _ in msgs])
    assert consumer.receive(10) == []
    # conversions settle over 72 h: part arrives later, and the total then matches
    full = app.state.mock.market._hour_facts
    total = sum(int(f[f.profile_id == VOLTRA]["orders"].sum()) for f in full)
    early = sum(b["attributed_conversions_7d"] for _, b in msgs
                if b["dataset_id"] == "sp-conversion")
    assert total >= 4 and early < total
    advance(http, 80)
    later = [b for _, b in drain(consumer) if b["dataset_id"] == "sp-conversion"
             and b["time_window_start"] < "2026-12-19"]
    assert early + sum(b["attributed_conversions_7d"] for b in later) == total


def drain(consumer):
    out = []
    while batch := consumer.receive(1000, visibility_s=600):
        out += batch
    return out


def test_unacked_messages_are_redelivered():
    _, http, client = make(history_days=0)
    client.subscribe_stream(VOLTRA, "sp-traffic", "arn:aws:sqs:eu-west-1:0:q")
    advance(http, 1)
    consumer = StreamConsumer(http)
    first = consumer.receive(10, visibility_s=0)
    assert first
    again = consumer.receive(10)
    assert {b["idempotency_id"] for _, b in again} & {b["idempotency_id"] for _, b in first}


def test_selling_partner_sales_and_inventory_with_stock_out():
    from datetime import datetime
    _, http, client = make(history_days=10)
    token = "mock-sp-refresh-kelvora"
    days = client.order_metrics(token, datetime(2026, 12, 10), datetime(2026, 12, 18))
    assert len(days) == 8 and all(d["totalSales"]["amount"] > 0 for d in days)
    inv = {i["sellerSku"]: i["totalQuantity"] for i in client.inventory(token)}
    assert inv["KEL-AF1"] == 900  # planted low stock (90 x VOLUME)
    http.post("/_mock/scenarios", json={"name": "stock_out", "params": {"sku": "KEL-MG1"}})
    advance(http, 24)
    inv = {i["sellerSku"]: i["totalQuantity"] for i in client.inventory(token)}
    assert inv["KEL-MG1"] == 0
    rows = client.get_report(KELVORA, "spAdvertisedProduct", SIM_TODAY, SIM_TODAY,
                             ["advertisedSku", "impressions"], ["advertiser"], "SUMMARY")
    assert sum(r["impressions"] for r in rows if r["advertisedSku"] == "KEL-MG1") == 0
    assert sum(r["impressions"] for r in rows if r["advertisedSku"] == "KEL-KT1") > 0
    with pytest.raises(AmazonAPIError):  # SP-API token for another seller can't be forged
        client.order_metrics("mock-sp-refresh-nobody", datetime(2026, 12, 10),
                             datetime(2026, 12, 11))


def test_cvr_crash_scenario_hits_conversions():
    results = {}
    for label, crash in (("normal", False), ("crash", True)):
        _, http, client = make(history_days=0)
        if crash:
            http.post("/_mock/scenarios", json={"name": "cvr_crash",
                                                "params": {"profile_id": VOLTRA, "factor": 0.1}})
        advance(http, 72)
        rows = client.get_report(VOLTRA, "spCampaigns", SIM_TODAY, SIM_TODAY + timedelta(days=1),
                                 ["campaignId", "clicks", "purchases7d"], ["campaign"], "SUMMARY")
        results[label] = sum(r["purchases7d"] for r in rows), sum(r["clicks"] for r in rows)
    assert results["crash"][0] < 0.35 * results["normal"][0]
    assert results["crash"][1] > 0.7 * results["normal"][1]
