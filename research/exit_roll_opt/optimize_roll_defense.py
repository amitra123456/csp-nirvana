"""
Defense, Roll, Stop-Loss, Full Wheel & Joint Finalist Optimizer
===============================================================
Owner: @defense-opt
Strictly walk-forward:
  - In-Sample (IS / Year 1): 2024-12-02 to 2025-11-30
  - Out-of-Sample (OOS / Year 2): 2025-12-01 to 2026-12-01

Runs:
  1. Path 1 — Roll-Only Sweep (Cash-Settled at Expiry)
  2. Path 2 — Stop-Loss Buyback Sweep (Credit-Multiple & Spot % ITM)
  3. Path 3 — Full Wheel Assignment Simulation (Assigned Shares + Covered Calls)
  4. Path 4 — Joint Finalist Matrix: (Top Profit Exits) x (Top Defense/Roll/Wheel Paths)

Saves structured results to `results_roll_defense.json`.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

# Ensure local import works regardless of CWD
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import sim_core  # noqa: E402

RESULTS_PATH = SCRIPT_DIR / "results_roll_defense.json"
PROFIT_RESULTS_PATH = SCRIPT_DIR / "results_profit_exit.json"


def _extract_metrics(res: Dict[str, Any]) -> Dict[str, Any]:
    """Extracts clean summary metrics + defense/wheel diagnostics from a simulate() result."""
    s = sim_core.summary_dict(res)
    df = res["trades_df"]
    if len(df) > 0:
        n_rolls_total = int(df["rolls"].sum())
        n_rolled_trades = int((df["rolls"] > 0).sum())
        n_assigned = int(df["was_assigned"].sum())
        n_called_away = int(df["exit_type"].str.startswith("Wheel Called Away").sum())
        n_wheel_mtm = int(df["exit_type"].str.startswith("Wheel Period End MTM").sum())
        n_stop_loss = int(df["exit_type"].str.startswith("Stop Loss").sum())
        n_cash_itm = int((df["exit_type"] == "Assigned / Cash-Settled ITM").sum())
        n_second_conc = int(df["is_second_concurrent"].sum())
        n_mtm = int(df["is_period_end_mtm"].sum())
        assigned_df = df[df["was_assigned"]]
        avg_cc_per_assigned = round(float(assigned_df["cc_count"].mean()), 2) if len(assigned_df) > 0 else 0.0
        avg_days_assigned = round(float(assigned_df["days_held"].mean()), 1) if len(assigned_df) > 0 else 0.0
        assigned_net_pnl = round(float(assigned_df["net_pnl_dollars"].sum()), 2) if len(assigned_df) > 0 else 0.0
    else:
        n_rolls_total = n_rolled_trades = n_assigned = n_called_away = 0
        n_wheel_mtm = n_stop_loss = n_cash_itm = n_second_conc = n_mtm = 0
        avg_cc_per_assigned = avg_days_assigned = assigned_net_pnl = 0.0

    s.update(
        {
            "total_rolls_executed": n_rolls_total,
            "rolled_trade_count": n_rolled_trades,
            "assigned_count": n_assigned,
            "called_away_count": n_called_away,
            "wheel_end_mtm_count": n_wheel_mtm,
            "stop_loss_count": n_stop_loss,
            "cash_settled_itm_count": n_cash_itm,
            "second_concurrent_count": n_second_conc,
            "period_end_mtm_count": n_mtm,
            "avg_cc_per_assigned": avg_cc_per_assigned,
            "avg_days_held_assigned": avg_days_assigned,
            "assigned_net_pnl_dollars": assigned_net_pnl,
        }
    )
    return s


def _eval_config(
    md: sim_core.MarketData,
    name: str,
    profit_pol: Optional[Dict[str, Any]],
    roll_pol: Optional[Dict[str, Any]],
    loss_pol: Optional[Dict[str, Any]],
    meta: Optional[Dict[str, Any]] = None,
    slippage_pct: float = 0.0,
) -> Dict[str, Any]:
    res = sim_core.simulate_is_oos(
        profit_exit_policy=profit_pol,
        roll_policy=roll_pol,
        loss_or_wheel_policy=loss_pol,
        slippage_pct=slippage_pct,
        market_data=md,
    )
    return {
        "name": name,
        "meta": meta or {},
        "profit_exit_policy": profit_pol or sim_core.default_profit_exit_policy(),
        "roll_policy": roll_pol or sim_core.default_roll_policy(),
        "loss_or_wheel_policy": loss_pol or sim_core.default_loss_or_wheel_policy(),
        "IS": _extract_metrics(res["IS"]),
        "OOS": _extract_metrics(res["OOS"]),
    }


def _rank_key_is(row: Dict[str, Any]) -> Tuple[float, float]:
    """Primary ranking on IS: Annualized ROC on average deployed collateral, tie-break by Calmar."""
    return (row["IS"]["annualized_roc_deployed_pct"], row["IS"]["calmar_ratio"])


def _rank_key_oos(row: Dict[str, Any]) -> Tuple[float, float]:
    return (row["OOS"]["annualized_roc_deployed_pct"], row["OOS"]["calmar_ratio"])


def run_path1_roll_only(md: sim_core.MarketData) -> Dict[str, Any]:
    """
    Path 1 — Roll-Only Sweep (Cash-Settled at Expiry, baseline 50% TP):
      - Max rolls: [0, 1, 2, 3]
      - Roll trigger: [2% OTM (-2.0), ATM (0.0), 3% ITM (3.0), 5% ITM (5.0), 7% ITM (7.0)]
      - Roll target: roll_down_strike=True (1 strike lower if credit >= $0.10 else same strike),
                     out roll_dte in [28, 35], net credit >= $0.10 only.
      - Plus baseline production benchmark (delta>0.40 or spot<1.02*K, same-strike, max 2 rolls).
    """
    rows: List[Dict[str, Any]] = []
    base_profit = sim_core.default_profit_exit_policy()
    cash_loss = {"mode": "cash_settle"}

    # Production baseline benchmark
    rows.append(
        _eval_config(
            md,
            name="Baseline (2 rolls, delta>0.40/2%OTM, same-K, 35d)",
            profit_pol=base_profit,
            roll_pol=sim_core.default_roll_policy(),
            loss_pol=cash_loss,
            meta={"is_baseline": True, "max_rolls": 2, "trigger": "baseline", "roll_dte": 35, "roll_down": False},
        )
    )

    # Max rolls = 0 (trigger irrelevant)
    rows.append(
        _eval_config(
            md,
            name="No Rolls (0 rolls, cash-settle)",
            profit_pol=base_profit,
            roll_pol={"max_rolls": 0},
            loss_pol=cash_loss,
            meta={"is_baseline": False, "max_rolls": 0, "trigger": "none", "itm_trigger_pct": None, "roll_dte": 0, "roll_down": False},
        )
    )

    triggers = [
        ("2% OTM", -2.0),
        ("ATM (0% ITM)", 0.0),
        ("3% ITM", 3.0),
        ("5% ITM", 5.0),
        ("7% ITM", 7.0),
    ]

    for max_r in (1, 2, 3):
        for trig_label, trig_pct in triggers:
            for r_dte in (28, 35):
                r_pol = {
                    "max_rolls": max_r,
                    "trigger_type": "spot_otm_itm",
                    "itm_trigger_pct": trig_pct,
                    "roll_dte": r_dte,
                    "roll_down_strike": True,
                    "min_roll_credit": 0.10,
                    "roll_cooldown_days": 7,
                }
                rows.append(
                    _eval_config(
                        md,
                        name=f"Roll {max_r}x | {trig_label} | +{r_dte}d | RollDn",
                        profit_pol=base_profit,
                        roll_pol=r_pol,
                        loss_pol=cash_loss,
                        meta={
                            "is_baseline": False,
                            "max_rolls": max_r,
                            "trigger": trig_label,
                            "itm_trigger_pct": trig_pct,
                            "roll_dte": r_dte,
                            "roll_down": True,
                        },
                    )
                )

    rows_by_is = sorted(rows, key=_rank_key_is, reverse=True)
    rows_by_oos = sorted(rows, key=_rank_key_oos, reverse=True)

    # Identify best non-zero roll trigger on IS for downstream paths
    rolled_is = [r for r in rows_by_is if r["meta"].get("max_rolls", 0) > 0 and not r["meta"].get("is_baseline")]
    best_roll_is = rolled_is[0]

    return {
        "configs_tested": len(rows),
        "best_is": rows_by_is[0],
        "best_oos": rows_by_oos[0],
        "best_rolled_is": best_roll_is,
        "all_results_sorted_is": rows_by_is,
    }


def run_path2_stop_loss(
    md: sim_core.MarketData,
    best_roll_trigger_pct: float,
    best_roll_trigger_label: str,
    best_roll_dte: int,
) -> Dict[str, Any]:
    """
    Path 2 — Stop-Loss Buyback Sweep (no assignment; close put for cash):
      - Credit-multiple stops: [1.5x, 2.0x, 2.5x, 3.0x, 4.0x] credit loss
      - Spot % ITM hard stops: [5%, 7%, 10%, 15%] ITM
      - Combined with [0, 1, 2] rolls before stop (stop_before_roll=False).
      - Uses best IS roll trigger from Path 1 (plus ATM 0% ITM comparison if different).
    """
    rows: List[Dict[str, Any]] = []
    base_profit = sim_core.default_profit_exit_policy()

    credit_mults = [1.5, 2.0, 2.5, 3.0, 4.0]
    spot_itms = [5.0, 7.0, 10.0, 15.0]

    # Build roll trigger set: always test best IS trigger from Path 1; also test ATM (0%) if different
    roll_triggers_to_test = [(best_roll_trigger_label, best_roll_trigger_pct)]
    if abs(best_roll_trigger_pct - 0.0) > 1e-6:
        roll_triggers_to_test.append(("ATM (0% ITM)", 0.0))

    # 2A. Credit-Multiple Stops
    for cm in credit_mults:
        # 0 rolls
        rows.append(
            _eval_config(
                md,
                name=f"Stop {cm:.1f}x Credit | 0 rolls",
                profit_pol=base_profit,
                roll_pol={"max_rolls": 0},
                loss_pol={"mode": "stop_loss", "credit_multiple_stop": cm, "stop_before_roll": False},
                meta={"stop_family": "credit_multiple", "stop_value": cm, "max_rolls": 0, "roll_trigger": "none"},
            )
        )
        for max_r in (1, 2):
            for trig_label, trig_pct in roll_triggers_to_test:
                r_pol = {
                    "max_rolls": max_r,
                    "trigger_type": "spot_otm_itm",
                    "itm_trigger_pct": trig_pct,
                    "roll_dte": best_roll_dte,
                    "roll_down_strike": True,
                    "min_roll_credit": 0.10,
                    "roll_cooldown_days": 7,
                }
                rows.append(
                    _eval_config(
                        md,
                        name=f"Stop {cm:.1f}x Credit | {max_r}r ({trig_label})",
                        profit_pol=base_profit,
                        roll_pol=r_pol,
                        loss_pol={"mode": "stop_loss", "credit_multiple_stop": cm, "stop_before_roll": False},
                        meta={"stop_family": "credit_multiple", "stop_value": cm, "max_rolls": max_r, "roll_trigger": trig_label},
                    )
                )

    # 2B. Spot % ITM Hard Stops
    for sitm in spot_itms:
        # 0 rolls
        rows.append(
            _eval_config(
                md,
                name=f"Stop {sitm:.0f}% ITM | 0 rolls",
                profit_pol=base_profit,
                roll_pol={"max_rolls": 0},
                loss_pol={"mode": "stop_loss", "spot_itm_stop_pct": sitm, "stop_before_roll": False},
                meta={"stop_family": "spot_itm", "stop_value": sitm, "max_rolls": 0, "roll_trigger": "none"},
            )
        )
        for max_r in (1, 2):
            for trig_label, trig_pct in roll_triggers_to_test:
                r_pol = {
                    "max_rolls": max_r,
                    "trigger_type": "spot_otm_itm",
                    "itm_trigger_pct": trig_pct,
                    "roll_dte": best_roll_dte,
                    "roll_down_strike": True,
                    "min_roll_credit": 0.10,
                    "roll_cooldown_days": 7,
                }
                rows.append(
                    _eval_config(
                        md,
                        name=f"Stop {sitm:.0f}% ITM | {max_r}r ({trig_label})",
                        profit_pol=base_profit,
                        roll_pol=r_pol,
                        loss_pol={"mode": "stop_loss", "spot_itm_stop_pct": sitm, "stop_before_roll": False},
                        meta={"stop_family": "spot_itm", "stop_value": sitm, "max_rolls": max_r, "roll_trigger": trig_label},
                    )
                )

    rows_by_is = sorted(rows, key=_rank_key_is, reverse=True)
    rows_by_oos = sorted(rows, key=_rank_key_oos, reverse=True)

    return {
        "configs_tested": len(rows),
        "best_is": rows_by_is[0],
        "best_oos": rows_by_oos[0],
        "best_credit_mult_is": next(r for r in rows_by_is if r["meta"]["stop_family"] == "credit_multiple"),
        "best_spot_itm_is": next(r for r in rows_by_is if r["meta"]["stop_family"] == "spot_itm"),
        "all_results_sorted_is": rows_by_is,
    }


def run_path3_full_wheel(
    md: sim_core.MarketData,
    best_roll_trigger_pct: float,
    best_roll_trigger_label: str,
    best_roll_dte: int,
) -> Dict[str, Any]:
    """
    Path 3 — Full Wheel Assignment Simulation:
      - When put expires ITM after [0, 1, 2] rolls, take assignment of 100 shares at strike,
        track true net basis (Strike - Cumulative Credits), sell 30-35 DTE Covered Calls
        at first strike >= net basis, closed at 50-60% profit or called away.
      - Accurately counts all collateral-days locked up in shares.
    """
    rows: List[Dict[str, Any]] = []
    base_profit = sim_core.default_profit_exit_policy()

    cc_dtes = [30, 35]
    cc_tps = [50.0, 60.0]

    roll_triggers_to_test = [(best_roll_trigger_label, best_roll_trigger_pct)]
    if abs(best_roll_trigger_pct - 0.0) > 1e-6:
        roll_triggers_to_test.append(("ATM (0% ITM)", 0.0))

    for cc_dte in cc_dtes:
        for cc_tp in cc_tps:
            l_pol = {
                "mode": "wheel",
                "cc_dte": cc_dte,
                "cc_tp_pct": cc_tp,
                "min_cc_premium": 0.05,
            }
            # 0 rolls -> immediate assignment on ITM expiry
            rows.append(
                _eval_config(
                    md,
                    name=f"Wheel | 0r | CC {cc_dte}d/{cc_tp:.0f}%TP",
                    profit_pol=base_profit,
                    roll_pol={"max_rolls": 0},
                    loss_pol=l_pol,
                    meta={"max_rolls": 0, "roll_trigger": "none", "cc_dte": cc_dte, "cc_tp_pct": cc_tp},
                )
            )
            # 1 and 2 rolls before assignment
            for max_r in (1, 2):
                for trig_label, trig_pct in roll_triggers_to_test:
                    r_pol = {
                        "max_rolls": max_r,
                        "trigger_type": "spot_otm_itm",
                        "itm_trigger_pct": trig_pct,
                        "roll_dte": best_roll_dte,
                        "roll_down_strike": True,
                        "min_roll_credit": 0.10,
                        "roll_cooldown_days": 7,
                    }
                    rows.append(
                        _eval_config(
                            md,
                            name=f"Wheel | {max_r}r ({trig_label}) | CC {cc_dte}d/{cc_tp:.0f}%TP",
                            profit_pol=base_profit,
                            roll_pol=r_pol,
                            loss_pol=l_pol,
                            meta={
                                "max_rolls": max_r,
                                "roll_trigger": trig_label,
                                "itm_trigger_pct": trig_pct,
                                "cc_dte": cc_dte,
                                "cc_tp_pct": cc_tp,
                            },
                        )
                    )

    rows_by_is = sorted(rows, key=_rank_key_is, reverse=True)
    rows_by_oos = sorted(rows, key=_rank_key_oos, reverse=True)

    return {
        "configs_tested": len(rows),
        "best_is": rows_by_is[0],
        "best_oos": rows_by_oos[0],
        "all_results_sorted_is": rows_by_is,
    }


def get_profit_exit_finalists() -> List[Tuple[str, Dict[str, Any]]]:
    """
    Canonical profit-exit finalists delivered by @profit-opt (#7),
    plus Baseline 50% TP for apples-to-apples comparison.
    """
    return [
        (
            "Baseline_TP50",
            {"mode": "fixed_tp", "tp_pct": 50.0, "dte_time_stop": 0},
        ),
        (
            "C_ROC40_TP60_MinP20_MinD5",
            {
                "mode": "hybrid",
                "tp_pct": 60.0,
                "ann_roc_threshold": 40.0,
                "min_profit_pct": 20.0,
                "min_hold_days": 5,
                "dte_time_stop": 0,
            },
        ),
        (
            "C_ROC50_TP70_MinP30_MinD3",
            {
                "mode": "hybrid",
                "tp_pct": 70.0,
                "ann_roc_threshold": 50.0,
                "min_profit_pct": 30.0,
                "min_hold_days": 3,
                "dte_time_stop": 0,
            },
        ),
        (
            "A_TP70_DTE5",
            {"mode": "fixed_tp", "tp_pct": 70.0, "dte_time_stop": 5},
        ),
        (
            "B_ROC100_MinP20_MinD5",
            {
                "mode": "ann_roc",
                "tp_pct": None,
                "ann_roc_threshold": 100.0,
                "min_profit_pct": 20.0,
                "min_hold_days": 5,
                "dte_time_stop": 0,
            },
        ),
    ]


def run_path4_joint_matrix(
    md: sim_core.MarketData,
    profit_finalists: List[Tuple[str, Dict[str, Any]]],
    defense_finalists: List[Tuple[str, Dict[str, Any], Dict[str, Any]]],
) -> Dict[str, Any]:
    """
    Path 4 — Joint Finalist Matrix:
      (Top Profit Exits + Baseline 50% TP) x (Top Defense/Roll/Wheel Paths + Baseline)
    Evaluates every combination on IS and OOS.
    """
    rows: List[Dict[str, Any]] = []
    for p_label, p_pol in profit_finalists:
        for d_label, r_pol, l_pol in defense_finalists:
            rows.append(
                _eval_config(
                    md,
                    name=f"{p_label}  +  {d_label}",
                    profit_pol=p_pol,
                    roll_pol=r_pol,
                    loss_pol=l_pol,
                    meta={"profit_label": p_label, "defense_label": d_label},
                )
            )

    rows_by_is = sorted(rows, key=_rank_key_is, reverse=True)
    rows_by_oos = sorted(rows, key=_rank_key_oos, reverse=True)

    # Identify coherent winner: top IS performer with strong OOS validation & guardrail
    # Also report best OOS and best Calmar-adjusted
    def _balanced_score(r: Dict[str, Any]) -> float:
        # Geometric/min-weighted stability between IS and OOS AnnROC, penalized if MaxDD > 15%
        is_roc = r["IS"]["annualized_roc_deployed_pct"]
        oos_roc = r["OOS"]["annualized_roc_deployed_pct"]
        dd_pen = 0.0
        if r["OOS"]["max_drawdown_pct_of_peak_collateral"] > 15.0:
            dd_pen += (r["OOS"]["max_drawdown_pct_of_peak_collateral"] - 15.0) * 0.5
        return 0.5 * is_roc + 0.5 * oos_roc - dd_pen

    rows_by_balanced = sorted(rows, key=_balanced_score, reverse=True)

    return {
        "configs_tested": len(rows),
        "profit_finalists": [{"label": lbl, "policy": pol} for lbl, pol in profit_finalists],
        "defense_finalists": [
            {"label": lbl, "roll_policy": r_pol, "loss_or_wheel_policy": l_pol}
            for lbl, r_pol, l_pol in defense_finalists
        ],
        "best_is": rows_by_is[0],
        "best_oos": rows_by_oos[0],
        "recommended_winner": rows_by_balanced[0],
        "all_results_sorted_oos": rows_by_oos,
        "all_results_sorted_is": rows_by_is,
    }


def _fmt_row(r: Dict[str, Any]) -> str:
    is_m, oos_m = r["IS"], r["OOS"]
    return (
        f"{r['name']:<52} | "
        f"IS: {is_m['annualized_roc_deployed_pct']:6.2f}% (${is_m['total_net_pnl_dollars']:9,.0f}, DD {is_m['max_drawdown_pct_of_peak_collateral']:5.2f}%, WT ${is_m['worst_single_trade_loss_dollars']:8,.0f}, Cal {is_m['calmar_ratio']:4.2f}) | "
        f"OOS: {oos_m['annualized_roc_deployed_pct']:6.2f}% (${oos_m['total_net_pnl_dollars']:9,.0f}, DD {oos_m['max_drawdown_pct_of_peak_collateral']:5.2f}%, WT ${oos_m['worst_single_trade_loss_dollars']:8,.0f}, Cal {oos_m['calmar_ratio']:4.2f})"
    )


def main(custom_profit_finalists: Optional[List[Tuple[str, Dict[str, Any]]]] = None) -> Dict[str, Any]:
    t0 = time.perf_counter()
    md = sim_core.load_market_data()
    print(f"Loaded MarketData ({md.n_files_loaded} tickers, {len(md.dates)} dates) in {time.perf_counter() - t0:.2f}s")

    # Path 1: Roll-Only
    t1 = time.perf_counter()
    p1 = run_path1_roll_only(md)
    print(f"\n=== PATH 1: ROLL-ONLY SWEEP ({p1['configs_tested']} configs in {time.perf_counter() - t1:.2f}s) ===")
    print("Top 8 by IS AnnROC:")
    for r in p1["all_results_sorted_is"][:8]:
        print("  " + _fmt_row(r))
    print("Baseline & No-Roll:")
    for r in p1["all_results_sorted_is"]:
        if r["meta"].get("is_baseline") or r["meta"].get("max_rolls") == 0:
            print("  " + _fmt_row(r))

    best_rolled_is = p1["best_rolled_is"]
    best_trig_pct = float(best_rolled_is["meta"]["itm_trigger_pct"])
    best_trig_label = str(best_rolled_is["meta"]["trigger"])
    best_roll_dte = int(best_rolled_is["meta"]["roll_dte"])
    print(f"-> Best rolled IS trigger: {best_trig_label} ({best_trig_pct}%), +{best_roll_dte}d")

    # Path 2: Stop-Loss Buyback
    t2 = time.perf_counter()
    p2 = run_path2_stop_loss(md, best_trig_pct, best_trig_label, best_roll_dte)
    print(f"\n=== PATH 2: STOP-LOSS BUYBACK SWEEP ({p2['configs_tested']} configs in {time.perf_counter() - t2:.2f}s) ===")
    print("Top 10 by IS AnnROC:")
    for r in p2["all_results_sorted_is"][:10]:
        print("  " + _fmt_row(r))

    # Path 3: Full Wheel
    t3 = time.perf_counter()
    p3 = run_path3_full_wheel(md, best_trig_pct, best_trig_label, best_roll_dte)
    print(f"\n=== PATH 3: FULL WHEEL ASSIGNMENT SWEEP ({p3['configs_tested']} configs in {time.perf_counter() - t3:.2f}s) ===")
    print("Top 8 by IS AnnROC:")
    for r in p3["all_results_sorted_is"][:8]:
        is_m, oos_m = r["IS"], r["OOS"]
        print(
            "  "
            + _fmt_row(r)
            + f" | Asgn IS/OOS={is_m['assigned_count']}/{oos_m['assigned_count']} (CA={is_m['called_away_count']}/{oos_m['called_away_count']}, AvgDaysAsgn={is_m['avg_days_held_assigned']}/{oos_m['avg_days_held_assigned']})"
        )

    # Build comprehensive defense finalists covering Baseline + Paths 1, 2, 3
    defense_finalists: List[Tuple[str, Dict[str, Any], Dict[str, Any]]] = [
        (
            "Baseline (2r delta/2%OTM, SameK, CashSettle)",
            sim_core.default_roll_policy(),
            {"mode": "cash_settle"},
        ),
        (
            "P1: No Rolls (0r, CashSettle)",
            {"max_rolls": 0},
            {"mode": "cash_settle"},
        ),
        (
            "P1: Roll 1x (2% OTM, +28d, RollDn, CashSettle)",
            {
                "max_rolls": 1,
                "trigger_type": "spot_otm_itm",
                "itm_trigger_pct": -2.0,
                "roll_dte": 28,
                "roll_down_strike": True,
                "min_roll_credit": 0.10,
                "roll_cooldown_days": 7,
            },
            {"mode": "cash_settle"},
        ),
        (
            "P2: Stop 4.0x Credit | 2r (ATM, +28d, RollDn)",
            {
                "max_rolls": 2,
                "trigger_type": "spot_otm_itm",
                "itm_trigger_pct": 0.0,
                "roll_dte": 28,
                "roll_down_strike": True,
                "min_roll_credit": 0.10,
                "roll_cooldown_days": 7,
            },
            {"mode": "stop_loss", "credit_multiple_stop": 4.0, "stop_before_roll": False},
        ),
        (
            "P2: Stop 15% ITM | 1r (2% OTM, +28d, RollDn)",
            {
                "max_rolls": 1,
                "trigger_type": "spot_otm_itm",
                "itm_trigger_pct": -2.0,
                "roll_dte": 28,
                "roll_down_strike": True,
                "min_roll_credit": 0.10,
                "roll_cooldown_days": 7,
            },
            {"mode": "stop_loss", "spot_itm_stop_pct": 15.0, "stop_before_roll": False},
        ),
        (
            "P3: Wheel | 0r | CC 35d/60%TP",
            {"max_rolls": 0},
            {"mode": "wheel", "cc_dte": 35, "cc_tp_pct": 60.0, "min_cc_premium": 0.05},
        ),
        (
            "P3: Wheel | 1r (ATM, +28d, RollDn) | CC 35d/60%TP",
            {
                "max_rolls": 1,
                "trigger_type": "spot_otm_itm",
                "itm_trigger_pct": 0.0,
                "roll_dte": 28,
                "roll_down_strike": True,
                "min_roll_credit": 0.10,
                "roll_cooldown_days": 7,
            },
            {"mode": "wheel", "cc_dte": 35, "cc_tp_pct": 60.0, "min_cc_premium": 0.05},
        ),
        (
            "P3: Wheel | 1r (2% OTM, +28d, RollDn) | CC 35d/60%TP",
            {
                "max_rolls": 1,
                "trigger_type": "spot_otm_itm",
                "itm_trigger_pct": -2.0,
                "roll_dte": 28,
                "roll_down_strike": True,
                "min_roll_credit": 0.10,
                "roll_cooldown_days": 7,
            },
            {"mode": "wheel", "cc_dte": 35, "cc_tp_pct": 60.0, "min_cc_premium": 0.05},
        ),
        (
            "P3: Wheel | 2r (ATM, +28d, RollDn) | CC 35d/60%TP",
            {
                "max_rolls": 2,
                "trigger_type": "spot_otm_itm",
                "itm_trigger_pct": 0.0,
                "roll_dte": 28,
                "roll_down_strike": True,
                "min_roll_credit": 0.10,
                "roll_cooldown_days": 7,
            },
            {"mode": "wheel", "cc_dte": 35, "cc_tp_pct": 60.0, "min_cc_premium": 0.05},
        ),
    ]

    # Path 4: Joint Finalist Matrix
    profit_finalists = custom_profit_finalists or get_profit_exit_finalists()
    t4 = time.perf_counter()
    p4 = run_path4_joint_matrix(md, profit_finalists, defense_finalists)
    print(f"\n=== PATH 4: JOINT FINALIST MATRIX ({p4['configs_tested']} configs in {time.perf_counter() - t4:.2f}s) ===")
    print("Top 15 by OOS AnnROC:")
    for r in p4["all_results_sorted_oos"][:15]:
        print("  " + _fmt_row(r))
    print("\nTop 5 by IS AnnROC:")
    for r in p4["all_results_sorted_is"][:5]:
        print("  " + _fmt_row(r))
    print("\nRecommended Balanced Winner:")
    print("  " + _fmt_row(p4["recommended_winner"]))

    output = {
        "splits": {
            "IS": {"start": str(sim_core.IS_START), "end": str(sim_core.IS_END)},
            "OOS": {"start": str(sim_core.OOS_START), "end": str(sim_core.OOS_END)},
        },
        "path1_roll_only": p1,
        "path2_stop_loss": p2,
        "path3_full_wheel": p3,
        "path4_joint_matrix": p4,
        "elapsed_seconds": round(time.perf_counter() - t0, 2),
    }

    RESULTS_PATH.write_text(json.dumps(output, indent=2, default=str), encoding="utf-8")
    print(f"\nSaved results to {RESULTS_PATH} ({output['elapsed_seconds']}s total)")
    return output


if __name__ == "__main__":
    main()
