"""
Path 1 — IRA Account Covered Call Optimization (optimize_ira_cc.py)
===================================================================
Optimizes tax-free Covered Calls + automatic credit reinvestment into shares
strictly on In-Sample (IS Year 1: 2024-12-02..2025-11-30) and validates
untouched on Out-of-Sample (OOS Year 2: 2025-12-01..2026-12-01) across BOTH:
  - `broad_pullback` (primary high-N regime calibration: IS n=404, OOS n=502)
  - `exact_csp` (live-pipeline validation: IS n=18, OOS n=44)

Stages:
1. Static Baselines & Uniform Grid Sweep:
   - Buy-and-Hold Assigned Shares
   - Static 0.30D / 35 DTE / 60% TP (strict_basis)
   - Uniform (Delta in [0.10..0.40]) x (DTE in [7,14,21,30,35,45]) x (TP in [50,60,70,80,Expiry])
2. Per-Regime Optimization (6 Causal Regimes) on IS broad_pullback:
   - Sweep each regime independently across (Delta [incl. PAUSE], DTE) at TP in [50%, 60%, Expiry]
     to avoid missing early-TP alpha (e.g. 50% TP vs Expiry).
   - Coordinate-ascent refinement (2 passes) on IS broad_pullback for the winning TP.
   - Assemble unified 6-regime IRA policy and validate untouched on OOS & exact_csp.
3. 3 Underwater Policies Head-to-Head (+ Breakout Pause & Call-Away Recycling):
   - (a) `strict_basis` (Strike >= Net Basis)
   - (b) `low_delta_below_basis` (0.10-0.20D below basis)
   - (c) `bull_pause` (pause CCs during BULL / strong breakouts when underwater)
   - Evaluated cleanly on BOTH the active 6-Regime winner AND the Static 0.30D/35d/60%TP baseline.
   - Plus `strong_breakout_override="pause"` and `call_away_policy` comparison.
4. Full IS vs OOS Comparison Tables & Structured JSON Output (`results_ira_cc.json`).
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from cc_sim_core import (  # noqa: E402
    REGIMES,
    CCMarketData,
    AssignedPosition,
    default_ira_policy,
    default_regime_params,
    load_all_datasets,
    load_cc_market_data,
    simulate_buy_and_hold,
    simulate_covered_calls,
)

# ---------------------------------------------------------------------------
# Search Grids
# ---------------------------------------------------------------------------

UNIFORM_DELTAS: Tuple[float, ...] = (0.10, 0.15, 0.20, 0.25, 0.30, 0.35, 0.40)
DTE_GRID: Tuple[int, ...] = (7, 14, 21, 30, 35, 45)
TP_GRID: Tuple[Optional[float], ...] = (50.0, 60.0, 70.0, 80.0, None)  # None = Hold to Expiry
STAGE2_TP_CANDIDATES: Tuple[Optional[float], ...] = (50.0, 60.0)
UNDERWATER_DELTAS: Tuple[float, ...] = (0.10, 0.15, 0.20)

SUMMARY_KEYS = (
    "position_count",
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
    "total_net_pnl_dollars",
    "total_option_pnl_dollars",
)


def _compact_metrics(res: Dict[str, Any]) -> Dict[str, Any]:
    out = {k: res[k] for k in SUMMARY_KEYS if k in res}
    if "per_regime_stats" in res:
        out["per_regime_stats"] = res["per_regime_stats"]
    return out


def _eval_all_splits(
    policy: Dict[str, Any],
    datasets: Dict[str, Dict[str, List[AssignedPosition]]],
    bh_cache: Dict[str, Dict[str, Dict[str, Any]]],
    cc_md: CCMarketData,
) -> Dict[str, Dict[str, Any]]:
    """Evaluates an IRA policy on both datasets (broad_pullback & exact_csp) and both splits (IS & OOS)."""
    out: Dict[str, Dict[str, Any]] = {}
    for ds_name in ("broad_pullback", "exact_csp"):
        out[ds_name] = {}
        for split in ("IS", "OOS"):
            res = simulate_covered_calls(
                datasets[ds_name][split],
                cc_md,
                policy=policy,
                split=split,
                slippage_pct=0.0,
                bh_baseline=bh_cache[ds_name][split],
            )
            out[ds_name][split] = _compact_metrics(res)
    return out


def _serialize_policy(policy: Dict[str, Any]) -> Dict[str, Any]:
    """Converts tuples to JSON-friendly lists while preserving exact values."""
    ser = dict(policy)
    if "regime_params" in ser and ser["regime_params"] is not None:
        ser["regime_params"] = {
            r: [v[0], v[1]] if v is not None else [None, 30]
            for r, v in ser["regime_params"].items()
        }
    if isinstance(ser.get("strong_breakout_override"), tuple):
        ser["strong_breakout_override"] = list(ser["strong_breakout_override"])
    return ser


def _fmt_tp(tp: Optional[float]) -> str:
    return "Expiry" if tp is None else f"{int(tp)}%"


def _print_comparison_table(title: str, rows: List[Tuple[str, Dict[str, Dict[str, Any]]]]) -> None:
    print(f"\n{'=' * 116}")
    print(f"  {title}")
    print(f"{'=' * 116}")
    for ds_name in ("broad_pullback", "exact_csp"):
        print(f"\n  Dataset: {ds_name}")
        hdr = (
            f"  {'Strategy':<38} | {'Split':<3} | {'AnnRet':>8} | {'Alpha':>8} | "
            f"{'ShGrw':>7} | {'OptYld':>7} | {'CA%':>6} | {'MaxDD':>7} | {'Calmar':>6} | {'Trades':>6}"
        )
        print(hdr)
        print("  " + "-" * (len(hdr) - 2))
        for label, eval_dict in rows:
            for split in ("IS", "OOS"):
                m = eval_dict[ds_name][split]
                print(
                    f"  {label if split == 'IS' else '':<38} | {split:<3} | "
                    f"{m['annualized_total_return_pct']:+7.2f}% | "
                    f"{m['alpha_vs_bh_pct']:+7.2f}% | "
                    f"{m['share_count_growth_pct']:+6.2f}% | "
                    f"{m['option_income_yield_ann_pct']:+6.2f}% | "
                    f"{m['call_away_rate_pct']:5.1f}% | "
                    f"{m['max_drawdown_pct']:6.2f}% | "
                    f"{m['calmar_ratio']:6.2f} | "
                    f"{m['total_cc_trades']:6d}"
                )


def main() -> None:
    t_start = time.perf_counter()
    print("Loading CCMarketData and dual assignment datasets...")
    cc_md = load_cc_market_data()
    datasets = load_all_datasets(cc_md)

    # Precompute Buy-and-Hold baselines for all 4 (dataset, split) pairs
    bh_cache: Dict[str, Dict[str, Dict[str, Any]]] = {"broad_pullback": {}, "exact_csp": {}}
    for ds_name in ("broad_pullback", "exact_csp"):
        for split in ("IS", "OOS"):
            bh_cache[ds_name][split] = simulate_buy_and_hold(
                datasets[ds_name][split], cc_md, split=split
            )

    bp_is = datasets["broad_pullback"]["IS"]
    bh_bp_is = bh_cache["broad_pullback"]["IS"]

    print(
        f"Loaded in {time.perf_counter() - t_start:.2f}s | "
        f"broad_pullback IS={len(bp_is)}, OOS={len(datasets['broad_pullback']['OOS'])} | "
        f"exact_csp IS={len(datasets['exact_csp']['IS'])}, OOS={len(datasets['exact_csp']['OOS'])}"
    )

    # =======================================================================
    # STAGE 1: Static Baselines & Uniform Grid Sweep (IS broad_pullback)
    # =======================================================================
    t1 = time.perf_counter()
    print("\n[Stage 1] Running Static Baselines & 210-config Uniform Grid Sweep on IS broad_pullback...")

    static_baseline_policy = default_ira_policy()
    static_baseline_policy.update(
        {
            "regime_params": default_regime_params(0.30, 35),
            "tp_pct": 60.0,
            "underwater_policy": "strict_basis",
            "strong_breakout_override": None,
            "call_away_policy": "reenter_stock",
            "reinvest_income": True,
        }
    )
    static_baseline_eval = _eval_all_splits(static_baseline_policy, datasets, bh_cache, cc_md)

    uniform_sweep: List[Dict[str, Any]] = []
    for delta in UNIFORM_DELTAS:
        for dte in DTE_GRID:
            for tp in TP_GRID:
                pol = default_ira_policy()
                pol.update(
                    {
                        "regime_params": default_regime_params(delta, dte),
                        "tp_pct": tp,
                        "underwater_policy": "strict_basis",
                        "strong_breakout_override": None,
                        "call_away_policy": "reenter_stock",
                        "reinvest_income": True,
                    }
                )
                res = simulate_covered_calls(
                    bp_is, cc_md, policy=pol, split="IS", slippage_pct=0.0, bh_baseline=bh_bp_is
                )
                uniform_sweep.append(
                    {
                        "delta": delta,
                        "dte": dte,
                        "tp_pct": tp,
                        "tp_label": _fmt_tp(tp),
                        "annualized_total_return_pct": res["annualized_total_return_pct"],
                        "alpha_vs_bh_pct": res["alpha_vs_bh_pct"],
                        "share_count_growth_pct": res["share_count_growth_pct"],
                        "option_income_yield_ann_pct": res["option_income_yield_ann_pct"],
                        "call_away_rate_pct": res["call_away_rate_pct"],
                        "max_drawdown_pct": res["max_drawdown_pct"],
                        "calmar_ratio": res["calmar_ratio"],
                        "total_cc_trades": res["total_cc_trades"],
                    }
                )

    uniform_sweep.sort(key=lambda x: x["annualized_total_return_pct"], reverse=True)
    best_uniform = uniform_sweep[0]
    best_uniform_policy = default_ira_policy()
    best_uniform_policy.update(
        {
            "regime_params": default_regime_params(best_uniform["delta"], best_uniform["dte"]),
            "tp_pct": best_uniform["tp_pct"],
            "underwater_policy": "strict_basis",
            "strong_breakout_override": None,
            "call_away_policy": "reenter_stock",
            "reinvest_income": True,
        }
    )
    best_uniform_eval = _eval_all_splits(best_uniform_policy, datasets, bh_cache, cc_md)

    print(f"  Stage 1 done in {time.perf_counter() - t1:.1f}s. Top 10 Uniform configs on IS broad_pullback:")
    for i, r in enumerate(uniform_sweep[:10], 1):
        print(
            f"    #{i:2d}: {r['delta']:.2f}D / {r['dte']:2d}d / TP={r['tp_label']:<6} | "
            f"AnnRet={r['annualized_total_return_pct']:+6.2f}% (Alpha={r['alpha_vs_bh_pct']:+6.2f}%) | "
            f"ShGrw={r['share_count_growth_pct']:+5.2f}% | OptYld={r['option_income_yield_ann_pct']:+5.2f}% | "
            f"CA={r['call_away_rate_pct']:4.1f}% | DD={r['max_drawdown_pct']:5.2f}% | Calmar={r['calmar_ratio']:.2f}"
        )

    # =======================================================================
    # STAGE 2: Per-Regime Optimization (6 Causal Regimes on IS broad_pullback)
    # =======================================================================
    t2 = time.perf_counter()
    print("\n[Stage 2] Per-Regime Optimization (6 Regimes) on IS broad_pullback (testing TP=50% & TP=60%)...")

    # Run isolated per-regime sweeps for both TP=50% and TP=60% on IS broad_pullback
    isolated_by_tp: Dict[str, Dict[str, Any]] = {}
    best_stage2_tp: Optional[float] = 50.0
    best_stage2_isolated_score = -1e9
    best_isolated_winners: Dict[str, Tuple[Optional[float], int]] = {}

    for cand_tp in STAGE2_TP_CANDIDATES:
        tp_key = _fmt_tp(cand_tp)
        reg_summary: Dict[str, Any] = {}
        iso_winners: Dict[str, Tuple[Optional[float], int]] = {}
        print(f"\n  --- Isolated 6-Regime Sweep at TP={tp_key} (strict_basis) ---")

        for reg in REGIMES:
            reg_rows: List[Dict[str, Any]] = []
            # PAUSE baseline (0 alpha vs B&H)
            pause_row = {
                "delta": None,
                "dte": 30,
                "label": "PAUSE",
                "annualized_total_return_pct": bh_bp_is["annualized_total_return_pct"],
                "alpha_vs_bh_pct": 0.0,
                "share_count_growth_pct": 0.0,
                "option_income_yield_ann_pct": 0.0,
                "call_away_rate_pct": 0.0,
                "max_drawdown_pct": bh_bp_is["max_drawdown_pct"],
                "calmar_ratio": bh_bp_is["calmar_ratio"],
                "total_cc_trades": 0,
            }

            active_rows: List[Dict[str, Any]] = []
            for delta in UNIFORM_DELTAS:
                for dte in DTE_GRID:
                    rp = {r: (None, 30) for r in REGIMES}
                    rp[reg] = (delta, dte)
                    pol = default_ira_policy()
                    pol.update(
                        {
                            "regime_params": rp,
                            "tp_pct": cand_tp,
                            "underwater_policy": "strict_basis",
                            "strong_breakout_override": None,
                            "call_away_policy": "reenter_stock",
                            "reinvest_income": True,
                        }
                    )
                    res = simulate_covered_calls(
                        bp_is, cc_md, policy=pol, split="IS", slippage_pct=0.0, bh_baseline=bh_bp_is
                    )
                    row = {
                        "delta": delta,
                        "dte": dte,
                        "label": f"{delta:.2f}D/{dte}d",
                        "annualized_total_return_pct": res["annualized_total_return_pct"],
                        "alpha_vs_bh_pct": res["alpha_vs_bh_pct"],
                        "share_count_growth_pct": res["share_count_growth_pct"],
                        "option_income_yield_ann_pct": res["option_income_yield_ann_pct"],
                        "call_away_rate_pct": res["call_away_rate_pct"],
                        "max_drawdown_pct": res["max_drawdown_pct"],
                        "calmar_ratio": res["calmar_ratio"],
                        "total_cc_trades": res["total_cc_trades"],
                    }
                    active_rows.append(row)

            active_rows.sort(key=lambda x: x["annualized_total_return_pct"], reverse=True)
            best_active = active_rows[0]
            all_rows = [pause_row] + active_rows
            all_rows.sort(key=lambda x: x["annualized_total_return_pct"], reverse=True)
            best_overall = all_rows[0]

            iso_winners[reg] = (best_overall["delta"], best_overall["dte"])
            reg_summary[reg] = {
                "best_overall": best_overall,
                "best_active": best_active,
                "top5_active": active_rows[:5],
            }
            print(
                f"    {reg:<14}: best={best_overall['label']:<10} (Alpha={best_overall['alpha_vs_bh_pct']:+6.3f}%) | "
                f"best_active={best_active['label']:<10} (Alpha={best_active['alpha_vs_bh_pct']:+6.3f}%, "
                f"ShGrw={best_active['share_count_growth_pct']:+5.2f}%, OptYld={best_active['option_income_yield_ann_pct']:+5.2f}%, "
                f"Trades={best_active['total_cc_trades']})"
            )

        # Evaluate assembled isolated 6-regime policy on IS
        pol_iso = default_ira_policy()
        pol_iso.update(
            {
                "regime_params": dict(iso_winners),
                "tp_pct": cand_tp,
                "underwater_policy": "strict_basis",
                "strong_breakout_override": None,
                "call_away_policy": "reenter_stock",
                "reinvest_income": True,
            }
        )
        res_iso = simulate_covered_calls(
            bp_is, cc_md, policy=pol_iso, split="IS", slippage_pct=0.0, bh_baseline=bh_bp_is
        )
        print(
            f"    => Assembled Isolated ({tp_key} TP) IS broad_pullback: "
            f"AnnRet={res_iso['annualized_total_return_pct']:+.3f}% "
            f"(Alpha={res_iso['alpha_vs_bh_pct']:+.3f}%, ShGrw={res_iso['share_count_growth_pct']:+.2f}%, "
            f"Trades={res_iso['total_cc_trades']})"
        )
        isolated_by_tp[tp_key] = {
            "tp_pct": cand_tp,
            "per_regime": reg_summary,
            "assembled_is": _compact_metrics(res_iso),
        }
        if res_iso["annualized_total_return_pct"] > best_stage2_isolated_score + 1e-9:
            best_stage2_isolated_score = res_iso["annualized_total_return_pct"]
            best_stage2_tp = cand_tp
            best_isolated_winners = dict(iso_winners)

    isolated_6reg_policy = default_ira_policy()
    isolated_6reg_policy.update(
        {
            "regime_params": dict(best_isolated_winners),
            "tp_pct": best_stage2_tp,
            "underwater_policy": "strict_basis",
            "strong_breakout_override": None,
            "call_away_policy": "reenter_stock",
            "reinvest_income": True,
        }
    )
    isolated_6reg_eval = _eval_all_splits(isolated_6reg_policy, datasets, bh_cache, cc_md)

    # 2B: Coordinate-Ascent Refinement (2 passes) on IS broad_pullback
    print(f"\n  Running Coordinate-Ascent Refinement (TP={_fmt_tp(best_stage2_tp)}) on IS broad_pullback...")
    coord_params = dict(best_isolated_winners)
    coord_history: List[Dict[str, Any]] = []
    for p_idx in range(1, 3):
        changed = False
        best_score_pass = -1e9
        for reg in REGIMES:
            best_choice = coord_params[reg]
            best_score = -1e9
            candidates: List[Tuple[Optional[float], int]] = [(None, 30)] + [
                (d, t) for d in UNIFORM_DELTAS for t in DTE_GRID
            ]
            for cand in candidates:
                trial_rp = dict(coord_params)
                trial_rp[reg] = cand
                pol = default_ira_policy()
                pol.update(
                    {
                        "regime_params": trial_rp,
                        "tp_pct": best_stage2_tp,
                        "underwater_policy": "strict_basis",
                        "strong_breakout_override": None,
                        "call_away_policy": "reenter_stock",
                        "reinvest_income": True,
                    }
                )
                res = simulate_covered_calls(
                    bp_is, cc_md, policy=pol, split="IS", slippage_pct=0.0, bh_baseline=bh_bp_is
                )
                score = res["annualized_total_return_pct"]
                if score > best_score + 1e-9:
                    best_score = score
                    best_choice = cand
            if best_choice != coord_params[reg]:
                changed = True
                coord_params[reg] = best_choice
            best_score_pass = best_score
            coord_history.append(
                {
                    "pass": p_idx,
                    "regime": reg,
                    "chosen": [best_choice[0], best_choice[1]],
                    "is_ann_ret_pct": round(best_score, 3),
                }
            )
        print(
            f"    Pass {p_idx} (changed={changed}) | IS AnnRet={best_score_pass:+.3f}% | "
            + ", ".join(
                f"{r}={'PAUSE' if coord_params[r][0] is None else f'{coord_params[r][0]:.2f}/{coord_params[r][1]}d'}"
                for r in REGIMES
            )
        )
        if not changed:
            break

    coord_6reg_policy = default_ira_policy()
    coord_6reg_policy.update(
        {
            "regime_params": dict(coord_params),
            "tp_pct": best_stage2_tp,
            "underwater_policy": "strict_basis",
            "strong_breakout_override": None,
            "call_away_policy": "reenter_stock",
            "reinvest_income": True,
        }
    )
    coord_6reg_eval = _eval_all_splits(coord_6reg_policy, datasets, bh_cache, cc_md)

    # Also build an "All-6-Active" (no PAUSE allowed) 6-regime comparison policy on IS
    all_active_rp = {
        r: (
            isolated_by_tp[_fmt_tp(best_stage2_tp)]["per_regime"][r]["best_active"]["delta"],
            isolated_by_tp[_fmt_tp(best_stage2_tp)]["per_regime"][r]["best_active"]["dte"],
        )
        for r in REGIMES
    }
    all_active_6reg_policy = default_ira_policy()
    all_active_6reg_policy.update(
        {
            "regime_params": all_active_rp,
            "tp_pct": best_stage2_tp,
            "underwater_policy": "strict_basis",
            "strong_breakout_override": None,
            "call_away_policy": "reenter_stock",
            "reinvest_income": True,
        }
    )
    all_active_6reg_eval = _eval_all_splits(all_active_6reg_policy, datasets, bh_cache, cc_md)

    print(f"  Stage 2 done in {time.perf_counter() - t2:.1f}s.")

    # =======================================================================
    # STAGE 3: 3 Underwater Policies Head-to-Head + TP / Breakout / Recycling
    # =======================================================================
    t3 = time.perf_counter()
    print("\n[Stage 3] Testing 3 Underwater Policies Head-to-Head + Breakout Pause + TP + Recycling...")

    underwater_variants: List[Tuple[str, Dict[str, Any]]] = [
        ("strict_basis", {"underwater_policy": "strict_basis", "underwater_delta": 0.15, "strong_breakout_override": None}),
        ("strict_basis + brk_pause", {"underwater_policy": "strict_basis", "underwater_delta": 0.15, "strong_breakout_override": "pause"}),
    ]
    for ud in UNDERWATER_DELTAS:
        underwater_variants.append(
            (
                f"low_delta_below_basis ({ud:.2f}D)",
                {"underwater_policy": "low_delta_below_basis", "underwater_delta": ud, "strong_breakout_override": None},
            )
        )
    for ud in UNDERWATER_DELTAS:
        underwater_variants.append(
            (
                f"bull_pause ({ud:.2f}D)",
                {"underwater_policy": "bull_pause", "underwater_delta": ud, "strong_breakout_override": None},
            )
        )
    for ud in UNDERWATER_DELTAS:
        underwater_variants.append(
            (
                f"bull_pause ({ud:.2f}D) + brk_pause",
                {"underwater_policy": "bull_pause", "underwater_delta": ud, "strong_breakout_override": "pause"},
            )
        )

    underwater_h2h_on_6reg: List[Dict[str, Any]] = []
    underwater_h2h_on_static: List[Dict[str, Any]] = []

    for label, overrides in underwater_variants:
        pol_6 = dict(coord_6reg_policy)
        pol_6.update(overrides)
        ev_6 = _eval_all_splits(pol_6, datasets, bh_cache, cc_md)
        underwater_h2h_on_6reg.append({"label": label, "overrides": overrides, "eval": ev_6})

        pol_st = dict(static_baseline_policy)
        pol_st.update(overrides)
        ev_st = _eval_all_splits(pol_st, datasets, bh_cache, cc_md)
        underwater_h2h_on_static.append({"label": label, "overrides": overrides, "eval": ev_st})

    # Rank underwater policies strictly on IS broad_pullback (using active 6-regime base)
    underwater_h2h_on_6reg.sort(
        key=lambda x: x["eval"]["broad_pullback"]["IS"]["annualized_total_return_pct"], reverse=True
    )
    best_uw_entry = underwater_h2h_on_6reg[0]
    best_uw_overrides = best_uw_entry["overrides"]
    print(f"  Best Underwater Policy on IS broad_pullback (6-regime): {best_uw_entry['label']}")
    for entry in underwater_h2h_on_6reg:
        m_is = entry["eval"]["broad_pullback"]["IS"]
        m_oos = entry["eval"]["broad_pullback"]["OOS"]
        print(
            f"    {entry['label']:<34} | IS AnnRet={m_is['annualized_total_return_pct']:+6.2f}% "
            f"(Alpha={m_is['alpha_vs_bh_pct']:+6.2f}%, ShGrw={m_is['share_count_growth_pct']:+5.2f}%, Trades={m_is['total_cc_trades']:4d}) | "
            f"OOS AnnRet={m_oos['annualized_total_return_pct']:+6.2f}% (Alpha={m_oos['alpha_vs_bh_pct']:+6.2f}%)"
        )

    # Sweep TP on the 6-regime + winning underwater policy (IS selection)
    tp_sweep_on_6reg: List[Dict[str, Any]] = []
    best_tp_final = best_stage2_tp
    best_tp_score = -1e9
    for tp in TP_GRID:
        pol = dict(coord_6reg_policy)
        pol.update(best_uw_overrides)
        pol["tp_pct"] = tp
        ev = _eval_all_splits(pol, datasets, bh_cache, cc_md)
        tp_sweep_on_6reg.append({"tp_pct": tp, "tp_label": _fmt_tp(tp), "eval": ev})
        sc = ev["broad_pullback"]["IS"]["annualized_total_return_pct"]
        if sc > best_tp_score + 1e-9:
            best_tp_score = sc
            best_tp_final = tp

    # Final 1-pass coordinate check under (best_uw_overrides, best_tp_final) on IS broad_pullback
    final_rp = dict(coord_params)
    for reg in REGIMES:
        best_choice = final_rp[reg]
        best_score = -1e9
        candidates = [(None, 30)] + [(d, t) for d in UNIFORM_DELTAS for t in DTE_GRID]
        for cand in candidates:
            trial_rp = dict(final_rp)
            trial_rp[reg] = cand
            pol = default_ira_policy()
            pol.update(best_uw_overrides)
            pol.update(
                {
                    "regime_params": trial_rp,
                    "tp_pct": best_tp_final,
                    "call_away_policy": "reenter_stock",
                    "reinvest_income": True,
                }
            )
            res = simulate_covered_calls(
                bp_is, cc_md, policy=pol, split="IS", slippage_pct=0.0, bh_baseline=bh_bp_is
            )
            if res["annualized_total_return_pct"] > best_score + 1e-9:
                best_score = res["annualized_total_return_pct"]
                best_choice = cand
        final_rp[reg] = best_choice

    # Call-away recycling comparison on the final winning 6-regime policy (IS selection)
    call_away_comparison: List[Dict[str, Any]] = []
    best_ca_pol = "reenter_stock"
    best_ca_score = -1e9
    for ca_mode in ("reenter_stock", "reenter_csp", "keep_cash"):
        pol = default_ira_policy()
        pol.update(best_uw_overrides)
        pol.update(
            {
                "regime_params": dict(final_rp),
                "tp_pct": best_tp_final,
                "call_away_policy": ca_mode,
                "reinvest_income": True,
            }
        )
        ev = _eval_all_splits(pol, datasets, bh_cache, cc_md)
        call_away_comparison.append({"call_away_policy": ca_mode, "eval": ev})
        sc = ev["broad_pullback"]["IS"]["annualized_total_return_pct"]
        if sc > best_ca_score + 1e-9:
            best_ca_score = sc
            best_ca_pol = ca_mode

    winning_ira_policy = default_ira_policy()
    winning_ira_policy.update(best_uw_overrides)
    winning_ira_policy.update(
        {
            "regime_params": dict(final_rp),
            "tp_pct": best_tp_final,
            "call_away_policy": best_ca_pol,
            "reinvest_income": True,
        }
    )
    winning_ira_eval = _eval_all_splits(winning_ira_policy, datasets, bh_cache, cc_md)

    print(f"  Stage 3 done in {time.perf_counter() - t3:.1f}s.")

    # =======================================================================
    # STAGE 4: Full IS vs OOS Comparison Tables & Save JSON
    # =======================================================================
    bh_eval = {
        ds: {sp: _compact_metrics(bh_cache[ds][sp]) for sp in ("IS", "OOS")}
        for ds in ("broad_pullback", "exact_csp")
    }

    summary_rows = [
        ("Buy-and-Hold Assigned Shares", bh_eval),
        ("Static 0.30D/35d/60%TP (strict)", static_baseline_eval),
        (
            f"Uniform Winner ({best_uniform['delta']:.2f}D/{best_uniform['dte']}d/{best_uniform['tp_label']})",
            best_uniform_eval,
        ),
        ("6-Regime All-Active (no PAUSE)", all_active_6reg_eval),
        (f"6-Regime Isolated ({_fmt_tp(best_stage2_tp)} TP)", isolated_6reg_eval),
        (f"6-Regime Coord ({_fmt_tp(best_stage2_tp)} TP, strict)", coord_6reg_eval),
        (f"WINNING IRA 6-Regime ({best_uw_entry['label']})", winning_ira_eval),
    ]
    _print_comparison_table("PATH 1 — IRA ACCOUNT: FULL IS vs OOS COMPARISON", summary_rows)

    uw_6reg_rows = [(e["label"], e["eval"]) for e in underwater_h2h_on_6reg]
    _print_comparison_table("UNDERWATER POLICIES HEAD-TO-HEAD (ON 6-REGIME COORD WINNER)", uw_6reg_rows)

    uw_static_rows = [(e["label"], e["eval"]) for e in underwater_h2h_on_static]
    _print_comparison_table("UNDERWATER POLICIES HEAD-TO-HEAD (ON STATIC 0.30D/35d/60%TP)", uw_static_rows)

    ca_rows = [(f"call_away={e['call_away_policy']}", e["eval"]) for e in call_away_comparison]
    _print_comparison_table("CALL-AWAY RECYCLING COMPARISON (ON WINNING 6-REGIME IRA)", ca_rows)

    print("\n  WINNING IRA 6-REGIME MATRIX:")
    for r in REGIMES:
        d_val, dte_val = winning_ira_policy["regime_params"][r]
        lbl = "PAUSE (No-Call)" if d_val is None else f"{d_val:.2f}D / {dte_val} DTE"
        print(f"    {r:<14}: {lbl}")
    tp_str = _fmt_tp(winning_ira_policy["tp_pct"])
    print(f"    TP%              : {tp_str}")
    print(f"    Underwater       : {winning_ira_policy['underwater_policy']} (uw_delta={winning_ira_policy['underwater_delta']})")
    print(f"    Breakout Override: {winning_ira_policy['strong_breakout_override']}")
    print(f"    Call-Away Policy : {winning_ira_policy['call_away_policy']}")

    # Save structured JSON
    results_payload = {
        "meta": {
            "account_type": "ira",
            "is_window": "2024-12-02..2025-11-30",
            "oos_window": "2025-12-01..2026-12-01",
            "selection_dataset": "broad_pullback_IS",
            "validation_datasets": ["broad_pullback_OOS", "exact_csp_IS", "exact_csp_OOS"],
            "runtime_sec": round(time.perf_counter() - t_start, 2),
        },
        "baselines": {
            "buy_and_hold": bh_eval,
            "static_030d_35dte_60tp": {
                "policy": _serialize_policy(static_baseline_policy),
                "eval": static_baseline_eval,
            },
            "uniform_winner": {
                "policy": _serialize_policy(best_uniform_policy),
                "eval": best_uniform_eval,
            },
            "uniform_sweep_top20_is": uniform_sweep[:20],
            "uniform_sweep_all_is_count": len(uniform_sweep),
        },
        "per_regime_optimization": {
            "isolated_by_tp_is": isolated_by_tp,
            "all_active_6regime": {
                "policy": _serialize_policy(all_active_6reg_policy),
                "eval": all_active_6reg_eval,
            },
            "isolated_6regime": {
                "policy": _serialize_policy(isolated_6reg_policy),
                "eval": isolated_6reg_eval,
            },
            "coord_6regime_strict_basis": {
                "policy": _serialize_policy(coord_6reg_policy),
                "eval": coord_6reg_eval,
                "coord_history": coord_history,
            },
        },
        "underwater_head_to_head": {
            "on_6regime_coord": underwater_h2h_on_6reg,
            "on_static_030d_35dte": underwater_h2h_on_static,
            "winner_on_is": best_uw_entry["label"],
        },
        "tp_sweep_on_6regime": tp_sweep_on_6reg,
        "call_away_recycling_comparison": call_away_comparison,
        "winning_ira_policy": _serialize_policy(winning_ira_policy),
        "winning_ira_eval": winning_ira_eval,
    }

    out_path = _THIS_DIR / "results_ira_cc.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(results_payload, f, indent=2)
    print(f"\nSaved structured results to {out_path} (total runtime: {time.perf_counter() - t_start:.1f}s)")


if __name__ == "__main__":
    main()
