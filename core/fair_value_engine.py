"""
Fair Value Triangulation Engine: Fundamental (Lens 1) & Microstructure (Lens 2)
================================================================================
Calculates:
1. Lens 1: Fundamental Intrinsic Fair Value
   - Free Cash Flow (FCF) Yield %
   - Reverse DCF: Market-Implied 5-Year FCF Growth Rate
   - Intrinsic Valuation & Margin of Safety vs. Analyst Consensus Target
   - Trailing and Forward P/E Valuation Multiples
2. Lens 2: Institutional Microstructure Fair Value
   - Anchored VWAP (AVWAP) from major swing low accumulation anchor
   - Dark Pool Volume-Weighted POC Shelf
   - Dark Pool Index (DPI %) & Block Order Accumulation Status
   - Strike Microstructure Shield (Distance from strike to institutional cost bases)
"""

from __future__ import annotations
import math
import logging
from typing import Dict, Any, Optional
import pandas as pd
import yfinance as yf

from datetime import datetime

logging.getLogger("yfinance").setLevel(logging.CRITICAL)

_FUNDAMENTALS_CACHE: Dict[str, Dict[str, Any]] = {}
_FUNDAMENTALS_CACHE_DATE: str = ""

def solve_reverse_dcf(fcf: float, mcap: float, r: float = 0.095, g_term: float = 0.03, years: int = 5) -> Optional[float]:
    """
    Solves for the implied 5-year FCF compound annual growth rate (CAGR)
    priced in by the current market capitalization via a 2-stage DCF model.
    """
    if not fcf or not mcap or fcf <= 0 or mcap <= 0:
        return None
    low, high = -0.30, 1.50
    for _ in range(50):
        mid = (low + high) / 2.0
        pv = 0.0
        for t in range(1, years + 1):
            pv += (fcf * ((1.0 + mid) ** t)) / ((1.0 + r) ** t)
        term_val = (fcf * ((1.0 + mid) ** years) * (1.0 + g_term)) / (r - g_term)
        pv += term_val / ((1.0 + r) ** years)
        if pv < mcap:
            low = mid
        else:
            high = mid
    return round(mid * 100.0, 1)

def compute_lens1_fundamentals(ticker: str, spot: float, as_of_date: Optional[str] = None) -> Dict[str, Any]:
    """
    Computes Lens 1: Fundamental Intrinsic Fair Value and Reverse DCF metrics.
    Uses daily cached values with as_of timestamp.
    """
    global _FUNDAMENTALS_CACHE, _FUNDAMENTALS_CACHE_DATE
    today_str = as_of_date or datetime.now().strftime("%Y-%m-%d")
    if _FUNDAMENTALS_CACHE_DATE != today_str:
        _FUNDAMENTALS_CACHE.clear()
        _FUNDAMENTALS_CACHE_DATE = today_str

    sym = ticker.strip().upper()
    if sym in _FUNDAMENTALS_CACHE:
        return _FUNDAMENTALS_CACHE[sym]

    try:
        t = yf.Ticker(sym)
        info = t.info or {}
    except Exception:
        t = None
        info = {}

    mcap = info.get("marketCap") or 0
    # Compute true TTM Free Cash Flow directly from the filed 4-quarter cash flow statement
    # (Operating Cash Flow - CapEx), NEVER trusting Yahoo's buggy info["freeCashflow"] or substituting Operating Cash Flow.
    fcf = 0.0
    if t is not None:
        try:
            qcf = t.quarterly_cashflow
            if qcf is not None and not qcf.empty:
                cols = qcf.columns[:4]
                if "Free Cash Flow" in qcf.index:
                    vals = qcf.loc["Free Cash Flow", cols].dropna()
                    if len(vals) >= 4:
                        fcf = float(vals.sum())
                if fcf == 0.0 and "Operating Cash Flow" in qcf.index and "Capital Expenditure" in qcf.index:
                    ocf = qcf.loc["Operating Cash Flow", cols].dropna()
                    capex = qcf.loc["Capital Expenditure", cols].dropna()
                    if len(ocf) >= 4 and len(capex) >= 4:
                        # CapEx in yfinance cashflow is negative; subtract abs(capex)
                        fcf = float(ocf.sum() - abs(capex.sum()))
        except Exception:
            pass
        if fcf == 0.0:
            try:
                acf = t.cashflow
                if acf is not None and not acf.empty:
                    col0 = acf.columns[0]
                    if "Free Cash Flow" in acf.index and pd.notna(acf.loc["Free Cash Flow", col0]):
                        fcf = float(acf.loc["Free Cash Flow", col0])
                    elif "Operating Cash Flow" in acf.index and "Capital Expenditure" in acf.index:
                        ocf0 = acf.loc["Operating Cash Flow", col0]
                        cap0 = acf.loc["Capital Expenditure", col0]
                        if pd.notna(ocf0) and pd.notna(cap0):
                            fcf = float(ocf0) - abs(float(cap0))
            except Exception:
                pass

    pe_trail = info.get("trailingPE")
    pe_fwd = info.get("forwardPE")
    analyst_target = info.get("targetMeanPrice")

    # Format scale
    if mcap >= 1e12:
        mcap_str = f"${mcap / 1e12:.2f}T"
    elif mcap >= 1e9:
        mcap_str = f"${mcap / 1e9:.1f}B"
    else:
        mcap_str = f"${mcap / 1e6:.0f}M" if mcap > 0 else "-"

    if fcf >= 1e9:
        fcf_str = f"${fcf / 1e9:.2f}B"
    elif fcf >= 1e6:
        fcf_str = f"${fcf / 1e6:.0f}M"
    elif fcf <= -1e6:
        fcf_str = f"-${abs(fcf) / 1e9:.2f}B" if abs(fcf) >= 1e9 else f"-${abs(fcf) / 1e6:.0f}M"
    else:
        fcf_str = "-"

    fcf_yield = (fcf / mcap * 100.0) if (mcap > 0 and fcf > 0) else 0.0
    implied_growth = solve_reverse_dcf(fcf, mcap)

    if analyst_target and spot > 0:
        target_upside = ((analyst_target - spot) / spot) * 100.0
        target_str = f"${analyst_target:.2f} ({target_upside:+.1f}% consensus)"
    else:
        target_str = "N/A"
        target_upside = 0.0

    # Valuation Assessment: strictly based on filed Free Cash Flow Yield (NEVER analyst target alone)
    if fcf_yield >= 4.0:
        assessment = "Strong FCF Yield (≥ 4.0% from 4Q Cash Flow)"
    elif fcf_yield >= 2.5:
        assessment = "Moderate FCF Yield (2.5%–4.0%)"
    elif fcf > 0:
        assessment = "Low FCF Yield (< 2.5% · Growth Priced)"
    else:
        assessment = "Negative or Unavailable TTM FCF"

    res = {
        "market_cap_str": mcap_str,
        "fcf_str": fcf_str,
        "fcf_yield_pct": round(fcf_yield, 2),
        "reverse_dcf_growth_pct": implied_growth,
        "analyst_target_str": target_str,
        "analyst_upside_pct": round(target_upside, 1),
        "pe_trailing": round(pe_trail, 1) if pe_trail else "N/A",
        "pe_forward": round(pe_fwd, 1) if pe_fwd else "N/A",
        "assessment": assessment,
        "as_of": today_str
    }
    _FUNDAMENTALS_CACHE[sym] = res
    return res

def compute_lens2_microstructure(
    spot: float,
    strike: float,
    smc: Dict[str, Any],
    dp: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """
    Computes Lens 2: Institutional Microstructure Fair Value and strike protection levels.
    """
    avwap = smc.get("anchored_vwap", spot)
    avwap_diff_pct = ((spot - avwap) / avwap) * 100.0 if avwap > 0 else 0.0

    dp_shelf = dp.get("vwap_20d_price", dp.get("dark_pool_shelf_price", spot)) if dp else spot
    dp_diff_pct = ((spot - dp_shelf) / dp_shelf) * 100.0 if dp_shelf > 0 else 0.0
    strike_vs_dp_pct = ((dp_shelf - strike) / dp_shelf) * 100.0 if dp_shelf > 0 else 0.0

    dpi = dp.get("dark_pool_ratio_pct") if dp else None
    is_accumulating = bool(dp.get("is_accumulating", False)) if dp else False

    # Exact Protection Evaluation
    below_avwap = strike <= avwap
    below_dp = strike <= dp_shelf

    if below_avwap:
        strike_vs_avwap_pct = ((avwap - strike) / avwap) * 100.0
        strike_avwap_val_str = f"{strike_vs_avwap_pct:.1f}% Below"
        strike_avwap_role_str = f"Strike (${strike:.2f}) sits {strike_vs_avwap_pct:.1f}% below Anchored VWAP (${avwap:.2f})."
    else:
        diff_above_pct = ((strike - avwap) / avwap) * 100.0
        strike_avwap_val_str = f"+{diff_above_pct:.1f}% Above"
        strike_avwap_role_str = f"Strike (${strike:.2f}) sits ${strike - avwap:.2f} (+{diff_above_pct:.1f}%) above AVWAP (${avwap:.2f}); unshielded by AVWAP."

    if below_dp:
        strike_dp_val_str = f"{strike_vs_dp_pct:.1f}% Below"
        strike_dp_role_str = f"Strike (${strike:.2f}) sits {strike_vs_dp_pct:.1f}% below 20-day VWAP (${dp_shelf:.2f})."
    else:
        diff_dp_above = ((strike - dp_shelf) / dp_shelf) * 100.0
        strike_dp_val_str = f"+{diff_dp_above:.1f}% Above"
        strike_dp_role_str = f"Strike (${strike:.2f}) sits ${strike - dp_shelf:.2f} (+{diff_dp_above:.1f}%) above 20-day VWAP (${dp_shelf:.2f})."

    # Multi-barrier confluence determination
    if below_avwap and below_dp:
        protection_badge = "🛡️ Dual VWAP Shield"
        protection_desc = f"Strike (${strike:.2f}) sits beneath BOTH Anchored VWAP (${avwap:.2f}) and 20-day VWAP (${dp_shelf:.2f})."
    elif below_dp and not below_avwap:
        protection_badge = "🛡️ 20d VWAP Shield"
        protection_desc = f"Strike (${strike:.2f}) sits beneath 20-day VWAP (${dp_shelf:.2f}), above AVWAP (${avwap:.2f})."
    elif below_avwap and not below_dp:
        protection_badge = "🛡️ AVWAP Shield"
        protection_desc = f"Strike (${strike:.2f}) sits beneath AVWAP (${avwap:.2f}), above 20-day VWAP (${dp_shelf:.2f})."
    else:
        protection_badge = "⚠️ Inside Range (Unshielded)"
        protection_desc = f"Strike (${strike:.2f}) sits above both AVWAP (${avwap:.2f}) and Dark Pool shelf (${dp_shelf:.2f}). No volume barrier defense."

    return {
        "anchored_vwap": round(avwap, 2),
        "avwap_diff_pct": round(avwap_diff_pct, 1),
        "below_avwap": below_avwap,
        "strike_avwap_val_str": strike_avwap_val_str,
        "strike_avwap_role_str": strike_avwap_role_str,
        "dark_pool_shelf": round(dp_shelf, 2),
        "dp_diff_pct": round(dp_diff_pct, 1),
        "below_dp": below_dp,
        "strike_dp_val_str": strike_dp_val_str,
        "strike_dp_role_str": strike_dp_role_str,
        "dark_pool_index_pct": round(dpi, 1),
        "is_accumulating": is_accumulating,
        "protection_badge": protection_badge,
        "protection_desc": protection_desc
    }
