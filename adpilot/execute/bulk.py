"""Bulk edits and campaign templates, for the team.

A bulk edit is a set of ordinary decisions made by a person: they go through the same
hard-limit checks and the same audit log as AdPilot's own changes, with the person as
the actor, and AdPilot then leaves those entities alone for a week.

A campaign template builds a standard campaign set for a product through the Ads API.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, select
from sqlalchemy.engine import Engine

from adpilot.engine import decisions as DS
from adpilot.execute.executor import Executor, Outcome
from adpilot.store import schema as S


def bulk_change(db: Engine, api, profile_id: int, user: str, now: datetime,
                entity_type: str, entity_ids: list[str], action: str, pct: float | None = None,
                value=None, refresh=None) -> list[Outcome]:
    """Change many bids or budgets by ``pct`` (e.g. -0.1), or set a ``value`` (a bid, a
    budget, or a state such as "PAUSED") on all of them."""
    e = S.entities
    field = {"set_bid": "bid", "set_budget": "budget", "set_state": "state"}[action]
    with db.connect() as cx:
        rows = cx.execute(select(e).where(and_(
            e.c.profile_id == profile_id, e.c.entity_type == entity_type,
            e.c.entity_id.in_([str(i) for i in entity_ids])))).fetchall()
    ds = []
    for r in rows:
        cur = getattr(r, field)
        if value is not None:
            new = value
        elif cur is not None and pct is not None:
            new = round(float(cur) * (1 + pct), 2)
        else:
            continue
        name = getattr(r, "name", None) or r.entity_id
        ds.append(DS.Decision(
            profile_id=profile_id, module="bulk", trigger=f"bulk edit by {user}",
            entity_type=entity_type, entity_id=str(r.entity_id), campaign_id=r.campaign_id,
            action=action, current_value=cur, proposed_value=new, label=name,
            explanation=f"Bulk edit by {user}."))
    DS.save(db, ds, now)
    t = S.decisions
    with db.connect() as cx:
        ids = [i for (i,) in cx.execute(select(t.c.id).where(and_(
            t.c.profile_id == profile_id, t.c.module == "bulk", t.c.status == "proposed",
            t.c.created_at == now)))]
    return Executor(db, api, refresh=refresh).execute_open(now, actor=f"user:{user}",
                                                           only_ids=ids)


@dataclass
class Template:
    name: str
    about: str
    campaigns: tuple[tuple[str, str, float], ...]  # (suffix, match type, budget share)


TEMPLATES = {
    "launch": Template(
        "Product launch: Exact + Broad",
        "An Exact campaign for proven terms and a Broad campaign for discovery. The Exact "
        "terms are blocked in Broad so the two don't bid against each other.",
        (("Exact", "EXACT", 0.6), ("Broad", "BROAD", 0.4))),
    "defence": Template(
        "Brand defence: Exact",
        "One Exact campaign on your branded terms.",
        (("Brand defence | Exact", "EXACT", 1.0),)),
}


def create_from_template(db: Engine, api, profile_id: int, user: str, now: datetime,
                         template: str, sku: str, keywords: list[str], daily_budget: float,
                         bid: float, brand: str) -> dict:
    """Build the template's campaigns, ad groups, product ads, keywords and (for launch)
    cross-negatives. Every created campaign is written to the audit log."""
    t = TEMPLATES[template]
    kws = sorted({k.strip().lower() for k in keywords if k.strip()})
    if not kws:
        raise ValueError("add at least one keyword")
    made: dict[str, dict] = {}
    for suffix, match, share in t.campaigns:
        name = f"{brand} | {sku} | SP | {suffix}"
        res = api.create_entities(profile_id, "campaigns", [{
            "name": name, "targetingType": "MANUAL", "state": "ENABLED",
            "startDate": now.date().isoformat(),
            "budget": {"budgetType": "DAILY", "budget": round(daily_budget * share, 2)}}])
        _raise(res, name)
        cid = str(res.success[0]["campaignId"])
        res = api.create_entities(profile_id, "adGroups", [{
            "campaignId": cid, "name": suffix, "state": "ENABLED", "defaultBid": bid}])
        _raise(res, name)
        agid = str(res.success[0]["adGroupId"])
        _raise(api.create_entities(profile_id, "productAds", [{
            "campaignId": cid, "adGroupId": agid, "sku": sku, "state": "ENABLED"}]), name)
        _raise(api.create_entities(profile_id, "keywords", [{
            "campaignId": cid, "adGroupId": agid, "keywordText": k, "matchType": match,
            "bid": bid, "state": "ENABLED"} for k in kws]), name)
        made[match] = {"campaign_id": cid, "ad_group_id": agid, "name": name}
        with db.begin() as cx:
            cx.execute(S.audit_log.insert().values(
                at=now, profile_id=profile_id, entity_type="campaign", entity_id=cid,
                campaign_id=cid, label=name, action="create_campaign", before=None,
                after={"template": template, "sku": sku, "keywords": kws,
                       "budget": round(daily_budget * share, 2), "bid": bid},
                status="executed", trigger=f"template '{t.name}' by {user}",
                reason=t.about, evidence={}, actor=f"user:{user}"))
    if "EXACT" in made and "BROAD" in made:
        b = made["BROAD"]
        _raise(api.create_entities(profile_id, "negativeKeywords", [{
            "campaignId": b["campaign_id"], "adGroupId": b["ad_group_id"], "keywordText": k,
            "matchType": "NEGATIVE_EXACT", "state": "ENABLED"} for k in kws]), b["name"])
    return made


def _raise(res, name: str):
    if res.errors:
        raise RuntimeError(f"Amazon rejected part of {name}: {res.errors[0]}")
