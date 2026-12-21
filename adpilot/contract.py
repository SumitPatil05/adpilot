"""Read-only checks that the API behaves the way AdPilot expects.

The same checks run against the mock (in the test suite) and against the real Amazon Ads
API (``python -m adpilot.connect check``, or the test suite with ADPILOT_CONTRACT_REAL=1),
so any difference between the mock and Amazon shows up as a failed line here instead of
as bad data later. Nothing in this module writes to Amazon.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from adpilot.amazon.client import AmazonAdsClient
from adpilot.config import Settings
from adpilot.pipeline.ingest import (
    ENTITY_TYPES,
    METRICS,
    REPORTS,
    STREAM_DATASETS,
    validate_report_rows,
)

REPORT_KEYS = {"spCampaigns": ["campaignId", "placementClassification"]}


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    required: bool = True  # a failed optional check is a note, not a failure

    def line(self) -> str:
        mark = "PASS" if self.ok else ("FAIL" if self.required else "NOTE")
        return f"[{mark}] {self.name}: {self.detail}"


def _try(name: str, fn, required: bool = True) -> Check:
    try:
        ok, detail = fn()
    except Exception as e:  # noqa: BLE001 - every problem becomes a readable line
        ok, detail = False, f"{type(e).__name__}: {str(e)[:300]}"
    return Check(name, ok, detail, required)


def india_profiles(api: AmazonAdsClient) -> list[dict]:
    return [p for p in api.list_profiles() if p.get("countryCode") == "IN"]


def run_checks(api: AmazonAdsClient, s: Settings, today: date | None = None,
               report: bool = True) -> list[Check]:
    """Run every read-only check. ``report=False`` skips the report round trip, which can
    take a few minutes on the real API."""
    out: list[Check] = []
    profiles: list[dict] = []

    def sign_in():
        nonlocal profiles
        profiles = india_profiles(api)
        if not profiles:
            return False, ("signed in, but no India advertising account was found"
                           + (" among ADPILOT_AMAZON_PROFILE_IDS" if s.amazon_profile_ids
                              else ""))
        names = ", ".join(f"{p['accountInfo']['name']} ({p['profileId']})" for p in profiles)
        return True, f"{len(profiles)} India account(s): {names}"
    out.append(_try("Sign-in and accounts", sign_in))
    if not profiles:
        return out
    pid = int(profiles[0]["profileId"])
    p0 = profiles[0]
    out.append(Check("Account details", all(p0.get(k) for k in ("currencyCode", "timezone")),
                     f"currency {p0.get('currencyCode')}, time zone {p0.get('timezone')}"))

    def entities():
        counts, problems = {}, []
        for api_name, (_, id_field) in ENTITY_TYPES.items():
            rows = api.list_entities(pid, api_name)
            counts[api_name] = len(rows)
            missing = [r for r in rows if not r.get(id_field)]
            if missing:
                problems.append(f"{len(missing)} {api_name} without {id_field}")
            if api_name == "campaigns":
                no_budget = [r for r in rows if not (r.get("budget") or {}).get("budget")]
                if no_budget:
                    problems.append(f"{len(no_budget)} campaigns without a budget")
        detail = ", ".join(f"{v} {k}" for k, v in counts.items())
        return not problems, detail + ("; " + "; ".join(problems) if problems else "")
    out.append(_try("Campaign settings (Sponsored Products v3)", entities))

    if report:
        def one_report():
            # "yesterday" in the account's own time zone, which is how Amazon dates reports
            tz = ZoneInfo(p0.get("timezone") or "Asia/Kolkata")
            day = (today or datetime.now(tz).date()) - timedelta(days=1)
            group_by, extra = REPORTS["spCampaigns"]
            rows = api.get_report(pid, "spCampaigns", day, day, ["date", *extra, *METRICS],
                                  group_by)
            b = validate_report_rows(rows, REPORT_KEYS["spCampaigns"], day, day)
            if b.bad:
                return False, (f"{len(b.bad)} of {len(rows)} rows rejected, e.g. "
                               f"{b.bad[0][1]}; columns seen: {sorted(b.bad[0][0])[:12]}")
            return True, f"{len(rows)} rows for {day}, all valid"
        out.append(_try("Daily report (Reporting v3)", one_report))

    def stream():
        subs = api.list_stream_subscriptions(pid)
        have = sorted({x["dataSetId"] for x in subs
                       if x.get("status", "ACTIVE") in ("ACTIVE", "PROVISIONING")})
        missing = [d for d in STREAM_DATASETS if d not in have]
        if not s.amazon_stream_queue_url and s.amazon_mode != "mock":
            return False, ("no SQS queue set, so AdPilot runs on reports only (hourly data "
                           "and the fastest monitors need Marketing Stream)")
        if missing:
            return False, f"subscribed to {have or 'nothing'}; setup will add {missing}"
        return True, f"subscribed to {', '.join(have)}"
    out.append(_try("Marketing Stream", stream, required=False))

    def selling_partner():
        tok = (s.amazon_sp_refresh_token.get_secret_value() if s.amazon_sp_refresh_token
               else ("mock-sp-refresh-voltra" if s.amazon_mode == "mock" else None))
        if not tok:
            return False, ("not connected, so total sales (TACoS) and stock levels are "
                           "missing; ads data still works")
        inv = api.inventory(tok)
        seller = p0.get("accountInfo", {}).get("id")
        items = api.listings(tok, seller) if seller else []
        asins = sorted({x["asin"] for it in items for x in it.get("summaries", [])
                        if x.get("asin")})[:20]
        offers = api.featured_offers(tok, asins) if asins else {}
        held = sum(1 for o in offers.values() if o and o.get("seller_id") == seller)
        return True, (f"{len(inv)} products with stock levels, {len(items)} listings, "
                      f"Buy Box held on {held} of {len(offers)} checked")
    out.append(_try("Selling Partner API (sales and stock)", selling_partner, required=False))

    out.append(Check("Writes to Amazon", True,
                     "ON: AdPilot will make changes within your hard limits"
                     if s.writes_allowed else
                     "OFF (shadow mode): AdPilot decides and logs, but sends nothing",
                     required=False))
    return out


def passed(checks: list[Check]) -> bool:
    return all(c.ok for c in checks if c.required)
