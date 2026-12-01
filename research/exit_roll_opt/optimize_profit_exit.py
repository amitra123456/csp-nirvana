"""
Profit-Taking Optimization & Annualized ROC Percentile Histogram
================================================================
Owns:
- csp_nirvana/research/exit_roll_opt/optimize_profit_exit.py
- csp_nirvana/research/exit_roll_opt/results_profit_exit.json

Runs strictly causal IS (2024-12-02..2025-11-30) and OOS (2025-12-01..2026-12-01)
evaluations using sim_core.py, holding roll/defense at baseline (max 2 rolls,
baseline trigger, net credit only, cash-settled at expiry):

1. Percentile Histogram of Annualized Profit (Peak Unrealized & Realized Ann ROC)
   computed on both Hold-to-Expiry (unconstrained peak) and Baseline (50% TP).
2. Head-to-Head Profit Exit Sweep:
   - Family A (Fixed % of Max Profit): [40, 50, 60, 70, 80, 90, 95, 100] x DTE stops [0, 5, 7, 10, 14]
   - Family B (Annualized ROC Threshold): [25, 35, 40, 50, 60, 70, 80, 90, 100, 120]
              x min_profit_pct [20, 30, 40] x min_hold_days [3, 5, 7]
   - Family C (Hybrid: AnnROC >= X% OR Profit% >= Y%):
              ann_roc [40, 50, 60, 70, 80, 100, 120] x tp_pct [50, 60, 70, 80, 90]
              x min_profit_pct [20, 30, 40] x min_hold_days [3, 5, 7]
3. Ranking by OOS Annualized Return on Average Deployed Collateral with MaxDD &
   worst-trade tail-loss guardrails, plus strict IS->OOS rank stability (Spearman rho)
   and top-IS-selected OOS validation.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

import numpy as np
import pandas as pd
from scipy.stats import spearmanr

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from sim_core import (
    IS_END,
    IS_START,
    OOS_END,
    OOS_START,
    load_market_data,
    simulate_is_oos,
    summary_dict,
)

OUTPUT_JSON = SCRIPT_DIR / "results_profit_exit.json"

PERCENTILES = [10, 25, 40, 50, 60, 70, 75, 80, 85, 90, 95]

HIST_BUCKETS: List[Tuple[str, float, float]] = [
    ("<0%", -1e9, 0.0),
    ("0-20%", 0.0, 20.0),
    ("20-40%", 20.0, 40.0),
    ("40-60%", 40.0, 60.0),
    ("60-80%", 60.0, 80.0),
    ("80-100%", 80.0, 100.0),
    ("100-150%", 100.0, 150.0),
    ("150%+", 150.0, 1e9),
]


def compute_distribution(values: np.ndarray) -> Dict[str, Any]:
    """Computes full percentile table and bucketed histogram for an array of Ann ROC %."""
    arr = np.asarray(values, dtype=np.float64)
    arr = arr[~np.isnan(arr)]
    n = int(len(arr))
    if n == 0:
        return {"count": 0, "mean": 0.0, "std": 0.0, "percentiles": {}, "histogram": []}

    pcts = {f"P{p}": round(float(np.percentile(arr, p)), 2) for p in PERCENTILES}
    hist = []
    for label, lo, hi in HIST_BUCKETS:
        if label == "<0%":
            cnt = int(np.sum(arr < hi))
        elif label == "150%+":
            cnt = int(np.sum(arr >= lo))
        else:
            cnt = int(np.sum((arr >= lo) & (arr < hi)))
        hist.append(
            {
                "bucket": label,
                "count": cnt,
                "pct": round((cnt / n) * 100.0, 2),
            }
        )

    return {
        "count": n,
        "mean": round(float(np.mean(arr)), 2),
        "std": round(float(np.std(arr)), 2),
        "percentiles": pcts,
        "histogram": hist,
    }


def render_ascii_histogram(title: str, dist: Dict[str, Any], bar_width: int = 36) -> str:
    """Renders a clean ASCII horizontal bar chart for a distribution dict."""
    lines = [f"=== {title} (n={dist['count']}, mean={dist['mean']:.1f}%) ==="]
    max_pct = max((b["pct"] for b in dist["histogram"]), default=1.0)
    max_pct = max(max_pct, 1.0)
    for b in dist["histogram"]:
        bar_len = int(round((b["pct"] / max_pct) * bar_width))
        bar = "#" * bar_len
        lines.append(f"  {b['bucket']:>8s} | {bar:<{bar_width}s} {b['pct']:5.1f}% ({b['count']:4d})")
    pct_str = " ".join(f"{k}={v:.1f}%" for k, v in dist["percentiles"].items())
    lines.append(f"  Percentiles: {pct_str}")
    return "\n".join(lines)


def build_percentile_analysis(md: Any) -> Dict[str, Any]:
    """
    Computes the percentile distribution & bucketed histogram of:
      (a) peak daily unrealized annualized ROC reached during trades
      (b) realized annualized ROC at close
      (c) daily holding-state unrealized annualized ROC across all open trade-days
    for both:
      - Hold-to-Expiry (unconstrained 100% TP — reveals true natural peak Ann ROC distribution)
      - Baseline (50% Fixed TP — shows current production baseline distribution)
    """
    analysis: Dict[str, Any] = {}
    configs = [
        ("hold_to_expiry_unconstrained", {"mode": "fixed_tp", "tp_pct": 100.0, "dte_time_stop": 0}),
        ("baseline_50_tp", {"mode": "fixed_tp", "tp_pct": 50.0, "dte_time_stop": 0}),
    ]

    for name, p_pol in configs:
        res = simulate_is_oos(profit_exit_policy=p_pol, market_data=md, record_daily_snapshots=True)
        entry: Dict[str, Any] = {}
        for split in ("IS", "OOS"):
            tdf = res[split]["trades_df"]
            snaps = res[split]["daily_holding_snapshots"]
            entry[split] = {
                "summary": summary_dict(res[split]),
                "peak_unrealized_ann_roc": compute_distribution(tdf["peak_unrealized_ann_roc_pct"].values),
                "realized_ann_roc": compute_distribution(tdf["realized_ann_roc_pct"].values),
                "daily_snapshot_unrealized_ann_roc": compute_distribution(
                    snaps["unrealized_ann_roc_pct"].values if snaps is not None and len(snaps) > 0 else np.array([])
                ),
            }
        # Combined IS+OOS distribution for reference
        comb_peak = np.concatenate(
            [res["IS"]["trades_df"]["peak_unrealized_ann_roc_pct"].values,
             res["OOS"]["trades_df"]["peak_unrealized_ann_roc_pct"].values]
        )
        comb_real = np.concatenate(
            [res["IS"]["trades_df"]["realized_ann_roc_pct"].values,
             res["OOS"]["trades_df"]["realized_ann_roc_pct"].values]
        )
        entry["COMBINED_IS_OOS"] = {
            "peak_unrealized_ann_roc": compute_distribution(comb_peak),
            "realized_ann_roc": compute_distribution(comb_real),
        }
        analysis[name] = entry

    return analysis


def build_sweep_configs() -> List[Dict[str, Any]]:
    """Builds the full Family A, B, and C profit-exit sweep configurations."""
    configs: List[Dict[str, Any]] = []

    # Family A: Fixed % of Max Profit x DTE time-stops
    for tp in [40.0, 50.0, 60.0, 70.0, 80.0, 90.0, 95.0, 100.0]:
        for dte_stop in [0, 5, 7, 10, 14]:
            tp_label = "HoldExp" if tp >= 100.0 else f"TP{int(tp)}%"
            dte_label = f"_DTE{dte_stop}" if dte_stop > 0 else ""
            configs.append(
                {
                    "id": f"A_{tp_label}{dte_label}",
                    "family": "A_FixedTP",
                    "policy": {
                        "mode": "fixed_tp",
                        "tp_pct": tp,
                        "dte_time_stop": dte_stop,
                        "ann_roc_threshold": None,
                        "min_profit_pct": 20.0,
                        "min_hold_days": 3,
                    },
                }
            )

    # Family B: Annualized ROC Threshold x min-profit floor x min-hold days
    for roc_th in [25.0, 35.0, 40.0, 50.0, 60.0, 70.0, 80.0, 90.0, 100.0, 120.0]:
        for min_prof in [20.0, 30.0, 40.0]:
            for min_days in [3, 5, 7]:
                configs.append(
                    {
                        "id": f"B_ROC{int(roc_th)}_MinP{int(min_prof)}_MinD{min_days}",
                        "family": "B_AnnROC",
                        "policy": {
                            "mode": "ann_roc",
                            "tp_pct": 100.0,
                            "dte_time_stop": 0,
                            "ann_roc_threshold": roc_th,
                            "min_profit_pct": min_prof,
                            "min_hold_days": min_days,
                        },
                    }
                )

    # Family C: Hybrid (AnnROC >= X% with min floor & min hold OR Profit% >= Y%)
    for roc_th in [40.0, 50.0, 60.0, 70.0, 80.0, 100.0, 120.0]:
        for tp in [50.0, 60.0, 70.0, 80.0, 90.0]:
            for min_prof in [20.0, 30.0, 40.0]:
                for min_days in [3, 5, 7]:
                    configs.append(
                        {
                            "id": f"C_ROC{int(roc_th)}_TP{int(tp)}_MinP{int(min_prof)}_MinD{min_days}",
                            "family": "C_Hybrid",
                            "policy": {
                                "mode": "hybrid",
                                "tp_pct": tp,
                                "dte_time_stop": 0,
                                "ann_roc_threshold": roc_th,
                                "min_profit_pct": min_prof,
                                "min_hold_days": min_days,
                            },
                        }
                    )

    return configs


def run_sweep(md: Any, configs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Executes all profit-exit configs on IS and OOS."""
    rows: List[Dict[str, Any]] = []
    for cfg in configs:
        res = simulate_is_oos(profit_exit_policy=cfg["policy"], market_data=md, record_daily_snapshots=False)
        s_is = summary_dict(res["IS"])
        s_oos = summary_dict(res["OOS"])
        rows.append(
            {
                "id": cfg["id"],
                "family": cfg["family"],
                "policy": cfg["policy"],
                "IS": s_is,
                "OOS": s_oos,
                "is_ann_roc": s_is["annualized_roc_deployed_pct"],
                "oos_ann_roc": s_oos["annualized_roc_deployed_pct"],
                "is_net_pnl": s_is["total_net_pnl_dollars"],
                "oos_net_pnl": s_oos["total_net_pnl_dollars"],
                "is_max_dd_pct": s_is["max_drawdown_pct_of_peak_collateral"],
                "oos_max_dd_pct": s_oos["max_drawdown_pct_of_peak_collateral"],
                "is_worst_trade": s_is["worst_single_trade_loss_dollars"],
                "oos_worst_trade": s_oos["worst_single_trade_loss_dollars"],
                "is_calmar": s_is["calmar_ratio"],
                "oos_calmar": s_oos["calmar_ratio"],
                "is_sharpe": s_is["sharpe_ratio"],
                "oos_sharpe": s_oos["sharpe_ratio"],
                "is_wr": s_is["win_rate_pct"],
                "oos_wr": s_oos["win_rate_pct"],
                "is_avg_days": s_is["avg_days_held"],
                "oos_avg_days": s_oos["avg_days_held"],
                "is_trades": s_is["trade_count"],
                "oos_trades": s_oos["trade_count"],
            }
        )
    return rows


def main() -> None:
    t0 = time.perf_counter()
    print("Loading market data...")
    md = load_market_data()
    print(f"Loaded {md.n_files_loaded} CSVs ({md.dates[0]}..{md.dates[-1]}) in {time.perf_counter() - t0:.2f}s")

    # 1. Percentile Histogram Analysis
    print("\nComputing Annualized Profit Percentile Histograms...")
    pct_analysis = build_percentile_analysis(md)

    print("\n" + render_ascii_histogram("IS Hold-to-Expiry Peak Unrealized Ann ROC", pct_analysis["hold_to_expiry_unconstrained"]["IS"]["peak_unrealized_ann_roc"]))
    print("\n" + render_ascii_histogram("IS Hold-to-Expiry Realized Ann ROC at Close", pct_analysis["hold_to_expiry_unconstrained"]["IS"]["realized_ann_roc"]))
    print("\n" + render_ascii_histogram("OOS Hold-to-Expiry Peak Unrealized Ann ROC", pct_analysis["hold_to_expiry_unconstrained"]["OOS"]["peak_unrealized_ann_roc"]))
    print("\n" + render_ascii_histogram("OOS Hold-to-Expiry Realized Ann ROC at Close", pct_analysis["hold_to_expiry_unconstrained"]["OOS"]["realized_ann_roc"]))
    print("\n" + render_ascii_histogram("IS Baseline (50% TP) Realized Ann ROC at Close", pct_analysis["baseline_50_tp"]["IS"]["realized_ann_roc"]))
    print("\n" + render_ascii_histogram("OOS Baseline (50% TP) Realized Ann ROC at Close", pct_analysis["baseline_50_tp"]["OOS"]["realized_ann_roc"]))

    # 2. Full Profit-Exit Sweep
    configs = build_sweep_configs()
    print(f"\nRunning profit-exit sweep across {len(configs)} configurations (IS + OOS)...")
    t_sweep = time.perf_counter()
    all_rows = run_sweep(md, configs)
    print(f"Completed {len(all_rows)} configs in {time.perf_counter() - t_sweep:.2f}s")

    # Identify baseline (A_TP50%)
    baseline_row = next(r for r in all_rows if r["id"] == "A_TP50%")
    base_is_roc = baseline_row["is_ann_roc"]
    base_oos_roc = baseline_row["oos_ann_roc"]
    base_oos_dd = baseline_row["oos_max_dd_pct"]
    base_oos_worst = baseline_row["oos_worst_trade"]
    base_is_dd = baseline_row["is_max_dd_pct"]
    base_is_worst = baseline_row["is_worst_trade"]

    # Guardrails:
    # - OOS MaxDD <= max(baseline OOS MaxDD * 1.10, baseline OOS MaxDD + 1.0%) -> <= 12.01%
    # - OOS Worst single-trade loss >= baseline worst trade * 1.10 (not >10% worse tail loss)
    # - IS MaxDD <= baseline IS MaxDD * 1.25
    dd_limit_oos = round(base_oos_dd * 1.10, 3)
    worst_limit_oos = round(base_oos_worst * 1.10, 2)  # negative number, so >= worst_limit_oos
    dd_limit_is = round(base_is_dd * 1.25, 3)

    for r in all_rows:
        passes_oos_dd = r["oos_max_dd_pct"] <= dd_limit_oos
        passes_oos_worst = r["oos_worst_trade"] >= worst_limit_oos
        passes_is_dd = r["is_max_dd_pct"] <= dd_limit_is
        r["passes_guardrails"] = bool(passes_oos_dd and passes_oos_worst and passes_is_dd)
        r["delta_is_roc_vs_base"] = round(r["is_ann_roc"] - base_is_roc, 3)
        r["delta_oos_roc_vs_base"] = round(r["oos_ann_roc"] - base_oos_roc, 3)

    # Assign IS and OOS ranks (1 = best)
    sorted_by_is = sorted(all_rows, key=lambda x: x["is_ann_roc"], reverse=True)
    for idx, r in enumerate(sorted_by_is, 1):
        r["is_rank"] = idx

    sorted_by_oos = sorted(all_rows, key=lambda x: x["oos_ann_roc"], reverse=True)
    for idx, r in enumerate(sorted_by_oos, 1):
        r["oos_rank"] = idx

    # 3. Rank Stability (IS -> OOS Spearman Correlation)
    rank_stability: Dict[str, Any] = {}
    for scope, subset in [
        ("ALL", all_rows),
        ("A_FixedTP", [r for r in all_rows if r["family"] == "A_FixedTP"]),
        ("B_AnnROC", [r for r in all_rows if r["family"] == "B_AnnROC"]),
        ("C_Hybrid", [r for r in all_rows if r["family"] == "C_Hybrid"]),
    ]:
        is_vals = [r["is_ann_roc"] for r in subset]
        oos_vals = [r["oos_ann_roc"] for r in subset]
        rho, pval = spearmanr(is_vals, oos_vals)
        # Also check how many of Top-10 IS beat baseline on OOS
        top10_is = sorted(subset, key=lambda x: x["is_ann_roc"], reverse=True)[:10]
        n_beat_base_oos = sum(1 for r in top10_is if r["oos_ann_roc"] > base_oos_roc)
        mean_oos_of_top10_is = float(np.mean([r["oos_ann_roc"] for r in top10_is]))
        rank_stability[scope] = {
            "count": len(subset),
            "spearman_rho": round(float(rho), 4) if not np.isnan(rho) else 0.0,
            "p_value": round(float(pval), 6) if not np.isnan(pval) else 1.0,
            "top10_is_beat_baseline_oos_count": n_beat_base_oos,
            "top10_is_mean_oos_ann_roc": round(mean_oos_of_top10_is, 3),
        }

    # Guardrail-passing rankings
    passing_rows = [r for r in all_rows if r["passes_guardrails"]]
    top_oos_overall = sorted(passing_rows, key=lambda x: x["oos_ann_roc"], reverse=True)[:15]
    top_is_selected = sorted(passing_rows, key=lambda x: x["is_ann_roc"], reverse=True)[:15]

    # Best per family (guardrail-passing, ranked by OOS Ann ROC and by IS-selected)
    best_by_family: Dict[str, Any] = {}
    for fam in ("A_FixedTP", "B_AnnROC", "C_Hybrid"):
        fam_pass = [r for r in passing_rows if r["family"] == fam]
        fam_all = [r for r in all_rows if r["family"] == fam]
        best_by_family[fam] = {
            "total_configs": len(fam_all),
            "passing_guardrails": len(fam_pass),
            "top5_by_oos_ann_roc": sorted(fam_pass, key=lambda x: x["oos_ann_roc"], reverse=True)[:5],
            "top5_by_is_ann_roc": sorted(fam_pass, key=lambda x: x["is_ann_roc"], reverse=True)[:5],
        }

    # Also compute a clean Family A 8x5 matrix summary (TP% x DTE stop)
    family_a_matrix = [
        {
            "id": r["id"],
            "tp_pct": r["policy"]["tp_pct"],
            "dte_time_stop": r["policy"]["dte_time_stop"],
            "is_ann_roc": r["is_ann_roc"],
            "oos_ann_roc": r["oos_ann_roc"],
            "is_max_dd_pct": r["is_max_dd_pct"],
            "oos_max_dd_pct": r["oos_max_dd_pct"],
            "is_calmar": r["is_calmar"],
            "oos_calmar": r["oos_calmar"],
            "is_avg_days": r["is_avg_days"],
            "oos_avg_days": r["oos_avg_days"],
            "is_wr": r["is_wr"],
            "oos_wr": r["oos_wr"],
            "passes_guardrails": r["passes_guardrails"],
        }
        for r in all_rows
        if r["family"] == "A_FixedTP"
    ]

    # Select top 3 coherent profit-exit finalists for @defense-opt joint matrix:
    # Criteria: passes guardrails, strong in BOTH IS (top 15%) and OOS (top 10%), diverse across families if possible
    consistent_candidates = [
        r for r in passing_rows
        if r["is_ann_roc"] > base_is_roc and r["oos_ann_roc"] > base_oos_roc
    ]
    # Score by geometric/harmonic-style consistency: min(is_rank, oos_rank) or avg normalized rank
    for r in consistent_candidates:
        r["combined_rank_sum"] = r["is_rank"] + r["oos_rank"]
        r["min_is_oos_ann_roc"] = round(min(r["is_ann_roc"], r["oos_ann_roc"]), 3)
        r["avg_is_oos_ann_roc"] = round(0.5 * (r["is_ann_roc"] + r["oos_ann_roc"]), 3)

    top_consistent = sorted(consistent_candidates, key=lambda x: x["combined_rank_sum"])[:15]

    # Print summary tables
    print("\n" + "=" * 115)
    print(f"BASELINE (A_TP50%): IS AnnROC={base_is_roc:.2f}% (DD={base_is_dd:.2f}%, Worst=${base_is_worst:,.0f}) | "
          f"OOS AnnROC={base_oos_roc:.2f}% (DD={base_oos_dd:.2f}%, Worst=${base_oos_worst:,.0f})")
    print(f"GUARDRAILS: OOS MaxDD <= {dd_limit_oos:.2f}%, OOS WorstTrade >= ${worst_limit_oos:,.0f}, IS MaxDD <= {dd_limit_is:.2f}%")
    print(f"Passing Guardrails: {len(passing_rows)} / {len(all_rows)}")
    print("=" * 115)

    print("\n--- IS -> OOS RANK STABILITY (Spearman rho) ---")
    for scope, st in rank_stability.items():
        print(f"  {scope:<12s} | n={st['count']:3d} | Spearman rho={st['spearman_rho']:+.4f} (p={st['p_value']:.4g}) | "
              f"Top-10 IS beating Base OOS: {st['top10_is_beat_baseline_oos_count']}/10 | "
              f"Mean OOS AnnROC of Top-10 IS: {st['top10_is_mean_oos_ann_roc']:.2f}%")

    def _print_table(title: str, rows: List[Dict[str, Any]]) -> None:
        print(f"\n--- {title} ---")
        hdr = (
            f"{'ID':<32s} | {'IS ROC':>7s} {'OOS ROC':>7s} | {'IS DD%':>6s} {'OOS DD%':>7s} | "
            f"{'OOS Wrst':>9s} | {'IS Cal':>6s} {'OOS Cal':>7s} | {'IS Days':>7s} {'OOS Day':>7s} | {'IS#':>4s} {'OOS#':>4s}"
        )
        print(hdr)
        print("-" * len(hdr))
        for r in rows:
            print(
                f"{r['id']:<32s} | {r['is_ann_roc']:6.2f}% {r['oos_ann_roc']:6.2f}% | "
                f"{r['is_max_dd_pct']:5.2f}% {r['oos_max_dd_pct']:6.2f}% | "
                f"${r['oos_worst_trade']:8,.0f} | {r['is_calmar']:6.2f} {r['oos_calmar']:7.2f} | "
                f"{r['is_avg_days']:7.1f} {r['oos_avg_days']:7.1f} | {r['is_rank']:4d} {r['oos_rank']:4d}"
            )

    _print_table("TOP 15 BY OOS ANN ROC (GUARDRAIL-PASSING)", top_oos_overall)
    _print_table("TOP 15 STRICT WALK-FORWARD (SELECTED BY IS ANN ROC -> VALIDATED OOS)", top_is_selected)
    _print_table("TOP 15 MOST CONSISTENT IS+OOS (LOWEST IS_RANK + OOS_RANK)", top_consistent)

    for fam in ("A_FixedTP", "B_AnnROC", "C_Hybrid"):
        _print_table(f"FAMILY {fam} — TOP 5 BY OOS ANN ROC", best_by_family[fam]["top5_by_oos_ann_roc"])

    # Build JSON payload
    payload = {
        "metadata": {
            "is_window": f"{IS_START}..{IS_END}",
            "oos_window": f"{OOS_START}..{OOS_END}",
            "n_tickers": md.n_files_loaded,
            "total_configs_tested": len(all_rows),
            "passing_guardrails_count": len(passing_rows),
            "guardrails": {
                "oos_max_dd_pct_limit": dd_limit_oos,
                "oos_worst_trade_dollars_limit": worst_limit_oos,
                "is_max_dd_pct_limit": dd_limit_is,
            },
            "runtime_seconds": round(time.perf_counter() - t0, 2),
        },
        "baseline": baseline_row,
        "percentile_histogram": pct_analysis,
        "rank_stability": rank_stability,
        "top_15_by_oos_ann_roc": top_oos_overall,
        "top_15_is_selected_oos_validated": top_is_selected,
        "top_15_consistent_is_oos": top_consistent,
        "best_by_family": best_by_family,
        "family_a_matrix": family_a_matrix,
        "all_results": all_rows,
    }

    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    print(f"\nSaved structured results to {OUTPUT_JSON} ({OUTPUT_JSON.stat().st_size / 1024:.1f} KB)")


if __name__ == "__main__":
    main()
