"""
Independent Quantitative Audit & Verification Suite (verify_cc_audit.py)
========================================================================
Read-only independent audit of the Covered Call optimization:
  1. Zero-Lookahead Truncation Test (truncate all 160 CSVs at 2025-07-15)
  2. Hard Compliance Invariants:
     - Path 2 (Taxable) exact 0.0% call-away rate across all datasets/splits/slippage
     - IRA share-reinvestment math (zero double-counting of cash vs shares)
     - Independent exact reproduction of winning IRA & Taxable rulebooks
  3. Slippage Stress Test (0%, 5%, 10% bid-ask slippage)
  4. Overfitting & Plateau Check (3x3 neighborhood: +/-0.05 Delta x +/-7 DTE)

Outputs structured JSON report to:
  csp_nirvana/research/covered_call_opt/cc_audit_report.json
"""

from __future__ import annotations

import copy
import glob
import json
import math
import shutil
import sys
import tempfile
import time
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import cc_sim_core as core
from cc_sim_core import (
    DATA_DIR,
    IS_START,
    REGIMES,
    REGIME_TO_ID,
    AssignedPosition,
    CCMarketData,
    build_broad_pullback_dataset,
    build_exact_csp_dataset,
    default_ira_policy,
    default_regime_params,
    load_all_datasets,
    load_cc_market_data,
    simulate_buy_and_hold,
    simulate_covered_calls,
)

RESULTS_IRA_PATH = _THIS_DIR / "results_ira_cc.json"
RESULTS_TAX_PATH = _THIS_DIR / "results_taxable_cc.json"
AUDIT_REPORT_PATH = _THIS_DIR / "cc_audit_report.json"

TRUNCATION_CUTOFF = date(2025, 7, 15)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _normalize_policy(pol: Dict[str, Any]) -> Dict[str, Any]:
    """Converts JSON-deserialized lists back to tuples for cc_sim_core."""
    out = copy.deepcopy(pol)
    if "regime_params" in out and isinstance(out["regime_params"], dict):
        rp = {}
        for k, v in out["regime_params"].items():
            if v is None:
                rp[k] = None
            else:
                rp[k] = (None if v[0] is None else float(v[0]), int(v[1]))
        out["regime_params"] = rp
    if "roll_dte_candidates" in out and out["roll_dte_candidates"] is not None:
        out["roll_dte_candidates"] = tuple(int(x) for x in out["roll_dte_candidates"])
    if "strong_breakout_override" in out and isinstance(out["strong_breakout_override"], list):
        v = out["strong_breakout_override"]
        out["strong_breakout_override"] = (None if v[0] is None else float(v[0]), int(v[1]))
    return out


def _static_030_35d_policy() -> Dict[str, Any]:
    pol = default_ira_policy()
    pol["regime_params"] = default_regime_params(0.30, 35)
    pol["tp_pct"] = 60.0
    pol["underwater_policy"] = "strict_basis"
    pol["call_away_policy"] = "reenter_stock"
    pol["strong_breakout_override"] = None
    return pol


def _compact_metrics(m: Dict[str, Any]) -> Dict[str, Any]:
    keys = [
        "annualized_total_return_pct",
        "alpha_vs_bh_pct",
        "bh_annualized_total_return_pct",
        "option_income_yield_ann_pct",
        "share_count_growth_pct",
        "call_away_rate_pct",
        "call_away_events",
        "total_cc_trades",
        "win_rate_pct",
        "max_drawdown_pct",
        "calmar_ratio",
        "net_tax_paid_dollars",
        "buyback_drag_dollars",
        "total_rolls_executed",
        "total_emergency_btcs",
        "total_net_pnl_dollars",
        "total_option_pnl_dollars",
    ]
    return {k: m[k] for k in keys if k in m}


# ---------------------------------------------------------------------------
# Audit 1: Zero-Lookahead Truncation Test (cutoff = 2025-07-15)
# ---------------------------------------------------------------------------

def run_truncation_audit(
    cc_md_full: CCMarketData,
    ira_win_pol: Dict[str, Any],
    ira_sb_pol: Dict[str, Any],
    tax_win_pol: Dict[str, Any],
) -> Dict[str, Any]:
    print("\n[Audit 1] Running Zero-Lookahead Truncation Test (cutoff = 2025-07-15)...")
    t0 = time.perf_counter()

    tmp_dir = Path(tempfile.mkdtemp(prefix="cc_trunc_audit_"))
    orig_is_end = core.IS_END
    try:
        csv_files = sorted(glob.glob(str(DATA_DIR / "*.csv")))
        truncated_files = 0
        for f in csv_files:
            df = pd.read_csv(f)
            t_col = next((c for c in df.columns if c.lower() == "timestamp"), df.columns[0])
            dt_series = pd.to_datetime(df[t_col]).dt.date
            df_trunc = df[dt_series <= TRUNCATION_CUTOFF]
            out_path = tmp_dir / Path(f).name
            df_trunc.to_csv(out_path, index=False)
            truncated_files += 1

        cc_md_trunc = load_cc_market_data(data_dir=tmp_dir, force_reload=True)

        # Verify ticker and date prefix alignment
        tickers_match = (cc_md_trunc.tickers == cc_md_full.tickers)
        n_trunc_dates = len(cc_md_trunc.dates)
        full_prefix_dates = [d for d in cc_md_full.dates if d <= TRUNCATION_CUTOFF]
        dates_match = (cc_md_trunc.dates == full_prefix_dates)

        # Feature-by-feature zero-diff verification
        float_features = [
            "close", "high", "put_iv", "call_iv",
            "sma50", "ema10", "ema20", "rsi14", "high20",
            "iv_rank_60", "hv_ratio",
        ]
        feature_diffs: Dict[str, Any] = {}
        all_features_zero = tickers_match and dates_match

        for feat in float_features:
            arr_full = getattr(cc_md_full, feat)[:n_trunc_dates, :]
            arr_trunc = getattr(cc_md_trunc, feat)
            nan_match = bool(np.array_equal(np.isnan(arr_full), np.isnan(arr_trunc)))
            valid = (~np.isnan(arr_full)) & (~np.isnan(arr_trunc))
            max_abs_diff = float(np.max(np.abs(arr_full[valid] - arr_trunc[valid]))) if np.any(valid) else 0.0
            passed = nan_match and (max_abs_diff == 0.0)
            feature_diffs[feat] = {
                "nan_mask_identical": nan_match,
                "max_abs_diff": max_abs_diff,
                "passed": passed,
            }
            if not passed:
                all_features_zero = False

        # Discrete regime_id and is_strong_breakout
        for feat in ("regime_id", "is_strong_breakout"):
            arr_full = getattr(cc_md_full, feat)[:n_trunc_dates, :]
            arr_trunc = getattr(cc_md_trunc, feat)
            mismatches = int(np.sum(arr_full != arr_trunc))
            passed = (mismatches == 0)
            feature_diffs[feat] = {
                "mismatch_count": mismatches,
                "passed": passed,
            }
            if not passed:
                all_features_zero = False

        # Bit-for-bit P&L comparison on [IS_START, TRUNCATION_CUTOFF]
        core.IS_END = TRUNCATION_CUTOFF
        pnl_checks: Dict[str, Any] = {}
        all_pnl_identical = True

        policies_to_check = {
            "ira_winning_low_delta": ira_win_pol,
            "ira_strict_basis": ira_sb_pol,
            "taxable_winning": tax_win_pol,
            "static_030_35d": _static_030_35d_policy(),
        }

        for ds_name in ("broad_pullback", "exact_csp"):
            if ds_name == "broad_pullback":
                pos_full = build_broad_pullback_dataset(cc_md_full, split="IS")
                pos_trunc = build_broad_pullback_dataset(cc_md_trunc, split="IS")
            else:
                pos_full = build_exact_csp_dataset(cc_md_full, split="IS")
                pos_trunc = build_exact_csp_dataset(cc_md_trunc, split="IS")

            positions_identical = (pos_full == pos_trunc)
            if not positions_identical:
                all_pnl_identical = False

            bh_full = simulate_buy_and_hold(pos_full, cc_md_full, split="IS")
            bh_trunc = simulate_buy_and_hold(pos_trunc, cc_md_trunc, split="IS")
            bh_diff = abs(bh_full["total_net_pnl_dollars"] - bh_trunc["total_net_pnl_dollars"])
            if bh_diff != 0.0:
                all_pnl_identical = False

            ds_res: Dict[str, Any] = {
                "position_count_full": len(pos_full),
                "position_count_trunc": len(pos_trunc),
                "positions_identical": positions_identical,
                "bh_net_pnl_diff": bh_diff,
                "policies": {},
            }

            for pol_name, pol in policies_to_check.items():
                r_full = simulate_covered_calls(
                    pos_full, cc_md_full, pol, split="IS", bh_baseline=bh_full, return_position_details=True
                )
                r_trunc = simulate_covered_calls(
                    pos_trunc, cc_md_trunc, pol, split="IS", bh_baseline=bh_trunc, return_position_details=True
                )
                net_pnl_diff = abs(r_full["total_net_pnl_dollars"] - r_trunc["total_net_pnl_dollars"])
                opt_pnl_diff = abs(r_full["total_option_pnl_dollars"] - r_trunc["total_option_pnl_dollars"])
                ann_ret_diff = abs(r_full["annualized_total_return_pct"] - r_trunc["annualized_total_return_pct"])
                trades_diff = abs(r_full["total_cc_trades"] - r_trunc["total_cc_trades"])
                ca_diff = abs(r_full["call_away_events"] - r_trunc["call_away_events"])
                df_equal = bool(r_full["positions_df"].equals(r_trunc["positions_df"]))
                pol_pass = (
                    net_pnl_diff == 0.0
                    and opt_pnl_diff == 0.0
                    and ann_ret_diff == 0.0
                    and trades_diff == 0
                    and ca_diff == 0
                    and df_equal
                )
                if not pol_pass:
                    all_pnl_identical = False
                ds_res["policies"][pol_name] = {
                    "net_pnl_full": r_full["total_net_pnl_dollars"],
                    "net_pnl_trunc": r_trunc["total_net_pnl_dollars"],
                    "net_pnl_diff": net_pnl_diff,
                    "opt_pnl_diff": opt_pnl_diff,
                    "ann_ret_diff": ann_ret_diff,
                    "trades_diff": trades_diff,
                    "call_away_diff": ca_diff,
                    "positions_df_identical": df_equal,
                    "passed": pol_pass,
                }
            pnl_checks[ds_name] = ds_res

        passed_all = all_features_zero and all_pnl_identical
        elapsed = time.perf_counter() - t0
        print(
            f"  [Audit 1] {'PASS' if passed_all else 'FAIL'} in {elapsed:.1f}s | "
            f"files={truncated_files}, trunc_dates={n_trunc_dates}, "
            f"all_features_zero_diff={all_features_zero}, all_pnl_bit_identical={all_pnl_identical}"
        )
        return {
            "cutoff_date": str(TRUNCATION_CUTOFF),
            "truncated_csv_count": truncated_files,
            "truncated_trading_days": n_trunc_dates,
            "tickers_match": tickers_match,
            "dates_match": dates_match,
            "all_features_zero_diff": all_features_zero,
            "all_pnl_bit_identical": all_pnl_identical,
            "passed": passed_all,
            "feature_diffs": feature_diffs,
            "pnl_checks": pnl_checks,
        }
    finally:
        core.IS_END = orig_is_end
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Audit 2: Hard Compliance Invariants & Independent Reproduction
# ---------------------------------------------------------------------------

def _run_synthetic_ira_reinvestment_check(cc_md: CCMarketData) -> Dict[str, Any]:
    """
    Constructs a flat-price synthetic single-ticker CCMarketData (spot=$100.00 every day,
    call_iv=0.40, regime=RANGE_HIGH_IV) to prove mathematically that IRA share reinvestment
    adds option income ONCE (converting cash -> fractional shares and zeroing cash),
    with zero double-counting of cash vs shares.
    """
    is_dates = [d for d in cc_md.dates if IS_START <= d <= core.IS_END]
    n_d = len(is_dates)
    close_arr = np.full((n_d, 1), 100.0, dtype=np.float64)
    high_arr = np.full((n_d, 1), 100.0, dtype=np.float64)
    piv_arr = np.full((n_d, 1), 0.40, dtype=np.float64)
    civ_arr = np.full((n_d, 1), 0.40, dtype=np.float64)
    nan_arr = np.full((n_d, 1), 100.0, dtype=np.float64)
    reg_arr = np.full((n_d, 1), REGIME_TO_ID["RANGE_HIGH_IV"], dtype=np.int8)
    brk_arr = np.zeros((n_d, 1), dtype=bool)

    synth_md = CCMarketData(
        md=cc_md.md,
        tickers=["SYNTH"],
        ticker_to_idx={"SYNTH": 0},
        dates=is_dates,
        date_to_idx={d: i for i, d in enumerate(is_dates)},
        close=close_arr,
        high=high_arr,
        put_iv=piv_arr,
        call_iv=civ_arr,
        sma50=nan_arr,
        ema10=nan_arr,
        ema20=nan_arr,
        rsi14=np.full((n_d, 1), 50.0, dtype=np.float64),
        high20=nan_arr,
        iv_rank_60=np.full((n_d, 1), 0.80, dtype=np.float64),
        hv_ratio=np.full((n_d, 1), 1.20, dtype=np.float64),
        regime_id=reg_arr,
        is_strong_breakout=brk_arr,
    )
    pos = [
        AssignedPosition(
            pos_id=1,
            dataset="synthetic",
            split="IS",
            sym_idx=0,
            ticker="SYNTH",
            assignment_date=is_dates[0],
            assignment_d_idx=0,
            entry_spot=100.0,
            strike=100.0,
            net_basis=97.0,
            shares=100.0,
            entry_regime="RANGE_HIGH_IV",
            csp_net_credit=3.0,
        )
    ]

    pol_reinv = default_ira_policy()
    pol_reinv["regime_params"] = default_regime_params(0.20, 21)
    pol_reinv["tp_pct"] = 50.0
    pol_reinv["reinvest_income"] = True

    pol_no_reinv = copy.deepcopy(pol_reinv)
    pol_no_reinv["reinvest_income"] = False

    r_reinv = simulate_covered_calls(pos, synth_md, pol_reinv, split="IS", return_position_details=True)
    r_no = simulate_covered_calls(pos, synth_md, pol_no_reinv, split="IS", return_position_details=True)

    row_reinv = r_reinv["positions_df"].iloc[0]
    row_no = r_no["positions_df"].iloc[0]

    # On a flat $100 stock with 0% price change, no call-aways:
    # 1) Without reinvestment: total_net_pnl == total_option_pnl, final_shares == 100.0
    # 2) With reinvestment: shares grow by total_option_pnl / 100.0; since spot stays $100,
    #    total_net_pnl == total_option_pnl (exact, because extra fractional shares don't trigger a 2nd contract
    #    until shares >= 200 and spot change is 0), and final_val == final_shares * 100.0!
    no_reinv_diff = abs(float(row_no["net_pnl_dollars"]) - float(row_no["option_pnl_dollars"]))
    reinv_pnl_vs_opt_diff = abs(float(row_reinv["net_pnl_dollars"]) - float(row_reinv["option_pnl_dollars"]))
    expected_shares = 100.0 + float(row_reinv["option_pnl_dollars"]) / 100.0
    shares_diff = abs(float(row_reinv["final_shares"]) - expected_shares)
    val_vs_shares_diff = abs(float(row_reinv["final_val"]) - float(row_reinv["final_shares"]) * 100.0)

    passed = (
        no_reinv_diff < 0.02
        and reinv_pnl_vs_opt_diff < 0.02
        and shares_diff < 0.01
        and val_vs_shares_diff < 0.05
        and float(row_reinv["option_pnl_dollars"]) > 0.0
    )
    return {
        "flat_price": 100.0,
        "cc_trades_reinvest": int(row_reinv["cc_count"]),
        "option_pnl_reinvest": float(row_reinv["option_pnl_dollars"]),
        "net_pnl_reinvest": float(row_reinv["net_pnl_dollars"]),
        "final_shares_reinvest": float(row_reinv["final_shares"]),
        "expected_shares_reinvest": round(expected_shares, 4),
        "final_val_reinvest": float(row_reinv["final_val"]),
        "no_reinv_pnl_vs_opt_diff": round(no_reinv_diff, 4),
        "reinv_pnl_vs_opt_diff": round(reinv_pnl_vs_opt_diff, 4),
        "shares_diff": round(shares_diff, 5),
        "val_vs_shares_diff": round(val_vs_shares_diff, 4),
        "passed": passed,
    }


def run_compliance_and_reproduction_audit(
    cc_md: CCMarketData,
    datasets: Dict[str, Dict[str, List[AssignedPosition]]],
    bh_cache: Dict[Tuple[str, str], Dict[str, Any]],
    ira_json: Dict[str, Any],
    tax_json: Dict[str, Any],
    ira_win_pol: Dict[str, Any],
    ira_sb_pol: Dict[str, Any],
    tax_win_pol: Dict[str, Any],
) -> Dict[str, Any]:
    print("\n[Audit 2] Running Hard Compliance Invariants & Independent Reproduction...")

    # 2A: Taxable 0.0% Call-Away Invariant across all datasets, splits, and slippage levels
    tax_ca_checks: List[Dict[str, Any]] = []
    tax_ca_all_pass = True
    for ds in ("broad_pullback", "exact_csp"):
        for sp in ("IS", "OOS"):
            for slip in (0.0, 5.0, 10.0):
                res = simulate_covered_calls(
                    datasets[ds][sp], cc_md, tax_win_pol, split=sp,
                    slippage_pct=slip, bh_baseline=bh_cache[(ds, sp)],
                    return_position_details=True,
                )
                df = res["positions_df"]
                max_pos_ca = int(df["called_away_count"].max()) if len(df) > 0 else 0
                non_shares_states = int((df["end_state"] != "SHARES").sum()) if len(df) > 0 else 0
                ok = (
                    res["call_away_rate_pct"] == 0.0
                    and res["call_away_events"] == 0
                    and res["net_tax_paid_dollars"] == 0.0
                    and max_pos_ca == 0
                    and non_shares_states == 0
                )
                if not ok:
                    tax_ca_all_pass = False
                tax_ca_checks.append({
                    "dataset": ds,
                    "split": sp,
                    "slippage_pct": slip,
                    "call_away_rate_pct": res["call_away_rate_pct"],
                    "call_away_events": res["call_away_events"],
                    "net_tax_paid_dollars": res["net_tax_paid_dollars"],
                    "max_pos_called_away": max_pos_ca,
                    "non_shares_end_states": non_shares_states,
                    "passed": ok,
                })

    # 2B: IRA Share-Reinvestment Zero Double-Counting (Synthetic + Real Position Reconciliation)
    synth_check = _run_synthetic_ira_reinvestment_check(cc_md)
    real_reconcil: List[Dict[str, Any]] = []
    real_reconcil_pass = True
    for pol_label, pol in (("ira_winning_low_delta", ira_win_pol), ("ira_strict_basis", ira_sb_pol)):
        for ds in ("broad_pullback", "exact_csp"):
            for sp in ("IS", "OOS"):
                res = simulate_covered_calls(
                    datasets[ds][sp], cc_md, pol, split=sp,
                    bh_baseline=bh_cache[(ds, sp)], return_position_details=True,
                )
                df = res["positions_df"]
                # 1. Sum of position net PnLs matches portfolio total_net_pnl_dollars
                sum_pnl_diff = abs(float(df["net_pnl_dollars"].sum()) - float(res["total_net_pnl_dollars"]))
                # 2. For every position in SHARES state, final_val == final_shares * end_spot
                sh_df = df[df["end_state"] == "SHARES"]
                max_val_share_err = (
                    float(np.max(np.abs(sh_df["final_val"] - sh_df["final_shares"] * sh_df["end_spot"])))
                    if len(sh_df) > 0
                    else 0.0
                )
                # 3. For every position with 0 CC trades, net_pnl == bh_pnl and final_shares == 100.0
                z_df = df[df["cc_count"] == 0]
                max_zero_cc_pnl_err = (
                    float(np.max(np.abs(z_df["net_pnl_dollars"] - z_df["bh_pnl_dollars"])))
                    if len(z_df) > 0
                    else 0.0
                )
                max_zero_cc_sh_err = (
                    float(np.max(np.abs(z_df["final_shares"] - 100.0)))
                    if len(z_df) > 0
                    else 0.0
                )
                # Tolerance accounts for 2-dec rounding of end_spot and 4-dec rounding of final_shares
                # (100 shares * $0.005 rounding = $0.50 max; across 502 rows sum rounding <= $2.50)
                ok = (
                    sum_pnl_diff < 5.0
                    and max_val_share_err < 1.50
                    and max_zero_cc_pnl_err < 0.02
                    and max_zero_cc_sh_err < 1e-4
                )
                if not ok:
                    real_reconcil_pass = False
                real_reconcil.append({
                    "policy": pol_label,
                    "dataset": ds,
                    "split": sp,
                    "positions": len(df),
                    "zero_cc_positions": len(z_df),
                    "sum_pnl_diff_dollars": round(sum_pnl_diff, 4),
                    "max_val_vs_shares_err_dollars": round(max_val_share_err, 4),
                    "max_zero_cc_pnl_err": round(max_zero_cc_pnl_err, 4),
                    "max_zero_cc_shares_err": round(max_zero_cc_sh_err, 6),
                    "passed": ok,
                })

    # 2C: Independent Reproduction of IRA & Taxable Reported JSON Metrics
    repro_checks: Dict[str, Any] = {}
    repro_all_pass = True
    check_keys = [
        "annualized_total_return_pct",
        "alpha_vs_bh_pct",
        "option_income_yield_ann_pct",
        "share_count_growth_pct",
        "call_away_rate_pct",
        "max_drawdown_pct",
        "calmar_ratio",
        "total_cc_trades",
        "net_tax_paid_dollars",
        "buyback_drag_dollars",
    ]

    def _compare_dict(repro: Dict[str, Any], reported: Dict[str, Any]) -> Tuple[bool, Dict[str, float]]:
        diffs = {}
        ok = True
        for k in check_keys:
            if k in reported and k in repro:
                d = abs(float(repro[k]) - float(reported[k]))
                diffs[k] = round(d, 6)
                if d > 1e-3:
                    ok = False
        return ok, diffs

    # Reproduce IRA winning policy
    repro_checks["ira_winning_low_delta"] = {}
    for ds in ("broad_pullback", "exact_csp"):
        repro_checks["ira_winning_low_delta"][ds] = {}
        for sp in ("IS", "OOS"):
            repro = simulate_covered_calls(
                datasets[ds][sp], cc_md, ira_win_pol, split=sp, bh_baseline=bh_cache[(ds, sp)]
            )
            reported = ira_json["winning_ira_eval"][ds][sp]
            ok, diffs = _compare_dict(repro, reported)
            if not ok:
                repro_all_pass = False
            repro_checks["ira_winning_low_delta"][ds][sp] = {
                "passed": ok,
                "max_diff": max(diffs.values()) if diffs else 0.0,
                "reproduced": _compact_metrics(repro),
            }

    # Reproduce IRA strict_basis variant
    repro_checks["ira_strict_basis"] = {}
    sb_reported_root = ira_json["per_regime_optimization"]["coord_6regime_strict_basis"]["eval"]
    for ds in ("broad_pullback", "exact_csp"):
        repro_checks["ira_strict_basis"][ds] = {}
        for sp in ("IS", "OOS"):
            repro = simulate_covered_calls(
                datasets[ds][sp], cc_md, ira_sb_pol, split=sp, bh_baseline=bh_cache[(ds, sp)]
            )
            reported = sb_reported_root[ds][sp]
            ok, diffs = _compare_dict(repro, reported)
            if not ok:
                repro_all_pass = False
            repro_checks["ira_strict_basis"][ds][sp] = {
                "passed": ok,
                "max_diff": max(diffs.values()) if diffs else 0.0,
                "reproduced": _compact_metrics(repro),
            }

    # Reproduce Taxable winning policy
    repro_checks["taxable_winning"] = {}
    for ds in ("broad_pullback", "exact_csp"):
        repro_checks["taxable_winning"][ds] = {}
        for sp in ("IS", "OOS"):
            repro = simulate_covered_calls(
                datasets[ds][sp], cc_md, tax_win_pol, split=sp, bh_baseline=bh_cache[(ds, sp)]
            )
            reported = tax_json["winning_taxable_metrics"][ds][sp]
            ok, diffs = _compare_dict(repro, reported)
            if not ok:
                repro_all_pass = False
            repro_checks["taxable_winning"][ds][sp] = {
                "passed": ok,
                "max_diff": max(diffs.values()) if diffs else 0.0,
                "reproduced": _compact_metrics(repro),
            }

    # Reproduce Static 0.30D/35d baseline
    static_pol = _static_030_35d_policy()
    repro_checks["static_030_35d"] = {}
    for ds in ("broad_pullback", "exact_csp"):
        repro_checks["static_030_35d"][ds] = {}
        for sp in ("IS", "OOS"):
            repro = simulate_covered_calls(
                datasets[ds][sp], cc_md, static_pol, split=sp, bh_baseline=bh_cache[(ds, sp)]
            )
            reported = ira_json["baselines"]["static_030d_35dte_60tp"]["eval"][ds][sp]
            ok, diffs = _compare_dict(repro, reported)
            if not ok:
                repro_all_pass = False
            repro_checks["static_030_35d"][ds][sp] = {
                "passed": ok,
                "max_diff": max(diffs.values()) if diffs else 0.0,
                "reproduced": _compact_metrics(repro),
            }

    all_pass = tax_ca_all_pass and synth_check["passed"] and real_reconcil_pass and repro_all_pass
    print(
        f"  [Audit 2] {'PASS' if all_pass else 'FAIL'} | "
        f"tax_0pct_ca={tax_ca_all_pass}, ira_synth_reinv={synth_check['passed']}, "
        f"ira_real_reconcil={real_reconcil_pass}, exact_reproduction={repro_all_pass}"
    )
    return {
        "passed": all_pass,
        "taxable_zero_call_away_invariant": {
            "passed": tax_ca_all_pass,
            "checks": tax_ca_checks,
        },
        "ira_share_reinvestment_audit": {
            "passed": synth_check["passed"] and real_reconcil_pass,
            "synthetic_flat_price_test": synth_check,
            "real_data_reconciliation": real_reconcil,
        },
        "independent_reproduction": {
            "passed": repro_all_pass,
            "details": repro_checks,
        },
    }


# ---------------------------------------------------------------------------
# Audit 3: Slippage Stress Test (0%, 5%, 10%)
# ---------------------------------------------------------------------------

def run_slippage_stress_test(
    cc_md: CCMarketData,
    datasets: Dict[str, Dict[str, List[AssignedPosition]]],
    bh_cache: Dict[Tuple[str, str], Dict[str, Any]],
    ira_win_pol: Dict[str, Any],
    ira_sb_pol: Dict[str, Any],
    tax_win_pol: Dict[str, Any],
) -> Dict[str, Any]:
    print("\n[Audit 3] Running Slippage Stress Test (0%, 5%, 10% Bid-Ask Slippage)...")
    t0 = time.perf_counter()

    strategies: Dict[str, Optional[Dict[str, Any]]] = {
        "Buy-and-Hold": None,
        "Static 0.30D/35d (IRA)": _static_030_35d_policy(),
        "Winning IRA (low_delta_0.20)": ira_win_pol,
        "Winning IRA (strict_basis)": ira_sb_pol,
        "Winning Taxable (0% CA)": tax_win_pol,
    }

    results: Dict[str, Any] = {}
    for ds in ("broad_pullback", "exact_csp"):
        results[ds] = {}
        for sp in ("IS", "OOS"):
            results[ds][sp] = {}
            bh = bh_cache[(ds, sp)]
            for s_name, pol in strategies.items():
                results[ds][sp][s_name] = {}
                for slip in (0.0, 5.0, 10.0):
                    slip_key = f"{int(slip)}%"
                    if pol is None:
                        results[ds][sp][s_name][slip_key] = _compact_metrics(bh)
                    else:
                        m = simulate_covered_calls(
                            datasets[ds][sp], cc_md, pol, split=sp,
                            slippage_pct=slip, bh_baseline=bh,
                        )
                        results[ds][sp][s_name][slip_key] = _compact_metrics(m)

    elapsed = time.perf_counter() - t0
    print(f"  [Audit 3] Completed 60 slippage stress-test runs in {elapsed:.1f}s")
    return results


# ---------------------------------------------------------------------------
# Audit 4: Overfitting & Plateau Check (+/-0.05 Delta x +/-7 DTE)
# ---------------------------------------------------------------------------

def run_plateau_audit(
    cc_md: CCMarketData,
    datasets: Dict[str, Dict[str, List[AssignedPosition]]],
    bh_cache: Dict[Tuple[str, str], Dict[str, Any]],
    ira_win_pol: Dict[str, Any],
    ira_sb_pol: Dict[str, Any],
    tax_win_pol: Dict[str, Any],
) -> Dict[str, Any]:
    print("\n[Audit 4] Running Overfitting & Plateau Check (+/-0.05 Delta x +/-7 DTE around 0.20D/21d)...")
    t0 = time.perf_counter()

    deltas = [0.15, 0.20, 0.25]
    dtes = [14, 21, 28]

    # Reference Static 0.30D/35d AnnRet for comparison
    static_pol = _static_030_35d_policy()
    static_ref: Dict[Tuple[str, str], float] = {}
    for ds in ("broad_pullback", "exact_csp"):
        for sp in ("IS", "OOS"):
            m = simulate_covered_calls(
                datasets[ds][sp], cc_md, static_pol, split=sp, bh_baseline=bh_cache[(ds, sp)]
            )
            static_ref[(ds, sp)] = m["annualized_total_return_pct"]

    base_policies = {
        "ira_strict_basis": ira_sb_pol,
        "ira_winning_low_delta": ira_win_pol,
        "taxable_winning": tax_win_pol,
    }

    plateau_out: Dict[str, Any] = {}
    for label, base_pol in base_policies.items():
        grid_rows: List[Dict[str, Any]] = []
        for d in deltas:
            for dte in dtes:
                pol = copy.deepcopy(base_pol)
                pol["regime_params"]["RANGE_HIGH_IV"] = (d, dte)
                row: Dict[str, Any] = {
                    "delta": d,
                    "dte": dte,
                    "is_center": (d == 0.20 and dte == 21),
                }
                for ds in ("broad_pullback", "exact_csp"):
                    row[ds] = {}
                    for sp in ("IS", "OOS"):
                        m = simulate_covered_calls(
                            datasets[ds][sp], cc_md, pol, split=sp, bh_baseline=bh_cache[(ds, sp)]
                        )
                        row[ds][sp] = {
                            "ann_ret": m["annualized_total_return_pct"],
                            "alpha": m["alpha_vs_bh_pct"],
                            "opt_yield": m["option_income_yield_ann_pct"],
                            "sh_growth": m["share_count_growth_pct"],
                            "ca_rate": m["call_away_rate_pct"],
                            "max_dd": m["max_drawdown_pct"],
                            "calmar": m["calmar_ratio"],
                            "trades": m["total_cc_trades"],
                        }
                grid_rows.append(row)

        # Compute summary plateau statistics
        summary: Dict[str, Any] = {}
        for ds in ("broad_pullback", "exact_csp"):
            summary[ds] = {}
            for sp in ("IS", "OOS"):
                vals = [r[ds][sp]["ann_ret"] for r in grid_rows]
                alphas = [r[ds][sp]["alpha"] for r in grid_rows]
                center_val = next(r[ds][sp]["ann_ret"] for r in grid_rows if r["is_center"])
                center_alpha = next(r[ds][sp]["alpha"] for r in grid_rows if r["is_center"])
                neighbors_beat_static = sum(1 for v in vals if v > static_ref[(ds, sp)])
                neighbors_pos_alpha = sum(1 for a in alphas if a > 0.0)
                max_ca = max(r[ds][sp]["ca_rate"] for r in grid_rows)
                summary[ds][sp] = {
                    "center_ann_ret": center_val,
                    "center_alpha": center_alpha,
                    "grid_min_ann_ret": min(vals),
                    "grid_max_ann_ret": max(vals),
                    "grid_mean_ann_ret": round(float(np.mean(vals)), 3),
                    "grid_std_ann_ret": round(float(np.std(vals)), 3),
                    "grid_spread_ann_ret": round(max(vals) - min(vals), 3),
                    "beat_static_030_count": f"{neighbors_beat_static}/9",
                    "positive_alpha_count": f"{neighbors_pos_alpha}/9",
                    "max_call_away_rate_pct": max_ca,
                }

        plateau_out[label] = {
            "summary": summary,
            "grid": grid_rows,
        }

    elapsed = time.perf_counter() - t0
    print(f"  [Audit 4] Completed 108 plateau neighborhood runs in {elapsed:.1f}s")
    return plateau_out


# ---------------------------------------------------------------------------
# Main Runner
# ---------------------------------------------------------------------------

def main() -> None:
    t_start = time.perf_counter()
    print("=" * 72)
    print("INDEPENDENT COVERED CALL QUANTITATIVE AUDIT (verify_cc_audit.py)")
    print("=" * 72)

    ira_json = json.loads(RESULTS_IRA_PATH.read_text(encoding="utf-8"))
    tax_json = json.loads(RESULTS_TAX_PATH.read_text(encoding="utf-8"))

    ira_win_pol = _normalize_policy(ira_json["winning_ira_policy"])
    ira_sb_pol = copy.deepcopy(ira_win_pol)
    ira_sb_pol["underwater_policy"] = "strict_basis"
    ira_sb_pol["underwater_delta"] = 0.15

    tax_win_pol = _normalize_policy(tax_json["winning_taxable_policy"])

    cc_md = load_cc_market_data(force_reload=True)
    datasets = load_all_datasets(cc_md)

    bh_cache: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for ds in ("broad_pullback", "exact_csp"):
        for sp in ("IS", "OOS"):
            bh_cache[(ds, sp)] = simulate_buy_and_hold(datasets[ds][sp], cc_md, split=sp)

    audit1 = run_truncation_audit(cc_md, ira_win_pol, ira_sb_pol, tax_win_pol)
    audit2 = run_compliance_and_reproduction_audit(
        cc_md, datasets, bh_cache, ira_json, tax_json, ira_win_pol, ira_sb_pol, tax_win_pol
    )
    audit3 = run_slippage_stress_test(cc_md, datasets, bh_cache, ira_win_pol, ira_sb_pol, tax_win_pol)
    audit4 = run_plateau_audit(cc_md, datasets, bh_cache, ira_win_pol, ira_sb_pol, tax_win_pol)

    overall_pass = bool(audit1["passed"] and audit2["passed"])

    report = {
        "audit_metadata": {
            "total_runtime_seconds": round(time.perf_counter() - t_start, 2),
            "overall_passed": overall_pass,
            "truncation_cutoff": str(TRUNCATION_CUTOFF),
            "datasets": {
                ds: {sp: len(datasets[ds][sp]) for sp in ("IS", "OOS")}
                for ds in ("broad_pullback", "exact_csp")
            },
        },
        "winning_policies_audited": {
            "ira_winning_low_delta": ira_win_pol,
            "ira_strict_basis": ira_sb_pol,
            "taxable_winning": tax_win_pol,
        },
        "audit_1_zero_lookahead_truncation": audit1,
        "audit_2_compliance_and_reproduction": audit2,
        "audit_3_slippage_stress_test": audit3,
        "audit_4_overfitting_and_plateau": audit4,
    }

    AUDIT_REPORT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"\nSaved audit report -> {AUDIT_REPORT_PATH}")
    print(f"OVERALL AUDIT VERDICT: {'PASS' if overall_pass else 'FAIL'} ({report['audit_metadata']['total_runtime_seconds']}s)")

    # Print concise summary tables for verification
    print("\n--- SLIPPAGE STRESS TEST SUMMARY (AnnRet / Alpha vs B&H) ---")
    for ds in ("broad_pullback", "exact_csp"):
        print(f"\nDataset: {ds}")
        for sp in ("IS", "OOS"):
            print(f"  [{sp}]")
            for s_name, sl_dict in audit3[ds][sp].items():
                r0 = sl_dict["0%"]
                r5 = sl_dict["5%"]
                r10 = sl_dict["10%"]
                print(
                    f"    {s_name:<30} | "
                    f"0%: {r0['annualized_total_return_pct']:+7.2f}% ({r0['alpha_vs_bh_pct']:+6.2f}%) | "
                    f"5%: {r5['annualized_total_return_pct']:+7.2f}% ({r5['alpha_vs_bh_pct']:+6.2f}%) | "
                    f"10%: {r10['annualized_total_return_pct']:+7.2f}% ({r10['alpha_vs_bh_pct']:+6.2f}%) | "
                    f"CA@10%: {r10['call_away_rate_pct']:5.1f}%"
                )

    print("\n--- PLATEAU CHECK SUMMARY (3x3 Grid: Delta [0.15,0.20,0.25] x DTE [14,21,28]) ---")
    for label, p_data in audit4.items():
        print(f"\nPolicy: {label}")
        for ds in ("broad_pullback", "exact_csp"):
            for sp in ("IS", "OOS"):
                s = p_data["summary"][ds][sp]
                print(
                    f"  {ds:<14} {sp:<3} | center={s['center_ann_ret']:+7.2f}% ({s['center_alpha']:+6.2f}%) | "
                    f"range=[{s['grid_min_ann_ret']:+7.2f}%, {s['grid_max_ann_ret']:+7.2f}%] "
                    f"spread={s['grid_spread_ann_ret']:.2f}% std={s['grid_std_ann_ret']:.2f}% | "
                    f"beat_static={s['beat_static_030_count']} pos_alpha={s['positive_alpha_count']} max_CA={s['max_call_away_rate_pct']:.1f}%"
                )


if __name__ == "__main__":
    main()
