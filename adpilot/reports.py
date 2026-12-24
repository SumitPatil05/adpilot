"""Downloadable brand reports: a one-page PDF summary and an Excel workbook.

One report per brand and period, the kind an agency sends a client or a brand manager
forwards to their boss: headline KPIs against the previous period, the month's budget
pace, top and bottom campaigns, top search terms, wasted spend, products, and what
AdPilot changed and how those changes did.
"""
from __future__ import annotations

import io
from datetime import date, datetime, time, timedelta

import pandas as pd
from sqlalchemy import and_, func, select
from sqlalchemy.engine import Engine

from adpilot import analytics as A
from adpilot import metrics as M
from adpilot.store import schema as S

KPI_ROWS = [("spend", "Spend", "inr"), ("ad_sales", "Ad sales", "inr"),
            ("total_sales", "Total sales", "inr"), ("roas", "ROAS", "x"),
            ("acos", "ACoS", "pct"), ("tacos", "TACoS", "pct"), ("orders", "Orders", "n"),
            ("clicks", "Clicks", "n"), ("cpc", "CPC", "inr2"), ("cvr", "Conversion rate", "pct")]
LOWER_IS_BETTER = {"spend", "acos", "tacos", "cpc"}
WASTE_MIN_SPEND = 200.0


def fmt(v, kind: str) -> str:
    if v is None or pd.isna(v):
        return "-"
    return {"inr": lambda: f"Rs {v:,.0f}", "inr2": lambda: f"Rs {v:,.2f}",
            "x": lambda: f"{v:.2f}x", "pct": lambda: f"{v * 100:.1f}%",
            "n": lambda: f"{v:,.0f}"}[kind]()


def brand_report(db: Engine, profile_id: int, start: date, end: date,
                 now: datetime | None = None) -> dict:
    """Everything the PDF and Excel reports show, as plain data."""
    name = dict(zip(*A.accounts(db)[["profile_id", "name"]].T.values)).get(profile_id, "")
    n = (end - start).days + 1
    pstart, pend = start - timedelta(days=n), start - timedelta(days=1)
    cur, prev = (A.period_kpis(db, [profile_id], start, end),
                 A.period_kpis(db, [profile_id], pstart, pend))
    camp = A.campaign_daily(db, [profile_id], start, end)
    camps = M.summarise(camp, ["campaign_id", "campaign"]) if len(camp) else pd.DataFrame()
    if len(camps):
        camps = camps.sort_values("spend", ascending=False)
    st = A.search_terms(db, [profile_id], start, end)
    ads_sku, tot = A.sku_daily(db, [profile_id], start, end)
    prods = M.summarise(ads_sku, ["sku"], total_sales=tot) if len(ads_sku) else pd.DataFrame()
    if len(prods):
        prods = prods.sort_values("ad_sales", ascending=False)
    waste = st[(st["orders"] == 0) & (st["spend"] >= WASTE_MIN_SPEND)] if len(st) else st
    a = S.audit_log
    s0, s1 = datetime.combine(start, time()), datetime.combine(end + timedelta(days=1), time())
    with db.connect() as cx:
        changes = pd.DataFrame(cx.execute(select(
            a.c.at, a.c.action, a.c.label, a.c.before.label("old_value"),
            a.c.after.label("new_value"), a.c.status, a.c.actor,
            a.c.reason.label("explanation")).where(and_(
                a.c.profile_id == profile_id, a.c.at >= s0, a.c.at < s1))
            .order_by(a.c.at.desc())).mappings().all())
        by_action = dict(cx.execute(select(a.c.action, func.count()).where(and_(
            a.c.profile_id == profile_id, a.c.at >= s0, a.c.at < s1, a.c.actor == "agent",
            a.c.status == "executed")).group_by(a.c.action)).all())
    verdicts = {}
    try:
        from adpilot.impact import action_impact
        imp = action_impact(db, now or datetime.now(), [profile_id], s0, s1)
        verdicts = imp["verdict"].value_counts().to_dict() if len(imp) else {}
    except Exception:  # noqa: BLE001 - impact needs settled data; the report stands without it
        verdicts = {}
    pace = None
    from adpilot.engine import pacing as P
    budget = P.budgets_for(db, profile_id, end).get("")
    if budget:
        f = P.forecast(db, profile_id, budget, min(end, (now or datetime.now()).date()))
        pace = {"month": f"{end:%B %Y}", "budget": budget, "spent": f.spent,
                "projected": f.projected, "status": f.status}
    change = {k: (cur[k] / prev[k] - 1) if cur.get(k) is not None and prev.get(k) else None
              for k, _, _ in KPI_ROWS}
    return {"brand": name, "profile_id": profile_id, "start": start, "end": end,
            "previous": (pstart, pend), "kpis": cur, "previous_kpis": prev, "change": change,
            "campaigns": camps, "search_terms": st.sort_values("ad_sales", ascending=False)
            if len(st) else st, "waste": waste.sort_values("spend", ascending=False)
            if len(waste) else waste, "products": prods, "changes": changes,
            "changes_by_action": by_action, "verdicts": verdicts, "pace": pace,
            "generated": now or datetime.now()}


def summary_lines(r: dict) -> list[str]:
    """Plain-English summary, the same in both formats."""
    k, ch = r["kpis"], r["change"]

    def d(m):
        return f" ({ch[m]:+.0%})" if ch.get(m) is not None else ""
    out = [(f"Spend {fmt(k.get('spend'), 'inr')}{d('spend')} brought "
            f"{fmt(k.get('ad_sales'), 'inr')} in ad sales{d('ad_sales')}: ACoS "
            f"{fmt(k.get('acos'), 'pct')}, ROAS {fmt(k.get('roas'), 'x')}.")]
    if k.get("tacos") is not None:
        out.append(f"Ads were {fmt(k.get('tacos'), 'pct')} of total sales of "
                   f"{fmt(k.get('total_sales'), 'inr')} (TACoS).")
    if r["pace"]:
        p = r["pace"]
        word = {"over": "heading over", "under": "heading under", "on": "on pace for"}[
            p["status"]]
        out.append(f"{p['month']}: {fmt(p['spent'], 'inr')} of a {fmt(p['budget'], 'inr')} "
                   f"budget spent, {word} budget (forecast {fmt(p['projected'], 'inr')}).")
    made = sum(r["changes_by_action"].values())
    if made:
        v = r["verdicts"]
        out.append(f"AdPilot made {made} changes. Of those it can judge so far, "
                   f"{v.get('helped', 0)} helped, {v.get('neutral', 0)} made no clear "
                   f"difference and {v.get('hurt', 0)} hurt.")
    w = r["waste"]
    if len(w):
        out.append(f"{len(w)} search terms spent {fmt(float(w['spend'].sum()), 'inr')} "
                   f"with no orders.")
    return out


# ------------------------------------------------------------------ Excel
def to_xlsx(r: dict) -> bytes:
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    buf = io.BytesIO()
    head = PatternFill("solid", fgColor="1F3A5F")
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        rows = [["Brand", r["brand"]],
                ["Period", f"{r['start']:%d %b %Y} to {r['end']:%d %b %Y}"],
                ["Compared with", f"{r['previous'][0]:%d %b %Y} to {r['previous'][1]:%d %b %Y}"],
                [], ["KPI", "This period", "Previous period", "Change"]]
        for key, label, _ in KPI_ROWS:
            c = r["change"].get(key)
            rows.append([label, r["kpis"].get(key), r["previous_kpis"].get(key), c])
        rows += [[], ["Summary"]] + [[line] for line in summary_lines(r)]
        pd.DataFrame(rows).to_excel(xw, sheet_name="Summary", index=False, header=False)
        ws = xw.sheets["Summary"]
        ws.column_dimensions["A"].width = 22
        for col in "BCD":
            ws.column_dimensions[col].width = 18
        for i, (key, _, kind) in enumerate(KPI_ROWS, start=6):
            f = {"inr": "#,##0", "inr2": "#,##0.00", "x": '0.00"x"', "pct": "0.0%",
                 "n": "#,##0"}[kind]
            ws.cell(i, 2).number_format = ws.cell(i, 3).number_format = f
            ws.cell(i, 4).number_format = "+0%;-0%"
        for c in ws[5]:
            c.font, c.fill = Font(bold=True, color="FFFFFF"), head
        ws["A1"].font = Font(bold=True, size=14)
        for row in ws.iter_rows(min_row=6 + len(KPI_ROWS) + 2):
            row[0].alignment = Alignment(wrap_text=False)

        def sheet(df, name, cols, labels):
            if not len(df):
                pd.DataFrame({"": ["No data for this period."]}).to_excel(
                    xw, sheet_name=name, index=False, header=False)
                return
            out = df[[c for c in cols if c in df]].rename(columns=labels)
            out.to_excel(xw, sheet_name=name, index=False)
            w = xw.sheets[name]
            for j, col in enumerate(out.columns, start=1):
                w.column_dimensions[get_column_letter(j)].width = max(12, min(
                    48, int(out[col].astype(str).str.len().quantile(0.9) or 0) + 2,
                    ) if col not in ("Campaign", "Search term", "Change") else 40)
                w.cell(1, j).font, w.cell(1, j).fill = Font(bold=True, color="FFFFFF"), head
                fmt_ = {"Spend": "#,##0", "Ad sales": "#,##0", "Total sales": "#,##0",
                        "ACoS": "0.0%", "TACoS": "0.0%", "CVR": "0.0%", "ROAS": '0.00"x"',
                        "CPC": "#,##0.00"}.get(col)
                if fmt_:
                    for cell in w.iter_cols(j, j, 2, len(out) + 1):
                        for c in cell:
                            c.number_format = fmt_
            w.freeze_panes = "A2"
        lab = {"campaign": "Campaign", "search_term": "Search term", "sku": "Product (SKU)",
               "spend": "Spend", "ad_sales": "Ad sales", "total_sales": "Total sales",
               "orders": "Orders", "clicks": "Clicks", "impressions": "Impressions",
               "acos": "ACoS", "tacos": "TACoS", "roas": "ROAS", "cpc": "CPC", "cvr": "CVR"}
        perf = ["spend", "ad_sales", "acos", "roas", "orders", "clicks", "impressions", "cpc",
                "cvr"]
        sheet(r["campaigns"], "Campaigns", ["campaign", *perf], lab)
        sheet(r["search_terms"], "Search terms", ["search_term", "campaign", *perf], lab)
        sheet(r["waste"], "Wasted spend", ["search_term", "campaign", "spend", "clicks"], lab)
        sheet(r["products"], "Products", ["sku", "spend", "ad_sales", "total_sales", "acos",
                                          "tacos", "orders"], lab)
        ch = r["changes"]
        if len(ch):
            ch = ch.assign(at=pd.to_datetime(ch["at"]).dt.strftime("%d %b %H:%M"),
                           actor=ch["actor"].map(lambda a: "AdPilot" if a == "agent"
                                                 else str(a).removeprefix("user:")))
        sheet(ch, "AdPilot changes", ["at", "actor", "label", "action", "old_value",
                                      "new_value", "status", "explanation"],
              {"at": "When", "actor": "Who", "label": "What", "action": "Change",
               "old_value": "From", "new_value": "To", "status": "Status",
               "explanation": "Why"})
    return buf.getvalue()


# ------------------------------------------------------------------ PDF
def _latin(s: str) -> str:
    return (str(s).replace("₹", "Rs ").replace("–", "-").replace("—", "-").replace("’", "'")
            .encode("latin-1", "replace").decode("latin-1"))


def to_pdf(r: dict) -> bytes:
    """A one-page A4 summary."""
    from fpdf import FPDF
    pdf = FPDF(format="A4")
    pdf.set_auto_page_break(True, 12)
    pdf.set_margins(14, 12, 14)
    pdf.add_page()
    navy, grey, green, orange = (31, 58, 95), (100, 110, 120), (21, 128, 61), (194, 65, 12)
    pdf.set_font("Helvetica", "B", 18)
    pdf.set_text_color(*navy)
    pdf.cell(0, 9, _latin(f"{r['brand']}: Amazon Ads report"), new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 9.5)
    pdf.set_text_color(*grey)
    pdf.cell(0, 5, _latin(f"{r['start']:%d %b %Y} to {r['end']:%d %b %Y}, compared with "
                          f"{r['previous'][0]:%d %b} to {r['previous'][1]:%d %b %Y}. "
                          f"Prepared by AdPilot on {r['generated']:%d %b %Y}."),
             new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)
    # KPI tiles, 5 per row
    tiles = [k for k in KPI_ROWS if r["kpis"].get(k[0]) is not None][:10]
    w = (pdf.w - 28 - 4 * 3) / 5
    for i, (key, label, kind) in enumerate(tiles):
        if i and i % 5 == 0:
            pdf.ln(19)
        x, y = 14 + (i % 5) * (w + 3), pdf.get_y()
        pdf.set_fill_color(244, 246, 249)
        pdf.rect(x, y, w, 17, "F")
        pdf.set_xy(x + 2, y + 1.5)
        pdf.set_font("Helvetica", "", 8)
        pdf.set_text_color(*grey)
        pdf.cell(w - 4, 4, _latin(label))
        pdf.set_xy(x + 2, y + 5.5)
        pdf.set_font("Helvetica", "B", 12)
        pdf.set_text_color(20, 20, 20)
        pdf.cell(w - 4, 6, _latin(fmt(r["kpis"][key], kind)))
        c = r["change"].get(key)
        if c is not None:
            good = (c < 0) if key in LOWER_IS_BETTER else (c > 0)
            pdf.set_xy(x + 2, y + 11.5)
            pdf.set_font("Helvetica", "", 8)
            pdf.set_text_color(*(green if good else orange))
            pdf.cell(w - 4, 4, f"{c:+.0%} vs before")
        pdf.set_xy(14, y)
    pdf.ln(21)
    pdf.set_text_color(20, 20, 20)
    _h(pdf, "Summary", navy)
    pdf.set_font("Helvetica", "", 9.5)
    for line in summary_lines(r):
        pdf.multi_cell(0, 5, _latin("- " + line), new_x="LMARGIN", new_y="NEXT")
    if r["pace"]:
        p = r["pace"]
        pdf.ln(1)
        y, full = pdf.get_y(), pdf.w - 28
        pdf.set_fill_color(230, 234, 240)
        pdf.rect(14, y, full, 3.5, "F")
        frac = min(p["spent"] / p["budget"], 1.0) if p["budget"] else 0
        pdf.set_fill_color(*{"over": orange, "under": (42, 120, 214), "on": green}[p["status"]])
        pdf.rect(14, y, full * frac, 3.5, "F")
        pdf.ln(6)
    _h(pdf, "Campaigns (top 8 by spend)", navy)
    _table(pdf, r["campaigns"].head(8) if len(r["campaigns"]) else r["campaigns"],
           [("campaign", "Campaign", 74, None), ("spend", "Spend", 24, "inr"),
            ("ad_sales", "Ad sales", 26, "inr"), ("acos", "ACoS", 18, "pct"),
            ("roas", "ROAS", 18, "x"), ("orders", "Orders", 22, "n")])
    _h(pdf, "Top search terms", navy)
    _table(pdf, r["search_terms"].head(6) if len(r["search_terms"]) else r["search_terms"],
           [("search_term", "Search term", 74, None), ("spend", "Spend", 24, "inr"),
            ("ad_sales", "Ad sales", 26, "inr"), ("acos", "ACoS", 18, "pct"),
            ("orders", "Orders", 22, "n")])
    if len(r["waste"]):
        _h(pdf, "Search terms with spend and no orders", navy)
        _table(pdf, r["waste"].head(5), [("search_term", "Search term", 74, None),
                                         ("campaign", "Campaign", 64, None),
                                         ("spend", "Spend", 24, "inr"),
                                         ("clicks", "Clicks", 20, "n")])
    pdf.set_auto_page_break(False)
    pdf.set_y(-14)
    pdf.set_font("Helvetica", "", 7.5)
    pdf.set_text_color(*grey)
    pdf.cell(0, 4, "Full detail (all campaigns, search terms, products and every AdPilot "
                   "change) is in the Excel version of this report.")
    return bytes(pdf.output())


def _h(pdf, text, color):
    pdf.ln(2)
    pdf.set_font("Helvetica", "B", 11)
    pdf.set_text_color(*color)
    pdf.cell(0, 6, _latin(text), new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(20, 20, 20)


def _table(pdf, df, cols):
    if not len(df):
        pdf.set_font("Helvetica", "", 9)
        pdf.cell(0, 5, "No data for this period.", new_x="LMARGIN", new_y="NEXT")
        return
    pdf.set_font("Helvetica", "B", 8.5)
    pdf.set_fill_color(31, 58, 95)
    pdf.set_text_color(255, 255, 255)
    for _, label, w, kind in cols:
        pdf.cell(w, 5.5, label, fill=True, align="L" if kind is None else "R")
    pdf.ln()
    pdf.set_font("Helvetica", "", 8.5)
    pdf.set_text_color(20, 20, 20)
    for i, (_, row) in enumerate(df.iterrows()):
        pdf.set_fill_color(*((247, 248, 250) if i % 2 else (255, 255, 255)))
        for key, _, w, kind in cols:
            v = row.get(key)
            text = _latin(fmt(v, kind) if kind else str(v if v is not None else ""))
            while kind is None and pdf.get_string_width(text) > w - 2 and len(text) > 4:
                text = text[:-2]
            pdf.cell(w, 5, text if kind or text == _latin(str(v)) else text + "...",
                     fill=True, align="L" if kind is None else "R")
        pdf.ln()


__all__ = ["brand_report", "summary_lines", "to_pdf", "to_xlsx"]
