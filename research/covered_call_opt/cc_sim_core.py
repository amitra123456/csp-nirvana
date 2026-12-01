"""
Strictly Causal, Point-in-Time Covered Call Simulation Engine (cc_sim_core.py)
==============================================================================
Fast, reusable Covered Call (CC) backtest & optimization core over all 160 real
Alpaca split-adjusted daily CSVs in `csp_nirvana/data/daily/*.csv`
(spanning 2024-12-02 to 2026-12-01).

Imports core Black-Scholes pricing, market data loader, and canonical IS/OOS
walk-forward boundaries from `csp_nirvana/research/exit_roll_opt/sim_core.py`
without modifying any production or prior-research files.

Core Capabilities:
1. 6-State Causal Regime Classifier (zero lookahead):
   - Trend: BULL (Close > SMA50 & EMA10 > EMA20), BEAR (Close < SMA50 & EMA10 < EMA20), RANGE (else)
   - Breakout flag: is_strong_breakout (RSI14 > 65 OR Close > 1.05 * EMA20)
   - Volatility: HIGH_IV (60d IV rank >= 50% OR HV20/HV60 >= 1.10), LOW_IV (else)
   - Combined 6 states: BULL_LOW_IV, BULL_HIGH_IV, RANGE_LOW_IV, RANGE_HIGH_IV, BEAR_LOW_IV, BEAR_HIGH_IV
2. Dual Strictly-Disjoint Assignment Datasets (IS: 2024-12-02..2025-11-30, OOS: 2025-12-01..2026-12-01):
   - `exact_csp`: Exact assignments from verified winning CSP rulebook
     (Hybrid 40% AnnROC / 60% TP + 1r 2% OTM +28d RollDn).
   - `broad_pullback`: Pullback >= 12% from causal 20d high across all 160 tickers
     (35-trading-day cooldown per ticker, 100 shares at spot, net_basis = spot * 0.97).
3. Exact Strike-for-Delta Solver (`solve_call_strike_for_delta`) rounded to realistic
   option strike increments ($0.50 / $1 / $2.50 / $5).
4. Dual-Path Covered Call Simulator:
   - IRA Path (0% tax): per-regime (delta, dte) including PAUSE (delta=None),
     optional strong-breakout override, profit exit (TP% or expiry), 3 underwater
     policies (`strict_basis`, `low_delta_below_basis`, `bull_pause`), call-away
     recycling (`keep_cash`, `reenter_stock`, `reenter_csp`), and automatic
     fractional-share reinvestment of net CC income.
   - Taxable Path:
     * Hard "Keep Shares" defense (`taxable_mode="keep_shares"`): 0.0% call-away
       invariant via Roll Up & Out (+14..35d, credit or debit <= max_roll_debit)
       and emergency Buy-to-Close at DTE <= 2 if unrollable.
     * Tax-Drag Comparison mode (`taxable_mode="tax_drag"`): allows call-away with
       30% STCG (<365d) / 15% LTCG (>=365d) tax on realized stock gains.
   - Buy-and-Hold Benchmark on the exact same assigned entries.
"""

from __future__ import annotations

import glob
import math
import sys
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

# ---------------------------------------------------------------------------
# Import verified primitives from exit_roll_opt/sim_core.py (read-only)
# ---------------------------------------------------------------------------

_EXIT_ROLL_DIR = Path(__file__).resolve().parents[1] / "exit_roll_opt"
if str(_EXIT_ROLL_DIR) not in sys.path:
    sys.path.insert(0, str(_EXIT_ROLL_DIR))

from sim_core import (  # noqa: E402
    DATA_DIR,
    IS_END,
    IS_START,
    OOS_END,
    OOS_START,
    RISK_FREE_RATE,
    MarketData,
    bs_call,
    bs_call_delta,
    bs_put,
    load_market_data,
    simulate as simulate_csp,
)

# ---------------------------------------------------------------------------
# Constants: 6 Regimes & Verified Winning CSP Rulebook
# ---------------------------------------------------------------------------

REGIMES: Tuple[str, ...] = (
    "BULL_LOW_IV",
    "BULL_HIGH_IV",
    "RANGE_LOW_IV",
    "RANGE_HIGH_IV",
    "BEAR_LOW_IV",
    "BEAR_HIGH_IV",
)
REGIME_TO_ID: Dict[str, int] = {r: i for i, r in enumerate(REGIMES)}
ID_TO_REGIME: Dict[int, str] = {i: r for i, r in enumerate(REGIMES)}

BULL_REGIME_IDS = frozenset({REGIME_TO_ID["BULL_LOW_IV"], REGIME_TO_ID["BULL_HIGH_IV"]})
RANGE_REGIME_IDS = frozenset({REGIME_TO_ID["RANGE_LOW_IV"], REGIME_TO_ID["RANGE_HIGH_IV"]})
BEAR_REGIME_IDS = frozenset({REGIME_TO_ID["BEAR_LOW_IV"], REGIME_TO_ID["BEAR_HIGH_IV"]})

WINNING_CSP_PROFIT_POLICY: Dict[str, Any] = {
    "mode": "hybrid",
    "tp_pct": 60.0,
    "ann_roc_threshold": 40.0,
    "min_profit_pct": 20.0,
    "min_hold_days": 5,
    "dte_time_stop": 0,
}

WINNING_CSP_ROLL_POLICY: Dict[str, Any] = {
    "max_rolls": 1,
    "trigger_type": "spot_otm_itm",
    "itm_trigger_pct": -2.0,
    "roll_dte": 28,
    "roll_down_strike": True,
    "min_roll_credit": 0.10,
    "roll_cooldown_days": 7,
}

# ---------------------------------------------------------------------------
# Fast Normal Inverse CDF (Acklam's approximation, max error < 1.15e-9)
# & Exact Strike-for-Delta Solver
# ---------------------------------------------------------------------------

def _norm_inv_cdf(p: float) -> float:
    """Fast, accurate inverse standard normal CDF (Acklam's rational approximation)."""
    if p <= 1e-12:
        return -7.0
    if p >= 1.0 - 1e-12:
        return 7.0

    a1 = -3.969683028665376e01
    a2 = 2.209460984245205e02
    a3 = -2.759285104469687e02
    a4 = 1.383577518672690e02
    a5 = -3.066479806614716e01
    a6 = 2.506628277459239e00

    b1 = -5.447609879822406e01
    b2 = 1.615858368580409e02
    b3 = -1.556989798598866e02
    b4 = 6.680131188771972e01
    b5 = -1.328068155288572e01

    c1 = -7.784894002430293e-03
    c2 = -3.223964580411365e-01
    c3 = -2.400758277161838e00
    c4 = -2.549732539343734e00
    c5 = 4.374664141464968e00
    c6 = 2.938163982698783e00

    d1 = 7.784695709041462e-03
    d2 = 3.224671290700398e-01
    d3 = 2.445134137142996e00
    d4 = 3.754408661907416e00

    p_low = 0.02425
    p_high = 1.0 - p_low

    if p < p_low:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c1 * q + c2) * q + c3) * q + c4) * q + c5) * q + c6) / (
            ((((d1 * q + d2) * q + d3) * q + d4) * q) + 1.0
        )
    elif p <= p_high:
        q = p - 0.5
        r = q * q
        return (
            (((((a1 * r + a2) * r + a3) * r + a4) * r + a5) * r + a6) * q
        ) / (((((b1 * r + b2) * r + b3) * r + b4) * r + b5) * r + 1.0)
    else:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        return -(((((c1 * q + c2) * q + c3) * q + c4) * q + c5) * q + c6) / (
            ((((d1 * q + d2) * q + d3) * q + d4) * q) + 1.0
        )


def get_cc_strike_inc(price: float) -> float:
    """Realistic option strike increments ($0.50 / $1.00 / $2.50 / $5.00)."""
    if price < 25.0:
        return 0.5
    elif price < 100.0:
        return 1.0
    elif price < 200.0:
        return 2.5
    else:
        return 5.0


def round_cc_strike_up(target: float) -> float:
    """Rounds strike up to the first valid option strike >= target."""
    if target <= 0.5:
        return 0.5
    inc = get_cc_strike_inc(target)
    return round(math.ceil(target / inc - 1e-9) * inc, 2)


def step_cc_strike_up(strike: float, steps: int = 1) -> float:
    """Steps strike up by `steps` realistic option strike increments."""
    k = float(strike)
    for _ in range(steps):
        inc = get_cc_strike_inc(k + 0.01)
        k = round(k + inc, 2)
    return k


def solve_call_strike_for_delta(
    S: float,
    T: float,
    sigma: float,
    target_delta: float,
    r: float = RISK_FREE_RATE,
) -> float:
    """
    Solves for the exact call strike K such that bs_call_delta(S, K, T, r, sigma) ~= target_delta,
    rounded to the nearest realistic option strike increment ($0.50/$1/$2.50/$5).
    """
    if S <= 0.0:
        return 0.5
    td = max(0.01, min(0.99, float(target_delta)))
    if T <= 1e-4 or sigma <= 1e-3:
        return round_cc_strike_up(S)

    sqrt_t = math.sqrt(T)
    d1 = _norm_inv_cdf(td)
    # d1 = (ln(S/K) + (r + 0.5*sigma^2)*T) / (sigma*sqrt(T))
    # => K = S * exp((r + 0.5*sigma^2)*T - d1 * sigma * sqrt(T))
    k_exact = S * math.exp((r + 0.5 * sigma * sigma) * T - d1 * sigma * sqrt_t)
    k_exact = max(0.5, k_exact)

    inc = get_cc_strike_inc(k_exact)
    k_lo = max(0.5, round(math.floor(k_exact / inc) * inc, 2))
    k_hi = max(0.5, round(math.ceil(k_exact / inc) * inc, 2))

    if k_lo == k_hi:
        return k_lo

    d_lo = bs_call_delta(S, k_lo, T, r=r, sigma=sigma)
    d_hi = bs_call_delta(S, k_hi, T, r=r, sigma=sigma)
    return k_lo if abs(d_lo - td) <= abs(d_hi - td) else k_hi


# ---------------------------------------------------------------------------
# Precomputed Causal Regime & Indicator Market Data Container
# ---------------------------------------------------------------------------

@dataclass
class CCMarketData:
    md: MarketData
    tickers: List[str]
    ticker_to_idx: Dict[str, int]
    dates: List[date]
    date_to_idx: Dict[date, int]
    close: np.ndarray               # (n_dates, n_tickers)
    high: np.ndarray                # (n_dates, n_tickers)
    put_iv: np.ndarray              # (n_dates, n_tickers)
    call_iv: np.ndarray             # (n_dates, n_tickers)
    sma50: np.ndarray               # (n_dates, n_tickers)
    ema10: np.ndarray               # (n_dates, n_tickers)
    ema20: np.ndarray               # (n_dates, n_tickers)
    rsi14: np.ndarray               # (n_dates, n_tickers)
    high20: np.ndarray              # (n_dates, n_tickers)
    iv_rank_60: np.ndarray          # (n_dates, n_tickers) in [0, 1]
    hv_ratio: np.ndarray            # (n_dates, n_tickers) HV20 / HV60
    regime_id: np.ndarray           # (n_dates, n_tickers) int8 in 0..5
    is_strong_breakout: np.ndarray  # (n_dates, n_tickers) bool


_CC_MARKET_DATA_CACHE: Optional[CCMarketData] = None


def load_cc_market_data(
    data_dir: Path = DATA_DIR,
    force_reload: bool = False,
) -> CCMarketData:
    """
    Loads `sim_core.MarketData` plus strictly causal 6-state regime matrices
    (SMA50, EMA10, EMA20, RSI14, 20d High, 60d IV rank, HV20/HV60, regime_id,
    and is_strong_breakout) for all 160 tickers.
    """
    global _CC_MARKET_DATA_CACHE
    if _CC_MARKET_DATA_CACHE is not None and not force_reload and data_dir == DATA_DIR:
        return _CC_MARKET_DATA_CACHE

    md = load_market_data(data_dir=data_dir, force_reload=force_reload)
    n_dates = len(md.dates)
    n_tickers = len(md.tickers)

    high_mat = np.full((n_dates, n_tickers), np.nan, dtype=np.float64)
    csv_files = sorted(glob.glob(str(Path(data_dir) / "*.csv")))
    for f in csv_files:
        sym = Path(f).stem.upper()
        sym_idx = md.ticker_to_idx.get(sym)
        if sym_idx is None:
            continue
        df = pd.read_csv(f)
        df.rename(
            columns={c: c.capitalize() for c in df.columns if c.lower() in ("high", "close", "timestamp")},
            inplace=True,
        )
        t_col = "Timestamp" if "Timestamp" in df.columns else df.columns[0]
        df["date_dt"] = pd.to_datetime(df[t_col]).dt.date
        df.sort_values("date_dt", inplace=True)
        df.drop_duplicates(subset=["date_dt"], keep="last", inplace=True)
        for d_val, h_val in zip(df["date_dt"].tolist(), df["High"].to_numpy(dtype=np.float64)):
            d_idx = md.date_to_idx.get(d_val)
            if d_idx is not None:
                high_mat[d_idx, sym_idx] = h_val

    sma50_mat = np.full((n_dates, n_tickers), np.nan, dtype=np.float64)
    ema10_mat = np.full((n_dates, n_tickers), np.nan, dtype=np.float64)
    ema20_mat = np.full((n_dates, n_tickers), np.nan, dtype=np.float64)
    rsi14_mat = np.full((n_dates, n_tickers), np.nan, dtype=np.float64)
    high20_mat = np.full((n_dates, n_tickers), np.nan, dtype=np.float64)
    iv_rank_mat = np.full((n_dates, n_tickers), np.nan, dtype=np.float64)
    hv_ratio_mat = np.full((n_dates, n_tickers), np.nan, dtype=np.float64)
    regime_mat = np.full((n_dates, n_tickers), REGIME_TO_ID["RANGE_LOW_IV"], dtype=np.int8)
    breakout_mat = np.zeros((n_dates, n_tickers), dtype=bool)

    sqrt_252 = math.sqrt(252.0)

    for sym_idx in range(n_tickers):
        c_col = md.close[:, sym_idx]
        valid_idx = np.flatnonzero(~np.isnan(c_col))
        if len(valid_idx) == 0:
            continue

        c_s = pd.Series(c_col[valid_idx])
        h_raw = high_mat[valid_idx, sym_idx]
        h_s = pd.Series(np.where(np.isnan(h_raw), c_col[valid_idx], h_raw))
        iv_s = pd.Series(md.call_iv[valid_idx, sym_idx])

        # Strictly causal trend indicators
        sma50 = c_s.rolling(50, min_periods=20).mean()
        ema10 = c_s.ewm(span=10, adjust=False).mean()
        ema20 = c_s.ewm(span=20, adjust=False).mean()

        # Strictly causal Wilder RSI(14)
        delta_c = c_s.diff()
        gain = delta_c.clip(lower=0.0)
        loss = (-delta_c).clip(lower=0.0)
        avg_gain = gain.ewm(alpha=1.0 / 14.0, adjust=False, min_periods=14).mean()
        avg_loss = loss.ewm(alpha=1.0 / 14.0, adjust=False, min_periods=14).mean()
        rs = avg_gain / avg_loss.replace(0.0, np.nan)
        rsi_fallback = pd.Series(
            np.where(avg_loss == 0.0, np.where(avg_gain > 0.0, 100.0, 50.0), 50.0),
            index=c_s.index,
        )
        rsi14 = (100.0 - (100.0 / (1.0 + rs))).fillna(rsi_fallback)

        # Strictly causal 20-day rolling high
        high20 = h_s.rolling(20, min_periods=10).max()

        # Strictly causal volatility regime indicators
        iv_min60 = iv_s.rolling(60, min_periods=20).min()
        iv_max60 = iv_s.rolling(60, min_periods=20).max()
        iv_span = iv_max60 - iv_min60
        iv_rank = np.where(iv_span > 1e-6, (iv_s - iv_min60) / iv_span, 0.0)
        iv_rank = np.where(np.isnan(iv_min60), 0.0, iv_rank)

        rets = c_s.pct_change()
        hv20 = rets.rolling(20, min_periods=15).std() * sqrt_252
        hv60 = rets.rolling(60, min_periods=20).std() * sqrt_252
        hv_rat = np.where((hv60 > 1e-6) & (~np.isnan(hv20)) & (~np.isnan(hv60)), hv20 / hv60, 1.0)

        c_arr = c_s.to_numpy(dtype=np.float64)
        sma50_arr = sma50.to_numpy(dtype=np.float64)
        ema10_arr = ema10.to_numpy(dtype=np.float64)
        ema20_arr = ema20.to_numpy(dtype=np.float64)
        rsi14_arr = rsi14.to_numpy(dtype=np.float64)
        high20_arr = high20.to_numpy(dtype=np.float64)

        is_bull = (~np.isnan(sma50_arr)) & (c_arr > sma50_arr) & (ema10_arr > ema20_arr)
        is_bear = (~np.isnan(sma50_arr)) & (c_arr < sma50_arr) & (ema10_arr < ema20_arr)
        is_high_iv = (iv_rank >= 0.50) | (hv_rat >= 1.10)
        is_breakout = (rsi14_arr > 65.0) | (c_arr > 1.05 * ema20_arr)

        # Encode 6-state regime ID
        reg_ids = np.full(len(valid_idx), REGIME_TO_ID["RANGE_LOW_IV"], dtype=np.int8)
        reg_ids[is_bull & (~is_high_iv)] = REGIME_TO_ID["BULL_LOW_IV"]
        reg_ids[is_bull & is_high_iv] = REGIME_TO_ID["BULL_HIGH_IV"]
        reg_ids[(~is_bull) & (~is_bear) & is_high_iv] = REGIME_TO_ID["RANGE_HIGH_IV"]
        reg_ids[is_bear & (~is_high_iv)] = REGIME_TO_ID["BEAR_LOW_IV"]
        reg_ids[is_bear & is_high_iv] = REGIME_TO_ID["BEAR_HIGH_IV"]

        sma50_mat[valid_idx, sym_idx] = sma50_arr
        ema10_mat[valid_idx, sym_idx] = ema10_arr
        ema20_mat[valid_idx, sym_idx] = ema20_arr
        rsi14_mat[valid_idx, sym_idx] = rsi14_arr
        high20_mat[valid_idx, sym_idx] = high20_arr
        iv_rank_mat[valid_idx, sym_idx] = iv_rank
        hv_ratio_mat[valid_idx, sym_idx] = hv_rat
        regime_mat[valid_idx, sym_idx] = reg_ids
        breakout_mat[valid_idx, sym_idx] = is_breakout

    cc_md = CCMarketData(
        md=md,
        tickers=md.tickers,
        ticker_to_idx=md.ticker_to_idx,
        dates=md.dates,
        date_to_idx=md.date_to_idx,
        close=md.close,
        high=high_mat,
        put_iv=md.put_iv,
        call_iv=md.call_iv,
        sma50=sma50_mat,
        ema10=ema10_mat,
        ema20=ema20_mat,
        rsi14=rsi14_mat,
        high20=high20_mat,
        iv_rank_60=iv_rank_mat,
        hv_ratio=hv_ratio_mat,
        regime_id=regime_mat,
        is_strong_breakout=breakout_mat,
    )

    if data_dir == DATA_DIR:
        _CC_MARKET_DATA_CACHE = cc_md
    return cc_md


def classify_regime_at(cc_md: CCMarketData, d_idx: int, sym_idx: int) -> Tuple[str, bool]:
    """Point-in-time lookup returning (regime_name, is_strong_breakout) on day d_idx."""
    reg_name = ID_TO_REGIME[int(cc_md.regime_id[d_idx, sym_idx])]
    return reg_name, bool(cc_md.is_strong_breakout[d_idx, sym_idx])


# ---------------------------------------------------------------------------
# Dual Assignment Datasets (Strictly Disjoint IS & OOS)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class AssignedPosition:
    pos_id: int
    dataset: str             # "exact_csp" | "broad_pullback"
    split: str               # "IS" | "OOS"
    sym_idx: int
    ticker: str
    assignment_date: date
    assignment_d_idx: int
    entry_spot: float
    strike: float
    net_basis: float
    shares: float = 100.0
    entry_regime: str = "RANGE_LOW_IV"
    csp_net_credit: float = 0.0


def build_exact_csp_dataset(
    cc_md: CCMarketData,
    split: str = "IS",
    slippage_pct: float = 0.0,
) -> List[AssignedPosition]:
    """
    Extracts exact assigned positions from running the verified winning CSP rulebook
    (Hybrid 40% AnnROC / 60% TP + 1r 2% OTM +28d RollDn) in `sim_core.py`
    strictly within IS or OOS.
    """
    start_d, end_d = (IS_START, IS_END) if split == "IS" else (OOS_START, OOS_END)
    eval_indices = [i for i, d in enumerate(cc_md.dates) if start_d <= d <= end_d]
    last_eval_idx = eval_indices[-1]

    res = simulate_csp(
        profit_exit_policy=WINNING_CSP_PROFIT_POLICY,
        roll_policy=WINNING_CSP_ROLL_POLICY,
        loss_or_wheel_policy={"mode": "cash_settle"},
        slippage_pct=slippage_pct,
        start_date=start_d,
        end_date=end_d,
        market_data=cc_md.md,
    )
    df = res["trades_df"]
    if len(df) == 0:
        return []

    assigned_df = df[df["exit_type"] == "Assigned / Cash-Settled ITM"].sort_values(
        ["close_date", "ticker", "trade_id"]
    )

    positions: List[AssignedPosition] = []
    pos_id = 1
    for row in assigned_df.itertuples(index=False):
        a_date = row.close_date
        a_idx = cc_md.date_to_idx[a_date]
        # Skip assignments on the very last trading day of the split (0 days to manage)
        if a_idx >= last_eval_idx:
            continue
        sym_idx = cc_md.ticker_to_idx[row.ticker]
        entry_spot = float(row.close_spot)
        strike = float(row.final_strike)
        csp_cred = float(row.total_net_credit)
        net_basis = max(0.5, round(strike - csp_cred, 4))
        reg_name = ID_TO_REGIME[int(cc_md.regime_id[a_idx, sym_idx])]
        positions.append(
            AssignedPosition(
                pos_id=pos_id,
                dataset="exact_csp",
                split=split,
                sym_idx=sym_idx,
                ticker=row.ticker,
                assignment_date=a_date,
                assignment_d_idx=a_idx,
                entry_spot=entry_spot,
                strike=strike,
                net_basis=net_basis,
                shares=100.0,
                entry_regime=reg_name,
                csp_net_credit=csp_cred,
            )
        )
        pos_id += 1
    return positions


def build_broad_pullback_dataset(
    cc_md: CCMarketData,
    split: str = "IS",
    pullback_pct: float = 12.0,
    cooldown_trading_days: int = 35,
    basis_discount_pct: float = 3.0,
) -> List[AssignedPosition]:
    """
    Across all 160 stocks within [start_d, end_d], generates pullback-assignment entries
    whenever Close <= (1 - pullback_pct/100) * causal_20d_high, with a cooldown of
    `cooldown_trading_days` trading days per ticker (reset per split for strict IS/OOS
    disjointness). Starts with 100 shares at entry_spot = spot, net_basis = spot * 0.97.
    """
    start_d, end_d = (IS_START, IS_END) if split == "IS" else (OOS_START, OOS_END)
    eval_indices = [i for i, d in enumerate(cc_md.dates) if start_d <= d <= end_d]
    if len(eval_indices) < 2:
        return []
    last_eval_idx = eval_indices[-1]
    eval_set = set(eval_indices)

    thresh_mult = 1.0 - pullback_pct / 100.0
    basis_mult = 1.0 - basis_discount_pct / 100.0

    raw_entries: List[Tuple[int, int, float, float, str]] = []
    n_tickers = len(cc_md.tickers)

    for sym_idx in range(n_tickers):
        c_col = cc_md.close[:, sym_idx]
        h20_col = cc_md.high20[:, sym_idx]
        valid_bars_seen = 0
        last_entry_bar = -10_000

        for d_idx in range(len(cc_md.dates)):
            c = c_col[d_idx]
            if math.isnan(c):
                continue
            valid_bars_seen += 1

            if d_idx not in eval_set or d_idx >= last_eval_idx:
                continue
            if valid_bars_seen < 20:
                continue
            if (valid_bars_seen - last_entry_bar) < cooldown_trading_days:
                continue

            h20 = h20_col[d_idx]
            if math.isnan(h20) or h20 <= 0.0:
                continue
            if c <= h20 * thresh_mult:
                reg_name = ID_TO_REGIME[int(cc_md.regime_id[d_idx, sym_idx])]
                raw_entries.append((d_idx, sym_idx, float(c), round(float(c) * basis_mult, 4), reg_name))
                last_entry_bar = valid_bars_seen

    raw_entries.sort(key=lambda x: (x[0], x[1]))
    positions: List[AssignedPosition] = []
    for pos_id, (d_idx, sym_idx, spot, net_basis, reg_name) in enumerate(raw_entries, start=1):
        positions.append(
            AssignedPosition(
                pos_id=pos_id,
                dataset="broad_pullback",
                split=split,
                sym_idx=sym_idx,
                ticker=cc_md.tickers[sym_idx],
                assignment_date=cc_md.dates[d_idx],
                assignment_d_idx=d_idx,
                entry_spot=spot,
                strike=spot,
                net_basis=net_basis,
                shares=100.0,
                entry_regime=reg_name,
                csp_net_credit=round(spot - net_basis, 4),
            )
        )
    return positions


def load_all_datasets(cc_md: Optional[CCMarketData] = None) -> Dict[str, Dict[str, List[AssignedPosition]]]:
    """Convenience loader returning both datasets on both IS and OOS."""
    if cc_md is None:
        cc_md = load_cc_market_data()
    return {
        "exact_csp": {
            "IS": build_exact_csp_dataset(cc_md, split="IS"),
            "OOS": build_exact_csp_dataset(cc_md, split="OOS"),
        },
        "broad_pullback": {
            "IS": build_broad_pullback_dataset(cc_md, split="IS"),
            "OOS": build_broad_pullback_dataset(cc_md, split="OOS"),
        },
    }


# ---------------------------------------------------------------------------
# Policy Defaults & Helpers
# ---------------------------------------------------------------------------

def default_regime_params(delta: Optional[float] = 0.25, dte: int = 30) -> Dict[str, Tuple[Optional[float], int]]:
    """Uniform (delta, dte) across all 6 regimes."""
    return {r: (delta, dte) for r in REGIMES}


def default_ira_policy() -> Dict[str, Any]:
    """Default IRA (0% tax) Covered Call policy."""
    return {
        "account_type": "ira",
        "regime_params": default_regime_params(0.25, 30),  # dict[regime -> (delta_or_None, dte)]
        "strong_breakout_override": None,   # None | "pause" | (delta_or_None, dte)
        "tp_pct": 60.0,                     # 50..80 or None (= hold to expiry)
        "underwater_policy": "strict_basis",# "strict_basis" | "low_delta_below_basis" | "bull_pause"
        "underwater_delta": 0.15,           # Used by low_delta_below_basis & bull_pause (in non-BULL)
        "call_away_policy": "reenter_stock",# "keep_cash" | "reenter_stock" | "reenter_csp"
        "reinvest_income": True,            # Auto-reinvest accumulated net CC cash into fractional shares
        "min_cc_premium": 0.05,             # Min net CC credit per share after slippage
        "csp_reentry_dte": 35,              # Used only if call_away_policy == "reenter_csp"
        "csp_reentry_cushion_pct": 8.0,     # OTM cushion for re-entry CSP
        "csp_reentry_tp_pct": 50.0,         # Profit-take % for re-entry CSP
    }


def default_taxable_policy() -> Dict[str, Any]:
    """Default Taxable Covered Call policy (Hard Keep-Shares 0.0% call-away invariant)."""
    return {
        "account_type": "taxable",
        "taxable_mode": "keep_shares",      # "keep_shares" (0% call-away) | "tax_drag" (allows call-away + STCG/LTCG tax)
        "regime_params": default_regime_params(0.18, 28),
        "strong_breakout_override": "pause",# None | "pause" | (delta_or_None, dte)
        "tp_pct": 60.0,                     # Profit take % or None (= expiry)
        "underwater_policy": "bull_pause",  # "strict_basis" | "low_delta_below_basis" | "bull_pause"
        "underwater_delta": 0.12,
        "reinvest_income": True,
        "min_cc_premium": 0.05,
        # Hard Keep-Shares defense parameters
        "roll_trigger_otm_pct": 1.0,        # Trigger roll when spot >= strike * (1 - pct/100); None to disable spot trigger
        "roll_trigger_delta": None,         # Optional delta trigger (e.g. 0.40 => trigger when call delta >= 0.40)
        "roll_dte_candidates": (14, 21, 28, 35),
        "max_roll_debit": 0.25,             # Max net debit/share allowed on Roll Up & Out (0.0 = credit only, None = unlimited)
        "roll_cooldown_days": 3,            # Min days between non-emergency rolls (ignored when dte <= 2)
        "max_rolls_per_cycle": 6,           # Max consecutive rolls before emergency BTC at dte <= 2 (None = unlimited)
        "emergency_btc_dte": 2,             # If dte <= emergency_btc_dte and spot >= strike and unrollable -> BTC
        "post_btc_cooldown_days": 5,        # Cooldown after emergency BTC before selling new CC
        # Tax-Drag Comparison mode parameters
        "allow_roll_in_tax_drag": False,    # If True, attempt Roll Up & Out in tax_drag mode too (still allows call-away)
        "stcg_tax_rate": 0.30,              # Short-term capital gains (< 365 days)
        "ltcg_tax_rate": 0.15,              # Long-term capital gains (>= 365 days)
        "tax_option_income": False,         # If True, also apply stcg_tax_rate to net positive realized CC income
        "call_away_policy": "reenter_stock",# Used only in tax_drag mode: "keep_cash" | "reenter_stock" | "reenter_csp"
        "csp_reentry_dte": 35,
        "csp_reentry_cushion_pct": 8.0,
        "csp_reentry_tp_pct": 50.0,
    }


# ---------------------------------------------------------------------------
# Buy-and-Hold Benchmark
# ---------------------------------------------------------------------------

def simulate_buy_and_hold(
    positions: Sequence[AssignedPosition],
    cc_md: CCMarketData,
    split: str = "IS",
) -> Dict[str, Any]:
    """
    Exact Buy-and-Hold benchmark on the same assigned entries: hold 100 shares
    passively from assignment_date through the end of the split with zero options.
    """
    start_d, end_d = (IS_START, IS_END) if split == "IS" else (OOS_START, OOS_END)
    eval_indices = [i for i, d in enumerate(cc_md.dates) if start_d <= d <= end_d]
    if not eval_indices or not positions:
        return _empty_metrics(split, 0)

    n_eval = len(eval_indices)
    last_d_idx = eval_indices[-1]
    last_date = cc_md.dates[last_d_idx]
    close_mat = cc_md.close

    daily_pnl = np.zeros(n_eval, dtype=np.float64)
    daily_cap = np.zeros(n_eval, dtype=np.float64)
    d_idx_to_step = {d_idx: s for s, d_idx in enumerate(eval_indices)}

    total_pnl = 0.0
    total_cap_years = 0.0
    pos_count = len(positions)

    for pos in positions:
        sym_idx = pos.sym_idx
        init_cap = pos.entry_spot * pos.shares
        start_step = d_idx_to_step[pos.assignment_d_idx]
        last_valid_spot = pos.entry_spot

        for step in range(start_step, n_eval):
            d_idx = eval_indices[step]
            sp = close_mat[d_idx, sym_idx]
            if not math.isnan(sp):
                last_valid_spot = sp
            daily_cap[step] += init_cap
            daily_pnl[step] += (last_valid_spot - pos.entry_spot) * pos.shares

        days_held = max(1, (last_date - pos.assignment_date).days)
        total_cap_years += init_cap * (days_held / 365.0)
        total_pnl += (last_valid_spot - pos.entry_spot) * pos.shares

    ann_ret = (total_pnl / total_cap_years) * 100.0 if total_cap_years > 0.0 else 0.0
    peak_cap = float(np.max(daily_cap)) if n_eval > 0 else 0.0
    running_peak = np.maximum.accumulate(np.insert(daily_pnl, 0, 0.0))[1:]
    drawdowns = running_peak - daily_pnl
    max_dd_dollars = float(np.max(drawdowns)) if len(drawdowns) > 0 else 0.0
    max_dd_pct = (max_dd_dollars / peak_cap) * 100.0 if peak_cap > 0.0 else 0.0
    calmar = (ann_ret / max_dd_pct) if max_dd_pct > 1e-9 else 0.0

    return {
        "split": split,
        "position_count": pos_count,
        "annualized_total_return_pct": round(ann_ret, 3),
        "alpha_vs_bh_pct": 0.0,
        "bh_annualized_total_return_pct": round(ann_ret, 3),
        "option_income_yield_ann_pct": 0.0,
        "share_count_growth_pct": 0.0,
        "call_away_rate_pct": 0.0,
        "call_away_events": 0,
        "total_cc_trades": 0,
        "win_rate_pct": 0.0,
        "max_drawdown_pct": round(max_dd_pct, 3),
        "max_drawdown_dollars": round(max_dd_dollars, 2),
        "calmar_ratio": round(calmar, 3),
        "net_tax_paid_dollars": 0.0,
        "buyback_drag_dollars": 0.0,
        "total_net_pnl_dollars": round(total_pnl, 2),
        "total_option_pnl_dollars": 0.0,
        "total_capital_years": round(total_cap_years, 2),
    }


def _empty_metrics(split: str, pos_count: int) -> Dict[str, Any]:
    return {
        "split": split,
        "position_count": pos_count,
        "annualized_total_return_pct": 0.0,
        "alpha_vs_bh_pct": 0.0,
        "bh_annualized_total_return_pct": 0.0,
        "option_income_yield_ann_pct": 0.0,
        "share_count_growth_pct": 0.0,
        "call_away_rate_pct": 0.0,
        "call_away_events": 0,
        "total_cc_trades": 0,
        "win_rate_pct": 0.0,
        "max_drawdown_pct": 0.0,
        "max_drawdown_dollars": 0.0,
        "calmar_ratio": 0.0,
        "net_tax_paid_dollars": 0.0,
        "buyback_drag_dollars": 0.0,
        "total_net_pnl_dollars": 0.0,
        "total_option_pnl_dollars": 0.0,
        "total_capital_years": 0.0,
        "per_regime_stats": {},
    }


# ---------------------------------------------------------------------------
# Core Covered Call Simulator (IRA & Taxable)
# ---------------------------------------------------------------------------

def simulate_covered_calls(
    positions: Sequence[AssignedPosition],
    cc_md: CCMarketData,
    policy: Optional[Dict[str, Any]] = None,
    split: str = "IS",
    slippage_pct: float = 0.0,
    bh_baseline: Optional[Dict[str, Any]] = None,
    return_position_details: bool = False,
) -> Dict[str, Any]:
    """
    Runs a strictly causal, point-in-time Covered Call simulation across `positions`
    within `split` ("IS" or "OOS").

    Parameters
    ----------
    positions : Sequence[AssignedPosition]
        Assigned positions from `build_exact_csp_dataset` or `build_broad_pullback_dataset`.
    cc_md : CCMarketData
        Preloaded market & causal regime matrices from `load_cc_market_data()`.
    policy : dict, optional
        Merged onto `default_ira_policy()` if `account_type == "ira"` (default),
        or `default_taxable_policy()` if `account_type == "taxable"`.
    split : str
        "IS" or "OOS".
    slippage_pct : float
        Percentage bid-ask slippage on every option fill (sells at mid*(1-s), buys at mid*(1+s)).
    bh_baseline : dict, optional
        Precomputed `simulate_buy_and_hold(positions, cc_md, split)` to avoid recomputing B&H
        during large parameter sweeps.
    return_position_details : bool
        If True, includes `positions_df` (per-position summary DataFrame) in the return dict.

    Returns
    -------
    dict containing all required metrics:
        annualized_total_return_pct, alpha_vs_bh_pct, option_income_yield_ann_pct,
        share_count_growth_pct, call_away_rate_pct, total_cc_trades, win_rate_pct,
        max_drawdown_pct, calmar_ratio, net_tax_paid_dollars, buyback_drag_dollars,
        plus diagnostics and per_regime_stats.
    """
    start_d, end_d = (IS_START, IS_END) if split == "IS" else (OOS_START, OOS_END)
    eval_indices = [i for i, d in enumerate(cc_md.dates) if start_d <= d <= end_d]
    if not eval_indices or not positions:
        return _empty_metrics(split, 0)

    # Merge policy onto appropriate defaults
    acct_type = (policy or {}).get("account_type", "ira")
    pol = default_taxable_policy() if acct_type == "taxable" else default_ira_policy()
    if policy:
        pol.update(policy)

    is_taxable = (pol["account_type"] == "taxable")
    taxable_mode = pol.get("taxable_mode", "keep_shares") if is_taxable else "ira"
    hard_keep_shares = is_taxable and (taxable_mode == "keep_shares")
    is_tax_drag = is_taxable and (taxable_mode == "tax_drag")

    # Convert regime_params to fast tuple indexed by regime_id (0..5)
    raw_rp = pol.get("regime_params") or default_regime_params(0.25, 30)
    regime_delta_by_id: List[Optional[float]] = [None] * 6
    regime_dte_by_id: List[int] = [30] * 6
    for r_name, r_id in REGIME_TO_ID.items():
        val = raw_rp.get(r_name)
        if val is None:
            regime_delta_by_id[r_id] = None
            regime_dte_by_id[r_id] = 30
        else:
            d_val, dte_val = val
            regime_delta_by_id[r_id] = float(d_val) if d_val is not None else None
            regime_dte_by_id[r_id] = int(dte_val)

    breakout_override = pol.get("strong_breakout_override")
    tp_pct = pol.get("tp_pct")
    if tp_pct is not None:
        tp_pct = float(tp_pct)
    underwater_policy = pol.get("underwater_policy", "strict_basis")
    underwater_delta = float(pol.get("underwater_delta", 0.15))
    call_away_policy = pol.get("call_away_policy", "reenter_stock")
    reinvest_income = bool(pol.get("reinvest_income", True))
    min_cc_premium = float(pol.get("min_cc_premium", 0.05))

    # Taxable defense params
    raw_roll_otm = pol.get("roll_trigger_otm_pct", 1.0)
    roll_trigger_mult: Optional[float] = (1.0 - float(raw_roll_otm) / 100.0) if raw_roll_otm is not None else None
    raw_roll_delta = pol.get("roll_trigger_delta", None)
    roll_trigger_delta: Optional[float] = float(raw_roll_delta) if raw_roll_delta is not None else None
    roll_dte_candidates = tuple(int(x) for x in pol.get("roll_dte_candidates", (14, 21, 28, 35)))
    raw_max_debit = pol.get("max_roll_debit", 0.25)
    max_roll_debit = float(raw_max_debit) if raw_max_debit is not None else float("inf")
    roll_cooldown_days = int(pol.get("roll_cooldown_days", 3))
    max_rolls_per_cycle = pol.get("max_rolls_per_cycle", 6)
    emergency_btc_dte = int(pol.get("emergency_btc_dte", 2))
    post_btc_cooldown_days = int(pol.get("post_btc_cooldown_days", 5))
    allow_roll_in_tax_drag = bool(pol.get("allow_roll_in_tax_drag", False))

    stcg_tax_rate = float(pol.get("stcg_tax_rate", 0.30))
    ltcg_tax_rate = float(pol.get("ltcg_tax_rate", 0.15))
    tax_option_income = bool(pol.get("tax_option_income", False)) and is_taxable

    csp_reentry_dte = int(pol.get("csp_reentry_dte", 35))
    csp_reentry_cushion = float(pol.get("csp_reentry_cushion_pct", 8.0))
    csp_reentry_tp = float(pol.get("csp_reentry_tp_pct", 50.0))

    slip_sell = 1.0 - (slippage_pct / 100.0)
    slip_buy = 1.0 + (slippage_pct / 100.0)

    dates = cc_md.dates
    close_mat = cc_md.close
    call_iv_mat = cc_md.call_iv
    put_iv_mat = cc_md.put_iv
    regime_mat = cc_md.regime_id
    breakout_mat = cc_md.is_strong_breakout

    n_eval = len(eval_indices)
    last_d_idx = eval_indices[-1]
    last_date = dates[last_d_idx]
    d_idx_to_step = {d_idx: s for s, d_idx in enumerate(eval_indices)}

    daily_pnl = np.zeros(n_eval, dtype=np.float64)
    daily_cap = np.zeros(n_eval, dtype=np.float64)

    # Aggregate counters
    total_pnl = 0.0
    total_option_pnl = 0.0
    total_cap_years = 0.0
    total_net_tax = 0.0
    total_buyback_drag = 0.0
    total_cc_trades = 0
    total_cc_wins = 0
    total_cc_closed = 0
    positions_called_away = 0
    total_call_away_events = 0
    total_rolls_executed = 0
    total_emergency_btcs = 0
    share_growth_list: List[float] = []
    pos_details: List[Dict[str, Any]] = []

    # Per-regime diagnostics: [trades, wins, opt_pnl_dollars, call_aways]
    reg_stats = [[0, 0, 0.0, 0] for _ in range(6)]

    # Helper: select CC (strike, dte, fill_price) for current day
    def _select_new_cc(
        spot: float,
        civ: float,
        net_basis: float,
        reg_id: int,
        is_brk: bool,
    ) -> Optional[Tuple[float, int, float]]:
        # 1. Check regime parameters + optional breakout override
        target_delta = regime_delta_by_id[reg_id]
        dte = regime_dte_by_id[reg_id]

        if is_brk and breakout_override is not None:
            if breakout_override == "pause":
                return None
            else:
                b_delta, b_dte = breakout_override
                if b_delta is None:
                    return None
                target_delta = float(b_delta)
                dte = int(b_dte)

        if target_delta is None:
            return None

        T = dte / 365.0
        # 2. Underwater handling (spot < net_basis)
        if spot < net_basis:
            if underwater_policy == "strict_basis":
                k_delta = solve_call_strike_for_delta(spot, T, civ, target_delta, r=RISK_FREE_RATE)
                k = max(k_delta, round_cc_strike_up(net_basis))
            elif underwater_policy == "low_delta_below_basis":
                eff_delta = min(target_delta, underwater_delta)
                k_delta = solve_call_strike_for_delta(spot, T, civ, eff_delta, r=RISK_FREE_RATE)
                k = max(k_delta, round_cc_strike_up(spot * 1.02))
            elif underwater_policy == "bull_pause":
                if reg_id in BULL_REGIME_IDS or is_brk:
                    return None
                eff_delta = min(target_delta, underwater_delta)
                k_delta = solve_call_strike_for_delta(spot, T, civ, eff_delta, r=RISK_FREE_RATE)
                k = max(k_delta, round_cc_strike_up(spot * 1.02))
            else:
                k = solve_call_strike_for_delta(spot, T, civ, target_delta, r=RISK_FREE_RATE)
        else:
            k = solve_call_strike_for_delta(spot, T, civ, target_delta, r=RISK_FREE_RATE)
            # Never sell ITM on a fresh CC open
            if k < spot:
                k = round_cc_strike_up(spot)

        mid = bs_call(spot, k, T, r=RISK_FREE_RATE, sigma=civ)
        fill = mid * slip_sell
        if fill < min_cc_premium:
            return None
        return (k, dte, fill)

    # Helper: attempt Roll Up & Out for Taxable Defense
    def _try_roll_up_and_out(
        cur_spot: float,
        cur_strike: float,
        cur_buyback: float,
        civ: float,
    ) -> Optional[Tuple[float, int, float, float]]:
        """
        Searches candidate DTEs in `roll_dte_candidates` and higher strikes > cur_strike.
        Returns (new_strike, new_dte, new_fill, net_cashflow_per_share) or None.
        Prefers OTM credit rolls with shortest DTE; falls back to highest-strike roll
        within `max_roll_debit`.
        """
        best_otm_credit: Optional[Tuple[int, float, float, float]] = None
        best_any_valid: Optional[Tuple[float, float, int, float]] = None

        # Candidate strikes strictly above cur_strike (up to +10 increments)
        cand_strikes: List[float] = []
        k_iter = cur_strike
        for _ in range(10):
            k_iter = step_cc_strike_up(k_iter, 1)
            cand_strikes.append(k_iter)

        for cand_dte in roll_dte_candidates:
            T_new = cand_dte / 365.0
            for cand_k in cand_strikes:
                new_mid = bs_call(cur_spot, cand_k, T_new, r=RISK_FREE_RATE, sigma=civ)
                new_fill = new_mid * slip_sell
                net_cf = new_fill - cur_buyback
                if net_cf < -max_roll_debit:
                    continue
                if cand_k > cur_spot and net_cf >= 0.0:
                    # Prefer shortest DTE, then highest strike, then highest credit
                    if best_otm_credit is None or (
                        cand_dte < best_otm_credit[0]
                        or (cand_dte == best_otm_credit[0] and cand_k > best_otm_credit[1])
                    ):
                        best_otm_credit = (cand_dte, cand_k, new_fill, net_cf)
                else:
                    # Prefer higher strike (back toward OTM), then better net_cf, then shorter DTE
                    if best_any_valid is None or (
                        cand_k > best_any_valid[0]
                        or (cand_k == best_any_valid[0] and net_cf > best_any_valid[1])
                        or (cand_k == best_any_valid[0] and net_cf == best_any_valid[1] and cand_dte < best_any_valid[2])
                    ):
                        best_any_valid = (cand_k, net_cf, cand_dte, new_fill)

        if best_otm_credit is not None:
            dte_w, k_w, fill_w, cf_w = best_otm_credit
            return (k_w, dte_w, fill_w, cf_w)
        if best_any_valid is not None:
            k_w, cf_w, dte_w, fill_w = best_any_valid
            return (k_w, dte_w, fill_w, cf_w)
        return None

    # -----------------------------------------------------------------------
    # Simulate each AssignedPosition causally from assignment_d_idx..last_d_idx
    # -----------------------------------------------------------------------
    for pos in positions:
        sym_idx = pos.sym_idx
        start_step = d_idx_to_step[pos.assignment_d_idx]
        init_cap = pos.entry_spot * pos.shares
        init_shares = pos.shares

        # Position state
        state = "SHARES"  # "SHARES" | "CASH" | "CSP_REENTRY"
        shares = init_shares
        cash = 0.0
        avg_basis = pos.net_basis
        acq_date = pos.assignment_date

        # Active CC state
        cc_active = False
        cc_strike = 0.0
        cc_entry_date: Optional[date] = None
        cc_dte = 30
        cc_entry_credit = 0.0
        cc_contracts = 0
        cc_entry_reg_id = REGIME_TO_ID[pos.entry_regime]
        cc_rolls_in_cycle = 0
        last_roll_date: Optional[date] = None
        cooldown_until_date: Optional[date] = None

        # Active CSP re-entry state (only used when call_away_policy == "reenter_csp")
        csp_active = False
        csp_strike = 0.0
        csp_entry_date: Optional[date] = None
        csp_dte = csp_reentry_dte
        csp_entry_credit = 0.0
        csp_contracts = 0

        # Per-position accounting
        pos_opt_pnl = 0.0
        pos_tax_paid = 0.0
        pos_buyback_drag = 0.0
        pos_called_away_count = 0
        pos_cc_count = 0
        last_valid_spot = pos.entry_spot
        prev_date = pos.assignment_date

        def _reinvest_positive_cash(cur_spot: float) -> None:
            nonlocal shares, cash, avg_basis
            if reinvest_income and state == "SHARES" and cash > 1e-6 and cur_spot > 0.0:
                bought = cash / cur_spot
                tot_cost = shares * avg_basis + cash
                shares += bought
                avg_basis = tot_cost / shares if shares > 0.0 else cur_spot
                cash = 0.0

        def _realize_opt_pnl(pnl_dollars: float, reg_id: int, is_win_event: bool = True) -> None:
            nonlocal cash, pos_opt_pnl, pos_tax_paid, total_cc_wins, total_cc_closed
            pos_opt_pnl += pnl_dollars
            reg_stats[reg_id][2] += pnl_dollars
            if is_win_event:
                total_cc_closed += 1
                if pnl_dollars > 0.0:
                    total_cc_wins += 1
                    reg_stats[reg_id][1] += 1
            if tax_option_income and pnl_dollars > 0.0:
                opt_tax = pnl_dollars * stcg_tax_rate
                cash -= opt_tax
                pos_tax_paid += opt_tax

        def _open_cc_if_eligible(cur_d: date, cur_spot: float, civ: float, reg_id: int, is_brk: bool) -> None:
            nonlocal cc_active, cc_strike, cc_entry_date, cc_dte, cc_entry_credit
            nonlocal cc_contracts, cc_entry_reg_id, cc_rolls_in_cycle, pos_cc_count, total_cc_trades
            if state != "SHARES" or cc_active:
                return
            if cooldown_until_date is not None and cur_d < cooldown_until_date:
                return
            n_c = int(shares // 100.0)
            if n_c < 1:
                return
            sel = _select_new_cc(cur_spot, civ, avg_basis, reg_id, is_brk)
            if sel is None:
                return
            k, dte_sel, fill = sel
            cc_active = True
            cc_strike = k
            cc_entry_date = cur_d
            cc_dte = dte_sel
            cc_entry_credit = fill
            cc_contracts = n_c
            cc_entry_reg_id = reg_id
            cc_rolls_in_cycle = 0
            pos_cc_count += 1
            total_cc_trades += 1
            reg_stats[reg_id][0] += 1

        def _open_reentry_csp(cur_d: date, cur_spot: float, piv: float) -> None:
            nonlocal csp_active, csp_strike, csp_entry_date, csp_dte, csp_entry_credit, csp_contracts
            if state != "CSP_REENTRY" or csp_active:
                return
            target_k = cur_spot * (1.0 - csp_reentry_cushion / 100.0)
            inc = get_cc_strike_inc(target_k)
            k = max(0.5, round(math.floor(target_k / inc) * inc, 2))
            n_c = int(cash // (k * 100.0))
            if n_c < 1:
                return
            mid = bs_put(cur_spot, k, csp_reentry_dte / 365.0, r=RISK_FREE_RATE, sigma=piv)
            fill = mid * slip_sell
            if fill < min_cc_premium:
                return
            csp_active = True
            csp_strike = k
            csp_entry_date = cur_d
            csp_dte = csp_reentry_dte
            csp_entry_credit = fill
            csp_contracts = n_c

        for step in range(start_step, n_eval):
            d_idx = eval_indices[step]
            cur_d = dates[d_idx]
            is_last_day = (d_idx == last_d_idx)
            sp = close_mat[d_idx, sym_idx]

            # Accrue risk-free interest on idle positive cash (e.g. CASH or CSP_REENTRY)
            dt_days = (cur_d - prev_date).days
            if dt_days > 0 and cash > 0.0 and state != "SHARES":
                cash *= (1.0 + RISK_FREE_RATE * (dt_days / 365.0))
            prev_date = cur_d

            if math.isnan(sp):
                # Carry forward last MTM on missing bar
                mtm_val = shares * last_valid_spot + cash
                daily_cap[step] += init_cap
                daily_pnl[step] += (mtm_val - init_cap)
                continue

            last_valid_spot = sp
            civ = call_iv_mat[d_idx, sym_idx]
            piv = put_iv_mat[d_idx, sym_idx]
            if math.isnan(civ):
                civ = 0.30
            if math.isnan(piv):
                piv = 0.35
            reg_id = int(regime_mat[d_idx, sym_idx])
            is_brk = bool(breakout_mat[d_idx, sym_idx])

            # On assignment day (step == start_step), open initial CC if eligible
            if step == start_step:
                if not is_last_day:
                    _open_cc_if_eligible(cur_d, sp, civ, reg_id, is_brk)
                cc_liab = 0.0
                if cc_active:
                    cur_mid = bs_call(sp, cc_strike, cc_dte / 365.0, r=RISK_FREE_RATE, sigma=civ)
                    cc_liab = (cur_mid * slip_buy - cc_entry_credit) * 100.0 * cc_contracts
                mtm_val = shares * sp + cash - cc_liab
                daily_cap[step] += init_cap
                daily_pnl[step] += (mtm_val - init_cap)
                continue

            # ---------------------------------------------------------------
            # Manage active position by state
            # ---------------------------------------------------------------
            if state == "SHARES":
                if cc_active and cc_entry_date is not None:
                    elapsed = (cur_d - cc_entry_date).days
                    rem_dte = max(0, cc_dte - elapsed)
                    T_rem = rem_dte / 365.0
                    cur_mid = bs_call(sp, cc_strike, T_rem, r=RISK_FREE_RATE, sigma=civ)
                    cur_buyback = cur_mid * slip_buy
                    cc_profit_pct = (
                        ((cc_entry_credit - cur_buyback) / cc_entry_credit) * 100.0
                        if cc_entry_credit > 0.0
                        else 0.0
                    )

                    # (1) Profit Exit Check (before expiration)
                    if (
                        tp_pct is not None
                        and tp_pct < 100.0
                        and rem_dte > 0
                        and not is_last_day
                        and cc_profit_pct >= tp_pct
                    ):
                        net_ps = cc_entry_credit - cur_buyback
                        pnl_d = net_ps * 100.0 * cc_contracts
                        cash += pnl_d
                        _realize_opt_pnl(pnl_d, cc_entry_reg_id, is_win_event=True)
                        cc_active = False
                        _reinvest_positive_cash(sp)
                        _open_cc_if_eligible(cur_d, sp, civ, reg_id, is_brk)

                    # (2) Taxable Defense: Roll Up & Out + Emergency BTC (0% call-away invariant)
                    elif (hard_keep_shares or (is_tax_drag and allow_roll_in_tax_drag)) and not is_last_day and (
                        (roll_trigger_mult is not None and sp >= cc_strike * roll_trigger_mult)
                        or (roll_trigger_delta is not None and bs_call_delta(sp, cc_strike, T_rem, r=RISK_FREE_RATE, sigma=civ) >= roll_trigger_delta)
                        or (rem_dte <= emergency_btc_dte and sp >= cc_strike)
                    ):
                        is_emergency = (rem_dte <= emergency_btc_dte and sp >= cc_strike)
                        can_try_roll = (
                            (max_rolls_per_cycle is None or cc_rolls_in_cycle < max_rolls_per_cycle)
                            and (
                                is_emergency
                                or last_roll_date is None
                                or (cur_d - last_roll_date).days >= roll_cooldown_days
                            )
                        )
                        rolled = False
                        if can_try_roll:
                            roll_res = _try_roll_up_and_out(sp, cc_strike, cur_buyback, civ)
                            if roll_res is not None:
                                new_k, new_dte, new_fill, net_cf = roll_res
                                # Close old leg, open new leg
                                old_leg_pnl = (cc_entry_credit - cur_buyback) * 100.0 * cc_contracts
                                # Debit drag if roll required net debit
                                if net_cf < 0.0:
                                    pos_buyback_drag += (-net_cf) * 100.0 * cc_contracts
                                # Book realized cashflow from closing old leg vs opening new leg
                                # Accounting: we track each CC leg cleanly:
                                # Realize old leg PnL on cash, start new leg with cc_entry_credit = new_fill
                                cash += old_leg_pnl
                                _realize_opt_pnl(old_leg_pnl, cc_entry_reg_id, is_win_event=True)
                                _reinvest_positive_cash(sp)

                                cc_strike = new_k
                                cc_entry_date = cur_d
                                cc_dte = new_dte
                                cc_entry_credit = new_fill
                                cc_entry_reg_id = reg_id
                                cc_rolls_in_cycle += 1
                                last_roll_date = cur_d
                                total_rolls_executed += 1
                                pos_cc_count += 1
                                total_cc_trades += 1
                                reg_stats[reg_id][0] += 1
                                rolled = True

                        if not rolled and hard_keep_shares and is_emergency:
                            # HARD INVARIANT: Emergency Buy-to-Close so shares are NEVER called away
                            net_ps = cc_entry_credit - cur_buyback
                            pnl_d = net_ps * 100.0 * cc_contracts
                            if net_ps < 0.0:
                                pos_buyback_drag += (-net_ps) * 100.0 * cc_contracts
                            cash += pnl_d
                            _realize_opt_pnl(pnl_d, cc_entry_reg_id, is_win_event=True)
                            cc_active = False
                            total_emergency_btcs += 1
                            if post_btc_cooldown_days > 0:
                                cooldown_until_date = cur_d + timedelta(days=post_btc_cooldown_days)
                            _reinvest_positive_cash(sp)

                    # (3) Expiration Check (rem_dte <= 0)
                    if cc_active and cc_entry_date is not None:
                        elapsed_now = (cur_d - cc_entry_date).days
                        rem_dte_now = max(0, cc_dte - elapsed_now)
                        if rem_dte_now <= 0:
                            if sp >= cc_strike:
                                if hard_keep_shares:
                                    # Safety net for hard_keep_shares (e.g. if gap on expiry day or last day)
                                    intrinsic = max(sp - cc_strike, 0.0) * slip_buy
                                    net_ps = cc_entry_credit - intrinsic
                                    pnl_d = net_ps * 100.0 * cc_contracts
                                    if net_ps < 0.0:
                                        pos_buyback_drag += (-net_ps) * 100.0 * cc_contracts
                                    cash += pnl_d
                                    _realize_opt_pnl(pnl_d, cc_entry_reg_id, is_win_event=True)
                                    cc_active = False
                                    total_emergency_btcs += 1
                                    _reinvest_positive_cash(sp)
                                else:
                                    # CALLED AWAY!
                                    pos_called_away_count += 1
                                    total_call_away_events += 1
                                    reg_stats[cc_entry_reg_id][3] += 1

                                    # Realize full CC credit (option exercised; stock sold at cc_strike)
                                    opt_pnl_d = cc_entry_credit * 100.0 * cc_contracts
                                    cash += opt_pnl_d
                                    _realize_opt_pnl(opt_pnl_d, cc_entry_reg_id, is_win_event=True)

                                    called_shares = cc_contracts * 100.0
                                    proceeds = called_shares * cc_strike
                                    shares -= called_shares
                                    cash += proceeds
                                    cc_active = False

                                    # Apply capital gains tax in Tax-Drag mode
                                    if is_tax_drag:
                                        cap_gain = (cc_strike - avg_basis) * called_shares
                                        if cap_gain > 0.0:
                                            hold_days = (cur_d - acq_date).days
                                            t_rate = stcg_tax_rate if hold_days < 365 else ltcg_tax_rate
                                            tax_amt = cap_gain * t_rate
                                            cash -= tax_amt
                                            pos_tax_paid += tax_amt

                                    # Apply call-away recycling policy
                                    if call_away_policy == "reenter_stock" and not is_last_day:
                                        if cash > 0.0 and sp > 0.0:
                                            new_sh = cash / sp
                                            tot_cost = shares * avg_basis + cash
                                            shares += new_sh
                                            avg_basis = tot_cost / shares if shares > 0.0 else sp
                                            acq_date = cur_d
                                            cash = 0.0
                                        state = "SHARES"
                                        _open_cc_if_eligible(cur_d, sp, civ, reg_id, is_brk)
                                    elif call_away_policy == "reenter_csp" and not is_last_day:
                                        # Liquidate any fractional residual shares into cash for clean CSP collateral
                                        if shares > 0.0:
                                            cash += shares * sp
                                            shares = 0.0
                                        state = "CSP_REENTRY"
                                        _open_reentry_csp(cur_d, sp, piv)
                                    else:
                                        # keep_cash
                                        if shares > 0.0:
                                            cash += shares * sp
                                            shares = 0.0
                                        state = "CASH"
                            else:
                                # CC expired worthless -> pocket 100% credit & reinvest
                                opt_pnl_d = cc_entry_credit * 100.0 * cc_contracts
                                cash += opt_pnl_d
                                _realize_opt_pnl(opt_pnl_d, cc_entry_reg_id, is_win_event=True)
                                cc_active = False
                                _reinvest_positive_cash(sp)
                                if not is_last_day:
                                    _open_cc_if_eligible(cur_d, sp, civ, reg_id, is_brk)

                else:
                    # No active CC on SHARES -> try opening one if not last day
                    if not is_last_day:
                        _reinvest_positive_cash(sp)
                        _open_cc_if_eligible(cur_d, sp, civ, reg_id, is_brk)

            elif state == "CSP_REENTRY":
                if csp_active and csp_entry_date is not None:
                    c_elapsed = (cur_d - csp_entry_date).days
                    c_rem_dte = max(0, csp_dte - c_elapsed)
                    c_mid = bs_put(sp, csp_strike, c_rem_dte / 365.0, r=RISK_FREE_RATE, sigma=piv)
                    c_buyback = c_mid * slip_buy
                    c_prof = (
                        ((csp_entry_credit - c_buyback) / csp_entry_credit) * 100.0
                        if csp_entry_credit > 0.0
                        else 0.0
                    )
                    if c_rem_dte > 0 and not is_last_day and c_prof >= csp_reentry_tp:
                        pnl_d = (csp_entry_credit - c_buyback) * 100.0 * csp_contracts
                        cash += pnl_d
                        pos_opt_pnl += pnl_d
                        csp_active = False
                        _open_reentry_csp(cur_d, sp, piv)
                    elif c_rem_dte <= 0:
                        if sp < csp_strike:
                            # Re-assigned shares at csp_strike!
                            opt_d = csp_entry_credit * 100.0 * csp_contracts
                            cash += opt_d
                            pos_opt_pnl += opt_d
                            bought_sh = csp_contracts * 100.0
                            cost = bought_sh * csp_strike
                            cash -= cost
                            shares = bought_sh
                            avg_basis = csp_strike - csp_entry_credit
                            acq_date = cur_d
                            csp_active = False
                            state = "SHARES"
                            _reinvest_positive_cash(sp)
                            if not is_last_day:
                                _open_cc_if_eligible(cur_d, sp, civ, reg_id, is_brk)
                        else:
                            opt_d = csp_entry_credit * 100.0 * csp_contracts
                            cash += opt_d
                            pos_opt_pnl += opt_d
                            csp_active = False
                            if not is_last_day:
                                _open_reentry_csp(cur_d, sp, piv)
                else:
                    if not is_last_day:
                        _open_reentry_csp(cur_d, sp, piv)

            # ---------------------------------------------------------------
            # Period-End MTM Close of any open option leg & daily equity mark
            # ---------------------------------------------------------------
            open_opt_liab = 0.0
            if state == "SHARES" and cc_active and cc_entry_date is not None:
                rem_dte_eod = max(0, cc_dte - (cur_d - cc_entry_date).days)
                eod_mid = bs_call(sp, cc_strike, rem_dte_eod / 365.0, r=RISK_FREE_RATE, sigma=civ)
                eod_buyback = eod_mid * slip_buy
                if is_last_day:
                    pnl_d = (cc_entry_credit - eod_buyback) * 100.0 * cc_contracts
                    cash += pnl_d
                    _realize_opt_pnl(pnl_d, cc_entry_reg_id, is_win_event=True)
                    cc_active = False
                    _reinvest_positive_cash(sp)
                else:
                    open_opt_liab = (eod_buyback - cc_entry_credit) * 100.0 * cc_contracts
            elif state == "CSP_REENTRY" and csp_active and csp_entry_date is not None:
                rem_dte_eod = max(0, csp_dte - (cur_d - csp_entry_date).days)
                eod_mid = bs_put(sp, csp_strike, rem_dte_eod / 365.0, r=RISK_FREE_RATE, sigma=piv)
                eod_buyback = eod_mid * slip_buy
                if is_last_day:
                    pnl_d = (csp_entry_credit - eod_buyback) * 100.0 * csp_contracts
                    cash += pnl_d
                    pos_opt_pnl += pnl_d
                    csp_active = False
                else:
                    open_opt_liab = (eod_buyback - csp_entry_credit) * 100.0 * csp_contracts

            mtm_val = shares * sp + cash - open_opt_liab
            daily_cap[step] += init_cap
            daily_pnl[step] += (mtm_val - init_cap)

        # End-of-period tally for this position
        final_val = shares * last_valid_spot + cash
        pos_net_pnl = final_val - init_cap
        days_held = max(1, (last_date - pos.assignment_date).days)
        cap_years = init_cap * (days_held / 365.0)

        total_pnl += pos_net_pnl
        total_option_pnl += pos_opt_pnl
        total_cap_years += cap_years
        total_net_tax += pos_tax_paid
        total_buyback_drag += pos_buyback_drag
        if pos_called_away_count > 0:
            positions_called_away += 1

        # Effective share count growth (if ended in SHARES, exact share growth; if CASH/CSP, equivalent shares at end spot)
        if state == "SHARES":
            eff_final_shares = shares + (cash / last_valid_spot if last_valid_spot > 0.0 and cash < 0.0 else 0.0)
        else:
            eff_final_shares = final_val / last_valid_spot if last_valid_spot > 0.0 else 0.0
        sh_growth_pct = ((eff_final_shares / init_shares) - 1.0) * 100.0
        share_growth_list.append(sh_growth_pct)

        if return_position_details:
            pos_details.append(
                {
                    "pos_id": pos.pos_id,
                    "ticker": pos.ticker,
                    "assignment_date": pos.assignment_date,
                    "entry_regime": pos.entry_regime,
                    "entry_spot": round(pos.entry_spot, 2),
                    "end_spot": round(last_valid_spot, 2),
                    "net_basis": round(pos.net_basis, 2),
                    "init_cap": round(init_cap, 2),
                    "final_val": round(final_val, 2),
                    "net_pnl_dollars": round(pos_net_pnl, 2),
                    "bh_pnl_dollars": round((last_valid_spot - pos.entry_spot) * init_shares, 2),
                    "option_pnl_dollars": round(pos_opt_pnl, 2),
                    "final_shares": round(eff_final_shares, 4),
                    "share_growth_pct": round(sh_growth_pct, 3),
                    "cc_count": pos_cc_count,
                    "called_away_count": pos_called_away_count,
                    "tax_paid_dollars": round(pos_tax_paid, 2),
                    "buyback_drag_dollars": round(pos_buyback_drag, 2),
                    "end_state": state,
                }
            )

    # -----------------------------------------------------------------------
    # Portfolio-Level Metrics & B&H Comparison
    # -----------------------------------------------------------------------
    bh = bh_baseline if bh_baseline is not None else simulate_buy_and_hold(positions, cc_md, split=split)
    bh_ann_ret = float(bh["annualized_total_return_pct"])

    ann_total_ret = (total_pnl / total_cap_years) * 100.0 if total_cap_years > 0.0 else 0.0
    alpha_vs_bh = ann_total_ret - bh_ann_ret
    opt_yield_ann = (total_option_pnl / total_cap_years) * 100.0 if total_cap_years > 0.0 else 0.0
    avg_share_growth = float(np.mean(share_growth_list)) if share_growth_list else 0.0
    call_away_rate = (positions_called_away / len(positions)) * 100.0 if positions else 0.0
    win_rate = (total_cc_wins / total_cc_closed) * 100.0 if total_cc_closed > 0 else 0.0

    peak_cap = float(np.max(daily_cap)) if n_eval > 0 else 0.0
    running_peak = np.maximum.accumulate(np.insert(daily_pnl, 0, 0.0))[1:]
    drawdowns = running_peak - daily_pnl
    max_dd_dollars = float(np.max(drawdowns)) if len(drawdowns) > 0 else 0.0
    max_dd_pct = (max_dd_dollars / peak_cap) * 100.0 if peak_cap > 0.0 else 0.0
    calmar = (ann_total_ret / max_dd_pct) if max_dd_pct > 1e-9 else 0.0

    per_regime_summary = {
        REGIMES[i]: {
            "cc_trades": reg_stats[i][0],
            "cc_wins": reg_stats[i][1],
            "option_pnl_dollars": round(reg_stats[i][2], 2),
            "call_aways": reg_stats[i][3],
        }
        for i in range(6)
    }

    out: Dict[str, Any] = {
        "split": split,
        "account_type": pol["account_type"],
        "taxable_mode": taxable_mode,
        "slippage_pct": slippage_pct,
        "position_count": len(positions),
        "annualized_total_return_pct": round(ann_total_ret, 3),
        "alpha_vs_bh_pct": round(alpha_vs_bh, 3),
        "bh_annualized_total_return_pct": round(bh_ann_ret, 3),
        "option_income_yield_ann_pct": round(opt_yield_ann, 3),
        "share_count_growth_pct": round(avg_share_growth, 3),
        "call_away_rate_pct": round(call_away_rate, 3),
        "call_away_events": total_call_away_events,
        "total_cc_trades": total_cc_trades,
        "win_rate_pct": round(win_rate, 2),
        "max_drawdown_pct": round(max_dd_pct, 3),
        "max_drawdown_dollars": round(max_dd_dollars, 2),
        "calmar_ratio": round(calmar, 3),
        "net_tax_paid_dollars": round(total_net_tax, 2),
        "buyback_drag_dollars": round(total_buyback_drag, 2),
        "total_rolls_executed": total_rolls_executed,
        "total_emergency_btcs": total_emergency_btcs,
        "total_net_pnl_dollars": round(total_pnl, 2),
        "total_option_pnl_dollars": round(total_option_pnl, 2),
        "total_capital_years": round(total_cap_years, 2),
        "per_regime_stats": per_regime_summary,
    }
    if return_position_details:
        out["positions_df"] = pd.DataFrame(pos_details)
    return out


# ---------------------------------------------------------------------------
# Quick Self-Test / Sanity Check
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import time

    t0 = time.perf_counter()
    cc_md = load_cc_market_data()
    t_load = time.perf_counter() - t0
    print(f"Loaded CCMarketData: {len(cc_md.tickers)} tickers, {len(cc_md.dates)} dates "
          f"({cc_md.dates[0]} to {cc_md.dates[-1]}) in {t_load:.2f}s")

    # 1. Verify solve_call_strike_for_delta accuracy
    print("\n--- Strike-for-Delta Solver Sanity Check (S=100, T=30/365, sigma=0.35) ---")
    for td in (0.10, 0.15, 0.20, 0.25, 0.30, 0.40):
        k_sol = solve_call_strike_for_delta(100.0, 30.0 / 365.0, 0.35, td)
        d_act = bs_call_delta(100.0, k_sol, 30.0 / 365.0, r=RISK_FREE_RATE, sigma=0.35)
        print(f"  target_delta={td:.2f} -> strike=${k_sol:.2f} (actual_delta={d_act:.4f})")

    # 2. Build both datasets on IS & OOS and print sizes + 6-regime distribution
    t1 = time.perf_counter()
    datasets = load_all_datasets(cc_md)
    t_ds = time.perf_counter() - t1
    print(f"\nBuilt dual assignment datasets in {t_ds:.2f}s")

    # Also print overall universe trading-day regime distribution for IS & OOS
    for split_name, (s_d, e_d) in (("IS", (IS_START, IS_END)), ("OOS", (OOS_START, OOS_END))):
        ev_idx = [i for i, d in enumerate(cc_md.dates) if s_d <= d <= e_d]
        sub_reg = cc_md.regime_id[ev_idx, :]
        valid_mask = ~np.isnan(cc_md.close[ev_idx, :])
        total_obs = int(valid_mask.sum())
        dist_str = ", ".join(
            f"{REGIMES[r]}={int(((sub_reg == r) & valid_mask).sum()) / total_obs * 100:.1f}%"
            for r in range(6)
        )
        print(f"  Universe {split_name} regime-day share ({total_obs:,} ticker-days): {dist_str}")

    for ds_name in ("exact_csp", "broad_pullback"):
        print(f"\n=== Dataset: {ds_name} ===")
        for split_name in ("IS", "OOS"):
            pos_list = datasets[ds_name][split_name]
            reg_counts = {r: 0 for r in REGIMES}
            for p in pos_list:
                reg_counts[p.entry_regime] += 1
            bh = simulate_buy_and_hold(pos_list, cc_md, split=split_name)
            reg_str = ", ".join(f"{r}:{reg_counts[r]}" for r in REGIMES)
            print(f"  [{split_name}] n={len(pos_list)} | Regimes: {reg_str}")
            print(
                f"       B&H: AnnRet={bh['annualized_total_return_pct']:+.2f}% | "
                f"MaxDD={bh['max_drawdown_pct']:.2f}% | Calmar={bh['calmar_ratio']:.2f} | "
                f"NetPnL=${bh['total_net_pnl_dollars']:,.0f}"
            )

            # Quick smoke test of IRA default, Taxable Keep-Shares, and Taxable Tax-Drag
            ira_res = simulate_covered_calls(pos_list, cc_md, default_ira_policy(), split=split_name, bh_baseline=bh)
            tax_keep = simulate_covered_calls(pos_list, cc_md, default_taxable_policy(), split=split_name, bh_baseline=bh)
            tax_drag_pol = default_taxable_policy()
            tax_drag_pol["taxable_mode"] = "tax_drag"
            tax_drag = simulate_covered_calls(pos_list, cc_md, tax_drag_pol, split=split_name, bh_baseline=bh)

            assert tax_keep["call_away_rate_pct"] == 0.0, "HARD INVARIANT VIOLATED: Keep-Shares had call-away!"
            assert tax_keep["call_away_events"] == 0, "HARD INVARIANT VIOLATED: Keep-Shares had call-away events!"

            print(
                f"       IRA Default:  AnnRet={ira_res['annualized_total_return_pct']:+.2f}% "
                f"(Alpha={ira_res['alpha_vs_bh_pct']:+.2f}%) | OptYld={ira_res['option_income_yield_ann_pct']:.2f}% | "
                f"ShGrw={ira_res['share_count_growth_pct']:+.2f}% | CA={ira_res['call_away_rate_pct']:.1f}% | "
                f"CCs={ira_res['total_cc_trades']} | WR={ira_res['win_rate_pct']:.1f}% | MaxDD={ira_res['max_drawdown_pct']:.2f}%"
            )
            print(
                f"       Tax KeepShr:  AnnRet={tax_keep['annualized_total_return_pct']:+.2f}% "
                f"(Alpha={tax_keep['alpha_vs_bh_pct']:+.2f}%) | OptYld={tax_keep['option_income_yield_ann_pct']:.2f}% | "
                f"ShGrw={tax_keep['share_count_growth_pct']:+.2f}% | CA={tax_keep['call_away_rate_pct']:.1f}% | "
                f"Rolls={tax_keep['total_rolls_executed']} | BTCs={tax_keep['total_emergency_btcs']} | "
                f"Drag=${tax_keep['buyback_drag_dollars']:,.0f}"
            )
            print(
                f"       Tax DragMode: AnnRet={tax_drag['annualized_total_return_pct']:+.2f}% "
                f"(Alpha={tax_drag['alpha_vs_bh_pct']:+.2f}%) | CA={tax_drag['call_away_rate_pct']:.1f}% | "
                f"TaxPaid=${tax_drag['net_tax_paid_dollars']:,.0f}"
            )
