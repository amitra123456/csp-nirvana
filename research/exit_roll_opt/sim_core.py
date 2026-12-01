"""
Strictly Causal, Point-in-Time CSP & Wheel Backtest Engine (sim_core.py)
========================================================================
Fast, reusable simulation core over all 160 real Alpaca split-adjusted daily
CSVs in `csp_nirvana/data/daily/*.csv` (spanning 2024-12-02 to 2026-12-01).

Hard Rules Enforced:
1. Strictly 1 contract per entry (100 shares; collateral = strike * 100).
2. Re-entry rule: A 2nd concurrent open contract on the SAME ticker is allowed
   ONLY IF the 1st open contract has been open >= 14 calendar days AND
   current spot < the 1st contract's original entry spot. Max 2 concurrent
   open positions per ticker.
3. Strict Walk-Forward Split:
   - In-Sample (IS / Year 1): 2024-12-02 to 2025-11-30
   - Out-of-Sample (OOS / Year 2): 2025-12-01 to 2026-12-01
4. Zero lookahead bias: all rolling indicators, volatility, and entry signals
   use only data up to and including day `t`.
5. No fabricated roll credits: every roll must achieve a genuine Black-Scholes
   net credit >= `min_roll_credit` (after slippage).
"""

from __future__ import annotations

import glob
import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

# ---------------------------------------------------------------------------
# Constants & Canonical Walk-Forward Splits
# ---------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data" / "daily"

IS_START = date(2024, 12, 2)
IS_END = date(2025, 11, 30)
OOS_START = date(2025, 12, 1)
OOS_END = date(2026, 12, 1)

RISK_FREE_RATE = 0.045
TARGET_DTE = 35
WARMUP_TRADING_DAYS = 20  # 20 trading days needed for SMA20 & Parkinson Vol

_INV_SQRT2 = 0.7071067811865475


# ---------------------------------------------------------------------------
# Fast Scalar Black-Scholes Pricing & Greeks (math.erf -> ~20x faster than scipy)
# ---------------------------------------------------------------------------

def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x * _INV_SQRT2))


def bs_put(S: float, K: float, T: float, r: float = RISK_FREE_RATE, sigma: float = 0.35) -> float:
    """European put option price via Black-Scholes."""
    if T <= 1e-4 or sigma <= 1e-3 or S <= 0.0 or K <= 0.0:
        return max(K - S, 0.0)
    sqrt_t = math.sqrt(T)
    sig_sqrt_t = sigma * sqrt_t
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / sig_sqrt_t
    d2 = d1 - sig_sqrt_t
    return K * math.exp(-r * T) * _norm_cdf(-d2) - S * _norm_cdf(-d1)


def bs_call(S: float, K: float, T: float, r: float = RISK_FREE_RATE, sigma: float = 0.35) -> float:
    """European call option price via Black-Scholes."""
    if T <= 1e-4 or sigma <= 1e-3 or S <= 0.0 or K <= 0.0:
        return max(S - K, 0.0)
    sqrt_t = math.sqrt(T)
    sig_sqrt_t = sigma * sqrt_t
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / sig_sqrt_t
    d2 = d1 - sig_sqrt_t
    return S * _norm_cdf(d1) - K * math.exp(-r * T) * _norm_cdf(d2)


def bs_put_delta(S: float, K: float, T: float, r: float = RISK_FREE_RATE, sigma: float = 0.35) -> float:
    """European put option Delta (negative, in [-1, 0])."""
    if T <= 1e-4 or sigma <= 1e-3 or S <= 0.0 or K <= 0.0:
        return -1.0 if S < K else 0.0
    sqrt_t = math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * sqrt_t)
    return -_norm_cdf(-d1)


def bs_call_delta(S: float, K: float, T: float, r: float = RISK_FREE_RATE, sigma: float = 0.35) -> float:
    """European call option Delta (positive, in [0, 1])."""
    if T <= 1e-4 or sigma <= 1e-3 or S <= 0.0 or K <= 0.0:
        return 1.0 if S > K else 0.0
    sqrt_t = math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * sqrt_t)
    return _norm_cdf(d1)


def get_strike_inc(price: float) -> float:
    """Standard institutional options strike increment."""
    if price < 25.0:
        return 0.5
    elif price < 100.0:
        return 1.0
    elif price < 200.0:
        return 2.5
    elif price < 500.0:
        return 5.0
    else:
        return 10.0


def round_strike_cushion(spot: float, cushion_pct: float = 14.0) -> float:
    """Rounds strike down to the nearest valid option grid below target cushion."""
    target = spot * (1.0 - cushion_pct / 100.0)
    inc = get_strike_inc(target)
    return float(math.floor(target / inc) * inc)


def round_strike_up(target: float) -> float:
    """Rounds strike up to the first valid option strike >= target."""
    if target <= 0.0:
        return 0.5
    inc = get_strike_inc(target)
    return float(math.ceil(target / inc - 1e-9) * inc)


def step_strike_down(strike: float, steps: int = 1) -> float:
    """Steps strike down by `steps` valid option grid increments."""
    k = float(strike)
    for _ in range(steps):
        inc = get_strike_inc(max(k - 0.01, 0.5))
        k = max(0.5, round(k - inc, 2))
    return k


# ---------------------------------------------------------------------------
# Preloaded Market Data Container (Singleton Cached)
# ---------------------------------------------------------------------------

@dataclass
class EntrySignal:
    sym_idx: int
    ticker: str
    spot: float
    strike: float
    entry_price: float
    put_iv: float
    call_iv: float
    cushion_pct: float
    roc_cycle: float
    score: float
    beta: float


@dataclass
class MarketData:
    tickers: List[str]
    ticker_to_idx: Dict[str, int]
    dates: List[date]
    date_to_idx: Dict[date, int]
    # Dense matrices of shape (n_dates, n_tickers), NaN where missing
    close: np.ndarray
    put_iv: np.ndarray
    call_iv: np.ndarray
    # Precomputed causal entry signals per date index
    signals_by_date_idx: List[List[EntrySignal]]
    n_files_loaded: int


_MARKET_DATA_CACHE: Optional[MarketData] = None


def load_market_data(data_dir: Path = DATA_DIR, force_reload: bool = False) -> MarketData:
    """
    Loads all 160 real Alpaca daily CSVs once, computes strictly causal rolling
    indicators, Parkinson IV (put skew 1.20x, call 1.00x), Nirvana scores, and
    precomputes candidate entry signals per trading day.
    """
    global _MARKET_DATA_CACHE
    if _MARKET_DATA_CACHE is not None and not force_reload and data_dir == DATA_DIR:
        return _MARKET_DATA_CACHE

    csv_files = sorted(glob.glob(str(Path(data_dir) / "*.csv")))
    if not csv_files:
        raise FileNotFoundError(f"No CSV files found in {data_dir}")

    # Load SPY returns first for causal 60-day rolling beta
    spy_path = Path(data_dir) / "SPY.csv"
    spy_rets: Dict[date, float] = {}
    if spy_path.exists():
        spy_df = pd.read_csv(spy_path)
        t_col = "Timestamp" if "Timestamp" in spy_df.columns else ("timestamp" if "timestamp" in spy_df.columns else spy_df.columns[0])
        spy_df["date_dt"] = pd.to_datetime(spy_df[t_col]).dt.date
        spy_df.rename(
            columns={c: c.capitalize() for c in spy_df.columns if c.lower() in ("open", "high", "low", "close", "volume", "vwap")},
            inplace=True,
        )
        spy_df.sort_values("date_dt", inplace=True)
        spy_df.drop_duplicates(subset=["date_dt"], keep="last", inplace=True)
        spy_df["spy_ret"] = spy_df["Close"].pct_change()
        spy_rets = spy_df.set_index("date_dt")["spy_ret"].to_dict()

    per_ticker_dfs: Dict[str, pd.DataFrame] = {}
    all_dates_set = set()

    for f in csv_files:
        sym = Path(f).stem.upper()
        df = pd.read_csv(f)
        if len(df) < 50:
            continue

        df.rename(
            columns={c: c.capitalize() for c in df.columns if c.lower() in ("open", "high", "low", "close", "volume", "vwap", "timestamp")},
            inplace=True,
        )
        t_col = "Timestamp" if "Timestamp" in df.columns else df.columns[0]
        df["date_dt"] = pd.to_datetime(df[t_col]).dt.date
        df.sort_values("date_dt", inplace=True)
        df.drop_duplicates(subset=["date_dt"], keep="last", inplace=True)
        df.reset_index(drop=True, inplace=True)

        # Strictly causal indicators (rolling windows use only <= t)
        df["prev_close"] = df["Close"].shift(1)
        df["ret"] = df["Close"].pct_change()
        df["SMA20"] = df["Close"].rolling(20, min_periods=20).mean()
        df["SMA50"] = df["Close"].rolling(50, min_periods=20).mean()
        df["SMA200"] = df["Close"].rolling(200, min_periods=50).mean()
        df["Vol20"] = df["Volume"].rolling(20, min_periods=20).mean()
        df["SwingLow252"] = df["Low"].rolling(252, min_periods=20).min()

        typ_px = (df["High"] + df["Low"] + df["Close"]) / 3.0
        cum_vol_px = (typ_px * df["Volume"]).rolling(252, min_periods=20).sum()
        cum_vol = df["Volume"].rolling(252, min_periods=20).sum()
        df["AVWAP252"] = (cum_vol_px / cum_vol.replace(0, np.nan)).fillna(df["SMA200"])

        # Rolling 60-day Beta vs SPY (strictly causal)
        df["spy_ret"] = df["date_dt"].map(spy_rets)
        cov = df["ret"].rolling(60, min_periods=20).cov(df["spy_ret"])
        var = df["spy_ret"].rolling(60, min_periods=20).var()
        df["beta"] = (cov / var.replace(0, np.nan)).clip(lower=0.40, upper=2.50).fillna(1.0)

        # Strictly causal 20-day Parkinson Volatility
        # Put skew factor 1.20x matches portfolio_tracker.py; call IV uses 1.00x (conservative)
        hl_ratio = (df["High"] / df["Low"].replace(0, np.nan)).clip(lower=1.0)
        hl_sq = np.log(hl_ratio) ** 2
        roll_pv = np.sqrt((1.0 / (4.0 * math.log(2.0) * 20.0)) * hl_sq.rolling(20, min_periods=20).sum()) * math.sqrt(252.0)
        df["put_iv"] = (roll_pv * 1.20).clip(lower=0.25, upper=1.20).fillna(0.35)
        df["call_iv"] = (roll_pv * 1.00).clip(lower=0.20, upper=1.10).fillna(0.30)

        per_ticker_dfs[sym] = df
        all_dates_set.update(df["date_dt"].tolist())

    tickers = sorted(per_ticker_dfs.keys())
    ticker_to_idx = {t: i for i, t in enumerate(tickers)}
    dates = sorted(all_dates_set)
    date_to_idx = {d: i for i, d in enumerate(dates)}

    n_dates = len(dates)
    n_tickers = len(tickers)

    close_mat = np.full((n_dates, n_tickers), np.nan, dtype=np.float64)
    put_iv_mat = np.full((n_dates, n_tickers), np.nan, dtype=np.float64)
    call_iv_mat = np.full((n_dates, n_tickers), np.nan, dtype=np.float64)
    signals_by_date_idx: List[List[EntrySignal]] = [[] for _ in range(n_dates)]

    T_entry = TARGET_DTE / 365.0

    for sym_idx, sym in enumerate(tickers):
        df = per_ticker_dfs[sym]
        for row_idx, row in enumerate(df.itertuples(index=False)):
            d_idx = date_to_idx[row.date_dt]
            c = float(row.Close)
            piv = float(row.put_iv)
            civ = float(row.call_iv)
            close_mat[d_idx, sym_idx] = c
            put_iv_mat[d_idx, sym_idx] = piv
            call_iv_mat[d_idx, sym_idx] = civ

            # Require at least WARMUP_TRADING_DAYS bars for this ticker
            if row_idx < WARMUP_TRADING_DAYS:
                continue
            prev_c = row.prev_close
            sma20 = row.SMA20
            if pd.isna(prev_c) or pd.isna(sma20) or prev_c <= 0.0:
                continue

            o = float(row.Open)
            prev_c = float(prev_c)
            sma20 = float(sma20)

            # Nirvana Entry Filter (matches portfolio_tracker.py lines 422-443)
            is_red = (c < o) or (c < prev_c)
            if not is_red:
                continue

            day_pct = (c - prev_c) / prev_c * 100.0
            if not (c <= sma20 or day_pct <= -0.8):
                continue

            strike = round_strike_cushion(c, cushion_pct=14.0)
            if strike <= 0.0:
                continue
            cushion = (c - strike) / c * 100.0
            if cushion < 12.0 or cushion > 22.0:
                continue

            opt_prem = bs_put(c, strike, T_entry, r=RISK_FREE_RATE, sigma=piv)
            roc_cycle = (opt_prem / strike) * 100.0
            if opt_prem < 1.20 or roc_cycle < 1.0:
                continue

            # Exact Nirvana Score at entry (matches portfolio_tracker.py lines 448-498)
            beta_val = float(row.beta) if not pd.isna(row.beta) else 1.0
            target_cushion = 12.0 * math.sqrt(max(0.5, min(2.5, beta_val)))
            cushion_sub = min(20.0, max(2.0, round((cushion / target_cushion) * 16.0, 1)))
            val_sub = 15.0

            sma50 = float(row.SMA50) if not pd.isna(row.SMA50) else c
            sma200 = float(row.SMA200) if not pd.isna(row.SMA200) else c * 0.90
            sw252 = float(row.SwingLow252) if not pd.isna(row.SwingLow252) else c * 0.80
            avwap252 = float(row.AVWAP252) if not pd.isna(row.AVWAP252) else c * 0.85
            macro_shelf = min(sw252, avwap252)

            is_golden = (sma50 > sma200) and (c > sma200)
            is_near_macro = (macro_shelf > 0) and (abs(c - macro_shelf) / c <= 0.035)
            is_under_macro = (macro_shelf > 0) and (strike <= macro_shelf)

            levels_base = 12.0
            if is_golden:
                levels_base += 4.0
            elif c > sma200:
                levels_base += 2.0
            elif c < sma200 and sma50 < sma200:
                levels_base -= 4.0

            if is_under_macro:
                levels_base += 3.0
            elif is_near_macro:
                levels_base += 2.0

            if beta_val >= 1.30 and not (is_under_macro or is_near_macro):
                levels_base -= 4.0
            levels_sub = min(20.0, max(2.0, round(levels_base, 1)))

            news_flow_sub = 14.0

            vol = float(row.Volume)
            vol20 = float(row.Vol20) if not pd.isna(row.Vol20) and row.Vol20 > 0 else vol
            vol_mult = (vol / vol20) if vol20 > 0 else 1.0
            is_whale = vol_mult >= 1.8
            is_up = c >= prev_c
            candle_base = 7.0
            if is_up and is_whale:
                candle_base += 3.0
            elif is_up and vol_mult >= 1.4:
                candle_base += 1.5
            elif is_whale:
                candle_base += 1.0
            candle_sub = min(10.0, max(1.0, round(candle_base, 1)))

            sig_sqrt_t = piv * math.sqrt(T_entry)
            d1 = (math.log(c / strike) + (RISK_FREE_RATE + 0.5 * piv * piv) * T_entry) / sig_sqrt_t
            d2 = d1 - sig_sqrt_t
            pos_otm = _norm_cdf(d2) * 100.0
            prob_sub = min(8.0, max(1.0, round(pos_otm * 0.08, 1)))

            yield_sub = min(7.0, max(1.0, round(roc_cycle * 2.0, 1)))
            total_score = round(
                min(100.0, max(15.0, cushion_sub + val_sub + levels_sub + news_flow_sub + candle_sub + prob_sub + yield_sub)),
                1,
            )

            signals_by_date_idx[d_idx].append(
                EntrySignal(
                    sym_idx=sym_idx,
                    ticker=sym,
                    spot=c,
                    strike=strike,
                    entry_price=opt_prem,
                    put_iv=piv,
                    call_iv=civ,
                    cushion_pct=round(cushion, 2),
                    roc_cycle=round(roc_cycle, 3),
                    score=total_score,
                    beta=round(beta_val, 2),
                )
            )

    md = MarketData(
        tickers=tickers,
        ticker_to_idx=ticker_to_idx,
        dates=dates,
        date_to_idx=date_to_idx,
        close=close_mat,
        put_iv=put_iv_mat,
        call_iv=call_iv_mat,
        signals_by_date_idx=signals_by_date_idx,
        n_files_loaded=len(tickers),
    )

    if data_dir == DATA_DIR:
        _MARKET_DATA_CACHE = md
    return md


# ---------------------------------------------------------------------------
# Policy Specifications (dicts or dataclasses accepted by simulate)
# ---------------------------------------------------------------------------

def default_profit_exit_policy() -> Dict[str, Any]:
    """Baseline profit exit: 50% fixed take-profit, no DTE time-stop."""
    return {
        "mode": "fixed_tp",       # "fixed_tp" | "ann_roc" | "hybrid"
        "tp_pct": 50.0,           # % of total net credit (None or >=100 => hold to expiry)
        "dte_time_stop": 0,       # Close CSP unconditionally if rem_dte <= dte_time_stop (0 = disabled)
        "ann_roc_threshold": None,# For "ann_roc" / "hybrid": close when unrealized ann ROC >= threshold
        "min_profit_pct": 20.0,   # Min % profit floor for ann_roc trigger
        "min_hold_days": 3,       # Min calendar days held before ann_roc trigger can fire
    }


def default_roll_policy() -> Dict[str, Any]:
    """Baseline defensive roll: max 2 rolls, baseline trigger (delta>0.40 or spot<1.02*K), net credit only."""
    return {
        "max_rolls": 2,
        "trigger_type": "baseline",   # "baseline" | "spot_otm_itm" | "delta"
        "itm_trigger_pct": -2.0,      # Used if trigger_type=="spot_otm_itm": -2.0=2% OTM, 0=ATM, 3=3% ITM, etc.
        "delta_trigger": 0.40,        # Used if trigger_type=="delta"
        "roll_dte": 35,               # New DTE on roll (28-35)
        "roll_down_strike": False,    # True => try 1 strike lower first if net credit >= min_roll_credit, else same strike
        "min_roll_credit": 0.10,      # Minimum net credit per share ($10/contract) after slippage; never debit
        "roll_cooldown_days": 7,      # Min calendar days between consecutive rolls on same position
    }


def default_loss_or_wheel_policy() -> Dict[str, Any]:
    """Baseline expiration handling: cash-settled at expiry, no stop-loss, no Wheel."""
    return {
        "mode": "cash_settle",        # "cash_settle" | "stop_loss" | "wheel"
        "credit_multiple_stop": None, # e.g. 2.0 => stop if unrealized loss >= 2.0x total_net_credit
        "spot_itm_stop_pct": None,    # e.g. 7.0 => stop if spot <= strike * (1 - 0.07)
        "stop_before_roll": False,    # If False, attempt eligible roll first; stop fires if cannot roll or rolls exhausted
        "cc_dte": 35,                 # Wheel: covered call DTE (30-35)
        "cc_tp_pct": 50.0,            # Wheel: covered call buyback TP % (50-60)
        "min_cc_premium": 0.05,       # Wheel: minimum CC credit per share after slippage to bother selling
    }


# ---------------------------------------------------------------------------
# Internal Position State
# ---------------------------------------------------------------------------

class _Position:
    __slots__ = (
        "trade_id",
        "sym_idx",
        "ticker",
        "orig_entry_date",
        "orig_entry_spot",
        "orig_strike",
        "orig_entry_credit",
        "strike",
        "cycle_entry_date",
        "cycle_dte",
        "last_roll_date",
        "total_net_credit",
        "rolls",
        "state",             # "CSP" | "WHEEL_SHARES"
        "assigned_strike",
        "cc_active",
        "cc_strike",
        "cc_entry_date",
        "cc_dte",
        "cc_entry_credit",
        "cc_count",
        "was_assigned",
        "is_second_concurrent",
        "score",
        "beta",
        "peak_unrealized_ann_roc",
        "peak_profit_pct",
        "max_paper_dd_dollars",
        "last_mtm_pnl",
    )

    def __init__(
        self,
        trade_id: int,
        sig: EntrySignal,
        entry_date: date,
        entry_credit_net: float,
        is_second_concurrent: bool,
    ) -> None:
        self.trade_id = trade_id
        self.sym_idx = sig.sym_idx
        self.ticker = sig.ticker
        self.orig_entry_date = entry_date
        self.orig_entry_spot = sig.spot
        self.orig_strike = sig.strike
        self.orig_entry_credit = entry_credit_net
        self.strike = sig.strike
        self.cycle_entry_date = entry_date
        self.cycle_dte = TARGET_DTE
        self.last_roll_date: Optional[date] = None
        self.total_net_credit = entry_credit_net
        self.rolls = 0
        self.state = "CSP"
        self.assigned_strike = 0.0
        self.cc_active = False
        self.cc_strike = 0.0
        self.cc_entry_date: Optional[date] = None
        self.cc_dte = 35
        self.cc_entry_credit = 0.0
        self.cc_count = 0
        self.was_assigned = False
        self.is_second_concurrent = is_second_concurrent
        self.score = sig.score
        self.beta = sig.beta
        self.peak_unrealized_ann_roc = 0.0
        self.peak_profit_pct = 0.0
        self.max_paper_dd_dollars = 0.0
        self.last_mtm_pnl = 0.0

    @property
    def collateral_dollars(self) -> float:
        if self.state == "WHEEL_SHARES":
            return self.assigned_strike * 100.0
        return self.strike * 100.0


# ---------------------------------------------------------------------------
# Core Simulation Engine
# ---------------------------------------------------------------------------

def simulate(
    profit_exit_policy: Optional[Dict[str, Any]] = None,
    roll_policy: Optional[Dict[str, Any]] = None,
    loss_or_wheel_policy: Optional[Dict[str, Any]] = None,
    slippage_pct: float = 0.0,
    start_date: date = IS_START,
    end_date: date = IS_END,
    market_data: Optional[MarketData] = None,
    record_daily_snapshots: bool = False,
    min_score: float = 0.0,
) -> Dict[str, Any]:
    """
    Runs a strictly causal, point-in-time backtest over `[start_date, end_date]`.

    Parameters
    ----------
    profit_exit_policy : dict, optional
        Merged onto `default_profit_exit_policy()`.
    roll_policy : dict, optional
        Merged onto `default_roll_policy()`.
    loss_or_wheel_policy : dict, optional
        Merged onto `default_loss_or_wheel_policy()`.
    slippage_pct : float
        Percentage bid-ask slippage applied to every option fill (e.g. 0.0, 5.0, 10.0).
        Sells fill at `mid * (1 - slippage_pct/100)`, buys fill at `mid * (1 + slippage_pct/100)`.
    start_date, end_date : datetime.date
        Inclusive walk-forward evaluation window (IS or OOS).
    market_data : MarketData, optional
        Preloaded `load_market_data()` object; loaded & cached automatically if omitted.
    record_daily_snapshots : bool
        If True, collects daily holding-state annualized ROC snapshots for every open CSP.
    min_score : float
        Optional minimum Nirvana score filter at entry (default 0.0 = all Nirvana signals).

    Returns
    -------
    dict with portfolio summary metrics, `trades_df` (pd.DataFrame),
    `daily_equity_df` (pd.DataFrame), and `daily_holding_snapshots` (pd.DataFrame or None).
    """
    md = market_data if market_data is not None else load_market_data()

    p_pol = default_profit_exit_policy()
    if profit_exit_policy:
        p_pol.update(profit_exit_policy)

    r_pol = default_roll_policy()
    if roll_policy:
        r_pol.update(roll_policy)

    l_pol = default_loss_or_wheel_policy()
    if loss_or_wheel_policy:
        l_pol.update(loss_or_wheel_policy)

    # Extract hot-loop config into local variables for speed
    p_mode = p_pol["mode"]
    tp_pct = p_pol["tp_pct"]
    dte_time_stop = int(p_pol.get("dte_time_stop") or 0)
    ann_roc_thresh = p_pol.get("ann_roc_threshold")
    min_profit_pct = float(p_pol.get("min_profit_pct", 20.0))
    min_hold_days = int(p_pol.get("min_hold_days", 3))

    max_rolls = int(r_pol["max_rolls"])
    roll_trigger_type = r_pol["trigger_type"]
    itm_trigger_pct = float(r_pol.get("itm_trigger_pct", -2.0))
    delta_trigger = float(r_pol.get("delta_trigger", 0.40))
    roll_dte = int(r_pol.get("roll_dte", 35))
    roll_down_strike = bool(r_pol.get("roll_down_strike", False))
    min_roll_credit = float(r_pol.get("min_roll_credit", 0.10))
    roll_cooldown_days = int(r_pol.get("roll_cooldown_days", 7))

    l_mode = l_pol["mode"]
    credit_mult_stop = l_pol.get("credit_multiple_stop")
    spot_itm_stop_pct = l_pol.get("spot_itm_stop_pct")
    stop_before_roll = bool(l_pol.get("stop_before_roll", False))
    cc_dte = int(l_pol.get("cc_dte", 35))
    cc_tp_pct = float(l_pol.get("cc_tp_pct", 50.0))
    min_cc_premium = float(l_pol.get("min_cc_premium", 0.05))

    slip_sell = 1.0 - (slippage_pct / 100.0)
    slip_buy = 1.0 + (slippage_pct / 100.0)

    close_mat = md.close
    put_iv_mat = md.put_iv
    call_iv_mat = md.call_iv
    signals_by_date_idx = md.signals_by_date_idx
    dates = md.dates

    # Identify date indices within [start_date, end_date]
    eval_date_indices = [i for i, d in enumerate(dates) if start_date <= d <= end_date]
    if not eval_date_indices:
        raise ValueError(f"No trading dates found in [{start_date}, {end_date}]")

    last_eval_idx = eval_date_indices[-1]
    n_eval_days = len(eval_date_indices)

    # Open positions per ticker index: list of _Position (max length 2)
    open_by_sym: Dict[int, List[_Position]] = {}
    closed_records: List[Dict[str, Any]] = []
    daily_snapshots: List[Tuple[date, str, int, int, int, float, float, float]] = []

    daily_collateral = np.zeros(n_eval_days, dtype=np.float64)
    daily_equity = np.zeros(n_eval_days, dtype=np.float64)
    daily_dates_list: List[date] = []

    realized_pnl_cum = 0.0
    next_trade_id = 1

    def _record_close(
        pos: _Position,
        close_date: date,
        close_spot: float,
        exit_debit_per_share: float,
        net_pnl_dollars: float,
        exit_type: str,
        is_mtm: bool = False,
    ) -> None:
        nonlocal realized_pnl_cum
        realized_pnl_cum += net_pnl_dollars
        days_held = max(1, (close_date - pos.orig_entry_date).days)
        coll = pos.orig_strike * 100.0
        profit_pct = (
            (net_pnl_dollars / (pos.total_net_credit * 100.0)) * 100.0
            if pos.total_net_credit > 0.0
            else 0.0
        )
        realized_ann_roc = (net_pnl_dollars / coll) * (365.0 / days_held) * 100.0
        closed_records.append(
            {
                "trade_id": pos.trade_id,
                "ticker": pos.ticker,
                "entry_date": pos.orig_entry_date,
                "close_date": close_date,
                "orig_entry_spot": round(pos.orig_entry_spot, 2),
                "close_spot": round(close_spot, 2),
                "orig_strike": pos.orig_strike,
                "final_strike": pos.strike,
                "collateral_dollars": coll,
                "orig_entry_credit": round(pos.orig_entry_credit, 4),
                "total_net_credit": round(pos.total_net_credit, 4),
                "exit_debit": round(exit_debit_per_share, 4),
                "net_pnl_dollars": round(net_pnl_dollars, 2),
                "profit_pct": round(profit_pct, 2),
                "days_held": days_held,
                "realized_ann_roc_pct": round(realized_ann_roc, 2),
                "peak_unrealized_ann_roc_pct": round(pos.peak_unrealized_ann_roc, 2),
                "peak_profit_pct": round(pos.peak_profit_pct, 2),
                "max_paper_drawdown_dollars": round(pos.max_paper_dd_dollars, 2),
                "rolls": pos.rolls,
                "cc_count": pos.cc_count,
                "was_assigned": pos.was_assigned,
                "is_period_end_mtm": is_mtm,
                "is_second_concurrent": pos.is_second_concurrent,
                "exit_type": exit_type,
                "result": "WIN" if net_pnl_dollars > 0.0 else "LOSS",
                "score": pos.score,
                "beta": pos.beta,
            }
        )

    def _try_sell_cc(pos: _Position, cur_date: date, cur_spot: float, civ: float) -> None:
        net_basis = pos.assigned_strike - pos.total_net_credit
        cc_k = round_strike_up(max(net_basis, 0.5))
        cc_mid = bs_call(cur_spot, cc_k, cc_dte / 365.0, r=RISK_FREE_RATE, sigma=civ)
        cc_fill = cc_mid * slip_sell
        if cc_fill >= min_cc_premium:
            pos.cc_active = True
            pos.cc_strike = cc_k
            pos.cc_entry_date = cur_date
            pos.cc_dte = cc_dte
            pos.cc_entry_credit = cc_fill
            pos.cc_count += 1

    def _check_roll_trigger(pos: _Position, cur_date: date, cur_spot: float, rem_dte: int, piv: float) -> bool:
        if pos.rolls >= max_rolls:
            return False
        if pos.last_roll_date is not None and (cur_date - pos.last_roll_date).days < roll_cooldown_days:
            return False
        if roll_trigger_type == "baseline":
            delta_abs = abs(bs_put_delta(cur_spot, pos.strike, rem_dte / 365.0, r=RISK_FREE_RATE, sigma=piv))
            return (delta_abs > 0.40) or (cur_spot < pos.strike * 1.02)
        elif roll_trigger_type == "spot_otm_itm":
            return cur_spot <= pos.strike * (1.0 - itm_trigger_pct / 100.0)
        elif roll_trigger_type == "delta":
            delta_abs = abs(bs_put_delta(cur_spot, pos.strike, rem_dte / 365.0, r=RISK_FREE_RATE, sigma=piv))
            return delta_abs >= delta_trigger
        return False

    def _try_execute_roll(pos: _Position, cur_date: date, cur_spot: float, cur_opt_buyback: float, piv: float) -> bool:
        # Try rolling down 1 strike first if configured, else same strike; NEVER roll for debit
        candidates = [step_strike_down(pos.strike, 1), pos.strike] if roll_down_strike else [pos.strike]
        T_new = roll_dte / 365.0
        for cand_k in candidates:
            new_mid = bs_put(cur_spot, cand_k, T_new, r=RISK_FREE_RATE, sigma=piv)
            new_fill = new_mid * slip_sell
            net_roll_credit = new_fill - cur_opt_buyback
            if net_roll_credit >= min_roll_credit:
                pos.strike = cand_k
                pos.cycle_entry_date = cur_date
                pos.cycle_dte = roll_dte
                pos.last_roll_date = cur_date
                pos.total_net_credit += net_roll_credit
                pos.rolls += 1
                return True
        return False

    def _check_stop_loss(pos: _Position, cur_spot: float, cur_opt_buyback: float) -> Optional[str]:
        if l_mode != "stop_loss":
            return None
        if credit_mult_stop is not None:
            unrealized_loss = cur_opt_buyback - pos.total_net_credit
            if unrealized_loss >= credit_mult_stop * pos.total_net_credit:
                return f"Stop Loss ({credit_mult_stop:.1f}x Credit)"
        if spot_itm_stop_pct is not None:
            if cur_spot <= pos.strike * (1.0 - spot_itm_stop_pct / 100.0):
                return f"Stop Loss ({spot_itm_stop_pct:.0f}% ITM)"
        return None

    # -----------------------------------------------------------------------
    # Main Causal Day-by-Day Loop
    # -----------------------------------------------------------------------
    for step_idx, d_idx in enumerate(eval_date_indices):
        cur_date = dates[d_idx]
        is_last_day = (d_idx == last_eval_idx)
        daily_dates_list.append(cur_date)

        # 1. Manage existing open positions
        for sym_idx in list(open_by_sym.keys()):
            pos_list = open_by_sym[sym_idx]
            cur_spot = close_mat[d_idx, sym_idx]
            if math.isnan(cur_spot):
                continue
            piv = put_iv_mat[d_idx, sym_idx]
            civ = call_iv_mat[d_idx, sym_idx]

            survivors: List[_Position] = []
            for pos in pos_list:
                days_held = (cur_date - pos.orig_entry_date).days

                if pos.state == "CSP":
                    cycle_elapsed = (cur_date - pos.cycle_entry_date).days
                    rem_dte = max(0, pos.cycle_dte - cycle_elapsed)
                    T_rem = rem_dte / 365.0

                    cur_opt_mid = bs_put(cur_spot, pos.strike, T_rem, r=RISK_FREE_RATE, sigma=piv)
                    cur_opt_buyback = cur_opt_mid * slip_buy
                    net_pnl_ps = pos.total_net_credit - cur_opt_buyback
                    net_pnl_dollars = net_pnl_ps * 100.0
                    profit_pct = (net_pnl_ps / pos.total_net_credit) * 100.0 if pos.total_net_credit > 0.0 else 0.0
                    eff_days = max(1, days_held)
                    coll = pos.strike * 100.0
                    unreal_ann_roc = (net_pnl_dollars / coll) * (365.0 / eff_days) * 100.0

                    if profit_pct > pos.peak_profit_pct:
                        pos.peak_profit_pct = profit_pct
                    if days_held >= 1 and unreal_ann_roc > pos.peak_unrealized_ann_roc:
                        pos.peak_unrealized_ann_roc = unreal_ann_roc
                    if net_pnl_dollars < pos.max_paper_dd_dollars:
                        pos.max_paper_dd_dollars = net_pnl_dollars
                    pos.last_mtm_pnl = net_pnl_dollars

                    if record_daily_snapshots and days_held >= 1:
                        daily_snapshots.append(
                            (cur_date, pos.ticker, pos.trade_id, days_held, rem_dte, profit_pct, unreal_ann_roc, coll)
                        )

                    # (A) Profit Exit Check
                    hit_profit_exit = False
                    profit_exit_label = ""
                    if p_mode == "fixed_tp":
                        if tp_pct is not None and tp_pct < 100.0 and profit_pct >= tp_pct:
                            hit_profit_exit = True
                            profit_exit_label = f"TP {tp_pct:.0f}%"
                    elif p_mode == "ann_roc":
                        if (
                            ann_roc_thresh is not None
                            and days_held >= min_hold_days
                            and profit_pct >= min_profit_pct
                            and unreal_ann_roc >= ann_roc_thresh
                        ):
                            hit_profit_exit = True
                            profit_exit_label = f"AnnROC>={ann_roc_thresh:.0f}%"
                    elif p_mode == "hybrid":
                        if tp_pct is not None and tp_pct < 100.0 and profit_pct >= tp_pct:
                            hit_profit_exit = True
                            profit_exit_label = f"Hybrid TP {tp_pct:.0f}%"
                        elif (
                            ann_roc_thresh is not None
                            and days_held >= min_hold_days
                            and profit_pct >= min_profit_pct
                            and unreal_ann_roc >= ann_roc_thresh
                        ):
                            hit_profit_exit = True
                            profit_exit_label = f"Hybrid AnnROC>={ann_roc_thresh:.0f}%"

                    if hit_profit_exit:
                        _record_close(pos, cur_date, cur_spot, cur_opt_buyback, net_pnl_dollars, profit_exit_label)
                        continue

                    # (B) Optional Stop-Loss BEFORE Roll
                    if stop_before_roll:
                        stop_label = _check_stop_loss(pos, cur_spot, cur_opt_buyback)
                        if stop_label is not None:
                            _record_close(pos, cur_date, cur_spot, cur_opt_buyback, net_pnl_dollars, stop_label)
                            continue

                    # (C) Defensive Roll Check (only if not last day of period)
                    rolled_today = False
                    if not is_last_day and _check_roll_trigger(pos, cur_date, cur_spot, rem_dte, piv):
                        rolled_today = _try_execute_roll(pos, cur_date, cur_spot, cur_opt_buyback, piv)

                    if rolled_today:
                        # Update MTM after roll
                        new_mid = bs_put(cur_spot, pos.strike, pos.cycle_dte / 365.0, r=RISK_FREE_RATE, sigma=piv)
                        pos.last_mtm_pnl = (pos.total_net_credit - new_mid * slip_buy) * 100.0
                        survivors.append(pos)
                        continue

                    # (D) Stop-Loss AFTER Roll (fires if rolls exhausted or credit roll unavailable)
                    if not stop_before_roll:
                        stop_label = _check_stop_loss(pos, cur_spot, cur_opt_buyback)
                        if stop_label is not None:
                            _record_close(pos, cur_date, cur_spot, cur_opt_buyback, net_pnl_dollars, stop_label)
                            continue

                    # (E) DTE Time-Stop Check
                    if dte_time_stop > 0 and rem_dte <= dte_time_stop and rem_dte > 0:
                        _record_close(pos, cur_date, cur_spot, cur_opt_buyback, net_pnl_dollars, f"TimeStop {dte_time_stop} DTE")
                        continue

                    # (F) Expiration Check
                    if rem_dte <= 0:
                        if cur_spot >= pos.strike:
                            # Expired worthless (no option buyback slippage)
                            pnl_exp = pos.total_net_credit * 100.0
                            _record_close(pos, cur_date, cur_spot, 0.0, pnl_exp, "Expired Worthless")
                        else:
                            if l_mode == "wheel" and not is_last_day:
                                # Take assignment of 100 shares at strike, enter Wheel
                                pos.state = "WHEEL_SHARES"
                                pos.was_assigned = True
                                pos.assigned_strike = pos.strike
                                _try_sell_cc(pos, cur_date, cur_spot, civ)
                                cc_val = (
                                    bs_call(cur_spot, pos.cc_strike, pos.cc_dte / 365.0, r=RISK_FREE_RATE, sigma=civ) * slip_buy
                                    if pos.cc_active
                                    else 0.0
                                )
                                pos.last_mtm_pnl = (
                                    (cur_spot - pos.assigned_strike)
                                    + pos.total_net_credit
                                    + (pos.cc_entry_credit if pos.cc_active else 0.0)
                                    - cc_val
                                ) * 100.0
                                survivors.append(pos)
                            else:
                                # Cash-settled at intrinsic value (no option slippage on expiration exercise)
                                intrinsic = pos.strike - cur_spot
                                pnl_exp = (pos.total_net_credit - intrinsic) * 100.0
                                _record_close(pos, cur_date, cur_spot, intrinsic, pnl_exp, "Assigned / Cash-Settled ITM")
                        continue

                    # (G) Period-End Mark-to-Market Close
                    if is_last_day:
                        _record_close(pos, cur_date, cur_spot, cur_opt_buyback, net_pnl_dollars, "Period End MTM", is_mtm=True)
                        continue

                    survivors.append(pos)

                else:
                    # STATE == "WHEEL_SHARES"
                    if not pos.cc_active and not is_last_day:
                        _try_sell_cc(pos, cur_date, cur_spot, civ)

                    cc_buyback = 0.0
                    if pos.cc_active and pos.cc_entry_date is not None:
                        cc_elapsed = (cur_date - pos.cc_entry_date).days
                        cc_rem_dte = max(0, pos.cc_dte - cc_elapsed)
                        cc_mid = bs_call(cur_spot, pos.cc_strike, cc_rem_dte / 365.0, r=RISK_FREE_RATE, sigma=civ)
                        cc_buyback = cc_mid * slip_buy
                        cc_profit_pct = (
                            ((pos.cc_entry_credit - cc_buyback) / pos.cc_entry_credit) * 100.0
                            if pos.cc_entry_credit > 0.0
                            else 0.0
                        )

                        if cc_rem_dte <= 0:
                            if cur_spot >= pos.cc_strike:
                                # Shares called away at cc_strike!
                                total_cred = pos.total_net_credit + pos.cc_entry_credit
                                final_pnl = ((pos.cc_strike - pos.assigned_strike) + total_cred) * 100.0
                                pos.total_net_credit = total_cred
                                _record_close(pos, cur_date, cur_spot, 0.0, final_pnl, f"Wheel Called Away ({pos.cc_count} CCs)")
                                continue
                            else:
                                # CC expired worthless; pocket full CC credit and sell next CC
                                pos.total_net_credit += pos.cc_entry_credit
                                pos.cc_active = False
                                pos.cc_entry_credit = 0.0
                                cc_buyback = 0.0
                                if not is_last_day:
                                    _try_sell_cc(pos, cur_date, cur_spot, civ)
                                    if pos.cc_active:
                                        cc_buyback = (
                                            bs_call(cur_spot, pos.cc_strike, pos.cc_dte / 365.0, r=RISK_FREE_RATE, sigma=civ)
                                            * slip_buy
                                        )
                        elif cc_profit_pct >= cc_tp_pct and not is_last_day:
                            # Take profit on CC and immediately re-sell next CC
                            pos.total_net_credit += (pos.cc_entry_credit - cc_buyback)
                            pos.cc_active = False
                            pos.cc_entry_credit = 0.0
                            cc_buyback = 0.0
                            _try_sell_cc(pos, cur_date, cur_spot, civ)
                            if pos.cc_active:
                                cc_buyback = (
                                    bs_call(cur_spot, pos.cc_strike, pos.cc_dte / 365.0, r=RISK_FREE_RATE, sigma=civ)
                                    * slip_buy
                                )

                    mtm_pnl = (
                        (cur_spot - pos.assigned_strike)
                        + pos.total_net_credit
                        + (pos.cc_entry_credit - cc_buyback if pos.cc_active else 0.0)
                    ) * 100.0
                    if mtm_pnl < pos.max_paper_dd_dollars:
                        pos.max_paper_dd_dollars = mtm_pnl
                    pos.last_mtm_pnl = mtm_pnl

                    if is_last_day:
                        if pos.cc_active:
                            pos.total_net_credit += (pos.cc_entry_credit - cc_buyback)
                        _record_close(
                            pos,
                            cur_date,
                            cur_spot,
                            cc_buyback,
                            mtm_pnl,
                            f"Wheel Period End MTM ({pos.cc_count} CCs)",
                            is_mtm=True,
                        )
                        continue

                    survivors.append(pos)

            if survivors:
                open_by_sym[sym_idx] = survivors
            else:
                del open_by_sym[sym_idx]

        # 2. Check new entry signals on this candle (not on last day of period)
        if not is_last_day:
            for sig in signals_by_date_idx[d_idx]:
                if min_score > 0.0 and sig.score < min_score:
                    continue

                existing = open_by_sym.get(sig.sym_idx)
                is_second = False
                if existing:
                    if len(existing) >= 2:
                        continue
                    # HARD RULE 2: Allow 2nd concurrent open contract on SAME ticker ONLY IF
                    # 1st open contract has been open >= 14 calendar days AND current spot < 1st original entry spot
                    first_pos = existing[0]
                    if (cur_date - first_pos.orig_entry_date).days < 14:
                        continue
                    if sig.spot >= first_pos.orig_entry_spot:
                        continue
                    is_second = True

                entry_credit_net = sig.entry_price * slip_sell
                if entry_credit_net <= 0.0:
                    continue

                pos = _Position(
                    trade_id=next_trade_id,
                    sig=sig,
                    entry_date=cur_date,
                    entry_credit_net=entry_credit_net,
                    is_second_concurrent=is_second,
                )
                # Immediate MTM on entry day reflects bid-ask spread if slippage > 0
                pos.last_mtm_pnl = (entry_credit_net - sig.entry_price * slip_buy) * 100.0
                next_trade_id += 1
                if existing is None:
                    open_by_sym[sig.sym_idx] = [pos]
                else:
                    existing.append(pos)

        # 3. Record daily deployed collateral & MTM equity
        day_coll = 0.0
        day_unreal = 0.0
        for pos_list in open_by_sym.values():
            for pos in pos_list:
                day_coll += pos.collateral_dollars
                day_unreal += pos.last_mtm_pnl

        daily_collateral[step_idx] = day_coll
        daily_equity[step_idx] = realized_pnl_cum + day_unreal

    # -----------------------------------------------------------------------
    # Compute Portfolio & Trade Metrics
    # -----------------------------------------------------------------------
    trades_df = pd.DataFrame(closed_records)
    period_days = max(1, (end_date - start_date).days)

    avg_daily_coll = float(np.mean(daily_collateral)) if n_eval_days > 0 else 0.0
    peak_daily_coll = float(np.max(daily_collateral)) if n_eval_days > 0 else 0.0
    total_net_pnl = float(trades_df["net_pnl_dollars"].sum()) if len(trades_df) > 0 else 0.0

    ann_roc_deployed = (
        (total_net_pnl / avg_daily_coll) * (365.0 / period_days) * 100.0
        if avg_daily_coll > 0.0
        else 0.0
    )

    trade_count = int(len(trades_df))
    if trade_count > 0:
        win_rate_pct = float((trades_df["net_pnl_dollars"] > 0.0).mean() * 100.0)
        avg_days_held = float(trades_df["days_held"].mean())
        avg_ann_roc_per_trade = float(trades_df["realized_ann_roc_pct"].mean())
        worst_single_trade_loss = float(min(0.0, trades_df["net_pnl_dollars"].min()))
    else:
        win_rate_pct = 0.0
        avg_days_held = 0.0
        avg_ann_roc_per_trade = 0.0
        worst_single_trade_loss = 0.0

    # Max drawdown on daily MTM equity curve
    running_peak = np.maximum.accumulate(np.insert(daily_equity, 0, 0.0))[1:]
    drawdowns = running_peak - daily_equity
    max_dd_dollars = float(np.max(drawdowns)) if len(drawdowns) > 0 else 0.0
    max_dd_pct_peak_coll = (
        (max_dd_dollars / peak_daily_coll) * 100.0
        if peak_daily_coll > 0.0
        else 0.0
    )

    calmar_ratio = (
        ann_roc_deployed / max_dd_pct_peak_coll
        if max_dd_pct_peak_coll > 1e-9
        else 0.0
    )

    # Annualized Sharpe ratio on daily MTM P&L normalized by average deployed collateral
    if n_eval_days > 2 and avg_daily_coll > 0.0:
        daily_pnl_diff = np.diff(np.insert(daily_equity, 0, 0.0))
        daily_rets = daily_pnl_diff / avg_daily_coll
        ret_std = float(np.std(daily_rets, ddof=1))
        sharpe_ratio = float((np.mean(daily_rets) / ret_std) * math.sqrt(252.0)) if ret_std > 1e-12 else 0.0
    else:
        sharpe_ratio = 0.0

    daily_equity_df = pd.DataFrame(
        {
            "date": daily_dates_list,
            "deployed_collateral": daily_collateral,
            "mtm_equity": daily_equity,
            "drawdown_dollars": drawdowns,
        }
    )

    snapshots_df = (
        pd.DataFrame(
            daily_snapshots,
            columns=[
                "date",
                "ticker",
                "trade_id",
                "days_held",
                "rem_dte",
                "profit_pct",
                "unrealized_ann_roc_pct",
                "collateral_dollars",
            ],
        )
        if record_daily_snapshots
        else None
    )

    return {
        "start_date": str(start_date),
        "end_date": str(end_date),
        "period_days": period_days,
        "slippage_pct": slippage_pct,
        "annualized_roc_deployed_pct": round(ann_roc_deployed, 3),
        "total_net_pnl_dollars": round(total_net_pnl, 2),
        "avg_daily_deployed_collateral": round(avg_daily_coll, 2),
        "peak_daily_deployed_collateral": round(peak_daily_coll, 2),
        "trade_count": trade_count,
        "win_rate_pct": round(win_rate_pct, 2),
        "avg_days_held": round(avg_days_held, 2),
        "avg_ann_roc_per_trade_pct": round(avg_ann_roc_per_trade, 2),
        "max_drawdown_dollars": round(max_dd_dollars, 2),
        "max_drawdown_pct_of_peak_collateral": round(max_dd_pct_peak_coll, 3),
        "worst_single_trade_loss_dollars": round(worst_single_trade_loss, 2),
        "calmar_ratio": round(calmar_ratio, 3),
        "sharpe_ratio": round(sharpe_ratio, 3),
        "trades_df": trades_df,
        "daily_equity_df": daily_equity_df,
        "daily_holding_snapshots": snapshots_df,
    }


def simulate_is_oos(
    profit_exit_policy: Optional[Dict[str, Any]] = None,
    roll_policy: Optional[Dict[str, Any]] = None,
    loss_or_wheel_policy: Optional[Dict[str, Any]] = None,
    slippage_pct: float = 0.0,
    market_data: Optional[MarketData] = None,
    record_daily_snapshots: bool = False,
    min_score: float = 0.0,
) -> Dict[str, Dict[str, Any]]:
    """Convenience helper running both IS (Year 1) and OOS (Year 2) backtests."""
    md = market_data if market_data is not None else load_market_data()
    return {
        "IS": simulate(
            profit_exit_policy=profit_exit_policy,
            roll_policy=roll_policy,
            loss_or_wheel_policy=loss_or_wheel_policy,
            slippage_pct=slippage_pct,
            start_date=IS_START,
            end_date=IS_END,
            market_data=md,
            record_daily_snapshots=record_daily_snapshots,
            min_score=min_score,
        ),
        "OOS": simulate(
            profit_exit_policy=profit_exit_policy,
            roll_policy=roll_policy,
            loss_or_wheel_policy=loss_or_wheel_policy,
            slippage_pct=slippage_pct,
            start_date=OOS_START,
            end_date=OOS_END,
            market_data=md,
            record_daily_snapshots=record_daily_snapshots,
            min_score=min_score,
        ),
    }


def summary_dict(res: Dict[str, Any]) -> Dict[str, Any]:
    """Strips DataFrames from a `simulate()` result for clean JSON serialization."""
    return {k: v for k, v in res.items() if k not in ("trades_df", "daily_equity_df", "daily_holding_snapshots")}


# ---------------------------------------------------------------------------
# Quick Self-Test / Sanity Check
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import time

    t0 = time.perf_counter()
    md = load_market_data()
    t_load = time.perf_counter() - t0
    print(f"Loaded {md.n_files_loaded} CSVs, {len(md.dates)} dates ({md.dates[0]} to {md.dates[-1]}) in {t_load:.2f}s")

    t1 = time.perf_counter()
    res = simulate_is_oos(market_data=md, record_daily_snapshots=True)
    t_sim = time.perf_counter() - t1
    print(f"Baseline IS + OOS simulation completed in {t_sim:.3f}s")

    for split_name in ("IS", "OOS"):
        s = summary_dict(res[split_name])
        df = res[split_name]["trades_df"]
        snaps = res[split_name]["daily_holding_snapshots"]
        n_second = int(df["is_second_concurrent"].sum()) if len(df) > 0 else 0
        n_mtm = int(df["is_period_end_mtm"].sum()) if len(df) > 0 else 0
        print(
            f"\n[{split_name}] {s['start_date']}..{s['end_date']} | "
            f"AnnROC={s['annualized_roc_deployed_pct']:.2f}% | NetPnL=${s['total_net_pnl_dollars']:,.0f} | "
            f"AvgColl=${s['avg_daily_deployed_collateral']:,.0f} | PeakColl=${s['peak_daily_deployed_collateral']:,.0f} | "
            f"Trades={s['trade_count']} (2ndConc={n_second}, EndMTM={n_mtm}) | WR={s['win_rate_pct']:.1f}% | "
            f"AvgDays={s['avg_days_held']:.1f} | MaxDD=${s['max_drawdown_dollars']:,.0f} ({s['max_drawdown_pct_of_peak_collateral']:.2f}%) | "
            f"WorstTrade=${s['worst_single_trade_loss_dollars']:,.0f} | Calmar={s['calmar_ratio']:.2f} | Sharpe={s['sharpe_ratio']:.2f} | "
            f"Snapshots={len(snaps)}"
        )

    # Sanity-test Wheel, Stop-Loss, AnnROC exit, and 5% slippage
    for label, p_pol, r_pol, l_pol, slip in [
        ("AnnROC>=60% (min 30%, 5d)", {"mode": "ann_roc", "ann_roc_threshold": 60.0, "min_profit_pct": 30.0, "min_hold_days": 5}, None, None, 0.0),
        ("StopLoss 2.0x Credit", None, {"max_rolls": 1, "trigger_type": "spot_otm_itm", "itm_trigger_pct": 0.0, "roll_down_strike": True}, {"mode": "stop_loss", "credit_multiple_stop": 2.0}, 0.0),
        ("Full Wheel (2 rolls, 50% CC TP)", None, {"max_rolls": 2, "trigger_type": "spot_otm_itm", "itm_trigger_pct": 0.0, "roll_down_strike": True}, {"mode": "wheel", "cc_dte": 35, "cc_tp_pct": 50.0}, 0.0),
        ("Baseline + 5% Slippage", None, None, None, 5.0),
    ]:
        r_test = simulate_is_oos(p_pol, r_pol, l_pol, slippage_pct=slip, market_data=md)
        s_is, s_oos = summary_dict(r_test["IS"]), summary_dict(r_test["OOS"])
        print(
            f"Test [{label}]: IS AnnROC={s_is['annualized_roc_deployed_pct']:.2f}% (Trades={s_is['trade_count']}, MaxDD={s_is['max_drawdown_pct_of_peak_collateral']:.2f}%) | "
            f"OOS AnnROC={s_oos['annualized_roc_deployed_pct']:.2f}% (Trades={s_oos['trade_count']}, MaxDD={s_oos['max_drawdown_pct_of_peak_collateral']:.2f}%)"
        )
