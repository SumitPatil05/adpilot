"""The analyst's tools: every figure the analyst quotes comes from one of these.

Each tool is a plain function over Postgres that returns JSON-ready numbers computed
with ``adpilot.metrics``. The same functions serve Claude (as tool definitions) and the
offline analyst (called directly), so both quote identical figures.

Dates are account-local ISO dates (YYYY-MM-DD), inclusive.
"""
from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta

import pandas as pd
from sqlalchemy import and_, func, select
from sqlalchemy.engine import Engine

from adpilot import analytics as A
from adpilot import metrics as M
from adpilot import sales_calendar as cal
from adpilot.store import schema as S

KPI_KEYS = ["spend", "ad_sales", "orders", "clicks", "impressions", "roas", "acos", "cpc",
            "ctr", "cvr", "tacos", "total_sales", "organic_sales"]
METRICS = ["spend", "ad_sales", "orders", "clicks", "impressions", "roas", "acos", "cpc",
           "ctr", "cvr"]
LEVELS = ["campaign", "sku", "search_term", "brand"]


class ToolError(ValueError):
    """A bad argument the caller can fix (unknown brand, bad date...)."""


def clean(v):
    if isinstance(v, float):
        return None if math.isnan(v) or math.isinf(v) else round(v, 4)
    if isinstance(v, dict):
        return {k: clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [clean(x) for x in v]
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    if hasattr(v, "item"):
        return clean(v.item())
    return v


def _d(s) -> date:
    if isinstance(s, date):
        return s
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError as e:
        raise ToolError(f"bad date {s!r}; use YYYY-MM-DD") from e


class Tools:
    def __init__(self, db: Engine, only: int | None = None):
        """``only``: a brand to stay inside. Pass a brand engine (store.isolation) as ``db``
        too where possible: then the database itself refuses other brands' rows."""
        self.db = db
        self._acc = A.accounts(db)
        self.only = only
        if only is not None:
            self._acc = self._acc[self._acc["profile_id"] == int(only)].reset_index(drop=True)

    # ------------------------------------------------------------ lookups
    def today(self) -> date:
        """The latest day with data (the simulator's 'today' in mock mode)."""
        with self.db.connect() as cx:
            h = cx.execute(select(func.max(S.stream_hourly.c.hour))).scalar()
            r = cx.execute(select(func.max(S.fact_placement_daily.c.date))).scalar()
        if h:
            return h.date()
        return (r + timedelta(days=1)) if r else date.today()

    def brands(self, brand: str | None) -> list[int]:
        if not brand or brand.lower() in ("all", "all brands", "*"):
            return self._acc["profile_id"].tolist()
        b = brand.lower()
        hit = self._acc[self._acc["name"].str.lower().str.contains(b, regex=False)]
        if not len(hit):
            hit = self._acc[[n.lower().split()[0] in b for n in self._acc["name"]]]
        if not len(hit):
            raise ToolError(f"unknown brand {brand!r}; brands: "
                            f"{', '.join(self._acc['name'])}")
        return hit["profile_id"].tolist()

    def brand_name(self, pids: list[int]) -> str:
        names = self._acc.set_index("profile_id").loc[pids, "name"].tolist()
        return "all brands" if len(names) == len(self._acc) and len(names) > 1 else (
            ", ".join(names))

    def products(self) -> pd.DataFrame:
        """SKU, product name and brand (from the Selling Partner API inventory feed)."""
        inv = S.inventory
        with self.db.connect() as cx:
            rows = cx.execute(select(inv.c.profile_id, inv.c.sku, func.max(inv.c.product_name))
                              .group_by(inv.c.profile_id, inv.c.sku)).all()
        df = pd.DataFrame(rows, columns=["profile_id", "sku", "product_name"])
        df["product_name"] = df["product_name"].fillna("")
        return df[df["profile_id"].isin(self._acc["profile_id"])].reset_index(drop=True)

    def resolve_sku(self, sku: str | None) -> tuple[str, int] | None:
        if not sku:
            return None
        p = self.products()
        s = sku.lower().strip()
        exact = p[p.sku.str.lower() == s]
        if len(exact):
            return exact.sku.iloc[0], int(exact.profile_id.iloc[0])
        words = [w for w in s.replace("'s", "").split() if len(w) > 2]
        best, score = None, 0
        for r in p.itertuples():
            name = str(r.product_name or "").lower()
            sc = sum(w in name for w in words)
            if sc > score:
                best, score = r, sc
        if best is None:
            raise ToolError(f"unknown product {sku!r}")
        return best.sku, int(best.profile_id)

    def resolve_campaign(self, campaign: str, pids: list[int]) -> list[str]:
        e = S.entities
        with self.db.connect() as cx:
            rows = cx.execute(select(e.c.entity_id, e.c.name).where(and_(
                e.c.entity_type == "campaign", e.c.profile_id.in_(pids)))).all()
        c = campaign.lower()
        hit = [i for i, n in rows if c in (n or "").lower()]
        if not hit:
            raise ToolError(f"no campaign matching {campaign!r}")
        return hit

    # ------------------------------------------------------------- tools
    def list_accounts(self) -> dict:
        """Brands, their products and campaign counts."""
        p = self.products()
        e = S.entities
        with self.db.connect() as cx:
            n = dict(cx.execute(select(e.c.profile_id, func.count()).where(and_(
                e.c.entity_type == "campaign", e.c.state == "ENABLED")).group_by(
                e.c.profile_id)).all())
        return clean({"today": self.today(), "brands": [
            {"brand": r.name, "profile_id": r.profile_id, "live_campaigns": n.get(
                r.profile_id, 0), "products": [
                {"sku": x.sku, "name": x.product_name}
                for x in p[p.profile_id == r.profile_id].itertuples()]}
            for r in self._acc.itertuples()]})

    def _facts(self, pids, start, end, campaign=None, sku=None):
        """Daily fact rows for the scope and the matching total sales (for TACoS)."""
        if sku:
            code, pid = self.resolve_sku(sku)
            ads, tot = A.sku_daily(self.db, [pid], start, end)
            ads = ads[ads.sku == code]
            tot = tot[tot.sku == code] if len(tot) else tot
            return ads, (float(tot["total_sales"].sum()) if len(tot) else None), code
        camp = A.campaign_daily(self.db, pids, start, end)
        if campaign:
            ids = self.resolve_campaign(campaign, pids)
            return camp[camp.campaign_id.isin(ids)], None, campaign
        _, tot = A.sku_daily(self.db, pids, start, end)
        return camp, (float(tot["total_sales"].sum()) if len(tot) else None), None

    def get_kpis(self, start: str, end: str, brand: str | None = None,
                 campaign: str | None = None, sku: str | None = None) -> dict:
        """Headline KPIs for a brand (or all), optionally one campaign or product."""
        s, e = _d(start), _d(end)
        pids = self.brands(brand)
        facts, total, scope = self._facts(pids, s, e, campaign, sku)
        if sku:
            pids = [self.resolve_sku(sku)[1]]
        if not len(facts):
            return {"start": s.isoformat(), "end": e.isoformat(), "note": "no data"}
        k = M.kpis(facts, total_sales=total)
        return clean({"brand": self.brand_name(pids), "scope": scope or "all campaigns",
                      "start": s, "end": e, **{x: k.get(x) for x in KPI_KEYS if x in k},
                      "unsettled_days": max(0, (e - (self.today() - timedelta(days=3))).days)})

    def compare(self, start: str, end: str, against: str = "previous",
                brand: str | None = None, campaign: str | None = None,
                sku: str | None = None) -> dict:
        """KPIs for a period against the previous period or the same period last year."""
        s, e = _d(start), _d(end)
        key = "same period last year" if "year" in against else "previous period"
        rs, re_ = A.compare_periods(s, e)[key]
        cur = self.get_kpis(s, e, brand, campaign, sku)
        ref = self.get_kpis(rs, re_, brand, campaign, sku)
        change = {}
        for k in METRICS + ["tacos"]:
            a, b = cur.get(k), ref.get(k)
            if a is not None and b:
                change[k] = (a - b) / b
        return clean({"current": cur, "reference": ref, "against": key,
                      "change_pct": change})

    def rank(self, start: str, end: str, level: str = "campaign", metric: str = "spend",
             brand: str | None = None, n: int = 5, ascending: bool = False,
             only_without_orders: bool = False, min_clicks: int = 0) -> dict:
        """Top or bottom campaigns, products, search terms or brands by a metric."""
        s, e = _d(start), _d(end)
        if level not in LEVELS:
            raise ToolError(f"level must be one of {LEVELS}")
        if metric not in METRICS:
            raise ToolError(f"metric must be one of {METRICS}")
        pids = self.brands(brand)
        if level == "search_term":
            df = A.search_terms(self.db, pids, s, e)
            key = ["search_term", "campaign"]
        elif level == "sku":
            ads, _ = A.sku_daily(self.db, pids, s, e)
            df = M.summarise(ads, ["sku"]) if len(ads) else ads
            names = dict(zip(self.products().sku, self.products().product_name))
            if len(df):
                df["product"] = df.sku.map(names)
            key = ["sku", "product"]
        else:
            camp = A.campaign_daily(self.db, pids, s, e)
            key = ["campaign"] if level == "campaign" else ["account"]
            df = M.summarise(camp, key) if len(camp) else camp
        if not len(df):
            return {"rows": [], "note": "no data"}
        if only_without_orders:
            df = df[df["orders"] < 0.5]
        if min_clicks:
            df = df[df["clicks"] >= min_clicks]
        df = df.dropna(subset=[metric]).sort_values(metric, ascending=ascending).head(int(n))
        cols = key + ["spend", "ad_sales", "orders", "clicks", "acos", "roas"]
        cols += [metric] if metric not in cols else []
        return clean({"brand": self.brand_name(pids), "start": s, "end": e, "level": level,
                      "metric": metric, "rows": df[cols].to_dict("records")})

    def daily(self, start: str, end: str, metric: str = "spend",
              brand: str | None = None, sku: str | None = None) -> dict:
        """A metric per day."""
        s, e = _d(start), _d(end)
        pids = self.brands(brand)
        facts, _, _ = self._facts(pids, s, e, None, sku)
        if not len(facts):
            return {"rows": []}
        d = M.summarise(facts, ["date"])
        return clean({"metric": metric, "rows": [{"date": r.date.date(), metric: getattr(
            r, metric)} for r in d.itertuples()]})

    def sale_event(self, name: str, brand: str | None = None) -> dict:
        """How a past sale went: KPIs during it, 14 days before it, and the lift.
        ``name`` is an event name or series ("Great Indian Festival 2025", "prime day")."""
        e = _find_event(name, self.today())
        pids = self.brands(brand)
        during = self.get_kpis(e.start, e.end, brand)
        pre_s, pre_e = e.start - timedelta(days=21), e.start - timedelta(days=8)
        before = self.get_kpis(pre_s, pre_e, brand)
        per_day = {}
        for k in ("spend", "ad_sales", "orders"):
            a, b = during.get(k), before.get(k)
            if a is not None and b:
                per_day[k] = (a / e.days) / (b / 14)
        prev = cal.previous_of(e)
        return clean({"event": e.name, "brand": self.brand_name(pids), "start": e.start,
                      "end": e.end, "days": e.days, "during": during,
                      "baseline_14_days_before": {"start": pre_s, "end": pre_e, **before},
                      "daily_lift_vs_baseline": per_day,
                      "previous_edition": prev.name if prev else None})

    def compare_sale_events(self, name: str, brand: str | None = None) -> dict:
        """A sale against the previous edition of the same sale (e.g. this year's Great
        Indian Festival against last year's)."""
        clean_name = re.sub(r"last year'?s?|previous|this year'?s?", "", name.lower())
        e = _find_event(clean_name, self.today())
        prev = cal.previous_of(e)
        if prev is None:
            raise ToolError(f"no earlier edition of {e.name} in the calendar")
        cur, old = self.sale_event(e.name, brand), self.sale_event(prev.name, brand)
        change = {}
        for k in ("spend", "ad_sales", "orders", "roas", "acos"):
            a, b = cur["during"].get(k), old["during"].get(k)
            if a is not None and b:
                change[k] = (a - b) / b
        return clean({"current": cur, "previous": old, "change_pct": change})

    def explain_change(self, start: str, end: str, brand: str | None = None,
                       sku: str | None = None, campaign: str | None = None) -> dict:
        """Why ACoS moved between the previous period and this one: splits the change
        into CPC, conversion rate and order value, and names the campaigns behind it."""
        s, e = _d(start), _d(end)
        c = self.compare(s, e, "previous", brand, campaign, sku)
        cur, ref = c["current"], c["reference"]
        out = {"current": cur, "reference": ref}

        def ratio(k):
            return cur[k] / ref[k] if cur.get(k) and ref.get(k) else None
        aov_c = cur["ad_sales"] / cur["orders"] if cur.get("orders") else None
        aov_r = ref["ad_sales"] / ref["orders"] if ref.get("orders") else None
        # ACoS = CPC / (CVR x AOV), so the ACoS ratio = CPC ratio / CVR ratio / AOV ratio
        contrib = {}
        if ratio("cpc"):
            contrib["cost per click"] = math.log(ratio("cpc"))
        if ratio("cvr"):
            contrib["conversion rate"] = -math.log(ratio("cvr"))
        if aov_c and aov_r:
            contrib["order value"] = -math.log(aov_c / aov_r)
        out["acos_change_contributions"] = contrib  # log-points; they sum to log(ACoS ratio)
        out["drivers"] = {"acos_ratio": ratio("acos"), "cpc_ratio": ratio("cpc"),
                          "cvr_ratio": ratio("cvr"),
                          "aov_ratio": aov_c / aov_r if aov_c and aov_r else None,
                          "aov_current": aov_c, "aov_reference": aov_r}
        pids = self.brands(brand)
        rs, re_ = A.compare_periods(s, e)["previous period"]
        if sku:
            out["note"] = "product-level change; campaign split not available per SKU"
        else:
            now = A.campaign_daily(self.db, pids, s, e)
            then = A.campaign_daily(self.db, pids, rs, re_)
            if len(now) and len(then):
                a = M.summarise(now, ["campaign"]).set_index("campaign")
                b = M.summarise(then, ["campaign"]).set_index("campaign")
                j = a[["spend", "ad_sales", "acos"]].join(
                    b[["spend", "ad_sales", "acos"]], rsuffix="_before", how="outer").fillna(0)
                j["extra_spend_vs_sales"] = (j.spend - j.spend_before) - (
                    (j.ad_sales - j.ad_sales_before) * (ref.get("acos") or 0))
                top = j.sort_values("extra_spend_vs_sales", ascending=False).head(3)
                out["campaigns_driving_it"] = top.reset_index().to_dict("records")
        out["agent_actions_in_period"] = self.agent_actions(
            brand=brand, since=s.isoformat(), until=e.isoformat(), limit=5)["actions"]
        return clean(out)

    def agent_actions(self, brand: str | None = None, since: str | None = None,
                      until: str | None = None, status: str | None = None,
                      limit: int = 20) -> dict:
        """What AdPilot did (or proposed, or was blocked from doing), newest first."""
        pids = self.brands(brand)
        t = S.decisions
        since_dt = datetime.combine(_d(since), datetime.min.time()) if since else (
            datetime.combine(self.today(), datetime.min.time()) - timedelta(days=1))
        q = select(t).where(and_(t.c.profile_id.in_(pids), t.c.created_at >= since_dt,
                                 t.c.status != "superseded"))
        if until:
            q = q.where(t.c.created_at < datetime.combine(_d(until) + timedelta(days=1),
                                                          datetime.min.time()))
        q = q.where(t.c.status == status) if status else q.where(
            t.c.status.in_(["executed", "reverted", "blocked", "proposed"]))
        with self.db.connect() as cx:
            rows = [dict(r._mapping) for r in cx.execute(
                q.order_by(t.c.created_at.desc()).limit(int(limit)))]
            counts = dict(cx.execute(select(t.c.status, func.count()).where(and_(
                t.c.profile_id.in_(pids), t.c.created_at >= since_dt,
                t.c.status != "superseded")).group_by(t.c.status)).all())
        return clean({"since": since_dt, "counts": counts, "actions": [
            {"at": r["created_at"], "status": r["status"], "module": r["module"],
             "action": r["action"], "what": (r["evidence"] or {}).get("label"),
             "from": r["current_value"], "to": r["proposed_value"],
             "why": r["explanation"] or r["skip_reason"]} for r in rows]})

    def alerts(self, brand: str | None = None) -> dict:
        """Open alerts: business monitors and data-feed health."""
        from adpilot.engine.monitors import open_alerts
        pids = self.brands(brand)
        names = self._acc.set_index("profile_id")["name"].to_dict()
        out = [{"brand": names.get(a["profile_id"]), "severity": a["severity"],
                "title": a["title"], "since": a["opened_at"], "message": a["message"]}
               for p in pids for a in open_alerts(self.db, p)]
        return clean({"alerts": out})


    def budget_pace(self, brand: str | None = None) -> dict:
        """This month's spend against each brand's monthly budget and the forecast."""
        from adpilot.engine import pacing as P
        today = self.today() + timedelta(days=1)
        out = []
        for pid in self.brands(brand):
            b = P.budgets_for(self.db, pid, today).get("")
            if not b:
                out.append({"brand": self.brand_name([pid]), "monthly_budget": None})
                continue
            f = P.forecast(self.db, pid, b, today)
            out.append({"brand": self.brand_name([pid]), "month": f"{today:%B %Y}",
                        "monthly_budget": b, "spent": round(f.spent),
                        "forecast": round(f.projected), "status": f.status,
                        "room_per_day": round(f.ideal_daily), "days_left": f.days_left})
        return clean({"brands": out})

    def share_of_voice(self, brand: str, queries: int = 15) -> dict:
        """Brand Analytics query shares and top-of-search share on brand-name keywords."""
        from adpilot.engine import share as SH
        pids = self.brands(brand)
        if len(pids) != 1:
            raise ToolError(f"name one brand (got {brand!r})")
        pid = pids[0]
        q = SH.query_share(self.db, [pid])
        out: dict = {"brand": self.brand_name([pid])}
        if len(q):
            wk = q["week_start"].max()
            last = q[q["week_start"] == wk].sort_values("query_volume", ascending=False)
            out["week_start"] = str(wk)
            out["queries"] = [{"query": r.search_query, "searches": int(r.query_volume),
                               "impression_share": round(r.impression_share, 4),
                               "click_share": round(r.click_share, 4),
                               "purchase_share": round(r.purchase_share, 4)}
                              for r in last.head(min(int(queries), 50)).itertuples()]
        kws = SH.branded_keywords(self.db, pid, out["brand"])
        if len(kws):
            end = self.today()
            d = SH.top_share_daily(self.db, [pid], end - timedelta(days=13), end,
                                   kws["target_id"].tolist())
            cut = end - timedelta(days=6)
            out["brand_terms_top_of_search_share"] = {
                "last_7_days": SH.weighted_share(d[d["date"] >= cut]),
                "previous_7_days": SH.weighted_share(d[d["date"] < cut])}
        return clean(out)

    def ad_types(self, start: str, end: str, brand: str | None = None) -> dict:
        """Sponsored Products, Brands and Display side by side, with new-to-brand orders."""
        from adpilot.engine.sbsd import sbsd_summary
        pids = self.brands(brand)
        s, e = _d(start), _d(end)
        camp, _, _ = self._facts(pids, s, e)
        k = M.kpis(camp)
        rows = [{"ad_type": "Sponsored Products", "spend": k.get("spend"),
                 "ad_sales": k.get("ad_sales"), "orders": k.get("orders"),
                 "acos": k.get("acos")}]
        x = sbsd_summary(self.db, pids, s, e)
        names = {"SB": "Sponsored Brands", "SD": "Sponsored Display"}
        for prod, g in x.groupby("ad_product") if len(x) else ():
            sp, sa = float(g.spend.sum()), float(g.ad_sales.sum())
            rows.append({"ad_type": names[prod], "spend": sp, "ad_sales": sa,
                         "orders": int(g.orders.sum()), "acos": sp / sa if sa else None,
                         "new_to_brand_orders": int(g.ntb_orders.sum()),
                         "new_to_brand_sales": float(g.ntb_sales.sum())})
        tot_sp = sum(r["spend"] or 0 for r in rows)
        tot_sa = sum(r["ad_sales"] or 0 for r in rows)
        return clean({"brand": self.brand_name(pids), "start": start, "end": end,
                      "by_ad_type": rows, "all_ad_types": {
                          "spend": tot_sp, "ad_sales": tot_sa,
                          "acos": tot_sp / tot_sa if tot_sa else None}})


def _find_event(name: str, today: date) -> cal.SaleEvent:
    n = name.lower()
    past = [e for e in cal.EVENTS if e.start <= today]
    exact = [e for e in past if e.name.lower() == n]
    if exact:
        return exact[0]
    aliases = {"gif": "gif", "great indian": "gif", "festival": "gif", "diwali": "gif",
               "prime day": "prime_day", "republic": "republic_day"}
    series = next((v for k, v in aliases.items() if k in n), None)
    cands = [e for e in past if (series and e.series == series) or n in e.name.lower()]
    years = [y for y in range(2020, 2031) if str(y) in n]
    if years:
        cands = [e for e in cands if e.start.year == years[0]]
    if not cands:
        raise ToolError(f"no past sale matching {name!r}; known: "
                        f"{', '.join(e.name for e in past)}")
    if "last year" in n or "previous" in n:
        latest = max(cands, key=lambda e: e.start)
        older = [e for e in cands if e.start < latest.start]
        return max(older, key=lambda e: e.start) if older else latest
    return max(cands, key=lambda e: e.start)


# ------------------------------------------------------------ tool schemas
def _obj(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required,
            "additionalProperties": False}


_DATE = {"type": "string", "description": "YYYY-MM-DD, inclusive"}
_BRAND = {"type": ["string", "null"], "description": "Brand name, or null for all brands"}
_SKU = {"type": ["string", "null"], "description": "SKU code or product words, e.g. 'air fryer'"}
_CAMP = {"type": ["string", "null"], "description": "Part of a campaign name"}

TOOL_SPECS = [
    {"name": "list_accounts", "description": "Brands, their products (SKU and name), live "
     "campaign counts, and today's date. Call first if unsure of names.",
     "input_schema": _obj({}, [])},
    {"name": "get_kpis", "description": "Headline KPIs (spend, ad sales, orders, ROAS, ACoS, "
     "TACoS, CPC, CTR, CVR, organic sales) for a date range.",
     "input_schema": _obj({"start": _DATE, "end": _DATE, "brand": _BRAND,
                           "campaign": _CAMP, "sku": _SKU},
                          ["start", "end", "brand", "campaign", "sku"])},
    {"name": "compare", "description": "KPIs for a range against the previous period of "
     "equal length or the same period last year, with % changes.",
     "input_schema": _obj({"start": _DATE, "end": _DATE,
                           "against": {"type": "string", "enum": ["previous", "last_year"]},
                           "brand": _BRAND, "campaign": _CAMP, "sku": _SKU},
                          ["start", "end", "against", "brand", "campaign", "sku"])},
    {"name": "rank", "description": "Top (or bottom) campaigns, products, search terms or "
     "brands by a metric. only_without_orders finds wasted spend.",
     "input_schema": _obj({"start": _DATE, "end": _DATE,
                           "level": {"type": "string", "enum": LEVELS},
                           "metric": {"type": "string", "enum": METRICS}, "brand": _BRAND,
                           "n": {"type": "integer"}, "ascending": {"type": "boolean"},
                           "only_without_orders": {"type": "boolean"},
                           "min_clicks": {"type": "integer"}},
                          ["start", "end", "level", "metric", "brand", "n", "ascending",
                           "only_without_orders", "min_clicks"])},
    {"name": "daily", "description": "One metric per day for a range.",
     "input_schema": _obj({"start": _DATE, "end": _DATE,
                           "metric": {"type": "string", "enum": METRICS},
                           "brand": _BRAND, "sku": _SKU},
                          ["start", "end", "metric", "brand", "sku"])},
    {"name": "sale_event", "description": "How a past sale event went: KPIs during it, the "
     "14 days before, and the daily lift. Accepts names like 'Great Indian Festival 2025' "
     "or 'last year's Prime Day'.",
     "input_schema": _obj({"name": {"type": "string"}, "brand": _BRAND}, ["name", "brand"])},
    {"name": "compare_sale_events", "description": "A sale event against the previous "
     "edition of the same sale (e.g. this year's Great Indian Festival vs last year's).",
     "input_schema": _obj({"name": {"type": "string"}, "brand": _BRAND}, ["name", "brand"])},
    {"name": "explain_change", "description": "Why ACoS changed versus the previous period "
     "of equal length: CPC, conversion rate and order value ratios, the campaigns behind "
     "it, and AdPilot's actions in the period.",
     "input_schema": _obj({"start": _DATE, "end": _DATE, "brand": _BRAND, "sku": _SKU,
                           "campaign": _CAMP}, ["start", "end", "brand", "sku", "campaign"])},
    {"name": "agent_actions", "description": "Changes AdPilot made, proposed, or was "
     "blocked from making, with reasons. Defaults to the last 24 hours.",
     "input_schema": _obj({"brand": _BRAND, "since": {"type": ["string", "null"]},
                           "until": {"type": ["string", "null"]},
                           "status": {"type": ["string", "null"], "enum": [
                               "executed", "reverted", "blocked", "proposed", None]},
                           "limit": {"type": "integer"}},
                          ["brand", "since", "until", "status", "limit"])},
    {"name": "alerts", "description": "Open alerts (anomalies, stock, listing problems, "
     "sales slumps such as bad reviews, sale events, data feeds).",
     "input_schema": _obj({"brand": _BRAND}, ["brand"])},
    {"name": "budget_pace", "description": "This month's spend against each brand's monthly "
     "budget: spent so far, month-end forecast, over/under/on pace, daily room left.",
     "input_schema": _obj({"brand": _BRAND}, ["brand"])},
    {"name": "share_of_voice", "description": "One brand's share of impressions, clicks and "
     "purchases on its top searches (Brand Analytics, weekly) and its top-of-search share "
     "on its own brand-name keywords (last 7 days vs the 7 before).",
     "input_schema": _obj({"brand": {"type": "string"},
                           "queries": {"type": "integer"}}, ["brand", "queries"])},
    {"name": "ad_types", "description": "Sponsored Products, Sponsored Brands and Sponsored "
     "Display side by side for a date range: spend, ad sales, orders, ACoS, and new-to-brand "
     "orders (SB/SD), plus the total across all ad types. get_kpis and the other tools cover "
     "Sponsored Products only.",
     "input_schema": _obj({"start": _DATE, "end": _DATE, "brand": _BRAND},
                          ["start", "end", "brand"])},
]


def run_tool(tools: Tools, name: str, args: dict) -> dict:
    fn = getattr(tools, name if name != "alerts" else "alerts", None)
    if name not in {t["name"] for t in TOOL_SPECS} or fn is None:
        raise ToolError(f"unknown tool {name}")
    return fn(**{k: v for k, v in (args or {}).items() if v is not None})
