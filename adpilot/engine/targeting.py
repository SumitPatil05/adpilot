"""Targeting: search-term harvesting, negative keywords, and the custom rule builder.

* Harvest: a search term that converts at or under the target ACoS, found through an
  auto, broad or phrase target, becomes an exact keyword in the product's exact ad
  group, and is added as a negative exact where it came from, so the traffic moves
  to the keyword that can be bid precisely.
* Negate: a search term that keeps spending without orders (or far above target)
  becomes a negative exact keyword in the ad group where it spends.
* Product pages: Amazon reports a product page where an ad showed as its ASIN in the
  search-term report. A competitor page that converts at or under target becomes a
  product target (ASIN_SAME_AS) in the brand's product-targeting ad group; a page that
  spends without selling becomes a negative product target where it spends.
* Rules: brand-defined if-this-then-that rules run next to the AI, so teams keep
  control of the cases they care about.
"""
from __future__ import annotations

import math
import operator
import re

import pandas as pd
from sqlalchemy import select

from adpilot.engine import data as D
from adpilot.engine.decisions import Decision
from adpilot.engine.optimise import Context, _bid_decision, _inr
from adpilot.store import schema as S

HARVEST_MIN_ORDERS = 2
HARVEST_MIN_CLICKS = 8
NEGATE_MIN_CLICKS = 10
NEGATE_SPEND_MULT = 2.0  # orders' worth of spend at the target with nothing sold
NEGATE_ACOS_MULT = 2.5  # or ACoS this many times the target, on enough clicks
NEGATE_ACOS_MIN_CLICKS = 30
WINDOW = 30
ASIN_RE = re.compile(r"^b0[a-z0-9]{8}$")


def is_asin(term: str) -> bool:
    return bool(ASIN_RE.match(str(term)))


def _asin_targets(ctx: Context):
    """(product-targeting ad groups {(campaign, ad group): n}, targeted {ag: {ASIN}},
    negated product pages {(ad group, ASIN)})."""
    tg = D.entities_of(ctx.db, ctx.p.profile_id, "target")
    groups: dict[tuple[str, str], int] = {}
    targeted: dict[str, set[str]] = {}
    for r in tg.itertuples():
        ex = ((r.data or {}).get("expression") or [{}])[0]
        if ex.get("type") == "ASIN_SAME_AS" and r.state != "ARCHIVED":
            targeted.setdefault(r.ad_group_id, set()).add(str(ex.get("value", "")).upper())
            if r.state == "ENABLED":
                groups[(r.campaign_id, r.ad_group_id)] = groups.get(
                    (r.campaign_id, r.ad_group_id), 0) + 1
    nt = D.entities_of(ctx.db, ctx.p.profile_id, "negativeTarget")
    negated = {(r.ad_group_id, str(((r.data or {}).get("expression") or [{}])[0].get(
        "value", "")).upper()) for r in nt.itertuples() if r.state == "ENABLED"}
    return groups, targeted, negated


def _negative_asin(ctx, asin, src, goal_text, ev, why, harvest=False) -> Decision:
    return Decision(
        profile_id=ctx.p.profile_id, module="harvest" if harvest else "negatives",
        entity_type="search_term", entity_id=f"{src.ad_group_id}:{asin}",
        campaign_id=src.campaign_id, ad_group_id=src.ad_group_id,
        action="create_negative_target",
        label=f"{asin.upper()} in {ctx.campaign_name(src.campaign_id)}",
        proposed_value={"campaignId": src.campaign_id, "adGroupId": src.ad_group_id,
                        "expression": [{"type": "ASIN_SAME_AS", "value": asin.upper()}]},
        trigger=why, evidence=ev | {"asin": asin.upper()}, goal=goal_text,
        confidence=0.8 if not harvest else 0.9,
        expected_effect=("stops ads here showing on this product page, so its traffic goes "
                         "to the new product target" if harvest else
                         "stops paying for clicks on this product page that do not sell"))


def harvest_asins(ctx: Context, st: pd.DataFrame, tgt_match: dict) -> tuple[list, set]:
    """Converting competitor product pages found by auto campaigns become product targets."""
    out: list[Decision] = []
    groups, targeted, negated = _asin_targets(ctx)
    all_targeted = set().union(*targeted.values()) if targeted else set()
    pages = st[st.search_term.map(is_asin)]
    if not len(pages):
        return out, set()
    lim, harvested = ctx.lim, set()
    dest = next((k for k, _ in sorted(groups.items(), key=lambda x: -x[1])
                 if ctx.live(k[0])), None)
    by = pages.groupby("search_term")[["clicks", "spend", "orders", "sales"]].sum()
    for term, r in by.iterrows():
        asin = term.upper()
        if asin in all_targeted or r.orders < HARVEST_MIN_ORDERS or r.clicks < HARVEST_MIN_CLICKS:
            continue
        sources = pages[(pages.search_term == term) & pages.target_id.map(
            lambda t: tgt_match.get(t) == "AUTO")]
        if not len(sources):
            continue
        src = sources.sort_values("orders", ascending=False).iloc[0]
        t, goal_text = ctx.target_acos(src.campaign_id)
        acos = r.spend / r.sales if r.sales else None
        if t is None or acos is None or acos > t:
            continue
        ev = {"window_days": WINDOW, "clicks": int(r.clicks), "orders": round(r.orders, 1),
              "spend": round(r.spend, 2), "sales": round(r.sales, 2), "acos": round(acos, 4),
              "target_acos": round(t, 4), "asin": asin,
              "source_campaign": ctx.campaign_name(src.campaign_id),
              "source_campaign_id": src.campaign_id}
        if dest is None:
            out.append(Decision(
                profile_id=ctx.p.profile_id, module="harvest", entity_type="search_term",
                entity_id=f"asin:{asin}", action="create_target", label=asin,
                trigger="converting product page", evidence=ev, status="skipped",
                goal=goal_text, skip_reason="No product-targeting campaign to add it to."))
            continue
        if not all(ctx.p.can_change(c)[0] for c in (dest[0], src.campaign_id)):
            continue
        cpc = r.spend / r.clicks if r.clicks else lim.min_bid
        bid = round(min(max(cpc * 1.1, lim.min_bid), lim.max_bid), 2)
        harvested.add(term)
        out.append(Decision(
            profile_id=ctx.p.profile_id, module="harvest", entity_type="search_term",
            entity_id=f"asin:{asin}", campaign_id=dest[0], ad_group_id=dest[1],
            action="create_target", label=asin,
            proposed_value={"campaignId": dest[0], "adGroupId": dest[1],
                            "expression": [{"type": "ASIN_SAME_AS", "value": asin}],
                            "bid": bid},
            trigger=(f"converted {r.orders:.0f} times in {WINDOW} days at ACoS {acos:.0%} "
                     f"(target {t:.0%}) when {ctx.campaign_name(src.campaign_id)} showed "
                     f"on this product page"),
            evidence=ev, goal=goal_text, confidence=round(min(1.0, r.orders / 6), 2),
            expected_effect=(f"a product target in {ctx.campaign_name(dest[0])} at "
                             f"{_inr(bid)} (its average CPC plus 10%), so this page can be "
                             "bid on directly")))
        if (src.ad_group_id, asin) not in negated:
            out.append(_negative_asin(ctx, term, src, goal_text, ev,
                                      f"so its traffic moves to the new product target in "
                                      f"{ctx.campaign_name(dest[0])}", harvest=True))
    return out, harvested


def _ad_group_skus(ctx: Context) -> dict[str, set[str]]:
    ads = D.entities_of(ctx.db, ctx.p.profile_id, "productAd")
    out: dict[str, set[str]] = {}
    for r in ads.itertuples():
        if r.state == "ENABLED":
            out.setdefault(r.ad_group_id, set()).add(r.name)
    return out


def _exact_ad_group_for(ctx: Context, sku: str, kws: pd.DataFrame,
                        ag_skus: dict[str, set[str]]) -> tuple[str, str] | None:
    """The enabled manual ad group for this SKU that holds the most exact keywords."""
    exact = kws[(kws.state == "ENABLED") & (kws.match == "EXACT")]
    counts = exact.groupby(["campaign_id", "ad_group_id"]).size().sort_values(ascending=False)
    for (cid, agid) in counts.index:
        if ag_skus.get(agid) == {sku} and ctx.live(cid):
            return cid, agid
    return None


def harvest_and_negate(ctx: Context) -> list[Decision]:
    out: list[Decision] = []
    st = D.search_term_window(ctx.db, ctx.p.profile_id, ctx.today, WINDOW)
    if not len(st):
        return out
    kws = D.entities_of(ctx.db, ctx.p.profile_id, "keyword")
    kws["match"] = [d.get("matchType") for d in kws["data"]]
    tgt_match = {r.entity_id: r.match for r in kws.itertuples()}
    tgt_match |= {r.entity_id: "AUTO" if "QUERY" in str(r.name) or "ASIN_" in str(r.name)
                  and "SAME_AS" not in str(r.name) else "PRODUCT"
                  for r in D.entities_of(ctx.db, ctx.p.profile_id, "target").itertuples()}
    negs = D.entities_of(ctx.db, ctx.p.profile_id, "negativeKeyword")
    negated = {(r.ad_group_id or r.campaign_id, str(r.name).lower()) for r in negs.itertuples()
               if r.state == "ENABLED"}
    negated |= {(r.campaign_id, str(r.name).lower()) for r in negs.itertuples()
                if r.state == "ENABLED"}
    existing_exact = {str(r.name).lower() for r in kws.itertuples()
                      if r.match == "EXACT" and r.state != "ARCHIVED"}
    ag_skus = _ad_group_skus(ctx)
    lim = ctx.lim
    # account-level average order value per SKU (for spend thresholds)
    aov_all = st["sales"].sum() / st["orders"].sum() if st["orders"].sum() else None

    # ---- product pages (ASINs) first, then search terms
    asin_out, harvested_asins = harvest_asins(ctx, st, tgt_match)
    out += asin_out
    _, asin_targeted, asin_negated = _asin_targets(ctx)
    # ---- harvest: aggregate by term across sources
    by_term = st[~st.search_term.map(is_asin)].groupby("search_term")[["clicks", "spend", "orders", "sales"]].sum()
    harvested: set[str] = set()
    for term, r in by_term.iterrows():
        if term in existing_exact or r.orders < HARVEST_MIN_ORDERS or (
                r.clicks < HARVEST_MIN_CLICKS):
            continue
        sources = st[(st.search_term == term) & st.target_id.map(
            lambda t: tgt_match.get(t) in ("AUTO", "BROAD", "PHRASE"))]
        if not len(sources):
            continue
        src = sources.sort_values("orders", ascending=False).iloc[0]
        skus = ag_skus.get(src.ad_group_id, set())
        if len(skus) != 1:
            continue
        sku = next(iter(skus))
        t, goal_text = ctx.target_acos(src.campaign_id)
        acos = r.spend / r.sales if r.sales else None
        if t is None or acos is None or acos > t:
            continue
        dest = _exact_ad_group_for(ctx, sku, kws, ag_skus)
        ev = {"window_days": WINDOW, "clicks": int(r.clicks), "orders": round(r.orders, 1),
              "spend": round(r.spend, 2), "sales": round(r.sales, 2), "acos": round(acos, 4),
              "target_acos": round(t, 4), "sku": sku,
              "source_campaign": ctx.campaign_name(src.campaign_id)}
        if dest is None:
            out.append(Decision(
                profile_id=ctx.p.profile_id, module="harvest", entity_type="search_term",
                entity_id=f"{sku}:{term}", action="create_keyword", trigger="converting term",
                evidence=ev, label=f"'{term}'", status="skipped", goal=goal_text,
                skip_reason=f"No exact-match campaign exists for {sku} to move it into."))
            continue
        if not all(ctx.p.can_change(c)[0] for c in (dest[0], src.campaign_id)):
            continue
        cpc = r.spend / r.clicks if r.clicks else lim.min_bid
        bid = round(min(max(cpc * 1.1, lim.min_bid), lim.max_bid), 2)
        harvested.add(term)
        out.append(Decision(
            profile_id=ctx.p.profile_id, module="harvest", entity_type="search_term",
            entity_id=f"{sku}:{term}", campaign_id=dest[0], ad_group_id=dest[1],
            action="create_keyword", label=f"'{term}'",
            proposed_value={"campaignId": dest[0], "adGroupId": dest[1], "keywordText": term,
                            "matchType": "EXACT", "bid": bid},
            trigger=(f"converted {r.orders:.0f} times in {WINDOW} days at ACoS {acos:.0%} "
                     f"(target {t:.0%}) through {ctx.campaign_name(src.campaign_id)}"),
            evidence=ev, goal=goal_text, confidence=round(min(1.0, r.orders / 6), 2),
            expected_effect=(f"an exact keyword in {ctx.campaign_name(dest[0])} at "
                             f"{_inr(bid)} (its average CPC plus 10%), so this proven term "
                             "can be bid on precisely")))
        if (src.ad_group_id, term) not in negated:
            out.append(_negative(ctx, term, src, goal_text, ev,
                                 f"so its traffic moves to the new exact keyword in "
                                 f"{ctx.campaign_name(dest[0])}", harvest=True))

    # ---- negate: per source ad group
    by_src = st.groupby(["search_term", "campaign_id", "ad_group_id"], as_index=False)[
        ["clicks", "spend", "orders", "sales"]].sum()
    for r in by_src.itertuples(index=False):
        if r.search_term in harvested or (r.ad_group_id, r.search_term) in negated or (
                r.campaign_id, r.search_term) in negated:
            continue
        page = is_asin(r.search_term)
        if page and (r.search_term in harvested_asins
                     or (r.ad_group_id, r.search_term.upper()) in asin_negated
                     or r.search_term.upper() in asin_targeted.get(r.ad_group_id, set())):
            continue  # already handled, or this ad group's own product target
        if not ctx.live(r.campaign_id) or not ctx.p.can_change(r.campaign_id)[0]:
            continue
        own = kws[(kws.ad_group_id == r.ad_group_id) & (kws.name.str.lower() == r.search_term)]
        if len(own):
            continue  # the term is this ad group's own keyword; bids handle it
        t, goal_text = ctx.target_acos(r.campaign_id)
        if t is None or r.clicks < NEGATE_MIN_CLICKS:
            continue
        acos = r.spend / r.sales if r.sales else None
        limit = NEGATE_SPEND_MULT * t * aov_all if aov_all else None
        ev = {"window_days": WINDOW, "clicks": int(r.clicks), "orders": round(r.orders, 1),
              "spend": round(r.spend, 2), "sales": round(r.sales, 2),
              "acos": round(acos, 4) if acos else None, "target_acos": round(t, 4),
              "campaign": ctx.campaign_name(r.campaign_id)}
        if r.orders < 0.5 and limit and r.spend >= limit:
            why = (f"spent {_inr(r.spend)} on {int(r.clicks)} clicks in {WINDOW} days with no "
                   f"orders")
        elif acos and acos >= NEGATE_ACOS_MULT * t and r.clicks >= NEGATE_ACOS_MIN_CLICKS:
            why = f"runs at ACoS {acos:.0%} over {WINDOW} days, far above the {t:.0%} target"
        else:
            continue
        if page:
            why = why.replace("this term", "this page")
            out.append(_negative_asin(ctx, r.search_term, r, goal_text, ev, why))
        else:
            out.append(_negative(ctx, r.search_term, r, goal_text, ev, why))
    return out


def _negative(ctx, term, src, goal_text, ev, why, harvest=False) -> Decision:
    return Decision(
        profile_id=ctx.p.profile_id, module="harvest" if harvest else "negatives",
        entity_type="search_term", entity_id=f"{src.ad_group_id}:{term}",
        campaign_id=src.campaign_id, ad_group_id=src.ad_group_id, action="create_negative",
        label=f"'{term}' in {ctx.campaign_name(src.campaign_id)}",
        proposed_value={"campaignId": src.campaign_id, "adGroupId": src.ad_group_id,
                        "keywordText": term, "matchType": "NEGATIVE_EXACT"},
        trigger=why, evidence=ev, goal=goal_text, confidence=0.8 if not harvest else 0.9,
        expected_effect=("stops this term showing here, so its traffic goes to the exact "
                         "keyword" if harvest else "stops paying for clicks that do not sell"))


# ---------------------------------------------------------------- rule builder
OPS = {">": operator.gt, ">=": operator.ge, "<": operator.lt, "<=": operator.le,
       "==": operator.eq}
METRICS = {"impressions", "clicks", "spend", "orders", "sales", "acos", "roas", "cpc", "ctr",
           "cvr"}
ACTIONS = {"keyword": {"bid_pct", "pause"}, "campaign": {"budget_pct", "pause"},
           "search_term": {"negate"}}


def validate_rule(rule: dict) -> None:
    if rule["scope"] not in ACTIONS:
        raise ValueError("scope must be keyword, campaign or search_term")
    if rule["action"]["type"] not in ACTIONS[rule["scope"]]:
        raise ValueError(f"action for {rule['scope']} must be one of "
                         f"{sorted(ACTIONS[rule['scope']])}")
    if not rule["conditions"]:
        raise ValueError("a rule needs at least one condition")
    for c in rule["conditions"]:
        if c["metric"] not in METRICS or c["op"] not in OPS:
            raise ValueError(f"bad condition {c}")


def save_rule(engine, rule: dict) -> int:
    validate_rule(rule)
    with engine.begin() as cx:
        return cx.execute(S.rules.insert().values(**rule).returning(S.rules.c.id)).scalar_one()


def _ratios(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    sales, spend, clicks, imp = (df[c].astype(float) for c in
                                 ("sales", "spend", "clicks", "impressions"))
    df["acos"] = (spend / sales).where(sales > 0)
    df["roas"] = (sales / spend).where(spend > 0)
    df["cpc"] = (spend / clicks).where(clicks > 0)
    df["ctr"] = (clicks / imp).where(imp > 0)
    df["cvr"] = (df["orders"] / clicks).where(clicks > 0)
    return df


def _matches(row, conditions) -> bool:
    for c in conditions:
        v = row[c["metric"]]
        if v is None or pd.isna(v):  # metric undefined (e.g. ACoS with no sales)
            return False
        if not OPS[c["op"]](float(v), float(c["value"])):
            return False
    return True


def _describe(conditions) -> str:
    def fmt(c):
        v = c["value"]
        if c["metric"] in ("acos", "ctr", "cvr"):
            v = f"{float(v):.0%}"
        elif c["metric"] in ("spend", "sales", "cpc"):
            v = _inr(float(v))
        return f"{c['metric'].upper() if len(c['metric']) <= 4 else c['metric']} {c['op']} {v}"
    return " and ".join(fmt(c) for c in conditions)


def run_rules(ctx: Context) -> list[Decision]:
    with ctx.db.connect() as cx:
        rules = [dict(r._mapping) for r in cx.execute(select(S.rules).where(
            S.rules.c.enabled, (S.rules.c.profile_id == ctx.p.profile_id)
            | S.rules.c.profile_id.is_(None)))]
    out: list[Decision] = []
    for rule in rules:
        days = int(rule["window_days"])
        if rule["scope"] == "keyword":
            df = D.target_window(ctx.db, ctx.p.profile_id, ctx.today, days)
            id_col = "target_id"
        elif rule["scope"] == "campaign":
            cd = D.campaign_days(ctx.db, ctx.p.profile_id, ctx.today, days)
            df = cd.groupby("campaign_id", as_index=False)[
                ["impressions", "clicks", "spend", "orders", "sales"]].sum()
            df["target_id"] = df["campaign_id"]
            id_col = "campaign_id"
        else:
            df = D.search_term_window(ctx.db, ctx.p.profile_id, ctx.today, days)
            id_col = "search_term"
        if not len(df):
            continue
        df = _ratios(df)
        for r in df.to_dict("records"):
            cid = r["campaign_id"]
            if rule.get("campaign_filter") and rule["campaign_filter"].lower() not in (
                    ctx.campaign_name(cid).lower()):
                continue
            if not ctx.live(cid) or not ctx.p.can_change(cid)[0]:
                continue
            if rule["scope"] == "keyword" and r.get("state") != "ENABLED":
                continue
            if not _matches(r, rule["conditions"]):
                continue
            out.append(_rule_decision(ctx, rule, r, id_col))
    return [d for d in out if d is not None]


def _rule_decision(ctx: Context, rule, r, id_col) -> Decision | None:
    a = rule["action"]
    trig = f"matched rule '{rule['name']}' ({_describe(rule['conditions'])}, " \
           f"last {rule['window_days']} days)"
    ev = {k: (round(float(v), 4) if isinstance(v, float) and not pd.isna(v) else v)
          for k, v in r.items() if k in METRICS}
    ev["rule_id"] = rule["id"]
    goal_text = ctx.target_acos(r["campaign_id"])[1]
    base = {"profile_id": ctx.p.profile_id, "module": "rule", "campaign_id": r["campaign_id"],
                "goal": goal_text}
    if rule["scope"] == "keyword":
        label = f"{r['name']} ({str(r['match_type']).lower()})"
        b = dict(base, entity_type=r["entity_type"], entity_id=r["target_id"],
                 ad_group_id=r["ad_group_id"], label=label)
        if a["type"] == "pause":
            return Decision(**b, action="set_state", current_value="ENABLED",
                            proposed_value="PAUSED", trigger=trig, evidence=ev,
                            expected_effect="stops this target", confidence=1.0)
        bid = float(r["bid"])
        return _bid_decision(dict(b, action="set_bid", current_value=bid), ev, bid,
                             bid * (1 + float(a["value"]) / 100), ctx.lim, trig, 1.0,
                             f"applies the rule's {float(a['value']):+.0f}% bid change")
    if rule["scope"] == "campaign":
        cur = float(ctx.camps.loc[r["campaign_id"], "budget"])
        b = dict(base, entity_type="campaign", entity_id=r["campaign_id"],
                 label=ctx.campaign_name(r["campaign_id"]))
        if a["type"] == "pause":
            return Decision(**b, action="set_state", current_value="ENABLED",
                            proposed_value="PAUSED", trigger=trig, evidence=ev,
                            expected_effect="stops this campaign", confidence=1.0)
        pct = max(min(float(a["value"]) / 100, ctx.lim.max_budget_change_pct),
                  -ctx.lim.max_budget_change_pct)
        return Decision(**b, action="set_budget", current_value=cur,
                        proposed_value=float(math.floor(cur * (1 + pct)) if pct > 0
                                             else math.ceil(cur * (1 + pct))),
                        trigger=trig, evidence=ev,
                        expected_effect=f"applies the rule's budget change ({pct:+.0%})",
                        confidence=1.0)
    return _negative(ctx, r["search_term"], pd.Series(r), goal_text, ev, trig) if a[
        "type"] == "negate" else None


TARGETING = (harvest_and_negate, run_rules)
