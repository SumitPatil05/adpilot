"""AdPilot dashboard (Streamlit).

    streamlit run adpilot/ui/app.py

Agency view (all brands, cross-account) or a single brand; any date range, compared
with the previous period or the same period last year. KPIs are the ones teams
steer by (ROAS, ACoS, TACoS, spend, sales, CPC, CTR, CVR), with organic vs ad sales
and an optional margin guardrail from a cost sheet entered here.
"""
from __future__ import annotations

from datetime import date, timedelta

import altair as alt
import pandas as pd
import streamlit as st
from sqlalchemy import func, select

from adpilot import analytics as A
from adpilot import metrics as M
from adpilot.config import get_settings
from adpilot.store import schema as S

# Reference categorical palette (validated order); text stays in neutral inks.
SERIES = ["#257de0", "#f47230", "#00b894"]
INR = "₹{:,.0f}"

st.set_page_config(page_title="AdPilot", layout="wide")


@st.cache_resource
def engine():
    e = S.make_engine(get_settings().database_url)
    S.create_all(e)
    return e


def latest_day(eng) -> date:
    with eng.connect() as cx:
        h = cx.execute(select(func.max(S.stream_hourly.c.hour))).scalar()
        d = cx.execute(select(func.max(S.fact_placement_daily.c.date))).scalar()
    cands = [x for x in (h.date() if h else None, d) if x]
    return max(cands) if cands else date.today()


def fmt_kpi(name: str, v) -> str:
    if v is None or pd.isna(v):
        return "–"
    if name in ("spend", "ad_sales", "total_sales", "organic_sales"):
        return INR.format(v)
    if name in ("acos", "tacos", "ctr", "cvr", "ad_share_of_sales"):
        return f"{v:.2%}" if name in ("ctr",) else f"{v:.1%}"
    if name == "roas":
        return f"{v:.2f}x"
    if name == "cpc":
        return f"₹{v:,.2f}"
    return f"{v:,.0f}"


LOWER_IS_BETTER = {"spend", "acos", "tacos", "cpc"}
TILES = [("spend", "Spend"), ("ad_sales", "Ad sales"), ("roas", "ROAS"), ("acos", "ACoS"),
         ("tacos", "TACoS"), ("orders", "Orders"), ("cpc", "CPC"), ("ctr", "CTR"),
         ("cvr", "CVR"), ("organic_sales", "Organic sales")]


def kpi_row(cur: dict, ref: dict, ref_label: str):
    cols = st.columns(5)
    for i, (k, label) in enumerate(TILES):
        v, r = cur.get(k), ref.get(k)
        delta = None
        if v is not None and r and not pd.isna(v) and not pd.isna(r) and r != 0:
            delta = f"{(v - r) / abs(r):+.1%} vs {ref_label}"
        cols[i % 5].metric(label, fmt_kpi(k, v), delta,
                           delta_color="inverse" if k in LOWER_IS_BETTER else "normal")


LABELS = {"account": "Brand", "campaign": "Campaign", "sku": "SKU", "placement": "Placement",
          "search_term": "Search term", "spend": "Spend (₹)", "ad_sales": "Ad sales (₹)",
          "total_sales": "Total sales (₹)", "organic_sales": "Organic sales (₹)",
          "profit_after_ads": "Profit after ads (₹)", "roas": "ROAS", "acos": "ACoS",
          "tacos": "TACoS", "cpc": "CPC (₹)", "ctr": "CTR", "cvr": "CVR", "orders": "Orders",
          "impressions": "Impressions", "clicks": "Clicks", "breakeven_acos": "Break-even ACoS",
          "ad_share_of_sales": "Ad share of sales", "loses_money": "Loses money"}


def table(df: pd.DataFrame, cols: list[str], money=("spend", "ad_sales", "total_sales",
                                                      "organic_sales", "profit_after_ads")):
    show = df[cols].copy()
    cfg = {}
    for c in cols:
        label = LABELS.get(c, c)
        if c in money:
            cfg[c] = st.column_config.NumberColumn(label, format="localized")
            show[c] = show[c].round(0)
        elif c in ("acos", "tacos", "cvr", "ctr", "breakeven_acos", "ad_share_of_sales"):
            show[c] = show[c] * 100
            cfg[c] = st.column_config.NumberColumn(label, format="%.1f%%")
        elif c == "roas":
            cfg[c] = st.column_config.NumberColumn(label, format="%.2fx")
        elif c == "cpc":
            cfg[c] = st.column_config.NumberColumn(label, format="%.2f")
        elif c in ("orders", "impressions", "clicks"):
            cfg[c] = st.column_config.NumberColumn(label, format="localized")
        else:
            cfg[c] = st.column_config.Column(label)
    st.dataframe(show, column_config=cfg, hide_index=True, width="stretch")


def trend_chart(daily: pd.DataFrame):
    long = daily.melt("date", ["spend", "ad_sales"], "measure", "value")
    long["measure"] = long["measure"].map({"spend": "Spend", "ad_sales": "Ad sales"})
    base = alt.Chart(long).encode(
        x=alt.X("date:T", title=None),
        y=alt.Y("value:Q", title="₹ per day", axis=alt.Axis(format=",.0f", grid=True)),
        color=alt.Color("measure:N", scale=alt.Scale(domain=["Spend", "Ad sales"],
                                                     range=SERIES[:2]),
                        legend=alt.Legend(orient="top", title=None)))
    hover = alt.selection_point(fields=["date"], nearest=True, on="pointerover", empty=False)
    lines = base.mark_line(strokeWidth=2)
    pts = base.mark_point(size=60, filled=True).encode(
        opacity=alt.condition(hover, alt.value(1), alt.value(0)),
        tooltip=[alt.Tooltip("date:T", format="%a %d %b %Y"), "measure:N",
                 alt.Tooltip("value:Q", format=",.0f", title="₹")]).add_params(hover)
    rule = alt.Chart(long).mark_rule(color="#999").encode(x="date:T").transform_filter(hover)
    st.altair_chart((lines + pts + rule).properties(height=260), width="stretch")


def acos_chart(daily: pd.DataFrame):
    d = daily.assign(acos_pct=daily["acos"] * 100)
    c = alt.Chart(d).mark_line(strokeWidth=2, color=SERIES[0]).encode(
        x=alt.X("date:T", title=None),
        y=alt.Y("acos_pct:Q", title="ACoS %", scale=alt.Scale(zero=True)),
        tooltip=[alt.Tooltip("date:T", format="%a %d %b %Y"),
                 alt.Tooltip("acos_pct:Q", format=".1f", title="ACoS %")])
    st.altair_chart(c.properties(height=180), width="stretch")


def today_strip(eng, pids, today):
    with eng.connect() as cx:
        h = cx.execute(select(func.max(S.stream_hourly.c.hour)).where(
            S.stream_hourly.c.profile_id.in_(pids))).scalar()
    t = A.campaign_daily(eng, pids, today, today)
    if not len(t) or h is None or h.date() != today:
        return
    k = M.kpis(t)
    st.subheader(f"Today so far, to {h + timedelta(hours=1):%H:%M}")
    cols = st.columns(5)
    for col, (key, label) in zip(cols, [("spend", "Spend"), ("ad_sales", "Ad sales"),
                                        ("acos", "ACoS"), ("orders", "Orders"),
                                        ("clicks", "Clicks")]):
        col.metric(label, fmt_kpi(key, k.get(key)))
    st.caption("Live from Amazon Marketing Stream, hourly. Today's sales are early figures.")
    st.divider()


def monitor_alerts(eng, pids, accts):
    """Business alerts raised by AdPilot's monitors around the clock."""
    from adpilot.engine.monitors import open_alerts
    names = dict(zip(accts["profile_id"], accts["name"]))
    rows = [a for p in pids for a in open_alerts(eng, p)]
    if not rows:
        return
    order = {"critical": 0, "warning": 1, "info": 2}
    st.subheader("Alerts")
    for a in sorted(rows, key=lambda a: (order.get(a["severity"], 3), a["opened_at"])):
        show = {"critical": st.error, "warning": st.warning}.get(a["severity"], st.info)
        show(f"**{names.get(a['profile_id'], '')}: {a['title']}** "
             f"(since {a['opened_at']:%d %b %H:%M}). {a['message']}")


def main():
    eng = engine()
    accts = A.accounts(eng)
    if not len(accts):
        st.info("No accounts yet. Run the pipeline setup first: "
                "`python -m adpilot.pipeline.worker --setup --cycles 1`.")
        return
    today = latest_day(eng)

    with st.sidebar:
        st.title("AdPilot")
        view = st.radio("View", ["Agency: all brands", "Single brand"], horizontal=False)
        if view == "Single brand":
            name = st.selectbox("Brand", accts["name"].tolist())
            pids = accts.loc[accts["name"] == name, "profile_id"].tolist()
        else:
            pids = accts["profile_id"].tolist()
        preset = st.selectbox("Date range", ["Last 7 days", "Last 14 days", "Last 30 days",
                                             "Month to date", "Last 90 days", "Custom"], 1)
        n = {"Last 7 days": 7, "Last 14 days": 14, "Last 30 days": 30, "Last 90 days": 90}
        last = today - timedelta(days=1)  # last complete day; today has its own strip
        if preset == "Custom":
            rng = st.date_input("From / to", (last - timedelta(days=13), last),
                                min_value=today - timedelta(days=730), max_value=today)
            start, end = (rng if isinstance(rng, tuple) and len(rng) == 2 else (rng, rng))
        elif preset == "Month to date":
            start, end = last.replace(day=1), last
        else:
            start, end = last - timedelta(days=n[preset] - 1), last
        compare = st.radio("Compare with", list(A.compare_periods(start, end)))
        st.caption("Ranges end with the last complete day. Conversions take up to 3 days to "
                   "settle on Amazon, so the most recent days' sales still rise.")

    st.header("Performance" + ("" if view.startswith("Agency") else f": {name}"))

    with eng.connect() as cx:
        al = cx.execute(select(S.health_alerts).where(
            S.health_alerts.c.resolved_at.is_(None),
            (S.health_alerts.c.profile_id.in_(pids)) | S.health_alerts.c.profile_id.is_(None)
        )).fetchall()
    for a in al:
        (st.error if a.severity == "critical" else st.warning)(f"Data health: {a.message}",
                                                                icon="⚠️")

    monitor_alerts(eng, pids, accts)
    today_strip(eng, pids, today)
    camp = A.campaign_daily(eng, pids, start, end)
    ads_sku, tot = A.sku_daily(eng, pids, start, end)
    if not len(camp):
        st.info("No data for this range.")
        return
    total = float(tot["total_sales"].sum()) if len(tot) else None
    cur = M.kpis(camp, total_sales=total)
    rs, re_ = A.compare_periods(start, end)[compare]
    ref_camp = A.campaign_daily(eng, pids, rs, re_)
    _, ref_tot = A.sku_daily(eng, pids, rs, re_)
    ref = M.kpis(ref_camp, total_sales=float(ref_tot["total_sales"].sum()) if len(
        ref_tot) else None) if len(ref_camp) else {}
    st.subheader(f"{start:%d %b} to {end:%d %b %Y}")
    st.caption(f"Compared with {compare}: {rs:%d %b %Y} to {re_:%d %b %Y}")
    kpi_row(cur, ref, compare)

    daily = M.summarise(camp, ["date"])
    left, right = st.columns([3, 2])
    with left:
        st.subheader("Spend and ad sales per day")
        trend_chart(daily)
    with right:
        st.subheader("ACoS per day")
        acos_chart(daily)

    tabs = st.tabs(["Brands", "Campaigns", "Products", "Placements", "Search terms",
                    "Goals and limits", "Decisions", "Rules", "Cost sheet"])
    ts_acc = A.total_sales_by_account(tot)
    with tabs[0]:
        acc = M.summarise(camp, ["profile_id", "account"], total_sales=ts_acc)
        table(acc.sort_values("spend", ascending=False),
              ["account", "spend", "ad_sales", "roas", "acos", "tacos", "total_sales",
               "organic_sales", "orders", "cpc", "ctr", "cvr"])
    with tabs[1]:
        c = M.summarise(camp, ["account", "campaign"])
        table(c.sort_values("spend", ascending=False),
              ["account", "campaign", "spend", "ad_sales", "roas", "acos", "orders",
               "impressions", "clicks", "cpc", "ctr", "cvr"])
    with tabs[2]:
        if len(ads_sku):
            sku = M.summarise(ads_sku, ["profile_id", "sku"], total_sales=tot)
            costs = A.sku_costs(eng, pids)
            cols = ["sku", "spend", "ad_sales", "total_sales", "organic_sales",
                    "ad_share_of_sales", "roas", "acos", "tacos", "orders"]
            if len(costs):
                sku = M.add_margin_guardrail(sku, M.unit_economics(costs))
                cols += ["breakeven_acos", "profit_after_ads", "loses_money"]
                st.caption("Margin guardrail on: break-even ACoS comes from the cost sheet. "
                           "'Loses money' means ACoS is above break-even.")
            table(sku.sort_values("spend", ascending=False), cols)
    with tabs[3]:
        pl = A.campaign_daily(eng, pids, start, end, by_placement=True)
        p = M.summarise(pl, ["placement"])
        table(p, ["placement", "spend", "ad_sales", "roas", "acos", "impressions", "clicks",
                  "ctr", "cvr", "cpc"])
    with tabs[4]:
        stt = A.search_terms(eng, pids, start, min(end, today - timedelta(days=1)))
        if len(stt):
            only = st.radio("Show", ["Top by spend", "Spend with no orders",
                                     "Best converting"], horizontal=True)
            if only == "Spend with no orders":
                stt = stt[stt["orders"] == 0]
            elif only == "Best converting":
                stt = stt[stt["clicks"] >= 20].sort_values("cvr", ascending=False)
            if only != "Best converting":
                stt = stt.sort_values("spend", ascending=False)
            table(stt.head(100), ["search_term", "campaign", "spend", "ad_sales", "orders",
                                  "clicks", "acos", "cvr", "cpc"])
        st.caption("Search terms come from daily reports, so today is not included.")
    with tabs[5]:
        goals_tab(eng, pids)
    with tabs[6]:
        decisions_tab(eng, pids)
    with tabs[7]:
        rules_tab(eng, pids, accts)
    with tabs[8]:
        cost_sheet(eng, pids, accts)


def goals_tab(eng, pids):
    from adpilot.engine import goals as G
    pols = G.load_account_policies(eng)
    names = A.entity_names(eng, "campaign")
    for pid in pids:
        p = pols.get(pid)
        if p is None:
            continue
        st.markdown(f"**{p.name}**: {p.default_goal.describe() if p.default_goal else 'no goal set'}")
        rows = [{"Campaign": names.get(c, c), "Goal": g.describe(), "Note": g.note or ""}
                for c, g in p.campaign_goals.items()]
        if rows:
            st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
        lim = p.limits
        st.caption(
            f"Hard limits: bid step at most {lim.max_bid_change_pct:.0%}, budget step at most "
            f"{lim.max_budget_change_pct:.0%}, daily spend at most "
            f"{lim.daily_spend_ceiling_pct:.0%} of budget, bids ₹{lim.min_bid:g} to "
            f"₹{lim.max_bid:g}, at least {lim.min_clicks_for_bid_change} clicks before a bid "
            f"change, at most {lim.max_actions_per_day} changes a day"
            + (f", {len(lim.protected_campaign_ids)} protected campaign(s)"
               if lim.protected_campaign_ids else "") + ".")
        on = st.toggle("Kill switch: stop all changes for this brand", value=lim.kill_switch,
                       key=f"kill-{pid}")
        if on != lim.kill_switch:
            G.set_kill_switch(eng, pid, on)
            st.rerun()
        st.divider()


def decisions_tab(eng, pids):
    t = S.decisions
    with eng.connect() as cx:
        rows = cx.execute(select(t.c.created_at, t.c.profile_id, t.c.module, t.c.status,
                                 t.c.explanation, t.c.confidence).where(
            t.c.profile_id.in_(pids), t.c.status.in_(["proposed", "skipped", "executed",
                                                      "blocked", "reverted"])).order_by(
            t.c.created_at.desc()).limit(500)).fetchall()
    if not rows:
        st.info("No decisions yet. The engine runs every cycle.")
        return
    df = pd.DataFrame(rows, columns=["When", "profile_id", "Module", "Status", "Explanation",
                                     "Confidence"])
    names = A.accounts(eng).set_index("profile_id")["name"]
    df.insert(1, "Brand", df.pop("profile_id").map(names))
    show = st.radio("Show", ["proposed", "skipped", "all"], horizontal=True,
                    format_func=lambda x: {"proposed": "Actions", "skipped":
                                           "Why AdPilot didn't act", "all": "All"}[x])
    if show != "all":
        df = df[df["Status"] == show]
    st.dataframe(df, hide_index=True, width="stretch", column_config={
        "Explanation": st.column_config.TextColumn(width="large"),
        "Confidence": st.column_config.ProgressColumn(min_value=0, max_value=1, format="%.2f")})


def rules_tab(eng, pids, accts):
    from adpilot.engine.targeting import ACTIONS, METRICS, OPS, save_rule
    with eng.connect() as cx:
        rules = cx.execute(select(S.rules)).fetchall()
    if rules:
        st.dataframe(pd.DataFrame([{
            "Rule": r.name, "Brand": "All" if r.profile_id is None else
            accts.set_index("profile_id")["name"].get(r.profile_id), "Applies to": r.scope,
            "When": " and ".join(f"{c['metric']} {c['op']} {c['value']}" for c in r.conditions),
            "Then": f"{r.action['type']} {r.action.get('value', '')}".strip(),
            "Window": f"{r.window_days} days", "On": r.enabled} for r in rules]),
            hide_index=True, width="stretch")
    with st.form("new-rule"):
        st.write("New rule: AdPilot checks it every cycle, inside the brand's hard limits.")
        c1, c2, c3 = st.columns(3)
        name = c1.text_input("Name", "Pause keywords that never convert")
        scope = c2.selectbox("Applies to", list(ACTIONS))
        window = c3.number_input("Look back (days)", 1, 60, 14)
        c4, c5, c6 = st.columns(3)
        metric = c4.selectbox("If", sorted(METRICS), index=sorted(METRICS).index("spend"))
        op = c5.selectbox("is", list(OPS), index=1)
        value = c6.number_input("value (fractions for ACoS, CTR, CVR)", value=500.0)
        c7, c8, c9 = st.columns(3)
        metric2 = c7.selectbox("and", ["(none)", *sorted(METRICS)],
                               index=1 + sorted(METRICS).index("orders"))
        op2 = c8.selectbox("is ", list(OPS), index=2)
        value2 = c9.number_input("value ", value=1.0)
        a1, a2, a3 = st.columns(3)
        action = a1.selectbox("Then", sorted(ACTIONS[scope]))
        amount = a2.number_input("by % (bid_pct, budget_pct)", value=-20.0)
        brand = a3.selectbox("Brand", ["All brands", *accts["name"].tolist()])
        if st.form_submit_button("Save rule"):
            conds = [{"metric": metric, "op": op, "value": value}]
            if metric2 != "(none)":
                conds.append({"metric": metric2, "op": op2, "value": value2})
            pid = None if brand == "All brands" else int(
                accts.loc[accts["name"] == brand, "profile_id"].iloc[0])
            try:
                save_rule(eng, {"profile_id": pid, "name": name, "scope": scope,
                                "window_days": int(window), "conditions": conds,
                                "action": {"type": action, "value": amount}})
                st.success("Rule saved.")
            except ValueError as e:
                st.error(str(e))


def cost_sheet(eng, pids, accts):
    st.write("Optional. Enter unit costs per SKU to switch on the margin guardrail, so "
             "AdPilot never scales a campaign that loses money. Stored in AdPilot; nothing "
             "is uploaded.")
    with eng.connect() as cx:
        skus = cx.execute(select(S.entities.c.profile_id, S.entities.c.name).where(
            S.entities.c.entity_type == "productAd", S.entities.c.profile_id.in_(pids))
        ).fetchall()
    base = pd.DataFrame(sorted(set(skus)), columns=["profile_id", "sku"])
    costs = A.sku_costs(eng, pids)
    if len(costs):
        base = base.merge(costs.drop(columns=["updated_at"]), how="left",
                          on=["profile_id", "sku"])
    for c, d in (("selling_price", None), ("cogs", None), ("gst_pct", 0.18),
                 ("amazon_fee_pct", 0.15), ("shipping_per_unit", 60.0), ("return_rate", 0.05)):
        if c not in base:
            base[c] = d
    base["brand"] = base["profile_id"].map(accts.set_index("profile_id")["name"])
    edited = st.data_editor(base[["brand", "sku", "selling_price", "cogs", "gst_pct",
                                  "amazon_fee_pct", "shipping_per_unit", "return_rate"]],
                            disabled=["brand", "sku"], hide_index=True,
                            width="stretch")
    if st.button("Save cost sheet"):
        edited["profile_id"] = base["profile_id"]
        rows = [r for r in edited.drop(columns=["brand"]).to_dict("records")
                if pd.notna(r["selling_price"]) and pd.notna(r["cogs"])]
        A.save_sku_costs(eng, rows)
        st.success(f"Saved {len(rows)} SKUs.")


main()
