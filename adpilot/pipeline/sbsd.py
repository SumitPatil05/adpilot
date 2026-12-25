"""Pulling Sponsored Brands and Sponsored Display: entities and daily reports.

Entities land in ``entities`` with their own types (sbCampaign, sbKeyword, sdCampaign,
sdTarget) so the Sponsored Products code never mistakes them for its own. States are
stored upper case, like Sponsored Products, whatever case the API uses.
"""
from __future__ import annotations

import json
from datetime import date, timedelta

SB_COLUMNS = ["date", "campaignId", "keywordId", "keywordText", "matchType", "impressions",
              "clicks", "cost", "purchases", "sales", "unitsSold", "newToBrandPurchases",
              "newToBrandSales"]
SD_COLUMNS = ["date", "campaignId", "targetingId", "targetingText", "impressions", "clicks",
              "cost", "purchases", "sales", "unitsSold", "newToBrandPurchases",
              "newToBrandSales"]
MAX_DAYS = 31  # per report request
HISTORY_DAYS = 90  # what setup loads (reports keep about 95 days)


def sd_label(t: dict) -> str:
    ex = t.get("expression") or []
    for e in ex:
        if e.get("type") == "asinSameAs":
            return f'asin="{e["value"]}"'
        if e.get("type") == "views":
            look = next((v.get("value") for v in e.get("value", [])
                         if v.get("type") == "lookback"), "30")
            return f"views remarketing ({look} days)"
    return json.dumps(ex)


def entity_rows(api, profile_id: int, now) -> list[dict]:
    rows = []

    def add(etype, eid, e, campaign_id, name, state, bid=None, budget=None):
        rows.append({"profile_id": profile_id, "entity_type": etype, "entity_id": str(eid),
                     "campaign_id": str(campaign_id), "ad_group_id": str(e.get("adGroupId"))
                     if e.get("adGroupId") else None, "name": name,
                     "state": (state or "").upper(), "bid": bid, "budget": budget, "data": e,
                     "synced_at": now})

    for c in api.sb_campaigns(profile_id):
        add("sbCampaign", c["campaignId"], c, c["campaignId"], c["name"], c["state"],
            budget=c.get("budget"))
    for k in api.sb_keywords(profile_id):
        add("sbKeyword", k["keywordId"], k, k["campaignId"],
            f"{k['keywordText']} ({k['matchType']})", k["state"], bid=k.get("bid"))
    for c in api.sd_campaigns(profile_id):
        add("sdCampaign", c["campaignId"], c, c["campaignId"], c["name"], c["state"],
            budget=c.get("budget"))
    for t in api.sd_targets(profile_id):
        add("sdTarget", t["targetId"], t, t["campaignId"], sd_label(t), t["state"],
            bid=t.get("bid"))
    return rows


def report_rows(api, profile_id: int, start: date, end: date, now) -> list[dict]:
    out = []
    d0 = start
    while d0 <= end:
        d1 = min(end, d0 + timedelta(days=MAX_DAYS - 1))
        for product, rtype, cols, idf, label in (
                ("SPONSORED_BRANDS", "sbTargeting", SB_COLUMNS, "keywordId", "keywordText"),
                ("SPONSORED_DISPLAY", "sdTargeting", SD_COLUMNS, "targetingId",
                 "targetingText")):
            for r in api.get_report(profile_id, rtype, d0, d1, cols, ["targeting"],
                                    ad_product=product):
                if r.get(idf) is None or r.get("date") is None:
                    continue
                text = r.get(label)
                if product == "SPONSORED_BRANDS" and r.get("matchType"):
                    text = f"{text} ({r['matchType'].lower()})"
                out.append({
                    "profile_id": profile_id, "date": date.fromisoformat(r["date"]),
                    "target_id": str(r[idf]),
                    "ad_product": "SB" if product == "SPONSORED_BRANDS" else "SD",
                    "campaign_id": str(r["campaignId"]), "targeting": text,
                    "impressions": int(r.get("impressions") or 0),
                    "clicks": int(r.get("clicks") or 0), "cost": float(r.get("cost") or 0),
                    "orders": int(r.get("purchases") or 0),
                    "units": int(r.get("unitsSold") or 0), "sales": float(r.get("sales") or 0),
                    "ntb_orders": int(r.get("newToBrandPurchases") or 0),
                    "ntb_sales": float(r.get("newToBrandSales") or 0), "pulled_at": now})
        d0 = d1 + timedelta(days=1)
    return out
