"""Downloadable brand reports: the data, the one-page PDF and the Excel workbook."""
import io
from datetime import timedelta

import openpyxl

from adpilot import reports as R
from adpilot.engine import pacing as P
from tests.test_execution import VOLTRA, cycle, live  # noqa: F401
from tests.test_pipeline import engine  # noqa: F401


def test_brand_report_pdf_and_excel(live):  # noqa: F811
    now, _, done = cycle(live)
    P.set_budget(live.db, VOLTRA, now.date(), 2_000_000, now=now)
    end = now.date()
    r = R.brand_report(live.db, VOLTRA, end - timedelta(days=6), end, now=now)
    assert r["brand"] == "Voltra" and r["kpis"]["spend"] > 0
    assert r["previous_kpis"]["spend"] > 0 and r["change"]["spend"] is not None
    assert len(r["campaigns"]) and len(r["search_terms"])
    assert sum(r["changes_by_action"].values()) == sum(o.status == "executed" for o in done
                                                      if o.profile_id == VOLTRA)
    lines = R.summary_lines(r)
    assert lines[0].startswith("Spend Rs ") and any("budget" in x for x in lines)

    pdf = R.to_pdf(r)
    assert pdf.startswith(b"%PDF") and pdf.count(b"/Type /Page\n") + pdf.count(
        b"/Type /Page ") + pdf.count(b"/Type /Page>") <= 2  # one page (plus the pages node)

    wb = openpyxl.load_workbook(io.BytesIO(R.to_xlsx(r)))
    assert wb.sheetnames == ["Summary", "Campaigns", "Search terms", "Wasted spend",
                             "Products", "AdPilot changes"]
    s = wb["Summary"]
    assert s["A1"].value == "Brand" and s["B1"].value == "Voltra"
    assert s["A6"].value == "Spend" and abs(s["B6"].value - r["kpis"]["spend"]) < 0.01
    ch = wb["AdPilot changes"]
    assert ch["A1"].value == "When" and ch.max_row - 1 == len(r["changes"])


def test_pdf_handles_rupee_and_long_names():
    assert R._latin("₹1,000 – ok") == "Rs 1,000 - ok"
    assert R.fmt(0.1234, "pct") == "12.3%" and R.fmt(None, "inr") == "-"
