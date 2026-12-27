"""AdPilot dashboard (Streamlit).

    streamlit run adpilot/ui/app.py

Agency view (all brands, cross-account) or a single brand; any date range, compared
with the previous period or the same period last year. KPIs are the ones teams
steer by (ROAS, ACoS, TACoS, spend, sales, CPC, CTR, CVR), with organic vs ad sales
and an optional margin guardrail from a cost sheet entered here.
"""
from __future__ import annotations

import io
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import altair as alt
import httpx
import pandas as pd
import streamlit as st
from sqlalchemy import and_, func, select

from adpilot import analytics as A
from adpilot import metrics as M
from adpilot.config import get_settings
from adpilot.store import schema as S

# Reference categorical palette (validated order); text stays in neutral inks.
SERIES = ["#257de0", "#f47230", "#00b894"]
INR = "₹{:,.0f}"

st.set_page_config(page_title="AdPilot", layout="wide")


def _password_gate() -> None:
    """Hosted demo: ask for ADPILOT_DASHBOARD_PASSWORD once per browser session."""
    import hmac
    import os
    want = os.getenv("ADPILOT_DASHBOARD_PASSWORD")
    if not want or st.session_state.get("signed_in"):
        return
    box = st.empty()  # cleared on success, so no trace of the form stays on the page
    with box.container():
        st.title("AdPilot")
        pw = st.text_input("Password", type="password")
        if pw and hmac.compare_digest(pw.encode(), want.encode()):
            st.session_state["signed_in"] = True
            box.empty()
            st.rerun()
        if pw:
            st.error("That password is not right.")
    st.stop()


@st.cache_resource
def engine():
    e = S.make_engine(get_settings().database_url)
    S.create_all(e)
    return e


USER = None  # the signed-in user (adpilot.auth.User), or None when sign-in is off


def _sign_in(eng) -> None:
    """Email and password sign-in once any user exists; else the old shared password."""
    global USER
    from adpilot import auth
    if not auth.any_users(eng):
        USER = None
        _password_gate()
        return
    uid = st.session_state.get("user_id")
    out = st.session_state.get("signed_out")
    USER = auth.get_user(eng, uid) if uid else None if out else auth.user_from_token(
        eng, st.context.cookies.get(COOKIE))  # a page refresh keeps you signed in
    if USER and not uid:
        st.session_state["user_id"] = USER.id
    if USER and st.session_state.pop("set_cookie", False):
        _cookie(auth.session_token(USER), auth.SESSION_HOURS * 3600)
    if USER:
        st.session_state["user_name"] = USER.name
        return
    if out:
        _cookie("", 0)  # the flag stays for this browser tab, so the old cookie is ignored
    box = st.empty()
    with box.container():
        st.title("Sign in to AdPilot")
        with st.form("signin"):
            email = st.text_input("Email")
            pw = st.text_input("Password", type="password")
            go = st.form_submit_button("Sign in", type="primary")
        if go:
            u = auth.authenticate(eng, email, pw)
            if u:
                st.session_state["user_id"] = u.id
                st.session_state["set_cookie"] = True
                st.session_state.pop("signed_out", None)
                box.empty()
                st.rerun()
            st.error("That email and password don't match an account.")
    st.stop()


COOKIE = "adpilot_session"


def _cookie(value: str, max_age: int) -> None:
    """Set (or with max_age 0, clear) the sign-in cookie in the browser."""
    import streamlit.components.v1 as components
    secure = "; Secure" if st.context.url.startswith("https") else ""
    components.html(f"<script>window.parent.document.cookie = '{COOKIE}={value}; path=/; "
                    f"max-age={max_age}; SameSite=Strict{secure}';</script>", height=0)


def can_edit() -> bool:
    """Viewers (a brand's own people) can look but not change anything."""
    return USER is None or USER.can_edit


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
    tiles = [(k, label) for k, label in TILES  # skip what can't be known at this level
             if cur.get(k) is not None and not pd.isna(cur.get(k))]
    cols = st.columns(5)
    for i, (k, label) in enumerate(tiles):
        v, r = cur.get(k), ref.get(k)
        delta = None
        if v is not None and r and not pd.isna(v) and not pd.isna(r) and r != 0:
            delta = f"{(v - r) / abs(r):+.1%}"
        cols[i % 5].metric(label, fmt_kpi(k, v), delta,
                           delta_color="inverse" if k in LOWER_IS_BETTER else "normal")


LABELS = {"account": "Brand", "campaign": "Campaign", "sku": "SKU", "placement": "Placement",
          "search_term": "Search term", "spend": "Spend (₹)", "ad_sales": "Ad sales (₹)",
          "total_sales": "Total sales (₹)", "organic_sales": "Organic sales (₹)",
          "profit_after_ads": "Profit after ads (₹)", "roas": "ROAS", "acos": "ACoS",
          "tacos": "TACoS", "cpc": "CPC (₹)", "ctr": "CTR", "cvr": "CVR", "orders": "Orders",
          "impressions": "Impressions", "clicks": "Clicks", "breakeven_acos": "Break-even ACoS",
          "ad_share_of_sales": "Ad share of sales", "loses_money": "Loses money",
          "state": "State", "targeting": "Targeting", "budget": "Daily budget (₹)",
          "budget_use": "Budget use"}


def table(df: pd.DataFrame, cols: list[str], money=("spend", "ad_sales", "total_sales",
                                                      "organic_sales", "profit_after_ads",
                                                      "budget"), two_dp=("cpc",)):
    show = df[cols].copy()
    cfg = {}
    for c in cols:
        label = LABELS.get(c, c)
        if c in money:
            cfg[c] = st.column_config.NumberColumn(label, format="localized")
            show[c] = show[c].round(0)
        elif c in ("acos", "tacos", "cvr", "ctr", "breakeven_acos", "ad_share_of_sales",
                   "budget_use"):
            show[c] = show[c] * 100
            cfg[c] = st.column_config.NumberColumn(label, format="%.1f%%")
        elif c == "roas":
            cfg[c] = st.column_config.NumberColumn(label, format="%.2fx")
        elif c in two_dp:
            cfg[c] = st.column_config.NumberColumn(label, format="%.2f")
        elif c in ("orders", "impressions", "clicks"):
            cfg[c] = st.column_config.NumberColumn(label, format="localized")
        else:
            cfg[c] = st.column_config.Column(label)
    st.dataframe(show, column_config=cfg, hide_index=True, width="stretch",
                 height=min(38 + 35 * len(show), 640))
    _excel_button(df[cols].rename(columns=LABELS), "_".join(cols[:2]))


def _excel_button(df: pd.DataFrame, name: str):
    """Excel download under a table (the table's own toolbar already offers CSV)."""
    n = st.session_state["_xl_n"] = st.session_state.get("_xl_n", 0) + 1
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        df.to_excel(xw, index=False, sheet_name="AdPilot")
    st.download_button("Excel", buf.getvalue(), f"adpilot_{name}_{V.start:%Y%m%d}-"
                       f"{V.end:%Y%m%d}.xlsx", icon=":material/download:", key=f"xl{n}",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                       type="tertiary")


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
                                        ("acos", "ACoS (early)"), ("orders", "Orders"),
                                        ("clicks", "Clicks")]):
        col.metric(label, fmt_kpi(key, k.get(key)))
    st.caption("Live from Amazon Marketing Stream, hourly. Most orders arrive hours to days "
               "after the click, so today's sales and ACoS look worse than they will end up.")
    st.divider()


def monitor_alerts(eng, pids, accts):
    """Business alerts raised by AdPilot's monitors around the clock."""
    from adpilot.engine.monitors import open_alerts
    names = dict(zip(accts["profile_id"], accts["name"]))
    rows = [a for p in pids for a in open_alerts(eng, p)]
    if not rows:
        return
    order = {"critical": 0, "warning": 1, "info": 2}
    st.subheader(f"Alerts ({len(rows)})")
    for a in sorted(rows, key=lambda a: (order.get(a["severity"], 3), a["opened_at"])):
        show = {"critical": st.error, "warning": st.warning}.get(a["severity"], st.info)
        show(f"**{names.get(a['profile_id'], '')}: {a['title']}** "
             f"(since {a['opened_at']:%d %b %H:%M}). {a['message']}")


CSS = """
<style>
.block-container {padding-top: 2.2rem; max-width: 1400px;}
[data-testid="stMetric"] {background: #f7f8fa; border: 1px solid #e3e6ea; border-radius: 10px;
    padding: 10px 14px;}
[data-testid="stMetricLabel"] p {color: #5b6573; font-size: 0.82rem;}
[data-testid="stMetricValue"] {font-size: 1.55rem;}
h1 {font-size: 1.9rem !important;}
h3 {margin-top: 0.6rem;}
</style>
"""


@dataclass
class View:
    """What the sidebar selected: which brands, which dates, compared with what."""

    eng: object
    accts: pd.DataFrame
    pids: list
    brand: str | None
    start: date
    end: date
    compare: str
    ref: tuple
    today: date

    @property
    def title(self) -> str:
        return self.brand or "All brands"


def sidebar(eng, accts, today) -> View:
    with st.sidebar:
        if USER is not None:
            accts = accts[[USER.sees(p) for p in accts["profile_id"]]]
        names = accts["name"].tolist()
        viewer = USER is not None and USER.role == "viewer"
        # a brand viewer works inside one brand at a time, on a brand-locked database session
        opts = names if len(names) == 1 or viewer else ["All brands"] + names
        pick = st.selectbox("Brand", opts, help="All brands is the agency view")
        brand = None if pick == "All brands" else pick
        pids = (accts["profile_id"] if brand is None
                else accts.loc[accts["name"] == brand, "profile_id"]).tolist()
        preset = st.selectbox("Dates", ["Last 7 days", "Last 14 days", "Last 30 days",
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
        periods = A.compare_periods(start, end)
        compare = st.radio("Compare with", list(periods), horizontal=True)
        if USER is None:
            st.text_input("Your name (for the team chat)", key="user_name", value="Team")
        else:
            from adpilot.auth import ROLE_LABELS
            st.caption(f"Signed in as **{USER.name}** · {ROLE_LABELS[USER.role]}")
            if st.button("Sign out", key="signout"):
                st.session_state.pop("user_id", None)
                st.session_state["signed_out"] = True
                st.rerun()
        st.caption("Ranges end with the last complete day. Amazon conversions take up to "
                   "3 days to settle, so the latest days' sales still rise.")
    if viewer:
        eng = brand_engine(int(pids[0]))
        accts = accts[accts["profile_id"] == int(pids[0])]
    return View(eng, accts, pids, brand, start, end, compare, periods[compare], today)


@st.cache_resource
def brand_engine(pid: int):
    """A database session that can only see one brand's rows (adpilot.store.isolation).
    If the database user can't create roles, sign-in refuses brand viewers instead."""
    from adpilot.store import isolation
    try:
        return isolation.brand_engine(engine(), pid)
    except isolation.IsolationUnavailable:
        st.error("Brand sign-in needs brand isolation in the database. An admin can turn it "
                 "on with `python -m adpilot.store.isolation setup`.")
        st.stop()


V: View | None = None  # set by main() before the page runs


def _period(v: View):
    camp = A.campaign_daily(v.eng, v.pids, v.start, v.end)
    ads_sku, tot = A.sku_daily(v.eng, v.pids, v.start, v.end)
    return camp, ads_sku, tot


def _ref_kpis(v: View, campaign_id: str | None = None) -> dict:
    rs, re_ = v.ref
    ref_camp = A.campaign_daily(v.eng, v.pids, rs, re_)
    if campaign_id:
        ref_camp = ref_camp[ref_camp["campaign_id"] == campaign_id]
        return M.kpis(ref_camp) if len(ref_camp) else {}
    _, ref_tot = A.sku_daily(v.eng, v.pids, rs, re_)
    return M.kpis(ref_camp, total_sales=float(ref_tot["total_sales"].sum()) if len(
        ref_tot) else None) if len(ref_camp) else {}


def _range_caption(v: View):
    rs, re_ = v.ref
    st.caption(f"{v.start:%d %b} to {v.end:%d %b %Y}, compared with {v.compare} "
               f"({rs:%d %b} to {re_:%d %b %Y})")


def page_overview():
    v = V
    st.title(f"Overview: {v.title}")
    with v.eng.connect() as cx:
        al = cx.execute(select(S.health_alerts).where(
            S.health_alerts.c.resolved_at.is_(None),
            (S.health_alerts.c.profile_id.in_(v.pids)) | S.health_alerts.c.profile_id.is_(None)
        )).fetchall()
    for a in al:
        (st.error if a.severity == "critical" else st.warning)(f"Data feed: {a.message}",
                                                                icon="⚠️")
    monitor_alerts(v.eng, v.pids, v.accts)
    today_strip(v.eng, v.pids, v.today)
    camp, _, tot = _period(v)
    if not len(camp):
        st.info("No data for this range.")
        return
    total = float(tot["total_sales"].sum()) if len(tot) else None
    st.subheader("Performance")
    _range_caption(v)
    kpi_row(M.kpis(camp, total_sales=total), _ref_kpis(v), v.compare)
    daily = M.summarise(camp, ["date"])
    left, right = st.columns([3, 2])
    with left:
        st.markdown("**Spend and ad sales per day**")
        trend_chart(daily)
    with right:
        st.markdown("**ACoS per day**")
        acos_chart(daily)
    ad_type_split(v, camp)
    if v.brand is None:
        brand_cards(v, camp, tot)


def ad_type_split(v: View, camp: pd.DataFrame):
    """Sponsored Products next to Sponsored Brands and Display, with a total."""
    from adpilot.engine.sbsd import sbsd_summary
    x = sbsd_summary(v.eng, v.pids, v.start, v.end)
    if not len(x):
        return
    k = M.kpis(camp)
    rows = [{"Ad type": "Sponsored Products", "Spend": k["spend"], "Ad sales": k["ad_sales"],
             "Orders": k["orders"], "New-to-brand orders": None}]
    names = {"SB": "Sponsored Brands", "SD": "Sponsored Display"}
    for prod, g in x.groupby("ad_product"):
        rows.append({"Ad type": names[prod], "Spend": float(g.spend.sum()),
                     "Ad sales": float(g.ad_sales.sum()), "Orders": int(g.orders.sum()),
                     "New-to-brand orders": int(g.ntb_orders.sum())})
    df = pd.DataFrame(rows)
    tot = {"Ad type": "All ad types", "Spend": df.Spend.sum(), "Ad sales": df["Ad sales"].sum(),
           "Orders": df.Orders.sum(), "New-to-brand orders": df["New-to-brand orders"].sum()}
    df = pd.concat([df, pd.DataFrame([tot])], ignore_index=True)
    df["ACoS"] = df.Spend / df["Ad sales"] * 100
    df["Share of spend"] = df.Spend / tot["Spend"] * 100
    st.markdown("**By ad type**")
    st.dataframe(df[["Ad type", "Spend", "Share of spend", "Ad sales", "ACoS", "Orders",
                     "New-to-brand orders"]], hide_index=True, use_container_width=True,
                 column_config={
                     "Spend": st.column_config.NumberColumn(format="₹%.0f"),
                     "Ad sales": st.column_config.NumberColumn(format="₹%.0f"),
                     "ACoS": st.column_config.NumberColumn(format="%.1f%%"),
                     "Share of spend": st.column_config.NumberColumn(format="%.0f%%"),
                     "New-to-brand orders": st.column_config.NumberColumn(
                         help="First purchase from the brand in 12 months (SB and SD only)")})


def _lakh(v) -> str:
    """Indian short form for big rupee amounts: ₹46.0 L, ₹1.80 Cr."""
    if v is None or pd.isna(v):
        return "–"
    if v >= 1e7:
        return f"₹{v / 1e7:.2f} Cr"
    if v >= 1e5:
        return f"₹{v / 1e5:.1f} L"
    return INR.format(v)


def brand_cards(v: View, camp: pd.DataFrame, tot: pd.DataFrame):
    """Agency view: one card per brand with its goal, alerts and AdPilot's activity."""
    from adpilot.engine.goals import load_account_policies
    from adpilot.engine.monitors import open_alerts
    st.subheader("Brands")
    pol = load_account_policies(v.eng)
    acc = M.summarise(camp, ["profile_id", "account"],
                      total_sales=A.total_sales_by_account(tot))
    since = datetime.combine(v.today, datetime.min.time()) - timedelta(hours=24)
    a = S.audit_log
    with v.eng.connect() as cx:
        made = dict(cx.execute(select(a.c.profile_id, func.count()).where(and_(
            a.c.profile_id.in_(v.pids), a.c.at >= since, a.c.actor == "agent",
            a.c.status.in_(["executed", "shadow"]))).group_by(a.c.profile_id)).all())
    cols = st.columns(3)
    for i, r in enumerate(acc.sort_values("spend", ascending=False).itertuples()):
        p = pol.get(r.profile_id)
        goal = p.default_goal if p else None
        tgt = goal.target_acos() if goal else None
        alerts = open_alerts(v.eng, r.profile_id)
        crit = sum(x["severity"] == "critical" for x in alerts)
        with cols[i % 3].container(border=True):
            st.markdown(f"#### {r.account}")
            if p and p.limits.kill_switch:
                st.error("Kill switch on: AdPilot is paused", icon="⏸️")
            c1, c2 = st.columns(2)
            c1.metric("Spend", _lakh(r.spend))
            c2.metric("Ad sales", _lakh(r.ad_sales))
            c1.metric("ACoS", fmt_kpi("acos", r.acos))
            c2.metric("TACoS", fmt_kpi("tacos", getattr(r, "tacos", None)))
            if goal and goal.kind == "target_tacos":
                on_goal = (getattr(r, "tacos", None) or 0) <= goal.value * 1.05
            else:
                on_goal = tgt is None or r.acos <= tgt * 1.05
            goal_txt = f" (goal: {goal.describe()})" if goal else ""
            st.markdown(
                ((":green[On goal]" if on_goal else ":orange[Off goal]") + goal_txt)
                + f" · {made.get(r.profile_id, 0)} AdPilot changes in 24 h · "
                + (f":red[{crit} critical alert{'s' if crit != 1 else ''}]" if crit
                   else f"{len(alerts)} alert{'s' if len(alerts) != 1 else ''}"))
            _pace_line(v, r.profile_id)


def _inr(v) -> str:
    return "–" if v is None or pd.isna(v) else f"₹{v:,.0f}"


def _pace_line(v: View, pid: int):
    from adpilot.engine import pacing as P
    budget = P.budgets_for(v.eng, pid, v.today).get("")
    if not budget:
        return
    f = P.forecast(v.eng, pid, budget, v.today)
    tone = {"over": "orange", "under": "blue", "on": "green"}[f.status]
    word = {"over": "Over pace", "under": "Under pace", "on": "On pace"}[f.status]
    st.progress(min(f.spent / budget, 1.0),
                text=f":{tone}[{word}] for {v.today:%B}: {_lakh(f.spent)} of {_lakh(budget)} "
                     f"spent, heading for {_lakh(f.projected)}")


def page_campaigns():
    v = V
    st.title(f"Campaigns: {v.title}")
    camp, _, _ = _period(v)
    if not len(camp):
        st.info("No data for this range.")
        return
    _range_caption(v)
    c = M.summarise(camp, ["profile_id", "account", "campaign_id", "campaign"])
    meta = A.campaigns_meta(v.eng, v.pids)
    c = c.merge(meta[["campaign_id", "state", "budget", "targeting"]], on="campaign_id",
                how="left")
    days = (v.end - v.start).days + 1
    c["budget_use"] = c["spend"] / days / c["budget"]
    cols = ["campaign", "state", "targeting", "budget", "budget_use", "spend",
            "ad_sales", "roas", "acos", "orders", "clicks", "cpc", "ctr", "cvr"]
    q = st.text_input("Find a campaign", placeholder="Type part of a name")
    show = c[c["campaign"].str.contains(q, case=False, na=False)] if q else c
    table(show.sort_values("spend", ascending=False), cols)
    st.caption("Budget use is average daily spend against today's daily budget. Near 100% "
               "means the campaign runs out of budget most days.")
    st.divider()
    names = show.sort_values("spend", ascending=False)
    if not len(names):
        return
    pick = st.selectbox("Open a campaign", names["campaign_id"].tolist(),
                        format_func=dict(zip(names["campaign_id"], names["campaign"])).get)
    campaign_detail(v, camp, pick, c.set_index("campaign_id").loc[pick])


def campaign_detail(v: View, camp: pd.DataFrame, cid: str, row):
    st.subheader(row["campaign"])
    st.caption(f"{row['account']} · {row['state']} · {row['targeting']} targeting · "
               f"daily budget {fmt_kpi('spend', row['budget'])}")
    one = camp[camp["campaign_id"] == cid]
    kpi_row(M.kpis(one), _ref_kpis(v, cid), v.compare)
    trend_chart(M.summarise(one, ["date"]))
    t1, t2, t3 = st.tabs(["Keywords and targets", "Search terms", "AdPilot's changes"])
    with t1:
        tp = A.target_perf(v.eng, v.pids, v.start, v.end, cid)
        if len(tp):
            target_table(tp.sort_values("spend", ascending=False), with_campaign=False)
        else:
            st.info("No keyword or target data in this range.")
    with t2:
        stt = A.search_terms(v.eng, v.pids, v.start, v.end)
        stt = stt[stt["campaign_id"] == cid] if len(stt) else stt
        if len(stt):
            table(stt.sort_values("spend", ascending=False).head(100),
                  ["search_term", "spend", "ad_sales", "orders", "clicks", "acos", "cvr", "cpc"])
        else:
            st.info("No search terms in this range.")
    with t3:
        audit_tab(v.eng, v.pids, v.accts, campaign_id=cid)


TARGET_COLS = {"target": "Keyword or target", "match": "Match", "kind": "Type",
               "state": "State", "bid": "Bid (₹)", "low": "Suggested low (₹)",
               "median": "Suggested (₹)", "high": "Suggested high (₹)"}


def target_table(df: pd.DataFrame, with_campaign=True):
    LABELS.update(TARGET_COLS)
    cols = (["campaign"] if with_campaign else []) + [
        "target", "match", "state", "bid"] + (["median"] if "median" in df else []) + [
        "spend", "ad_sales", "acos", "orders", "clicks", "cvr", "cpc"]
    table(df, cols, money=("spend", "ad_sales"), two_dp=("bid", "median", "cpc"))


def page_targets():
    v = V
    st.title(f"Keywords and targets: {v.title}")
    end = min(v.end, v.today - timedelta(days=1))
    tp = A.target_perf(v.eng, v.pids, v.start, end)
    if not len(tp):
        st.info("No keyword or target data in this range.")
        return
    _range_caption(v)
    c1, c2, c3 = st.columns([2, 2, 3])
    kind = c1.selectbox("Type", ["All", "Keyword", "Product target"])
    only = c2.selectbox("Show", ["All", "Spend with no orders", "Above the brand's ACoS goal",
                                 "Paused"])
    q = c3.text_input("Find", placeholder="keyword, ASIN or campaign")
    if kind != "All":
        tp = tp[tp["kind"] == kind]
    if only == "Spend with no orders":
        tp = tp[(tp["orders"] == 0) & (tp["spend"] > 0)]
    elif only == "Paused":
        tp = tp[tp["state"] == "Paused"]
    elif only == "Above the brand's ACoS goal":
        from adpilot.engine.goals import load_account_policies
        pol = load_account_policies(v.eng)
        goal = tp["profile_id"].map(lambda p: (pol[p].default_goal.target_acos()
                                               if p in pol and pol[p].default_goal else None))
        tp = tp[goal.notna() & (tp["acos"] > goal.astype(float))]
    if q:
        tp = tp[tp["target"].str.contains(q, case=False, na=False)
                | tp["campaign"].str.contains(q, case=False, na=False)]
    st.caption(f"{len(tp):,} keywords and targets, top 300 by spend. Suggested bids come "
               "from Amazon.")
    target_table(tp.sort_values("spend", ascending=False).head(300))


def page_sbsd():
    from adpilot.engine.sbsd import PRODUCT, window
    v = V
    st.title(f"Sponsored Brands and Display: {v.title}")
    st.caption("Headline and video ads on searches (Sponsored Brands) and ads on product "
               "pages and to past viewers (Sponsored Display). AdPilot steers their bids and "
               "budgets to the same goal as Sponsored Products. New-to-brand orders are "
               "shoppers buying from the brand for the first time in 12 months.")
    names = dict(zip(v.accts["profile_id"], v.accts["name"]))
    frames = []
    for pid in v.pids:
        w = window(v.eng, pid, v.end + timedelta(days=1), (v.end - v.start).days + 1)
        if len(w):
            frames.append(w.assign(profile_id=pid))
    if not frames:
        st.info("No Sponsored Brands or Display data for this range.")
        return
    w = pd.concat(frames, ignore_index=True)
    for c in ("spend", "sales", "ntb_sales"):
        w[c] = w[c].astype(float)
    cols = st.columns(2)
    for i, (prod, label) in enumerate((("SB", "Sponsored Brands"), ("SD", "Sponsored Display"))):
        g = w[w.ad_product == prod]
        with cols[i].container(border=True):
            st.markdown(f"#### {label}")
            sp, sa, o, n = g.spend.sum(), g.sales.sum(), g.orders.sum(), g.ntb_orders.sum()
            a, b = st.columns(2)
            a.metric("Spend", _lakh(sp))
            b.metric("Ad sales", _lakh(sa))
            c, d = st.columns(2)
            c.metric("ACoS", f"{sp / sa:.1%}" if sa else "–")
            d.metric("New-to-brand orders", f"{n / o:.0%}" if o else "–",
                     help="Share of orders from shoppers buying from the brand for the "
                          "first time in 12 months")
    e = S.entities
    with v.eng.connect() as cx:
        ents = pd.read_sql(select(e.c.entity_type, e.c.entity_id, e.c.campaign_id, e.c.name,
                                  e.c.state, e.c.bid, e.c.budget).where(and_(
            e.c.profile_id.in_([int(p) for p in v.pids]),
            e.c.entity_type.in_(list(PRODUCT)))), cx)
    camps = ents[ents.entity_type.isin(["sbCampaign", "sdCampaign"])].set_index("entity_id")
    agg = w.groupby(["profile_id", "campaign_id"])[["impressions", "clicks", "spend", "orders",
                                                    "sales", "ntb_orders"]].sum().reset_index()
    agg["Brand"] = agg.profile_id.map(names)
    agg["Campaign"] = agg.campaign_id.map(camps["name"])
    agg["Type"] = agg.campaign_id.map(camps["entity_type"]).map(PRODUCT)
    agg["State"] = agg.campaign_id.map(camps["state"]).str.title()
    agg["Daily budget"] = agg.campaign_id.map(camps["budget"])
    agg["ACoS"] = agg.spend / agg.sales.where(agg.sales > 0) * 100
    agg["NTB"] = agg.ntb_orders / agg.orders.where(agg.orders > 0) * 100
    st.subheader("Campaigns")
    money = st.column_config.NumberColumn(format="₹%.0f")
    pct = st.column_config.NumberColumn(format="%.1f%%")
    st.dataframe(agg.sort_values("spend", ascending=False)[
        ["Brand", "Type", "Campaign", "State", "Daily budget", "spend", "sales", "ACoS",
         "orders", "NTB"]].rename(columns={"spend": "Spend", "sales": "Ad sales",
                                           "orders": "Orders", "NTB": "New to brand"}),
        hide_index=True, use_container_width=True,
        column_config={"Daily budget": money, "Spend": money, "Ad sales": money,
                       "ACoS": pct, "New to brand": st.column_config.NumberColumn(
                           format="%.0f%%")})
    st.subheader("Keywords and targets")
    t = w.groupby(["profile_id", "target_id"])[["clicks", "spend", "orders", "sales"]].sum()
    t = t.reset_index().merge(ents.rename(columns={"entity_id": "target_id"})[
        ["target_id", "entity_type", "campaign_id", "name", "bid", "state"]], on="target_id")
    t["Brand"] = t.profile_id.map(names)
    t["Type"] = t.entity_type.map(PRODUCT)
    t["Campaign"] = t.campaign_id.map(camps["name"])
    t["ACoS"] = t.spend / t.sales.where(t.sales > 0) * 100
    only = st.toggle("Only those above 40% ACoS or spending with no orders", key="sbsd_bad")
    if only:
        t = t[(t.ACoS > 40) | ((t.orders == 0) & (t.spend > 0))]
    st.dataframe(t.sort_values("spend", ascending=False)[
        ["Brand", "Type", "Campaign", "name", "bid", "clicks", "spend", "sales", "ACoS",
         "orders"]].rename(columns={"name": "Keyword or target", "bid": "Bid",
                                    "clicks": "Clicks", "spend": "Spend", "sales": "Ad sales",
                                    "orders": "Orders"}),
        hide_index=True, use_container_width=True,
        column_config={"Bid": st.column_config.NumberColumn(format="₹%.2f"), "Spend": money,
                       "Ad sales": money, "ACoS": pct})


def page_share():
    from adpilot.engine import share as SH
    v = V
    st.title(f"Share of voice: {v.title}")
    st.caption("How much of the shelf your brands hold, from Amazon's own numbers: the "
               "top-of-search impression share of each keyword (Ads reports, daily) and your "
               "share of each search's impressions, clicks and purchases, ads and organic "
               "together (Brand Analytics Search Query Performance, weekly).")
    names = dict(zip(v.accts["profile_id"], v.accts["name"]))
    start = v.end - timedelta(days=29)
    st.subheader("Your own brand searches")
    st.caption("Top-of-search share on keywords that contain the brand's name. A sudden drop "
               "means another brand is bidding on your name; AdPilot raises those bids and "
               "raises an alert.")
    rows = []
    for pid in v.pids:
        kws = SH.branded_keywords(v.eng, pid, names[pid])
        if not len(kws):
            continue
        d = SH.top_share_daily(v.eng, [pid], start, v.end, kws["target_id"].tolist())
        for day, g in d.groupby("date"):
            rows.append({"date": pd.Timestamp(day), "brand": names[pid],
                         "share": SH.weighted_share(g)})
    if rows:
        df = pd.DataFrame(rows)
        st.altair_chart(alt.Chart(df).mark_line(strokeWidth=2, point=True).encode(
            x=alt.X("date:T", title=None),
            y=alt.Y("share:Q", title="Top-of-search share", axis=alt.Axis(format="%"),
                    scale=alt.Scale(domain=[0, 1])),
            color=alt.Color("brand:N", title=None),
            tooltip=["brand:N", alt.Tooltip("date:T", format="%d %b"),
                     alt.Tooltip("share:Q", format=".0%")]).properties(height=260),
            use_container_width=True)
    else:
        st.info("No brand keywords with top-of-search data yet.")

    st.subheader("Keywords: top-of-search share")
    d = SH.top_share_daily(v.eng, v.pids, v.end - timedelta(days=13), v.end)
    if len(d):
        cut = v.end - timedelta(days=6)
        cur = d[d["date"] >= cut].groupby(["profile_id", "target_id", "targeting"]).apply(
            lambda g: pd.Series({"impressions": g["impressions"].sum(),
                                 "spend": g["cost"].sum(), "share": SH.weighted_share(g)}),
            include_groups=False)
        prev = d[d["date"] < cut].groupby(["profile_id", "target_id", "targeting"]).apply(
            lambda g: pd.Series({"share_before": SH.weighted_share(g)}), include_groups=False)
        t = cur.join(prev).reset_index()
        t["brand"] = t["profile_id"].map(names)
        t["change"] = (t["share"] - t["share_before"]) * 100
        t["spend"] = t["spend"].round(0)
        t = t.sort_values("spend", ascending=False).head(40)
        st.dataframe(t[["brand", "targeting", "impressions", "spend", "share", "change"]],
                     hide_index=True, width="stretch", column_config={
                         "brand": "Brand", "targeting": "Keyword or target",
                         "impressions": st.column_config.NumberColumn("Impressions (7 d)",
                                                                      format="localized"),
                         "spend": st.column_config.NumberColumn("Spend (7 d)",
                                                                format="localized"),
                         "share": st.column_config.ProgressColumn(
                             "Top-of-search share", min_value=0, max_value=1, format="percent"),
                         "change": st.column_config.NumberColumn("Change (points)",
                                                                 format="%+.0f")})
        _excel_button(t[["brand", "targeting", "impressions", "spend", "share", "change"]],
                      "top_of_search_share")
    st.subheader("Search queries: your share of the shelf")
    q = SH.query_share(v.eng, v.pids)
    if not len(q):
        st.info("No Brand Analytics data yet. It needs a brand registered in Amazon Brand "
                "Registry and arrives once a week.")
        return
    weeks = sorted(q["week_start"].unique())
    last = q[q["week_start"] == weeks[-1]].copy()
    if len(weeks) > 1:
        prev = q[q["week_start"] == weeks[-2]][["profile_id", "search_query",
                                                "purchase_share"]]
        last = last.merge(prev, on=["profile_id", "search_query"], how="left",
                          suffixes=("", "_before"))
        last["purchase_change"] = (last["purchase_share"] - last["purchase_share_before"]) * 100
    else:
        last["purchase_change"] = None
    last["brand"] = last["profile_id"].map(names)
    last = last.sort_values("query_volume", ascending=False)
    st.caption(f"Week of {pd.Timestamp(weeks[-1]):%d %b %Y} (Sunday to Saturday), compared "
               f"with the week before.")
    cols = ["brand", "search_query", "query_volume", "impression_share", "click_share",
            "purchase_share", "purchase_change"]
    st.dataframe(last[cols], hide_index=True, width="stretch", column_config={
        "brand": "Brand", "search_query": "Search query",
        "query_volume": st.column_config.NumberColumn("Searches", format="localized"),
        "impression_share": st.column_config.ProgressColumn(
            "Impression share", min_value=0, max_value=1, format="percent"),
        "click_share": st.column_config.ProgressColumn(
            "Click share", min_value=0, max_value=1, format="percent"),
        "purchase_share": st.column_config.ProgressColumn(
            "Purchase share", min_value=0, max_value=1, format="percent"),
        "purchase_change": st.column_config.NumberColumn("Purchase share change (points)",
                                                         format="%+.1f")})
    _excel_button(last[cols], "search_query_share")


def page_products():
    v = V
    st.title(f"Products: {v.title}")
    _, ads_sku, tot = _period(v)
    if not len(ads_sku):
        st.info("No product data in this range.")
        return
    _range_caption(v)
    sku = M.summarise(ads_sku, ["profile_id", "sku"], total_sales=tot)
    costs = A.sku_costs(v.eng, v.pids)
    cols = ["sku", "spend", "ad_sales", "total_sales", "organic_sales",
            "ad_share_of_sales", "roas", "acos", "tacos", "orders"]
    if len(costs):
        sku = M.add_margin_guardrail(sku, M.unit_economics(costs))
        cols += ["breakeven_acos", "profit_after_ads", "loses_money"]
        st.caption("Margin guardrail on: break-even ACoS comes from the cost sheet. "
                   "'Loses money' means ACoS is above break-even.")
    table(sku.sort_values("spend", ascending=False), cols)


def page_placements():
    v = V
    st.title(f"Placements: {v.title}")
    _range_caption(v)
    pl = A.campaign_daily(v.eng, v.pids, v.start, v.end, by_placement=True)
    if not len(pl):
        st.info("No data for this range.")
        return
    p = M.summarise(pl, ["placement"])
    table(p, ["placement", "spend", "ad_sales", "roas", "acos", "impressions", "clicks",
              "ctr", "cvr", "cpc"])


def page_search_terms():
    v = V
    st.title(f"Search terms: {v.title}")
    _range_caption(v)
    stt = A.search_terms(v.eng, v.pids, v.start, min(v.end, v.today - timedelta(days=1)))
    if not len(stt):
        st.info("No search terms in this range.")
        return
    only = st.radio("Show", ["Top by spend", "Spend with no orders", "Best converting"],
                    horizontal=True)
    if only == "Spend with no orders":
        stt = stt[stt["orders"] == 0]
    elif only == "Best converting":
        stt = stt[stt["clicks"] >= 20].sort_values("cvr", ascending=False)
    if only != "Best converting":
        stt = stt.sort_values("spend", ascending=False)
    table(stt.head(200), ["search_term", "campaign", "spend", "ad_sales", "orders",
                          "clicks", "acos", "cvr", "cpc"])
    st.caption("Search terms come from daily reports, so today is not included.")


def page_chat():
    st.title("Team chat")
    chat_tab(V.eng, V.pids, V.accts, V.brand)


def page_activity():
    st.title(f"Activity: {V.title}")
    t1, t2 = st.tabs(["Changes made", "Decisions"])
    with t1:
        audit_tab(V.eng, V.pids, V.accts)
    with t2:
        decisions_tab(V.eng, V.pids)


def page_impact():
    st.title(f"Impact: {V.title}")
    impact_tab(V.eng, V.pids, V.accts, V.today)


def page_reports():
    from adpilot import reports as R
    v = V
    st.title("Reports")
    st.caption("A one-page PDF to send a client or your boss, and an Excel workbook with "
               "every campaign, search term, product and AdPilot change. The period is the "
               "date range in the sidebar, compared with the period just before it.")
    names = dict(zip(v.accts["profile_id"], v.accts["name"]))
    for pid in v.pids:
        with st.container(border=True):
            st.markdown(f"#### {names[pid]}")
            st.caption(f"{v.start:%d %b} to {v.end:%d %b %Y}")
            key = (pid, v.start, v.end)
            done = st.session_state.setdefault("_reports", {})
            if key not in done:
                if not st.button("Prepare report", key=f"prep{pid}"):
                    continue
                with st.spinner("Preparing..."):
                    r = R.brand_report(v.eng, pid, v.start, v.end, now=_now(v))
                    done[key] = (r, R.to_pdf(r), R.to_xlsx(r))
            r, pdf, xlsx = done[key]
            for line in R.summary_lines(r):
                st.markdown(f"- {line.replace('Rs ', '₹')}")
            stem = f"{names[pid].replace(' ', '_')}_{v.start:%Y%m%d}-{v.end:%Y%m%d}"
            c1, c2, _ = st.columns([1, 1, 3])
            c1.download_button("PDF report", pdf, f"{stem}.pdf", "application/pdf",
                               icon=":material/picture_as_pdf:", key=f"pdf{pid}",
                               type="primary")
            c2.download_button(
                "Excel report", xlsx, f"{stem}.xlsx",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                icon=":material/table_view:", key=f"xlsx{pid}")
    weekly_emails(v, names)


def weekly_emails(v: View, names: dict):
    from adpilot import client_reports as C
    st.subheader("Weekly email to the client")
    st.caption("AdPilot emails each brand's report every week: the summary in the email, "
               "the PDF and Excel attached. It only ever writes to the contacts listed here, "
               f"at most {get_settings().email_daily_cap} emails per brand a day, and the "
               "brand's kill switch holds emails too. Every email is logged below.")
    if not get_settings().smtp_host:
        st.info("No mail server is set up yet (ADPILOT_SMTP_HOST), so emails are prepared "
                "and kept in the outbox instead of being sent.")
    user = st.session_state.get("user_name") or "Team"
    edit = can_edit()
    for pid in v.pids:
        with st.container(border=True):
            st.markdown(f"#### {names[pid]}")
            sch = C.schedule(v.eng, pid)
            c1, c2, c3 = st.columns([2, 2, 1])
            on = c1.toggle("Send every week", sch.enabled, key=f"wk_on{pid}", disabled=not edit)
            day = c2.selectbox("Day", range(7), sch.weekday, format_func=C.WEEKDAYS.__getitem__,
                               key=f"wk_day{pid}", disabled=not edit)
            hour = c3.number_input("Hour", 0, 23, sch.hour, key=f"wk_hr{pid}",
                                   disabled=not edit)
            if edit and (on, day, hour) != (sch.enabled, sch.weekday, sch.hour):
                C.set_schedule(v.eng, pid, on, day, int(hour), by=user)
                st.rerun()
            people = C.contacts(v.eng, pid)
            st.markdown("**Contacts:** " + (", ".join(
                f"{c['name']} <{c['email']}>" if c["name"] else c["email"] for c in people)
                or "none yet, so nothing is sent."))
            if edit:
                a1, a2, a3, a4 = st.columns([3, 2, 1, 1], vertical_alignment="bottom")
                em = a1.text_input("Email", key=f"ct_em{pid}", placeholder="name@brand.in")
                nm = a2.text_input("Name (optional)", key=f"ct_nm{pid}")
                if a3.button("Add", key=f"ct_add{pid}", disabled=not em):
                    try:
                        C.add_contact(v.eng, pid, em, nm, by=user)
                        st.rerun()
                    except ValueError as e:
                        st.error(str(e))
                if people and a4.button("Send now", key=f"wk_now{pid}", type="primary"):
                    with st.spinner("Preparing and sending..."):
                        row = C.send_report(v.eng, pid, amazon().clock.now(), by=f"user:{user}")
                    st.toast(f"Report {row['status']}." if row else "No contacts to send to.")
                    st.rerun()
                if people:
                    with st.popover("Remove a contact"):
                        gone = st.selectbox("Contact", [c["email"] for c in people],
                                            key=f"ct_rm{pid}")
                        if st.button("Remove", key=f"ct_rmb{pid}"):
                            C.remove_contact(v.eng, pid, gone)
                            st.rerun()
    box = C.outbox(v.eng, v.pids, limit=30)
    if box:
        st.markdown("**Outbox**")
        st.dataframe(pd.DataFrame([{
            "When": b["created_at"], "Brand": names.get(b["profile_id"]),
            "To": ", ".join(b["recipients"]), "Subject": b["subject"],
            "Status": b["status"], "Note": b["error"] or "",
            "By": b["created_by"].removeprefix("user:")} for b in box]),
            hide_index=True, use_container_width=True)
        with st.expander("Read the latest email"):
            st.markdown(f"**{box[0]['subject']}**  \nTo: {', '.join(box[0]['recipients'])}  \n"
                        f"Attached: {', '.join(box[0]['attachments'] or [])}")
            st.text(box[0]["body"])


def _now(v: View) -> datetime:
    return datetime.combine(v.today, datetime.min.time()) + timedelta(hours=23)


def page_goals():
    st.title("Goals and limits")
    goals_tab(V.eng, V.pids)


def page_rules():
    st.title("Rules")
    rules_tab(V.eng, V.pids, V.accts)


def page_pacing():
    import altair as alt

    from adpilot.engine import pacing as P
    v = V
    st.title("Budgets and pacing")
    st.caption("Give each brand a monthly budget and AdPilot paces daily budgets to land on "
               "it: it trims the least efficient campaigns when the month is heading over, "
               "and frees budget raises when it is heading under. Campaigns with their own "
               "monthly budget get a daily budget of what is left per day. Sale days count "
               "for more, so a Prime Day spike is planned for, not cut.")
    names = dict(zip(v.accts["profile_id"], v.accts["name"]))
    month = st.date_input("Month", v.today, key="pc_month", format="DD/MM/YYYY")
    month = P.month_start(month)
    current = month == P.month_start(v.today)
    for pid in v.pids:
        budgets = P.budgets_for(v.eng, pid, month)
        with st.container(border=True):
            st.markdown(f"#### {names[pid]}")
            c1, c2 = st.columns([2, 3])
            amt = c1.number_input(f"Monthly budget for {month:%B %Y} (₹, 0 = none)",
                                  min_value=0, step=10_000, key=f"mb{pid}{month}",
                                  value=int(budgets.get("", 0)))
            if amt != int(budgets.get("", 0)) and c1.button("Save", key=f"mbs{pid}{month}"):
                P.set_budget(v.eng, pid, month, amt, by="user:Team")
                st.rerun()
            b = budgets.get("")
            if not b or not current:
                c2.caption("Set a budget to see the month-end forecast." if not b else
                           "Forecasts are shown for the current month.")
                continue
            f = P.forecast(v.eng, pid, b, v.today)
            word = {"over": "Heading over budget", "under": "Heading under budget",
                    "on": "On pace"}[f.status]
            m1, m2, m3, m4 = c2.columns(4)
            m1.metric("Spent", _lakh(f.spent))
            m2.metric("Forecast", _lakh(f.projected), f"{f.pace - 1:+.0%}",
                      delta_color="off", help="Where spend lands at month end at the "
                      "current run rate, against the budget")
            m3.metric("Run rate", _inr(f.run_rate), help="Average daily spend, last 7 days")
            m4.metric("Room/day", _inr(f.ideal_daily),
                      help="What a normal day may spend from today to land on the budget")
            c2.markdown({"over": ":orange", "under": ":blue", "on": ":green"}[f.status]
                        + f"[{word}] · {f.days_left} days left in {v.today:%B}")
            days = P.daily_spend(v.eng, pid, month, v.today)
            if len(days):
                d = days.groupby("date")["spend"].sum().reset_index()
                d["kind"] = "Actual"
                d["cum"] = d["spend"].cumsum()
                fut = [v.today + timedelta(days=i) for i in range(1, f.days_left)]
                cum, rows = float(f.spent), []
                for x in fut:
                    cum += f.run_rate * P.day_weight(x)
                    rows.append({"date": x, "cum": cum, "kind": "Forecast"})
                if rows:
                    rows.insert(0, {"date": v.today, "cum": float(f.spent), "kind": "Forecast"})
                chart_df = pd.concat([d[["date", "cum", "kind"]], pd.DataFrame(rows)])
                chart_df["date"] = pd.to_datetime(chart_df["date"])
                line = alt.Chart(chart_df).mark_line(strokeWidth=2).encode(
                    x=alt.X("date:T", title=None),
                    y=alt.Y("cum:Q", title="Spend this month (₹)"),
                    color=alt.Color("kind:N", title=None, scale=alt.Scale(
                        domain=["Actual", "Forecast"], range=["#2a78d6", "#9aa4b1"])),
                    strokeDash=alt.condition(alt.datum.kind == "Forecast",
                                             alt.value([5, 4]), alt.value([1, 0])),
                    tooltip=[alt.Tooltip("date:T", format="%d %b"), "kind:N",
                             alt.Tooltip("cum:Q", format=",.0f", title="₹ so far")])
                rule = alt.Chart(pd.DataFrame({"b": [b]})).mark_rule(
                    color="#c2410c", strokeDash=[2, 2]).encode(y="b:Q")
                st.altair_chart((line + rule).properties(height=220), use_container_width=True)
                st.caption("Dashed orange line: the monthly budget.")
            camp_b = {k: a for k, a in budgets.items() if k}
            if camp_b:
                cn = A.entity_names(v.eng, "campaign")
                st.markdown("**Campaign monthly budgets**")
                for cid, a in camp_b.items():
                    cf = P.forecast(v.eng, pid, a, v.today, cid)
                    st.markdown(f"- {cn.get(cid, cid)}: {_inr(cf.spent)} of {_inr(a)} spent, "
                                f"forecast {_inr(cf.projected)} ({cf.status} pace)")
            with st.expander("Give a campaign its own monthly budget"):
                m = A.campaigns_meta(v.eng, [pid]).sort_values("name")
                cid = st.selectbox("Campaign", m["campaign_id"].tolist(), key=f"cbc{pid}",
                                   format_func=dict(zip(m["campaign_id"], m["name"])).get)
                ca = st.number_input("Monthly budget (₹, 0 removes it)", min_value=0,
                                     step=5_000, key=f"cba{pid}",
                                     value=int(budgets.get(cid, 0)))
                if st.button("Save campaign budget", key=f"cbs{pid}"):
                    P.set_budget(v.eng, pid, month, ca, campaign_id=cid, by="user:Team")
                    st.rerun()

    st.subheader("Flights")
    st.caption("A flighted campaign runs only between its dates. AdPilot switches it on when "
               "the flight starts and pauses it when the flight ends.")
    fl = P.flights_for(v.eng, v.pids)
    cn = A.entity_names(v.eng, "campaign")
    if not fl:
        st.info("No flights yet.")
    for f in fl:
        with st.container(border=True):
            left, right = st.columns([6, 1])
            live = f["start_date"] <= v.today <= f["end_date"]
            left.markdown(f"**{cn.get(f['campaign_id'], f['campaign_id'])}** · "
                          f"{f['start_date']:%d %b} to {f['end_date']:%d %b %Y} · "
                          + (":green[running now]" if live else
                             ":gray[ended]" if f["end_date"] < v.today else ":blue[upcoming]")
                          + (f"  \n{f['note']}" if f["note"] else ""))
            if right.button("Remove", key=f"rmfl{f['id']}"):
                P.remove_flight(v.eng, f["id"])
                st.rerun()
    with st.container(border=True):
        c1, c2 = st.columns(2)
        brand = c1.selectbox("Brand", [names[p] for p in v.pids], key="fl_brand")
        pid = next(p for p in v.pids if names[p] == brand)
        m = A.campaigns_meta(v.eng, [pid]).sort_values("name")
        cid = c2.selectbox("Campaign", m["campaign_id"].tolist(), key="fl_c",
                           format_func=dict(zip(m["campaign_id"], m["name"])).get)
        c3, c4, c5 = st.columns([1, 1, 2])
        start = c3.date_input("Starts", v.today, key="fl_s", format="DD/MM/YYYY")
        end = c4.date_input("Ends", v.today + timedelta(days=7), key="fl_e",
                            format="DD/MM/YYYY")
        note = c5.text_input("Note (optional)", key="fl_n", placeholder="e.g. New Year sale")
        if st.button("Add flight", type="primary", key="fl_add"):
            if end < start:
                st.error("The flight ends before it starts.")
            else:
                P.add_flight(v.eng, pid, cid, start, end, "user:Team", datetime.now(),
                             note or None)
                st.rerun()


def page_preferences():
    from adpilot.engine import preferences as PREF
    v = V
    st.title("Preferences")
    st.caption("Things the team told AdPilot not to do. AdPilot checks every change against "
               "these and skips the ones that match. They come from \"Don't do this again\" "
               "after an undo in the team chat, from AdPilot noticing repeated undos, or from "
               "a note written here.")
    names = dict(zip(v.accts["profile_id"], v.accts["name"]))
    prefs = [p for pid in v.pids for p in PREF.load(v.eng, pid)]
    t = S.decisions
    with v.eng.connect() as cx:
        skipped = cx.execute(select(t.c.skip_reason).where(and_(
            t.c.profile_id.in_(v.pids), t.c.status == "skipped",
            t.c.skip_reason.like("Team preference:%")))).scalars().all()
    if not prefs:
        st.info("No preferences yet.")
    src = {"undo": "From an undo by {who}", "learned": "Learned by AdPilot from repeated undos",
           "manual": "Written by {who}"}
    for p in prefs:
        who = p.created_by.removeprefix("user:")
        stopped = sum(1 for s in skipped if s.startswith(f"Team preference: {p.describe()}"))
        with st.container(border=True):
            left, right = st.columns([6, 1])
            left.markdown(f"**{p.describe()}**" + (f"  \n{p.note}" if p.note else ""))
            left.caption(f"{names.get(p.profile_id, '')} · "
                         f"{src.get(p.source, '{who}').format(who=who)} on "
                         f"{p.created_at:%d %b %Y} · stopped {stopped} change"
                         f"{'s' if stopped != 1 else ''} so far")
            if right.button("Remove", key=f"rmpref{p.id}"):
                PREF.remove(v.eng, p.id)
                st.rerun()
    st.subheader("Add a preference")
    with st.container(border=True):
        c1, c2 = st.columns(2)
        brand = c1.selectbox("Brand", [names[p] for p in v.pids], key="pf_brand")
        pid = next(p for p in v.pids if names[p] == brand)
        scope = c2.selectbox("Applies to", list(PREF.SCOPES), key="pf_scope",
                             format_func={"brand": "The whole brand", "campaign": "A campaign",
                                          "sku": "A product", "entity": "A keyword or target"
                                          }.get)
        sid = label = None
        if scope == "campaign":
            m = A.campaigns_meta(v.eng, [pid]).sort_values("name")
            sid = st.selectbox("Campaign", m["campaign_id"].tolist(), key="pf_c",
                               format_func=dict(zip(m["campaign_id"], m["name"])).get)
            label = dict(zip(m["campaign_id"], m["name"])).get(sid)
        elif scope == "sku":
            skus = sorted({s for ss in PREF.campaign_skus(v.eng, pid).values() for s in ss})
            sid = label = st.selectbox("Product (SKU)", skus, key="pf_s")
        elif scope == "entity":
            e = S.entities
            with v.eng.connect() as cx:
                rows = cx.execute(select(e.c.entity_id, e.c.name, e.c.campaign_id).where(and_(
                    e.c.profile_id == pid, e.c.entity_type.in_(["keyword", "target"]),
                    e.c.state != "ARCHIVED"))).all()
            camps = A.entity_names(v.eng, "campaign")
            opts = {str(r[0]): f"{r[1]} ({camps.get(r[2], r[2])})" for r in rows}
            sid = st.selectbox("Keyword or target", sorted(opts, key=opts.get), key="pf_e",
                               format_func=opts.get)
            label = opts.get(sid)
        c3, c4 = st.columns(2)
        change = c3.selectbox("Don't", list(PREF.CHANGES), key="pf_ch",
                              format_func=PREF.CHANGES.get)
        during = c4.selectbox("When", list(PREF.DURING), key="pf_du",
                              format_func=PREF.DURING.get)
        d0 = d1 = None
        if during == "dates":
            rng = st.date_input("From / to", (v.today, v.today + timedelta(days=7)),
                                key="pf_dates")
            d0, d1 = (rng if isinstance(rng, tuple) and len(rng) == 2 else (rng, rng))
        note = st.text_input("Note for the team (why)", key="pf_note",
                             placeholder="e.g. hero product during festive weeks")
        if st.button("Add preference", type="primary"):
            try:
                PREF.add(v.eng, pid, scope, sid, change,
                         f"user:{st.session_state.get('user_name') or 'Team'}",
                         amazon().clock.now(), scope_label=label, during=during,
                         start_date=d0, end_date=d1, note=note)
            except ValueError as e:
                st.error(str(e))
            else:
                st.rerun()


def page_bulk():
    st.title("Bulk edit")
    bulk_tab(V.eng, V.pids, V.accts)


def page_users():
    from adpilot import auth
    v = V
    st.title("Users")
    st.caption("Who can sign in. Admins and analysts work across every brand; a brand viewer "
               "sees only their own brands and can't change anything. Sign-in turns on as soon "
               "as the first user is added, so add yourself as an admin first.")
    users = auth.list_users(v.eng)
    names = dict(zip(v.accts["profile_id"], v.accts["name"]))
    if users:
        df = pd.DataFrame([{
            "Email": u["email"], "Name": u["name"], "Role": auth.ROLE_LABELS[u["role"]],
            "Brands": "All" if u["profile_ids"] is None else ", ".join(
                names.get(p, str(p)) for p in u["profile_ids"]),
            "Active": u["active"], "Last sign-in": u["last_login"]} for u in users])
        st.dataframe(df, hide_index=True, use_container_width=True)
    with st.expander("Add a user", expanded=not users), \
            st.form("add_user", clear_on_submit=True):
            c1, c2 = st.columns(2)
            email = c1.text_input("Email")
            name = c2.text_input("Name")
            role = c1.selectbox("Role", auth.ROLES, index=0 if not users else 1,
                                format_func=auth.ROLE_LABELS.get)
            brands = c2.multiselect("Brands (brand viewers only)", list(names),
                                    format_func=names.get)
            pw = st.text_input(f"Password (at least {auth.MIN_PASSWORD} characters)",
                               type="password")
            if st.form_submit_button("Add user", type="primary"):
                try:
                    u = auth.add_user(v.eng, email, name, role, pw, brands)
                except ValueError as e:
                    st.error(str(e))
                else:
                    if USER is None:  # the first account: sign them straight in
                        st.session_state["user_id"] = u.id
                    st.success(f"Added {u.email}.")
                    st.rerun()
    if users:
        with st.expander("Turn a user off or reset a password"):
            pick = st.selectbox("User", [u["id"] for u in users],
                                format_func={u["id"]: u["email"] for u in users}.get)
            c1, c2 = st.columns(2)
            cur = next(u for u in users if u["id"] == pick)
            if c1.button("Turn on" if not cur["active"] else "Turn off", key="u_toggle"):
                try:
                    auth.set_active(v.eng, pick, not cur["active"])
                    st.rerun()
                except ValueError as e:
                    st.error(str(e))
            new = c2.text_input("New password", type="password", key="u_pw")
            if c2.button("Set password", key="u_setpw", disabled=not new):
                try:
                    auth.set_password(v.eng, pick, new)
                    st.success("Password changed.")
                except ValueError as e:
                    st.error(str(e))


def page_costs():
    st.title("Cost sheet")
    cost_sheet(V.eng, V.pids, V.accts)


PAGES = [  # (sidebar section, page, url path, title, Material icon)
    ("", page_overview, "", "Overview", "dashboard"),
    ("AdPilot", page_chat, "chat", "Team chat", "forum"),
    ("AdPilot", page_activity, "activity", "Activity", "history"),
    ("AdPilot", page_impact, "impact", "Impact", "insights"),
    ("AdPilot", page_reports, "reports", "Reports", "description"),
    ("Performance", page_campaigns, "campaigns", "Campaigns", "campaign"),
    ("Performance", page_targets, "targets", "Keywords and targets", "key"),
    ("Performance", page_products, "products", "Products", "inventory_2"),
    ("Performance", page_placements, "placements", "Placements", "view_quilt"),
    ("Performance", page_search_terms, "search_terms", "Search terms", "search"),
    ("Performance", page_sbsd, "sbsd", "Brands and Display ads", "ad_group"),
    ("Performance", page_share, "share", "Share of voice", "pie_chart"),
    ("Settings", page_goals, "goals", "Goals and limits", "flag"),
    ("Settings", page_pacing, "pacing", "Budgets and pacing", "savings"),
    ("Settings", page_rules, "rules", "Rules", "rule"),
    ("Settings", page_preferences, "preferences", "Preferences", "thumbs_up_down"),
    ("Settings", page_bulk, "bulk", "Bulk edit", "edit_note"),
    ("Settings", page_costs, "costs", "Cost sheet", "payments"),
    ("Settings", page_users, "users", "Users", "group"),
]


def main():
    global V
    st.markdown(CSS, unsafe_allow_html=True)
    st.logo(str(Path(__file__).with_name("logo.svg")), size="large")
    eng = engine()
    _sign_in(eng)
    accts = A.accounts(eng)
    if not len(accts):
        st.info("No accounts yet. Run the pipeline setup first: "
                "`python -m adpilot.pipeline.worker --setup --cycles 1`.")
        return
    sections: dict[str, list] = {}
    for section, fn, path, title, icon in PAGES:
        if section == "Settings" and not can_edit():
            continue  # brand viewers: read-only
        if path == "users" and USER is not None and not USER.is_admin:
            continue
        sections.setdefault(section, []).append(st.Page(
            fn, title=title, icon=f":material/{icon}:", default=path == "",
            **({"url_path": path} if path else {})))
    nav = st.navigation(sections, expanded=True)
    V = sidebar(eng, accts, latest_day(eng))
    if not get_settings().writes_allowed:
        st.info("**Shadow mode:** AdPilot is connected read-only. It decides and logs what it "
                "would change, but sends nothing to Amazon. Set ADPILOT_AMAZON_WRITES=true "
                "to let it act.")
    nav.run()



@st.cache_resource
def amazon():
    """The Amazon Ads connection, for reverts made from the dashboard."""
    from adpilot.pipeline.worker import build
    pipe, _ = build()
    return pipe


def chat_tab(eng, pids, accts, brand):
    from adpilot.chat import TeamChat
    pipe = amazon()
    chat = TeamChat(eng, get_settings(), api=pipe.api, refresh=pipe.sync_entities)
    names = dict(zip(accts["profile_id"], accts["name"]))
    user = st.session_state.get("user_name") or "Team"
    agent = get_settings().agent_name
    shown = list(names.values())  # examples name only brands this person can see
    b1, b2 = shown[0].split()[0], shown[-1].split()[0]
    st.caption(f"{agent} is the AdPilot account executive on these brands. Give {agent} a "
               f"task the way you would a colleague (\"send me {b1}'s pacing every evening "
               f"at 6\", \"pause ads for a product till Monday\", \"let me know if {b2}'s "
               "spend crosses ₹40k today\") or ask anything about the accounts. "
               f"{agent} also posts a morning plan, an end-of-day note, every change made "
               "and every alert.")
    if not get_settings().ai_enabled:
        st.caption(":material/info: Answers come from AdPilot's built-in analyst, which "
                   "handles common questions. Switch on Claude for open-ended analysis: sign "
                   "in with `ant auth login` (or add an Anthropic API key) and set "
                   "ADPILOT_AI_MODE=claude.")
    main, side = st.columns([3, 1])
    show = main.segmented_control(
        "Show", ["Conversation", "Everything"], default="Conversation",
        label_visibility="collapsed", key="chat_show",
        help="Conversation: messages, tasks, reports, plans and meeting recaps. Everything "
             "adds each change AdPilot makes and every alert.")
    box = main.container(height=560)
    msgs = chat.messages(pids, limit=300)
    if show != "Everything":
        msgs = [m for m in msgs if m["kind"] not in ("actions", "alert")]
    msgs = msgs[-80:]
    action_ids = [i["audit_id"] for m in msgs for i in (m["items"] or [])]
    reverted = chat.reverted_ids(action_ids)
    with box:
        if not msgs:
            st.info("Nothing yet. AdPilot posts after its next cycle.")
        for m in msgs:
            mine = m["author"].startswith("user:")
            who = m["author"].removeprefix("user:") if mine else agent
            with st.chat_message("user" if mine else "assistant"):
                st.caption(f"{who} · {names.get(m['profile_id'], 'All brands')} · "
                           f"{m['at']:%d %b %H:%M}")
                st.markdown(m["text"].replace("\n", "  \n"))
                items = m["items"] or []
                if m["kind"] == "actions" and items:
                    with st.expander(f"Show {len(items)} change{'s' * (len(items) != 1)}"):
                        for it in items:
                            left, right = st.columns([5, 2])
                            done = it["audit_id"] in reverted
                            left.markdown(("~~" + it["line"] + "~~ (reverted)") if done
                                          else it["line"])
                            if it["status"] == "executed" and not done and can_edit() and right.button(
                                    "Revert", key=f"rv{m['id']}-{it['audit_id']}"):
                                chat.revert(pipe.clock.now(), it["audit_id"], user)
                                st.rerun()
                            if done and can_edit():
                                with right.popover("Don't do this again"):
                                    dont_again(chat, pipe, it["audit_id"], user,
                                               f"{m['id']}-{it['audit_id']}")
    _scroll_chat_to_bottom(len(msgs))
    from adpilot.assistant.core import Assistant
    helper = Assistant(eng, get_settings(), api=pipe.api, refresh=pipe.sync_entities)
    with side:
        tasks_panel(helper, pipe, pids, names)
    q = st.chat_input(f"Message {agent}, e.g. 'Send me {b1}'s pacing every day at 6pm'")
    if q:
        pid = pids[0] if brand else None
        with st.spinner(f"{agent} is typing..."):
            helper.handle(clock_now(pipe), user, q, profile_id=pid)
        st.rerun()


def _scroll_chat_to_bottom(n: int) -> None:
    """Open the chat at the newest message, like any chat app."""
    import streamlit.components.v1 as components
    components.html(f"""<script>/* {n} */
      const go = () => window.parent.document.querySelectorAll(
          '[data-testid="stVerticalBlockBorderWrapper"]').forEach(el => {{
        const box = el.querySelector(':scope > div') || el;
        [el, box].forEach(b => {{ if (b.scrollHeight > b.clientHeight + 20)
          b.scrollTop = b.scrollHeight; }});
      }});
      setTimeout(go, 300); setTimeout(go, 1200);
    </script>""", height=0)


def clock_now(pipe) -> datetime:
    """The API's clock, or the newest data hour when the API can't be reached."""
    try:
        return pipe.clock.now()
    except httpx.HTTPError:
        with pipe.db.connect() as cx:
            last = cx.execute(select(func.max(S.stream_hourly.c.hour))).scalar()
        return (last + timedelta(hours=1)) if last else datetime.now()


def tasks_panel(helper, pipe, pids, names):
    """What managers have asked for and what's pending, with a way to stop each."""
    from adpilot.assistant import when as W
    st.markdown("**Tasks**")
    open_ = helper.tasks(("needs_info", "scheduled", "active"), profile_ids=pids)
    if not open_:
        st.caption("Nothing pending. Tasks you give in the chat show up here.")
    now = clock_now(pipe)
    for t in open_:
        with st.container(border=True):
            st.markdown(t["summary"])
            bits = [f"From {t['requested_by']}"]
            if t["status"] == "needs_info":
                bits.append("waiting for your answer")
            elif t["next_run_at"] and t["kind"] in ("report", "goal"):
                bits.append("next " + W.when_text(t["next_run_at"], now))
            elif t["ends_at"]:
                bits.append("until " + W.when_text(t["ends_at"], now))
            st.caption(" · ".join(bits))
            if can_edit() and st.button("Stop", key=f"stop{t['id']}"):
                helper.handle(now, st.session_state.get("user_name") or "Team",
                              f"cancel task {t['summary']}", post_question=False)
                st.rerun()
    done = helper.tasks(("done",), profile_ids=pids)[-5:]
    if done:
        with st.expander(f"Recently done ({len(done)})"):
            for t in reversed(done):
                st.caption(f"✓ {t['summary']}")


def dont_again(chat, pipe, audit_id: int, user: str, key: str):
    """After an undo: turn it into a standing preference."""
    from adpilot.engine.preferences import DURING
    scope = st.radio("Don't make this kind of change again for", ["entity", "campaign", "sku",
                                                                   "brand"],
                     format_func={"entity": "this keyword or target",
                                  "campaign": "this campaign", "sku": "this product",
                                  "brand": "the whole brand"}.get, key=f"sc{key}")
    during = st.radio("When", ["always", "sale_events"], format_func=DURING.get,
                      key=f"du{key}", horizontal=True)
    note = st.text_input("Why (optional, shown to the team)", key=f"no{key}",
                         placeholder="e.g. hero product, keep it visible")
    if st.button("Save preference", key=f"sv{key}", type="primary"):
        chat.remember(pipe.clock.now(), audit_id, user, scope, during, note)
        st.rerun()


def audit_tab(eng, pids, accts, campaign_id: str | None = None):
    from adpilot.chat import describe
    from adpilot.execute.executor import audit_rows
    rows = audit_rows(eng, pids, limit=1000)
    if campaign_id:
        rows = [r for r in rows if str(r.get("campaign_id")) == str(campaign_id)]
    if not rows:
        st.info("AdPilot hasn't changed anything yet.")
        return
    names = dict(zip(accts["profile_id"], accts["name"]))
    df = pd.DataFrame([{"When": r["at"], "Brand": names.get(r["profile_id"]),
                        "Change": describe(r) if not r["action"].startswith("revert:")
                        else "Undo: " + describe(r), "Status": r["status"],
                        "By": "AdPilot" if r["actor"] == "agent" else
                        r["actor"].removeprefix("user:"),
                        "Amazon request id": r["api_request_id"]} for r in rows])
    status = st.multiselect("Status", ["executed", "shadow", "blocked", "failed", "reverted"],
                            ["executed", "shadow", "blocked", "failed", "reverted"],
                            key=f"audit_status_{campaign_id}")
    st.dataframe(df[df["Status"].isin(status)], hide_index=True, width="stretch",
                 column_config={"Change": st.column_config.TextColumn(width="large")})
    st.caption("Every change AdPilot makes, blocks or reverts, newest first. Revert a change "
               "from the team chat. The kill switch is under Goals and limits.")


def impact_tab(eng, pids, accts, today):
    """Weekly impact report per brand, and before/after for each change."""
    from datetime import datetime

    from adpilot.impact import action_impact, weekly_report
    # judge against the newest data AdPilot holds: the API clock can lag it, for example
    # when the demo is reopened with a freshly started mock
    with eng.connect() as cx:
        last = cx.execute(select(func.max(S.stream_hourly.c.hour))).scalar()
    try:
        api_now = amazon().clock.now()
    except httpx.HTTPError:  # API unreachable (e.g. the mock is stopped): use the data
        api_now = last + timedelta(hours=1) if last else datetime.now()
    now = max(api_now, last + timedelta(hours=1)) if last else api_now
    week_end = st.date_input("Week ending", today - timedelta(days=1), key="impact_week")
    for pid in pids:
        rep = weekly_report(eng, pid, week_end, now)
        with st.container(border=True):
            st.markdown(f"**{rep['brand']}**  \n" + rep["text"].split("\n", 1)[1]
                        .replace("\n", "  \n"))
            v = rep["verdicts"]
            c1, c2, c3, c4 = st.columns(4)
            c1.metric("Changes that helped", v.get("helped", 0))
            c2.metric("Made no clear difference", v.get("neutral", 0))
            c3.metric("Hurt", v.get("hurt", 0))
            c4.metric("Reverted by people", f"{rep['revert_rate'] * 100:.1f}%")
    st.caption("A change is judged on equal windows before and after it, up to 7 days each, "
               "once its sales have settled (about 4 days after the change).")
    s0 = datetime.combine(week_end - timedelta(days=6), datetime.min.time())
    imp = action_impact(eng, now, pids, s0, s0 + timedelta(days=7))
    if len(imp) and "acos_before" in imp:
        names = dict(zip(accts["profile_id"], accts["name"]))
        imp.insert(1, "Brand", imp.pop("profile_id").map(names))
        cols = [c for c in ["at", "Brand", "label", "action", "before", "after", "verdict",
                            "spend_before", "spend_after", "sales_before", "sales_after",
                            "acos_before", "acos_after", "window_days"] if c in imp]
        st.dataframe(imp[cols].astype({"before": str, "after": str}), hide_index=True,
                     width="stretch")


def bulk_tab(eng, pids, accts):
    """Bulk bid changes and campaign templates (they pass the same hard limits)."""
    from adpilot.execute.bulk import TEMPLATES, bulk_change, create_from_template
    pipe = amazon()
    user = st.session_state.get("user_name") or "Team"
    names = dict(zip(accts["profile_id"], accts["name"]))
    pid = st.selectbox("Brand", pids, format_func=names.get, key="bulk_brand")
    e = S.entities
    with eng.connect() as cx:
        camps = dict(cx.execute(select(e.c.entity_id, e.c.name).where(
            e.c.profile_id == pid, e.c.entity_type == "campaign",
            e.c.state == "ENABLED")).all())
    st.subheader("Change many bids at once")
    cid = st.selectbox("Campaign", list(camps), format_func=camps.get, key="bulk_camp")
    with eng.connect() as cx:
        kws = cx.execute(select(e.c.entity_id, e.c.name, e.c.bid).where(
            e.c.profile_id == pid, e.c.campaign_id == cid, e.c.entity_type == "keyword",
            e.c.state == "ENABLED")).fetchall()
    picked = st.multiselect("Keywords", [k.entity_id for k in kws],
                            format_func=lambda i: next(f"{k.name} (₹{k.bid:.2f})" for k in kws
                                                       if k.entity_id == i))
    pct = st.slider("Change bids by (%)", -20, 20, -10)
    if st.button("Apply bulk change", disabled=not picked):
        out = bulk_change(eng, pipe.api, pid, user, pipe.clock.now(), "keyword", picked,
                          "set_bid", pct=pct / 100, refresh=pipe.sync_entities)
        ok = sum(o.status == "executed" for o in out)
        st.success(f"{ok} of {len(out)} bids changed. Blocked or failed ones are in the "
                   f"audit log with the reason.")
    st.caption("Bulk edits pass the same hard limits as AdPilot, are written to the audit "
               "log under your name, and AdPilot leaves those keywords alone for 7 days.")
    st.subheader("New campaigns from a template")
    tkey = st.selectbox("Template", list(TEMPLATES), format_func=lambda k: TEMPLATES[k].name)
    st.caption(TEMPLATES[tkey].about)
    with eng.connect() as cx:
        skus = sorted({r[0] for r in cx.execute(select(S.inventory.c.sku).where(
            S.inventory.c.profile_id == pid))})
    sku = st.selectbox("Product (SKU)", skus)
    words = st.text_area("Keywords, one per line")
    c1, c2 = st.columns(2)
    budget = c1.number_input("Daily budget (₹)", 100, 100000, 1000, 100)
    bid = c2.number_input("Starting bid (₹)", 1.0, 500.0, 12.0, 1.0)
    if st.button("Create campaigns", disabled=not (sku and words.strip())):
        try:
            made = create_from_template(eng, pipe.api, pid, user, pipe.clock.now(), tkey, sku,
                                        words.splitlines(), budget, bid, names[pid])
            pipe.sync_entities(pid)
            st.success("Created " + ", ".join(m["name"] for m in made.values()) + ".")
        except (ValueError, RuntimeError) as ex:
            st.error(str(ex))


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
            t.c.profile_id.in_(pids), t.c.status.in_(["proposed", "skipped", "executed", "shadow",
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
    if show == "proposed":  # actions: waiting, made, or logged in shadow mode
        df = df[df["Status"].isin(["proposed", "executed", "shadow"])]
    elif show != "all":
        df = df[df["Status"] == show]
    st.dataframe(df, hide_index=True, width="stretch", column_config={
        "Explanation": st.column_config.TextColumn(width="large"),
        "Confidence": st.column_config.ProgressColumn(min_value=0, max_value=1, format="%.2f")})


RULE_METRICS = {"spend": "Spend (₹)", "sales": "Ad sales (₹)", "orders": "Orders",
                "clicks": "Clicks", "impressions": "Impressions", "acos": "ACoS (%)",
                "roas": "ROAS", "cpc": "CPC (₹)", "ctr": "CTR (%)", "cvr": "Conversion rate (%)"}
RULE_PCT = {"acos", "ctr", "cvr"}  # entered as %, stored as fractions
RULE_ACTIONS = {"bid_pct": "Change bid by %", "budget_pct": "Change budget by %",
                "pause": "Pause it", "negate": "Add as a negative keyword"}
RULE_SCOPES = {"keyword": "Keywords", "campaign": "Campaigns", "search_term": "Search terms"}


def _rule_text(c: dict) -> str:
    v = c["value"] * 100 if c["metric"] in RULE_PCT else c["value"]
    unit = "%" if c["metric"] in RULE_PCT else ""
    label = RULE_METRICS.get(c["metric"], c["metric"]).split(" (")[0]
    return f"{label} {c['op']} {v:g}{unit}"


def rules_tab(eng, pids, accts):
    from adpilot.engine.targeting import ACTIONS, OPS, save_rule
    with eng.connect() as cx:
        rules = cx.execute(select(S.rules)).fetchall()
    if rules:
        st.dataframe(pd.DataFrame([{
            "Rule": r.name, "Brand": "All" if r.profile_id is None else
            accts.set_index("profile_id")["name"].get(r.profile_id),
            "Applies to": RULE_SCOPES.get(r.scope, r.scope),
            "When": " and ".join(_rule_text(c) for c in r.conditions),
            "Then": RULE_ACTIONS.get(r.action["type"], r.action["type"]).replace(
                "by %", f"by {r.action.get('value', 0):+g}%") if r.action["type"].endswith(
                "_pct") else RULE_ACTIONS.get(r.action["type"], r.action["type"]),
            "Window": f"{r.window_days} days", "On": r.enabled} for r in rules]),
            hide_index=True, width="stretch")
    with st.form("new-rule"):
        st.write("New rule: AdPilot checks it every cycle, inside the brand's hard limits.")
        c1, c2, c3 = st.columns(3)
        name = c1.text_input("Name", "Cut bids on keywords that never convert")
        scope = c2.selectbox("Applies to", list(ACTIONS), format_func=RULE_SCOPES.get)
        window = c3.number_input("Look back (days)", 1, 60, 14)
        c4, c5, c6 = st.columns(3)
        ms = list(RULE_METRICS)
        metric = c4.selectbox("If", ms, index=ms.index("spend"), format_func=RULE_METRICS.get)
        op = c5.selectbox("is", list(OPS), index=1)
        value = c6.number_input("value", value=500.0)
        c7, c8, c9 = st.columns(3)
        metric2 = c7.selectbox("and", ["(none)", *ms], index=1 + ms.index("orders"),
                               format_func=lambda m: RULE_METRICS.get(m, m))
        op2 = c8.selectbox("is ", list(OPS), index=2)
        value2 = c9.number_input("value ", value=1.0)
        a1, a2, a3 = st.columns(3)
        acts = [a for a in RULE_ACTIONS if any(a in v for v in ACTIONS.values())]
        action = a1.selectbox("Then", acts, format_func=RULE_ACTIONS.get)
        amount = a2.number_input("by % (for bid or budget changes)", value=-20.0)
        brand = a3.selectbox("Brand", ["All brands", *accts["name"].tolist()])
        if st.form_submit_button("Save rule"):
            def frac(m, v):
                return v / 100 if m in RULE_PCT else v
            conds = [{"metric": metric, "op": op, "value": frac(metric, value)}]
            if metric2 != "(none)":
                conds.append({"metric": metric2, "op": op2, "value": frac(metric2, value2)})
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
