"""
Path 2 — Taxable Account Covered Call Optimizer (Hard 0.0% Call-Away Invariant)
===============================================================================
Goal: Keep the shares with 0.0% call-away, generate steady Covered Call income,
and reinvest net credits into buying more shares.

Strictly causal walk-forward methodology (zero OOS peeking):
1. Benchmarks on IS & OOS across BOTH `broad_pullback` and `exact_csp`:
   - Buy-and-Hold Assigned Shares (0% tax drag, 0% options)
   - Tax-Drag Benchmarks (allowing call-aways with 30% STCG / 15% LTCG tax)
   - Static Taxable 0.15Δ / 30 DTE / 60% TP with Hard Keep-Shares defense
2. Defense & Roll Mechanics Sweep (300 configs, Hard 0.0% Call-Away) on IS
   `broad_pullback` (n=404) at Static 0.15Δ / 30 DTE.
3. Joint Per-Regime + Defense Optimization strictly on IS `broad_pullback`:
   - Stage 3A: Isolated 6-regime sweep (Delta in [PAUSE, 0.05..0.30] x DTE in
     [7, 14, 21, 30, 35, 45]) under disciplined Credit-Only + 50% TP defense
     (and compared against the Static-defense winner to avoid Static-BULL bias).
   - Stage 3B: Full 300-config Defense & Roll Mechanics re-sweep on the
     Stage 3A selective 6-regime matrix (strictly on IS).
   - Stage 3C: Coordinate-descent refinement across all 6 regimes on IS using
     the Stage 3B winning defense, plus breakout-override & underwater-policy
     ablation on IS.
4. Untouched OOS Validation (Year 2: 2025-12-01..2026-12-01) across BOTH
   `broad_pullback` (n=502) and `exact_csp` (n=44), plus `exact_csp` IS (n=18).

Outputs structured JSON to:
  csp_nirvana/research/covered_call_opt/results_taxable_cc.json
"""

from __future__ import annotations

import copy
import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from cc_sim_core import (  # noqa: E402
    REGIMES,
    default_regime_params,
    default_taxable_policy,
    load_all_datasets,
    load_cc_market_data,
    simulate_buy_and_hold,
    simulate_covered_calls,
)

RESULTS_PATH = _THIS_DIR / "results_taxable_cc.json"

# ---------------------------------------------------------------------------
# Worker-Process Global State (loaded once per worker process)
# ---------------------------------------------------------------------------

_W_CC_MD = None
_W_BP_IS = None
_W_BP_IS_BH = None


def _init_worker() -> None:
    global _W_CC_MD, _W_BP_IS, _W_BP_IS_BH
    _W_CC_MD = load_cc_market_data()
    ds = load_all_datasets(_W_CC_MD)
    _W_BP_IS = ds["broad_pullback"]["IS"]
    _W_BP_IS_BH = simulate_buy_and_hold(_W_BP_IS, _W_CC_MD, split="IS")


def _eval_policy_bp_is(payload: Tuple[str, Dict[str, Any]]) -> Tuple[str, Dict[str, Any]]:
    key, policy = payload
    res = simulate_covered_calls(
        _W_BP_IS,
        _W_CC_MD,
        policy=policy,
        split="IS",
        slippage_pct=0.0,
        bh_baseline=_W_BP_IS_BH,
    )
    if policy.get("taxable_mode", "keep_shares") == "keep_shares":
        assert res["call_away_rate_pct"] == 0.0, f"Call-away invariant violated for {key}!"
        assert res["call_away_events"] == 0, f"Call-away events > 0 for {key}!"
    return key, _compact_metrics(res)


def _compact_metrics(res: Dict[str, Any]) -> Dict[str, Any]:
    """Extracts clean, JSON-serializable summary metrics from simulate_covered_calls output."""
    cap_yrs = float(res.get("total_capital_years", 0.0))
    buyback_drag = float(res.get("buyback_drag_dollars", 0.0))
    drag_yield_ann = (buyback_drag / cap_yrs) * 100.0 if cap_yrs > 0.0 else 0.0
    return {
        "annualized_total_return_pct": res["annualized_total_return_pct"],
        "alpha_vs_bh_pct": res["alpha_vs_bh_pct"],
        "bh_annualized_total_return_pct": res["bh_annualized_total_return_pct"],
        "option_income_yield_ann_pct": res["option_income_yield_ann_pct"],
        "share_count_growth_pct": res["share_count_growth_pct"],
        "call_away_rate_pct": res["call_away_rate_pct"],
        "call_away_events": res["call_away_events"],
        "total_cc_trades": res["total_cc_trades"],
        "win_rate_pct": res["win_rate_pct"],
        "max_drawdown_pct": res["max_drawdown_pct"],
        "max_drawdown_dollars": res["max_drawdown_dollars"],
        "calmar_ratio": res["calmar_ratio"],
        "net_tax_paid_dollars": res["net_tax_paid_dollars"],
        "buyback_drag_dollars": res["buyback_drag_dollars"],
        "buyback_drag_yield_ann_pct": round(drag_yield_ann, 3),
        "total_rolls_executed": res.get("total_rolls_executed", 0),
        "total_emergency_btcs": res.get("total_emergency_btcs", 0),
        "total_net_pnl_dollars": res["total_net_pnl_dollars"],
        "total_option_pnl_dollars": res["total_option_pnl_dollars"],
        "total_capital_years": res["total_capital_years"],
        "per_regime_stats": res.get("per_regime_stats", {}),
    }


def _evaluate_all_4(
    policy: Dict[str, Any],
    datasets: Dict[str, Dict[str, Any]],
    cc_md: Any,
    bh_cache: Dict[Tuple[str, str], Dict[str, Any]],
    enforce_zero_ca: bool = False,
) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """Evaluates a policy on both datasets (broad_pullback, exact_csp) and both splits (IS, OOS)."""
    out: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for ds_name in ("broad_pullback", "exact_csp"):
        out[ds_name] = {}
        for split in ("IS", "OOS"):
            res = simulate_covered_calls(
                datasets[ds_name][split],
                cc_md,
                policy=policy,
                split=split,
                slippage_pct=0.0,
                bh_baseline=bh_cache[(ds_name, split)],
            )
            if enforce_zero_ca:
                assert res["call_away_rate_pct"] == 0.0, (
                    f"HARD INVARIANT VIOLATED on {ds_name}/{split}: call_away_rate={res['call_away_rate_pct']}"
                )
                assert res["call_away_events"] == 0, (
                    f"HARD INVARIANT VIOLATED on {ds_name}/{split}: call_away_events={res['call_away_events']}"
                )
            out[ds_name][split] = _compact_metrics(res)
    return out


def _serialize_policy(policy: Dict[str, Any]) -> Dict[str, Any]:
    """Converts tuples in policy dict to JSON-friendly lists while keeping exact keys."""
    p = copy.deepcopy(policy)
    if "regime_params" in p and isinstance(p["regime_params"], dict):
        p["regime_params"] = {
            k: [v[0], v[1]] if isinstance(v, (tuple, list)) else v
            for k, v in p["regime_params"].items()
        }
    if "roll_dte_candidates" in p and isinstance(p["roll_dte_candidates"], tuple):
        p["roll_dte_candidates"] = list(p["roll_dte_candidates"])
    return p


def _rank_key(m: Dict[str, Any]) -> Tuple[float, float, float]:
    """Primary IS objective: maximize alpha_vs_bh_pct (equiv. AnnRet), tie-break Calmar then -buyback_drag."""
    return (
        float(m["alpha_vs_bh_pct"]),
        float(m["calmar_ratio"]),
        -float(m["buyback_drag_dollars"]),
    )


def _run_defense_sweep(
    base_policy: Dict[str, Any],
    n_workers: int,
) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """Sweeps all 300 (trigger x extension x max_roll_debit x tp_pct) configs on IS broad_pullback."""
    roll_triggers = [
        ("0pct_itm_atm", 0.0, None),
        ("2pct_otm", 2.0, None),
        ("delta_040", None, 0.40),
    ]
    roll_extensions = [
        ("+14d", (14,)),
        ("+21d", (21,)),
        ("+28d", (28,)),
        ("+35d", (35,)),
        ("ladder_14_35", (14, 21, 28, 35)),
    ]
    debit_caps = [
        ("credit_only_0.00", 0.0),
        ("debit_0.25", 0.25),
        ("debit_0.50", 0.50),
        ("unlimited", None),
    ]
    tp_options = [
        ("tp_50", 50.0),
        ("tp_60", 60.0),
        ("tp_70", 70.0),
        ("tp_80", 80.0),
        ("expiry", None),
    ]

    tasks: List[Tuple[str, Dict[str, Any]]] = []
    meta: Dict[str, Dict[str, Any]] = {}

    for trig_name, trig_otm, trig_delta in roll_triggers:
        for ext_name, ext_tuple in roll_extensions:
            for cap_name, cap_val in debit_caps:
                for tp_name, tp_val in tp_options:
                    key = f"{trig_name}|{ext_name}|{cap_name}|{tp_name}"
                    pol = copy.deepcopy(base_policy)
                    pol.update(
                        {
                            "roll_trigger_otm_pct": trig_otm,
                            "roll_trigger_delta": trig_delta,
                            "roll_dte_candidates": ext_tuple,
                            "max_roll_debit": cap_val,
                            "tp_pct": tp_val,
                        }
                    )
                    tasks.append((key, pol))
                    meta[key] = {
                        "roll_trigger": trig_name,
                        "roll_trigger_otm_pct": trig_otm,
                        "roll_trigger_delta": trig_delta,
                        "roll_extension": ext_name,
                        "roll_dte_candidates": list(ext_tuple),
                        "max_roll_debit_label": cap_name,
                        "max_roll_debit": cap_val,
                        "tp_label": tp_name,
                        "tp_pct": tp_val,
                    }

    results: List[Dict[str, Any]] = []
    with ProcessPoolExecutor(max_workers=n_workers, initializer=_init_worker) as pool:
        futs = [pool.submit(_eval_policy_bp_is, task) for task in tasks]
        for fut in as_completed(futs):
            key, metrics = fut.result()
            row = dict(meta[key])
            row["key"] = key
            row["is_metrics"] = metrics
            results.append(row)

    results.sort(key=lambda r: _rank_key(r["is_metrics"]), reverse=True)

    def _dim_summary(field: str) -> Dict[str, Dict[str, Any]]:
        buckets: Dict[str, List[Dict[str, Any]]] = {}
        for r in results:
            buckets.setdefault(str(r[field]), []).append(r)
        out_s: Dict[str, Dict[str, Any]] = {}
        for k, rows in buckets.items():
            rows_sorted = sorted(rows, key=lambda x: _rank_key(x["is_metrics"]), reverse=True)
            alphas = [x["is_metrics"]["alpha_vs_bh_pct"] for x in rows]
            drags = [x["is_metrics"]["buyback_drag_dollars"] for x in rows]
            out_s[k] = {
                "count": len(rows),
                "mean_alpha_vs_bh_pct": round(sum(alphas) / len(alphas), 3),
                "best_alpha_vs_bh_pct": rows_sorted[0]["is_metrics"]["alpha_vs_bh_pct"],
                "mean_buyback_drag_dollars": round(sum(drags) / len(drags), 2),
                "best_config": rows_sorted[0]["key"],
            }
        return out_s

    marginals = {
        "by_roll_trigger": _dim_summary("roll_trigger"),
        "by_roll_extension": _dim_summary("roll_extension"),
        "by_max_roll_debit": _dim_summary("max_roll_debit_label"),
        "by_tp_pct": _dim_summary("tp_label"),
    }
    return results, marginals


def main() -> None:
    t0 = time.perf_counter()
    n_workers = max(1, min(os.cpu_count() or 4, 8))
    print(f"=== Path 2: Taxable Account Covered Call Optimizer (workers={n_workers}) ===")

    cc_md = load_cc_market_data()
    datasets = load_all_datasets(cc_md)

    # Precompute B&H baselines for all 4 (dataset, split) pairs
    bh_cache: Dict[Tuple[str, str], Dict[str, Any]] = {}
    bh_results: Dict[str, Dict[str, Dict[str, Any]]] = {"broad_pullback": {}, "exact_csp": {}}
    for ds_name in ("broad_pullback", "exact_csp"):
        for split in ("IS", "OOS"):
            bh = simulate_buy_and_hold(datasets[ds_name][split], cc_md, split=split)
            bh_cache[(ds_name, split)] = bh
            bh_results[ds_name][split] = _compact_metrics(bh)

    # -----------------------------------------------------------------------
    # [1/4] Benchmarks
    # -----------------------------------------------------------------------
    print("\n[1/4] Running Benchmarks across broad_pullback & exact_csp (IS & OOS)...")

    pol_tax_drag_030 = default_taxable_policy()
    pol_tax_drag_030.update(
        {
            "taxable_mode": "tax_drag",
            "regime_params": default_regime_params(0.30, 35),
            "strong_breakout_override": None,
            "tp_pct": 60.0,
            "underwater_policy": "strict_basis",
            "allow_roll_in_tax_drag": False,
            "stcg_tax_rate": 0.30,
            "ltcg_tax_rate": 0.15,
            "tax_option_income": False,
            "call_away_policy": "reenter_stock",
        }
    )

    pol_tax_drag_015 = default_taxable_policy()
    pol_tax_drag_015.update(
        {
            "taxable_mode": "tax_drag",
            "regime_params": default_regime_params(0.15, 30),
            "strong_breakout_override": None,
            "tp_pct": 60.0,
            "underwater_policy": "strict_basis",
            "allow_roll_in_tax_drag": False,
            "stcg_tax_rate": 0.30,
            "ltcg_tax_rate": 0.15,
            "tax_option_income": False,
            "call_away_policy": "reenter_stock",
        }
    )

    pol_static_taxable = default_taxable_policy()
    pol_static_taxable.update(
        {
            "taxable_mode": "keep_shares",
            "regime_params": default_regime_params(0.15, 30),
            "strong_breakout_override": "pause",
            "tp_pct": 60.0,
            "underwater_policy": "bull_pause",
            "underwater_delta": 0.12,
            "roll_trigger_otm_pct": 1.0,
            "roll_trigger_delta": None,
            "roll_dte_candidates": (14, 21, 28, 35),
            "max_roll_debit": 0.25,
        }
    )

    benchmarks = {
        "buy_and_hold": bh_results,
        "tax_drag_030_35d": {
            "policy": _serialize_policy(pol_tax_drag_030),
            "metrics": _evaluate_all_4(pol_tax_drag_030, datasets, cc_md, bh_cache, enforce_zero_ca=False),
        },
        "tax_drag_015_30d": {
            "policy": _serialize_policy(pol_tax_drag_015),
            "metrics": _evaluate_all_4(pol_tax_drag_015, datasets, cc_md, bh_cache, enforce_zero_ca=False),
        },
        "static_taxable_015_30d": {
            "policy": _serialize_policy(pol_static_taxable),
            "metrics": _evaluate_all_4(pol_static_taxable, datasets, cc_md, bh_cache, enforce_zero_ca=True),
        },
    }

    for b_name in ("buy_and_hold", "tax_drag_030_35d", "tax_drag_015_30d", "static_taxable_015_30d"):
        m_dict = benchmarks[b_name] if b_name == "buy_and_hold" else benchmarks[b_name]["metrics"]
        bp_is = m_dict["broad_pullback"]["IS"]
        bp_oos = m_dict["broad_pullback"]["OOS"]
        print(
            f"  {b_name:24s} | BP IS: AnnRet={bp_is['annualized_total_return_pct']:+6.2f}% "
            f"(Alpha={bp_is['alpha_vs_bh_pct']:+5.2f}%, CA={bp_is['call_away_rate_pct']:4.1f}%, "
            f"Tax=${bp_is['net_tax_paid_dollars']:8,.0f}, Drag=${bp_is['buyback_drag_dollars']:7,.0f}) | "
            f"BP OOS: AnnRet={bp_oos['annualized_total_return_pct']:+6.2f}% "
            f"(Alpha={bp_oos['alpha_vs_bh_pct']:+5.2f}%, CA={bp_oos['call_away_rate_pct']:4.1f}%)"
        )

    # -----------------------------------------------------------------------
    # [2/4] Defense & Roll Mechanics Sweep on Static 0.15Δ / 30 DTE (IS broad_pullback)
    # -----------------------------------------------------------------------
    print("\n[2/4] Running 300-Config Defense & Roll Sweep on Static 0.15Δ/30d (IS broad_pullback)...")
    t_def = time.perf_counter()
    static_def_results, static_def_marginals = _run_defense_sweep(pol_static_taxable, n_workers)
    best_static_def = static_def_results[0]
    print(f"  Completed {len(static_def_results)} defense configs in {time.perf_counter() - t_def:.1f}s")
    print("  Top 5 Defense Configs (Static 0.15Δ/30d, IS broad_pullback):")
    for i, r in enumerate(static_def_results[:5], 1):
        m = r["is_metrics"]
        print(
            f"    #{i}: {r['key']:46s} | AnnRet={m['annualized_total_return_pct']:+6.2f}% "
            f"Alpha={m['alpha_vs_bh_pct']:+5.2f}% OptYld={m['option_income_yield_ann_pct']:+5.2f}% "
            f"Drag=${m['buyback_drag_dollars']:7,.0f} Rolls={m['total_rolls_executed']:4d} "
            f"BTCs={m['total_emergency_btcs']:3d} CA={m['call_away_rate_pct']:.1f}%"
        )

    # -----------------------------------------------------------------------
    # [3/4] Joint Per-Regime + Defense Optimization (Strictly on IS broad_pullback)
    # -----------------------------------------------------------------------
    # Insight: On Static 0.15Δ/30d (selling across all 6 regimes including BULL_LOW_IV),
    # unlimited debit + expiry wins only by slowing bleeding during rallies.
    # For selective regime selling, we start Stage 3A with disciplined Credit-Only ($0.00)
    # + 50% TP + 2% OTM + flexible ladder (14,21,28,35) + strict_basis + breakout pause,
    # then re-sweep all 300 defense configs on the winning 6-regime matrix (Stage 3B),
    # and run coordinate-descent refinement across all 6 regimes (Stage 3C).
    print("\n[3/4] Running Joint Per-Regime + Defense Optimization (IS broad_pullback)...")
    t_reg = time.perf_counter()

    deltas: List[Optional[float]] = [None, 0.05, 0.10, 0.15, 0.20, 0.25, 0.30]
    dtes: List[int] = [7, 14, 21, 30, 35, 45]
    regime_cands: List[Tuple[str, Optional[float], int]] = [("PAUSE", None, 30)]
    for d in deltas:
        if d is None:
            continue
        for dte in dtes:
            regime_cands.append((f"{d:.2f}d_{dte}dte", d, dte))

    seed_defense_pol = default_taxable_policy()
    seed_defense_pol.update(
        {
            "taxable_mode": "keep_shares",
            "strong_breakout_override": "pause",
            "underwater_policy": "strict_basis",
            "roll_trigger_otm_pct": 2.0,
            "roll_trigger_delta": None,
            "roll_dte_candidates": (14, 21, 28, 35),
            "max_roll_debit": 0.0,
            "tp_pct": 50.0,
        }
    )

    # Stage 3A: Isolated 6-regime sweep on IS (other 5 regimes = PAUSE)
    iso_tasks: List[Tuple[str, Dict[str, Any]]] = []
    iso_meta: Dict[str, Tuple[str, str, Optional[float], int]] = {}
    for reg in REGIMES:
        for label, d_val, dte_val in regime_cands:
            key = f"{reg}|{label}"
            pol = copy.deepcopy(seed_defense_pol)
            rp = {r: (None, 30) for r in REGIMES}
            rp[reg] = (d_val, dte_val)
            pol["regime_params"] = rp
            iso_tasks.append((key, pol))
            iso_meta[key] = (reg, label, d_val, dte_val)

    iso_by_regime: Dict[str, List[Dict[str, Any]]] = {r: [] for r in REGIMES}
    with ProcessPoolExecutor(max_workers=n_workers, initializer=_init_worker) as pool:
        futs = [pool.submit(_eval_policy_bp_is, task) for task in iso_tasks]
        for fut in as_completed(futs):
            key, metrics = fut.result()
            reg, label, d_val, dte_val = iso_meta[key]
            iso_by_regime[reg].append(
                {
                    "label": label,
                    "delta": d_val,
                    "dte": dte_val,
                    "is_metrics": metrics,
                }
            )

    isolated_matrix: Dict[str, Tuple[Optional[float], int]] = {}
    isolated_top5: Dict[str, List[Dict[str, Any]]] = {}
    print(f"  Stage 3A (Isolated 6-regime sweep under Credit-Only/50% TP, {len(iso_tasks)} runs) in {time.perf_counter() - t_reg:.1f}s:")
    for reg in REGIMES:
        rows = sorted(iso_by_regime[reg], key=lambda x: _rank_key(x["is_metrics"]), reverse=True)
        isolated_top5[reg] = rows[:5]
        w = rows[0]
        isolated_matrix[reg] = (w["delta"], w["dte"])
        m = w["is_metrics"]
        print(
            f"    {reg:14s} -> {w['label']:12s} | IS Alpha={m['alpha_vs_bh_pct']:+6.3f}% "
            f"OptYld={m['option_income_yield_ann_pct']:+6.3f}% ShGr={m['share_count_growth_pct']:+6.3f}% "
            f"Drag=${m['buyback_drag_dollars']:8,.0f} Trades={m['total_cc_trades']:4d}"
        )

    # Stage 3B: Re-sweep all 300 Defense & Roll Mechanics configs on the Stage 3A selective matrix (IS)
    print("\n  Stage 3B: Re-sweeping all 300 Defense & Roll configs on Stage 3A selective matrix (IS)...")
    t_def2 = time.perf_counter()
    stage3b_base = copy.deepcopy(seed_defense_pol)
    stage3b_base["regime_params"] = dict(isolated_matrix)
    selective_def_results, selective_def_marginals = _run_defense_sweep(stage3b_base, n_workers)
    best_sel_def = selective_def_results[0]
    print(f"  Completed 300 selective defense configs in {time.perf_counter() - t_def2:.1f}s")
    print("  Top 5 Defense Configs (Selective 6-Regime Matrix, IS broad_pullback):")
    for i, r in enumerate(selective_def_results[:5], 1):
        m = r["is_metrics"]
        print(
            f"    #{i}: {r['key']:46s} | AnnRet={m['annualized_total_return_pct']:+6.2f}% "
            f"Alpha={m['alpha_vs_bh_pct']:+5.2f}% OptYld={m['option_income_yield_ann_pct']:+5.2f}% "
            f"ShGr={m['share_count_growth_pct']:+5.2f}% Drag=${m['buyback_drag_dollars']:7,.0f} "
            f"Rolls={m['total_rolls_executed']:3d} BTCs={m['total_emergency_btcs']:3d} CA={m['call_away_rate_pct']:.1f}%"
        )

    # Lock Stage 3B winning defense parameters
    winning_defense_base = copy.deepcopy(stage3b_base)
    winning_defense_base.update(
        {
            "roll_trigger_otm_pct": best_sel_def["roll_trigger_otm_pct"],
            "roll_trigger_delta": best_sel_def["roll_trigger_delta"],
            "roll_dte_candidates": tuple(best_sel_def["roll_dte_candidates"]),
            "max_roll_debit": best_sel_def["max_roll_debit"],
            "tp_pct": best_sel_def["tp_pct"],
        }
    )

    # Stage 3C: Coordinate-descent refinement across all 6 regimes on IS using Stage 3B winning defense
    print("\n  Stage 3C: Coordinate-descent refinement across all 6 regimes on IS...")
    t_cd = time.perf_counter()
    current_matrix = dict(isolated_matrix)
    cd_history: List[Dict[str, Any]] = []

    with ProcessPoolExecutor(max_workers=n_workers, initializer=_init_worker) as pool:
        for reg in REGIMES:
            cd_tasks: List[Tuple[str, Dict[str, Any]]] = []
            cd_meta: Dict[str, Tuple[str, Optional[float], int]] = {}
            for label, d_val, dte_val in regime_cands:
                key = f"{reg}|{label}"
                pol = copy.deepcopy(winning_defense_base)
                rp = dict(current_matrix)
                rp[reg] = (d_val, dte_val)
                pol["regime_params"] = rp
                cd_tasks.append((key, pol))
                cd_meta[key] = (label, d_val, dte_val)

            cd_rows: List[Dict[str, Any]] = []
            futs = [pool.submit(_eval_policy_bp_is, task) for task in cd_tasks]
            for fut in as_completed(futs):
                key, metrics = fut.result()
                label, d_val, dte_val = cd_meta[key]
                cd_rows.append({"label": label, "delta": d_val, "dte": dte_val, "is_metrics": metrics})

            cd_rows.sort(key=lambda x: _rank_key(x["is_metrics"]), reverse=True)
            best_r = cd_rows[0]
            old_val = current_matrix[reg]
            new_val = (best_r["delta"], best_r["dte"])
            current_matrix[reg] = new_val
            m = best_r["is_metrics"]
            changed = old_val != new_val
            cd_history.append(
                {
                    "regime": reg,
                    "from": [old_val[0], old_val[1]],
                    "to": [new_val[0], new_val[1]],
                    "changed": changed,
                    "is_alpha_vs_bh_pct": m["alpha_vs_bh_pct"],
                    "is_ann_ret_pct": m["annualized_total_return_pct"],
                    "top3": [
                        {
                            "label": r["label"],
                            "delta": r["delta"],
                            "dte": r["dte"],
                            "alpha_vs_bh_pct": r["is_metrics"]["alpha_vs_bh_pct"],
                            "opt_yield_pct": r["is_metrics"]["option_income_yield_ann_pct"],
                            "buyback_drag_dollars": r["is_metrics"]["buyback_drag_dollars"],
                        }
                        for r in cd_rows[:3]
                    ],
                }
            )
            print(
                f"    {reg:14s}: {old_val} -> {new_val} {'(UPDATED)' if changed else '(kept)   '} | "
                f"Unified IS AnnRet={m['annualized_total_return_pct']:+6.2f}% "
                f"(Alpha={m['alpha_vs_bh_pct']:+5.2f}%, OptYld={m['option_income_yield_ann_pct']:+5.2f}%, "
                f"ShGr={m['share_count_growth_pct']:+5.2f}%, Drag=${m['buyback_drag_dollars']:7,.0f})"
            )

    print(f"  Stage 3C completed in {time.perf_counter() - t_cd:.1f}s")

    # Stage 3D: Breakout override & Underwater policy ablation on unified 6-regime policy (IS)
    print("\n  Stage 3D: Ablating strong_breakout_override & underwater_policy on IS...")
    abl_tasks: List[Tuple[str, Dict[str, Any]]] = []
    abl_meta: Dict[str, Tuple[Any, str]] = {}
    for brk in ("pause", None):
        for uw in ("strict_basis", "low_delta_below_basis", "bull_pause"):
            key = f"brk={brk}|uw={uw}"
            pol = copy.deepcopy(winning_defense_base)
            pol["regime_params"] = dict(current_matrix)
            pol["strong_breakout_override"] = brk
            pol["underwater_policy"] = uw
            abl_tasks.append((key, pol))
            abl_meta[key] = (brk, uw)

    abl_rows: List[Dict[str, Any]] = []
    with ProcessPoolExecutor(max_workers=n_workers, initializer=_init_worker) as pool:
        futs = [pool.submit(_eval_policy_bp_is, task) for task in abl_tasks]
        for fut in as_completed(futs):
            key, metrics = fut.result()
            brk, uw = abl_meta[key]
            abl_rows.append(
                {
                    "key": key,
                    "strong_breakout_override": brk,
                    "underwater_policy": uw,
                    "is_metrics": metrics,
                }
            )
    abl_rows.sort(key=lambda r: _rank_key(r["is_metrics"]), reverse=True)
    for r in abl_rows:
        m = r["is_metrics"]
        print(
            f"    {r['key']:36s} | IS AnnRet={m['annualized_total_return_pct']:+6.2f}% "
            f"Alpha={m['alpha_vs_bh_pct']:+5.2f}% OptYld={m['option_income_yield_ann_pct']:+5.2f}% "
            f"ShGr={m['share_count_growth_pct']:+5.2f}% Drag=${m['buyback_drag_dollars']:7,.0f}"
        )

    best_abl = abl_rows[0]

    # Assemble final winning Taxable policy (selected strictly on IS)
    winning_taxable_policy = copy.deepcopy(winning_defense_base)
    winning_taxable_policy["regime_params"] = dict(current_matrix)
    winning_taxable_policy["strong_breakout_override"] = best_abl["strong_breakout_override"]
    winning_taxable_policy["underwater_policy"] = best_abl["underwater_policy"]

    # Also build an apples-to-apples Tax-Drag version of the winning 6-regime matrix
    winning_matrix_tax_drag = copy.deepcopy(winning_taxable_policy)
    winning_matrix_tax_drag.update(
        {
            "taxable_mode": "tax_drag",
            "allow_roll_in_tax_drag": False,
            "stcg_tax_rate": 0.30,
            "ltcg_tax_rate": 0.15,
            "call_away_policy": "reenter_stock",
        }
    )

    # -----------------------------------------------------------------------
    # [4/4] Untouched OOS Validation across BOTH datasets
    # -----------------------------------------------------------------------
    print("\n[4/4] Validating Winning Taxable Policy UNTOUCHED on OOS (broad_pullback & exact_csp)...")

    eval_winning = _evaluate_all_4(winning_taxable_policy, datasets, cc_md, bh_cache, enforce_zero_ca=True)
    eval_winning_tax_drag = _evaluate_all_4(winning_matrix_tax_drag, datasets, cc_md, bh_cache, enforce_zero_ca=False)

    comparison_summary: Dict[str, Dict[str, Dict[str, Any]]] = {"broad_pullback": {}, "exact_csp": {}}
    for ds_name in ("broad_pullback", "exact_csp"):
        for split in ("IS", "OOS"):
            w_m = eval_winning[ds_name][split]
            bh_m = benchmarks["buy_and_hold"][ds_name][split]
            td030_m = benchmarks["tax_drag_030_35d"]["metrics"][ds_name][split]
            td015_m = benchmarks["tax_drag_015_30d"]["metrics"][ds_name][split]
            tdwin_m = eval_winning_tax_drag[ds_name][split]
            st_m = benchmarks["static_taxable_015_30d"]["metrics"][ds_name][split]

            comparison_summary[ds_name][split] = {
                "winning_taxable": w_m,
                "buy_and_hold_ann_ret_pct": bh_m["annualized_total_return_pct"],
                "alpha_vs_bh_pct": round(w_m["annualized_total_return_pct"] - bh_m["annualized_total_return_pct"], 3),
                "alpha_vs_tax_drag_030_35d_pct": round(
                    w_m["annualized_total_return_pct"] - td030_m["annualized_total_return_pct"], 3
                ),
                "alpha_vs_tax_drag_015_30d_pct": round(
                    w_m["annualized_total_return_pct"] - td015_m["annualized_total_return_pct"], 3
                ),
                "alpha_vs_winning_matrix_tax_drag_pct": round(
                    w_m["annualized_total_return_pct"] - tdwin_m["annualized_total_return_pct"], 3
                ),
                "alpha_vs_static_taxable_015_30d_pct": round(
                    w_m["annualized_total_return_pct"] - st_m["annualized_total_return_pct"], 3
                ),
            }

            print(
                f"  [{ds_name:14s} | {split:3s}] "
                f"WinTax={w_m['annualized_total_return_pct']:+6.2f}% | "
                f"B&H={bh_m['annualized_total_return_pct']:+6.2f}% (Alpha={w_m['alpha_vs_bh_pct']:+5.2f}%) | "
                f"TaxDrag(0.30/35d)={td030_m['annualized_total_return_pct']:+6.2f}% "
                f"(vsTD={w_m['annualized_total_return_pct'] - td030_m['annualized_total_return_pct']:+5.2f}%) | "
                f"TaxDrag(WinMat)={tdwin_m['annualized_total_return_pct']:+6.2f}% "
                f"(vsWinTD={w_m['annualized_total_return_pct'] - tdwin_m['annualized_total_return_pct']:+5.2f}%) | "
                f"OptYld={w_m['option_income_yield_ann_pct']:+5.2f}% | "
                f"ShGr={w_m['share_count_growth_pct']:+5.2f}% | "
                f"Drag=${w_m['buyback_drag_dollars']:7,.0f} | "
                f"CA={w_m['call_away_rate_pct']:.1f}% ({w_m['call_away_events']} ev)"
            )

    output_payload = {
        "metadata": {
            "path": "Path 2 - Taxable Account (Hard 0.0% Call-Away Invariant)",
            "is_window": "2024-12-02..2025-11-30",
            "oos_window": "2025-12-01..2026-12-01",
            "training_dataset": "broad_pullback (IS, n=404)",
            "validation_datasets": ["broad_pullback (OOS, n=502)", "exact_csp (IS, n=18; OOS, n=44)"],
            "runtime_seconds": round(time.perf_counter() - t0, 2),
        },
        "benchmarks": benchmarks,
        "defense_sweep_static_015_30d": {
            "total_configs_tested": len(static_def_results),
            "winner": best_static_def,
            "top_10": static_def_results[:10],
            "marginals": static_def_marginals,
        },
        "defense_sweep_selective_matrix": {
            "total_configs_tested": len(selective_def_results),
            "winner": best_sel_def,
            "top_10": selective_def_results[:10],
            "marginals": selective_def_marginals,
        },
        "regime_optimization": {
            "stage_3a_isolated_matrix": {k: [v[0], v[1]] for k, v in isolated_matrix.items()},
            "stage_3a_top5_per_regime": isolated_top5,
            "stage_3c_coordinate_descent_history": cd_history,
            "stage_3d_breakout_underwater_ablation": abl_rows,
        },
        "winning_taxable_policy": _serialize_policy(winning_taxable_policy),
        "winning_taxable_metrics": eval_winning,
        "winning_matrix_tax_drag_metrics": eval_winning_tax_drag,
        "comparison_summary": comparison_summary,
    }

    with open(RESULTS_PATH, "w", encoding="utf-8") as f:
        json.dump(output_payload, f, indent=2)

    print(f"\nSaved structured results to {RESULTS_PATH} (total runtime: {time.perf_counter() - t0:.1f}s)")


if __name__ == "__main__":
    main()
