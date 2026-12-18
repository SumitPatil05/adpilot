"""Core advertising KPIs.

Everything AdPilot decides or reports on is computed here in plain pandas, so
numbers are exact and testable; Claude only ever cites them.

Primary KPIs (what brands and agencies steer by):
  CTR   = clicks / impressions
  CPC   = spend / clicks
  CVR   = orders / clicks
  ROAS  = ad_sales / spend
  ACoS  = spend / ad_sales
  TACoS = spend / total_sales            (total sales come from the Selling Partner API)
  organic_sales = total_sales - ad_sales

Optional margin guardrail (never the headline): from a SKU cost sheet we derive
the break-even ACoS, the ACoS above which an ad sale loses money.

  net_revenue    = selling_price / (1 + gst)
  fees           = selling_price * amazon_fee_pct
  return_cost    = return_rate * (2 * shipping + 10% of COGS)
  contribution   = net_revenue - cogs - fees - shipping - return_cost
  breakeven_acos = max(contribution, 0) / selling_price
"""
from __future__ import annotations

from collections.abc import Iterable

import numpy as np
import pandas as pd

# Additive measures. Ratios are always recomputed from these, never averaged.
SUMS = ["impressions", "clicks", "spend", "orders", "units", "ad_sales"]

# Amazon Ads Reporting v3 (Sponsored Products) column names -> AdPilot names.
# 7-day attribution is Amazon's default for Sponsored Products.
REPORT_V3_COLUMNS = {
    "impressions": "impressions",
    "clicks": "clicks",
    "cost": "spend",
    "purchases7d": "orders",
    "unitsSoldClicks7d": "units",
    "sales7d": "ad_sales",
}


def from_report_v3(rows: Iterable[dict] | pd.DataFrame) -> pd.DataFrame:
    """Normalise rows of a Reporting v3 SP report into AdPilot's column names."""
    df = pd.DataFrame(rows).rename(columns=REPORT_V3_COLUMNS)
    for col in SUMS:
        if col not in df:
            df[col] = 0
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0)
    return df


def _safe_div(num, den):
    num = np.asarray(num, dtype="float64")
    den = np.asarray(den, dtype="float64")
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(den > 0, num / den, np.nan)


def add_ratios(df: pd.DataFrame) -> pd.DataFrame:
    """Add CTR, CPC, CVR, ROAS, ACoS (and TACoS / organic sales when total_sales is present)."""
    df = df.copy()
    df["ctr"] = _safe_div(df["clicks"], df["impressions"])
    df["cpc"] = _safe_div(df["spend"], df["clicks"])
    df["cvr"] = _safe_div(df["orders"], df["clicks"])
    df["roas"] = _safe_div(df["ad_sales"], df["spend"])
    df["acos"] = _safe_div(df["spend"], df["ad_sales"])
    if "total_sales" in df:
        df["tacos"] = _safe_div(df["spend"], df["total_sales"])
        df["organic_sales"] = (df["total_sales"] - df["ad_sales"]).clip(lower=0)
        df["ad_share_of_sales"] = _safe_div(df["ad_sales"], df["total_sales"])
    return df


def summarise(
    facts: pd.DataFrame,
    by: list[str],
    start: str | pd.Timestamp | None = None,
    end: str | pd.Timestamp | None = None,
    total_sales: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Aggregate fact rows to any grain (account, campaign, target, SKU, day...) and date range.

    ``facts`` needs a ``date`` column plus the SUMS columns. ``total_sales`` (optional)
    needs the same ``by`` keys that it can join on, a ``date`` column and ``total_sales``;
    it is filtered to the same range and summed before joining.
    """
    df = _in_range(facts, start, end)
    out = df.groupby(by, as_index=False, dropna=False)[SUMS].sum() if by else (
        df[SUMS].sum().to_frame().T
    )
    if total_sales is not None:
        keys = [k for k in by if k in total_sales.columns]
        ts = _in_range(total_sales, start, end)
        ts = ts.groupby(keys, as_index=False)["total_sales"].sum() if keys else (
            pd.DataFrame({"total_sales": [ts["total_sales"].sum()]})
        )
        out = out.merge(ts, on=keys, how="left") if keys else out.assign(
            total_sales=ts["total_sales"].iloc[0]
        )
    return add_ratios(out)


def kpis(facts: pd.DataFrame, total_sales: float | None = None) -> dict[str, float]:
    """Headline KPIs for a set of fact rows, as a plain dict."""
    t = {c: float(facts[c].sum()) for c in SUMS}
    row = pd.DataFrame([t | ({"total_sales": total_sales} if total_sales is not None else {})])
    return {k: float(v) for k, v in add_ratios(row).iloc[0].items()}


def unit_economics(costs: pd.DataFrame) -> pd.DataFrame:
    """Per-SKU contribution and break-even ACoS on Amazon, from a SKU cost sheet.

    Required columns: sku, selling_price, cogs, gst_pct, amazon_fee_pct,
    shipping_per_unit, return_rate.
    """
    c = costs.copy()
    sp = c["selling_price"].astype(float)
    ship = c["shipping_per_unit"].astype(float)
    cogs = c["cogs"].astype(float)
    net = sp / (1 + c["gst_pct"].astype(float))
    fees = sp * c["amazon_fee_pct"].astype(float)
    ret = c["return_rate"].astype(float) * (2 * ship + 0.10 * cogs)
    c["contribution_per_unit"] = (net - cogs - fees - ship - ret).round(2)
    c["contribution_margin_pct"] = (c["contribution_per_unit"] / sp).round(4)
    c["breakeven_acos"] = (c["contribution_per_unit"].clip(lower=0) / sp).round(4)
    return c


def add_margin_guardrail(summary: pd.DataFrame, econ: pd.DataFrame) -> pd.DataFrame:
    """Join break-even ACoS onto a SKU-level summary and flag ads that lose money."""
    out = summary.merge(
        econ[["sku", "contribution_per_unit", "breakeven_acos"]], on="sku", how="left"
    )
    out["profit_after_ads"] = out["units"] * out["contribution_per_unit"] - out["spend"]
    out["loses_money"] = out["acos"] > out["breakeven_acos"]
    return out


def _in_range(df: pd.DataFrame, start, end) -> pd.DataFrame:
    if start is None and end is None:
        return df
    d = pd.to_datetime(df["date"])
    mask = pd.Series(True, index=df.index)
    if start is not None:
        mask &= d >= pd.Timestamp(start)
    if end is not None:
        mask &= d <= pd.Timestamp(end)
    return df[mask]
