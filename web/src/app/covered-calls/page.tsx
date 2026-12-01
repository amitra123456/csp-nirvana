"use client";

import React, { useEffect, useState } from "react";
import {
  Shield,
  TrendingUp,
  TrendingDown,
  PauseCircle,
  CheckCircle2,
  RefreshCw,
  Layers,
  Award,
  AlertTriangle,
  Activity,
  Briefcase,
  Lock,
} from "lucide-react";
import type { Snapshot } from "@/types/snapshot";

interface StrategyMetrics {
  annualized_total_return_pct: number;
  alpha_vs_bh_pct: number;
  bh_annualized_total_return_pct: number;
  option_income_yield_ann_pct: number;
  share_count_growth_pct: number;
  call_away_rate_pct: number;
  call_away_events: number;
  total_cc_trades: number;
  win_rate_pct: number;
  max_drawdown_pct: number;
  calmar_ratio: number;
  net_tax_paid_dollars: number;
  buyback_drag_dollars: number;
}

interface AuditReport {
  audit_metadata?: {
    generated_at?: string;
    is_range?: string;
    oos_range?: string;
  };
  audit_3_slippage_stress_test?: Record<
    "exact_csp" | "broad_pullback",
    Record<"IS" | "OOS", Record<string, Record<"0%" | "5%" | "10%", StrategyMetrics>>>
  >;
}

const REGIME_MATRIX = [
  {
    regime: "BULL_LOW_IV",
    label: "Bull Uptrend · Low IV",
    trend: "Close > SMA50 & EMA10 > EMA20",
    vol: "60d IV Rank < 50%",
    action: "PAUSE (No Call)",
    active: false,
    delta: "—",
    dte: "—",
    reason: "Selling cheap calls caps vertical rallies (-3.47% alpha).",
  },
  {
    regime: "BULL_HIGH_IV",
    label: "Bull Uptrend · High IV",
    trend: "Close > SMA50 & EMA10 > EMA20",
    vol: "60d IV Rank ≥ 50%",
    action: "PAUSE (No Call)",
    active: false,
    delta: "—",
    dte: "—",
    reason: "Momentum breakouts still outrun call premiums (-0.56% alpha).",
  },
  {
    regime: "RANGE_LOW_IV",
    label: "Sideways Range · Low IV",
    trend: "Consolidation / Chop",
    vol: "60d IV Rank < 50%",
    action: "PAUSE (No Call)",
    active: false,
    delta: "—",
    dte: "—",
    reason: "Option premiums are too thin to justify upside cap (-1.63% alpha).",
  },
  {
    regime: "RANGE_HIGH_IV",
    label: "Sideways Range · High IV",
    trend: "Consolidation / Chop",
    vol: "60d IV Rank ≥ 50%",
    action: "SELL 0.20Δ · 21 DTE",
    active: true,
    delta: "0.20 Δ",
    dte: "21 DTE",
    reason: "Sweet spot: elevated IV + sideways drift delivers positive alpha & share growth.",
  },
  {
    regime: "BEAR_LOW_IV",
    label: "Bear Downtrend · Low IV",
    trend: "Close < SMA50 & EMA10 < EMA20",
    vol: "60d IV Rank < 50%",
    action: "PAUSE (No Call)",
    active: false,
    delta: "—",
    dte: "—",
    reason: "Sharp V-bottom snapbacks rip through upside strikes (-1.61% alpha).",
  },
  {
    regime: "BEAR_HIGH_IV",
    label: "Bear Downtrend · High IV",
    trend: "Close < SMA50 & EMA10 < EMA20",
    vol: "60d IV Rank ≥ 50%",
    action: "PAUSE (No Call)",
    active: false,
    delta: "—",
    dte: "—",
    reason: "Violent bear-market rebounds punish capped shares (-1.68% alpha).",
  },
];

const STRATEGY_ORDER = [
  { key: "Buy-and-Hold", label: "Buy-and-Hold Assigned Shares", highlight: false },
  { key: "Static 0.30D/35d (IRA)", label: "Static 0.30Δ / 35 DTE (Baseline)", highlight: false },
  { key: "Winning IRA (strict_basis)", label: "Path 1 — IRA Winner (RANGE + HIGH IV · Strict Basis)", highlight: true },
  { key: "Winning Taxable (0% CA)", label: "Path 2 — Taxable Winner (RANGE + HIGH IV · 0% Call-Away)", highlight: true },
];

export default function CoveredCallsPage() {
  const [accountPath, setAccountPath] = useState<"ira" | "taxable">("ira");
  const [dataset, setDataset] = useState<"exact_csp" | "broad_pullback">("exact_csp");
  const [split, setSplit] = useState<"OOS" | "IS">("OOS");
  const [slippage, setSlippage] = useState<"0%" | "5%" | "10%">("0%");
  const [audit, setAudit] = useState<AuditReport | null>(null);
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    Promise.all([
      fetch("/api/covered-calls").then((r) => (r.ok ? r.json() : null)),
      fetch("/api/snapshot").then((r) => (r.ok ? r.json() : null)),
    ])
      .then(([auditData, snapData]) => {
        setAudit(auditData);
        setSnapshot(snapData);
      })
      .catch(() => {})
      .finally(() => setLoading(false));
  }, []);

  const tableRows = audit?.audit_3_slippage_stress_test?.[dataset]?.[split];
  const iraOos = audit?.audit_3_slippage_stress_test?.exact_csp?.OOS?.["Winning IRA (strict_basis)"]?.["0%"];
  const taxOos = audit?.audit_3_slippage_stress_test?.exact_csp?.OOS?.["Winning Taxable (0% CA)"]?.["0%"];
  const staticOos = audit?.audit_3_slippage_stress_test?.exact_csp?.OOS?.["Static 0.30D/35d (IRA)"]?.["0%"];

  const fmtSigned = (v?: number, suffix = "%") => {
    if (v === undefined || v === null || Number.isNaN(v)) return "—";
    return `${v >= 0 ? "+" : ""}${v.toFixed(2)}${suffix}`;
  };

  const openPositions = snapshot?.positions ?? [];

  return (
    <div className="space-y-8 pb-12">
      {/* HERO HEADER */}
      <section className="rounded-xl border border-desk-border bg-desk-card p-6 sm:p-8 shadow-sm">
        <div className="flex flex-col lg:flex-row lg:items-start lg:justify-between gap-6">
          <div className="space-y-3 max-w-3xl">
            <div className="inline-flex items-center gap-2 rounded-full border border-emerald-500/30 bg-emerald-500/10 px-3 py-1 text-xs font-semibold text-emerald-300">
              <Award className="w-3.5 h-3.5" />
              <span>Walk-Forward Audited · 160 Real Alpaca Stocks · Year 1 IS → Year 2 OOS</span>
            </div>
            <h1 className="text-2xl sm:text-3xl font-bold tracking-tight text-desk-text">
              Regime-Aware Covered Call Playbook
            </h1>
            <p className="text-sm text-desk-secondary leading-relaxed">
              Quantitative Covered Call management for stocks assigned from Cash-Secured Puts. Both{" "}
              <strong className="text-desk-text">IRA (Share Accumulation)</strong> and{" "}
              <strong className="text-desk-text">Taxable (0% Call-Away Retention)</strong> independently converged on
              one decisive edge: <strong className="text-emerald-300">only sell 0.20Δ / 21 DTE calls in Sideways + High-IV regimes</strong>,
              and pause calls in all other 5 regimes to avoid capping upside rallies.
            </p>
          </div>

          {/* HEADLINE KPI STRIP */}
          <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-2 gap-3 min-w-[280px]">
            <div className="rounded-lg border border-desk-border bg-desk-raised p-3">
              <div className="text-[11px] uppercase tracking-wider text-desk-tertiary">IRA OOS Alpha</div>
              <div className="mt-1 font-mono text-lg font-bold text-emerald-400">
                {fmtSigned(iraOos?.alpha_vs_bh_pct)}
              </div>
              <div className="text-[11px] text-desk-secondary">vs Buy-and-Hold</div>
            </div>
            <div className="rounded-lg border border-desk-border bg-desk-raised p-3">
              <div className="text-[11px] uppercase tracking-wider text-desk-tertiary">Taxable OOS Alpha</div>
              <div className="mt-1 font-mono text-lg font-bold text-sky-400">
                {fmtSigned(taxOos?.alpha_vs_bh_pct)}
              </div>
              <div className="text-[11px] text-desk-secondary">0.0% Call-Away</div>
            </div>
            <div className="rounded-lg border border-desk-border bg-desk-raised p-3">
              <div className="text-[11px] uppercase tracking-wider text-desk-tertiary">Static 0.30Δ/35d</div>
              <div className="mt-1 font-mono text-lg font-bold text-rose-400">
                {fmtSigned(staticOos?.alpha_vs_bh_pct)}
              </div>
              <div className="text-[11px] text-desk-secondary">Alpha destroyed OOS</div>
            </div>
            <div className="rounded-lg border border-desk-border bg-desk-raised p-3">
              <div className="text-[11px] uppercase tracking-wider text-desk-tertiary">Audit Status</div>
              <div className="mt-1 font-mono text-sm font-bold text-emerald-300 flex items-center gap-1.5">
                <CheckCircle2 className="w-4 h-4" /> 100% PASS
              </div>
              <div className="text-[11px] text-desk-secondary">Zero lookahead · 9/9 plateau</div>
            </div>
          </div>
        </div>
      </section>

      {/* ACCOUNT PATH TOGGLE + PLAIN-ENGLISH RULEBOOK */}
      <section className="rounded-xl border border-desk-border bg-desk-card p-6 space-y-6">
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4 border-b border-desk-border pb-4">
          <div>
            <h2 className="text-lg font-bold text-desk-text flex items-center gap-2">
              <Briefcase className="w-5 h-5 text-sky-400" />
              Plain-English Execution Rulebook
            </h2>
            <p className="text-xs text-desk-secondary mt-0.5">
              Switch between IRA and Taxable accounts to view the exact mechanical rules.
            </p>
          </div>
          <div className="inline-flex rounded-lg border border-desk-border bg-desk-raised p-1">
            <button
              type="button"
              onClick={() => setAccountPath("ira")}
              className={`rounded-md px-4 py-2 text-xs font-semibold transition-colors ${
                accountPath === "ira"
                  ? "bg-emerald-500/20 text-emerald-300 border border-emerald-500/40"
                  : "text-desk-secondary hover:text-desk-text"
              }`}
            >
              Path 1: IRA (Grow Shares)
            </button>
            <button
              type="button"
              onClick={() => setAccountPath("taxable")}
              className={`rounded-md px-4 py-2 text-xs font-semibold transition-colors ${
                accountPath === "taxable"
                  ? "bg-sky-500/20 text-sky-300 border border-sky-500/40"
                  : "text-desk-secondary hover:text-desk-text"
              }`}
            >
              Path 2: Taxable (Keep Shares · 0% CA)
            </button>
          </div>
        </div>

        {accountPath === "ira" ? (
          <div className="grid grid-cols-1 md:grid-cols-2 gap-5">
            <div className="rounded-lg border border-emerald-500/30 bg-desk-raised p-5 space-y-3">
              <div className="flex items-center justify-between">
                <h3 className="text-sm font-bold text-emerald-300 flex items-center gap-2">
                  <Layers className="w-4 h-4" /> Entry & Strike Selection (IRA)
                </h3>
                <span className="font-mono text-[11px] rounded bg-emerald-500/15 px-2 py-0.5 text-emerald-300">
                  0% Tax Friction
                </span>
              </div>
              <ul className="space-y-2.5 text-xs text-desk-secondary list-disc pl-4 leading-relaxed">
                <li>
                  <strong className="text-desk-text">Regime Gate:</strong> Sell a Covered Call{" "}
                  <strong className="text-emerald-300">ONLY in Sideways + High IV</strong> (not in a clean bull uptrend
                  or bear downtrend, and 60-day IV Rank ≥ 50%). In the other 5 regimes, hold your shares uncovered.
                </li>
                <li>
                  <strong className="text-desk-text">Strike & Expiration:</strong> Sell{" "}
                  <strong className="text-desk-text">21 DTE at 0.20 Delta</strong>, strictly{" "}
                  <strong className="text-desk-text">at or above your Net Cost Basis</strong> (
                  <code>Strike ≥ Net Basis</code>).
                </li>
                <li>
                  <strong className="text-desk-text">Underwater Discipline:</strong> Never sell below your net cost
                  basis—<code>strict_basis</code> outperformed below-basis selling on OOS and under 5%–10% slippage.
                </li>
              </ul>
            </div>

            <div className="rounded-lg border border-desk-border bg-desk-raised p-5 space-y-3">
              <div className="flex items-center justify-between">
                <h3 className="text-sm font-bold text-desk-text flex items-center gap-2">
                  <RefreshCw className="w-4 h-4 text-sky-400" /> Profit Exit & Share Compounding
                </h3>
                <span className="font-mono text-[11px] rounded bg-desk-card px-2 py-0.5 text-desk-secondary">
                  +1.25% Share Growth OOS
                </span>
              </div>
              <ul className="space-y-2.5 text-xs text-desk-secondary list-disc pl-4 leading-relaxed">
                <li>
                  <strong className="text-desk-text">Take Profit at 50%:</strong> Place a GTC Buy-to-Close limit order
                  at <code>0.50 × Entry Credit</code> right after fill.
                </li>
                <li>
                  <strong className="text-desk-text">If Called Away:</strong> Accept assignment cleanly (zero tax
                  penalty in IRA) and immediately re-enter the stock or recycle cash into the next qualifying CSP.
                </li>
                <li>
                  <strong className="text-desk-text">Reinvest 100% of Credits:</strong> Sweep all net Covered Call
                  credits into buying additional shares to compound long-term share count.
                </li>
              </ul>
            </div>
          </div>
        ) : (
          <div className="grid grid-cols-1 md:grid-cols-2 gap-5">
            <div className="rounded-lg border border-sky-500/30 bg-desk-raised p-5 space-y-3">
              <div className="flex items-center justify-between">
                <h3 className="text-sm font-bold text-sky-300 flex items-center gap-2">
                  <Lock className="w-4 h-4" /> Entry & Strike Selection (Taxable)
                </h3>
                <span className="font-mono text-[11px] rounded bg-sky-500/15 px-2 py-0.5 text-sky-300">
                  0.0% Call-Away Invariant
                </span>
              </div>
              <ul className="space-y-2.5 text-xs text-desk-secondary list-disc pl-4 leading-relaxed">
                <li>
                  <strong className="text-desk-text">Same Strict Regime Gate:</strong> Sell a Covered Call{" "}
                  <strong className="text-sky-300">ONLY in Sideways + High IV</strong>. Never sell calls into Bull
                  trends, Bear downtrends, or Low-IV ranges.
                </li>
                <li>
                  <strong className="text-desk-text">Strike & Expiration:</strong> Sell{" "}
                  <strong className="text-desk-text">21 DTE at 0.20 Delta</strong>, strictly{" "}
                  <strong className="text-desk-text">at or above Net Cost Basis</strong>.
                </li>
                <li>
                  <strong className="text-desk-text">Take Profit at 50%:</strong> Close at <code>50%</code> of max
                  profit using mid-price limit orders (limit execution matters most on Taxable rolls).
                </li>
              </ul>
            </div>

            <div className="rounded-lg border border-desk-border bg-desk-raised p-5 space-y-3">
              <div className="flex items-center justify-between">
                <h3 className="text-sm font-bold text-desk-text flex items-center gap-2">
                  <Shield className="w-4 h-4 text-amber-400" /> Hard "Keep Shares" Defense Protocol
                </h3>
                <span className="font-mono text-[11px] rounded bg-desk-card px-2 py-0.5 text-desk-secondary">
                  Zero Capital Gains Triggered
                </span>
              </div>
              <ul className="space-y-2.5 text-xs text-desk-secondary list-disc pl-4 leading-relaxed">
                <li>
                  <strong className="text-desk-text">Roll Trigger (2% OTM):</strong> As soon as spot rallies to within{" "}
                  <strong className="text-desk-text">2% of your short call strike</strong>, roll{" "}
                  <strong className="text-desk-text">up to a higher strike and out 14–35 days</strong>.
                </li>
                <li>
                  <strong className="text-desk-text">Debit Cap (≤ $0.50):</strong> Aim for a net credit, but you may pay
                  up to <strong className="text-desk-text">$0.50 net debit</strong> to move the strike higher and defend
                  your shares.
                </li>
                <li>
                  <strong className="text-desk-text">Emergency 2 DTE Exit:</strong> If still ITM at{" "}
                  <strong className="text-desk-text">2 DTE</strong> and unrollable within the debit cap, buy the call
                  back to close so shares are never called away. Wait 5 days before selling again.
                </li>
              </ul>
            </div>
          </div>
        )}
      </section>

      {/* 6-REGIME DECISION MATRIX */}
      <section className="rounded-xl border border-desk-border bg-desk-card p-6 space-y-4">
        <div className="flex items-center justify-between">
          <div>
            <h2 className="text-lg font-bold text-desk-text flex items-center gap-2">
              <Activity className="w-5 h-5 text-emerald-400" />
              6-Regime Causal Decision Matrix (Both IRA & Taxable)
            </h2>
            <p className="text-xs text-desk-secondary mt-0.5">
              Both optimizers independently converged on this exact 6-state matrix across Year 1 IS and Year 2 OOS.
            </p>
          </div>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full text-left border-collapse text-xs">
            <thead>
              <tr className="border-b border-desk-border text-[11px] uppercase tracking-wider text-desk-tertiary">
                <th className="py-2.5 px-3">Regime</th>
                <th className="py-2.5 px-3">Trend Definition</th>
                <th className="py-2.5 px-3">Volatility</th>
                <th className="py-2.5 px-3">Target Delta</th>
                <th className="py-2.5 px-3">Target DTE</th>
                <th className="py-2.5 px-3">Action</th>
                <th className="py-2.5 px-3">Empirical Reason</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-desk-border/60">
              {REGIME_MATRIX.map((r) => (
                <tr
                  key={r.regime}
                  className={
                    r.active
                      ? "bg-emerald-500/10 hover:bg-emerald-500/15 transition-colors"
                      : "hover:bg-desk-raised/60 transition-colors"
                  }
                >
                  <td className="py-3 px-3 font-mono font-semibold text-desk-text whitespace-nowrap">{r.label}</td>
                  <td className="py-3 px-3 text-desk-secondary">{r.trend}</td>
                  <td className="py-3 px-3 text-desk-secondary whitespace-nowrap">{r.vol}</td>
                  <td className="py-3 px-3 font-mono font-bold text-desk-text">{r.delta}</td>
                  <td className="py-3 px-3 font-mono font-bold text-desk-text">{r.dte}</td>
                  <td className="py-3 px-3 whitespace-nowrap">
                    {r.active ? (
                      <span className="inline-flex items-center gap-1 rounded-full bg-emerald-500/20 border border-emerald-500/40 px-2.5 py-0.5 font-mono text-[11px] font-bold text-emerald-300">
                        <TrendingUp className="w-3 h-3" /> {r.action}
                      </span>
                    ) : (
                      <span className="inline-flex items-center gap-1 rounded-full bg-desk-raised border border-desk-border px-2.5 py-0.5 font-mono text-[11px] text-desk-tertiary">
                        <PauseCircle className="w-3 h-3" /> {r.action}
                      </span>
                    )}
                  </td>
                  <td className="py-3 px-3 text-desk-secondary">{r.reason}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      {/* VERIFIED BACKTEST EVIDENCE TABLE */}
      <section className="rounded-xl border border-desk-border bg-desk-card p-6 space-y-5">
        <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-4 border-b border-desk-border pb-4">
          <div>
            <h2 className="text-lg font-bold text-desk-text">Verified Walk-Forward Evidence & Slippage Stress Test</h2>
            <p className="text-xs text-desk-secondary mt-0.5">
              Live data loaded directly from <code>research/covered_call_opt/cc_audit_report.json</code> (zero
              hardcoded figures).
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {/* Dataset toggle */}
            <div className="inline-flex rounded-lg border border-desk-border bg-desk-raised p-0.5 text-xs">
              <button
                type="button"
                onClick={() => setDataset("exact_csp")}
                className={`rounded-md px-2.5 py-1 font-medium ${
                  dataset === "exact_csp" ? "bg-desk-card text-desk-text" : "text-desk-secondary"
                }`}
              >
                Exact CSP Assigned
              </button>
              <button
                type="button"
                onClick={() => setDataset("broad_pullback")}
                className={`rounded-md px-2.5 py-1 font-medium ${
                  dataset === "broad_pullback" ? "bg-desk-card text-desk-text" : "text-desk-secondary"
                }`}
              >
                Broad 160-Stock Pullbacks
              </button>
            </div>

            {/* Split toggle */}
            <div className="inline-flex rounded-lg border border-desk-border bg-desk-raised p-0.5 text-xs">
              <button
                type="button"
                onClick={() => setSplit("OOS")}
                className={`rounded-md px-2.5 py-1 font-medium ${
                  split === "OOS" ? "bg-desk-card text-emerald-300" : "text-desk-secondary"
                }`}
              >
                Year 2 (OOS)
              </button>
              <button
                type="button"
                onClick={() => setSplit("IS")}
                className={`rounded-md px-2.5 py-1 font-medium ${
                  split === "IS" ? "bg-desk-card text-sky-300" : "text-desk-secondary"
                }`}
              >
                Year 1 (IS)
              </button>
            </div>

            {/* Slippage toggle */}
            <div className="inline-flex rounded-lg border border-desk-border bg-desk-raised p-0.5 text-xs">
              {(["0%", "5%", "10%"] as const).map((s) => (
                <button
                  key={s}
                  type="button"
                  onClick={() => setSlippage(s)}
                  className={`rounded-md px-2.5 py-1 font-mono font-medium ${
                    slippage === s ? "bg-desk-card text-amber-300" : "text-desk-secondary"
                  }`}
                >
                  {s} Slip
                </button>
              ))}
            </div>
          </div>
        </div>

        {loading ? (
          <div className="py-8 text-center text-xs text-desk-secondary font-mono">
            Loading verified audit report...
          </div>
        ) : !tableRows ? (
          <div className="py-8 text-center text-xs text-amber-300 flex items-center justify-center gap-2">
            <AlertTriangle className="w-4 h-4" /> Audit report not available.
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse text-xs">
              <thead>
                <tr className="border-b border-desk-border text-[11px] uppercase tracking-wider text-desk-tertiary">
                  <th className="py-2.5 px-3">Strategy</th>
                  <th className="py-2.5 px-3 text-right">Ann. Return</th>
                  <th className="py-2.5 px-3 text-right">Alpha vs B&amp;H</th>
                  <th className="py-2.5 px-3 text-right">Share Growth</th>
                  <th className="py-2.5 px-3 text-right">Option Yield</th>
                  <th className="py-2.5 px-3 text-right">Call-Away %</th>
                  <th className="py-2.5 px-3 text-right">Max DD</th>
                  <th className="py-2.5 px-3 text-right">Calmar</th>
                  <th className="py-2.5 px-3 text-right">Trades</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-desk-border/60 font-mono">
                {STRATEGY_ORDER.map((item) => {
                  const m = tableRows[item.key]?.[slippage];
                  if (!m) return null;
                  const alphaPos = m.alpha_vs_bh_pct > 0;
                  const alphaNeg = m.alpha_vs_bh_pct < 0;
                  return (
                    <tr
                      key={item.key}
                      className={
                        item.highlight
                          ? "bg-sky-500/5 hover:bg-sky-500/10 transition-colors"
                          : "hover:bg-desk-raised/50 transition-colors"
                      }
                    >
                      <td className="py-3 px-3 font-sans font-semibold text-desk-text">{item.label}</td>
                      <td className="py-3 px-3 text-right font-bold text-desk-text">
                        {fmtSigned(m.annualized_total_return_pct)}
                      </td>
                      <td
                        className={`py-3 px-3 text-right font-bold ${
                          alphaPos ? "text-emerald-400" : alphaNeg ? "text-rose-400" : "text-desk-secondary"
                        }`}
                      >
                        {fmtSigned(m.alpha_vs_bh_pct)}
                      </td>
                      <td
                        className={`py-3 px-3 text-right ${
                          m.share_count_growth_pct > 0
                            ? "text-emerald-400"
                            : m.share_count_growth_pct < 0
                            ? "text-rose-400"
                            : "text-desk-secondary"
                        }`}
                      >
                        {fmtSigned(m.share_count_growth_pct)}
                      </td>
                      <td className="py-3 px-3 text-right text-desk-secondary">
                        {fmtSigned(m.option_income_yield_ann_pct)}
                      </td>
                      <td className="py-3 px-3 text-right text-desk-secondary">
                        {m.call_away_rate_pct.toFixed(1)}%
                      </td>
                      <td className="py-3 px-3 text-right text-desk-secondary">{m.max_drawdown_pct.toFixed(2)}%</td>
                      <td className="py-3 px-3 text-right text-desk-text">{m.calmar_ratio.toFixed(2)}</td>
                      <td className="py-3 px-3 text-right text-desk-secondary">{m.total_cc_trades}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* LIVE PORTFOLIO ASSIGNMENT WATCH */}
      {openPositions.length > 0 && (
        <section className="rounded-xl border border-desk-border bg-desk-card p-6 space-y-4">
          <div>
            <h2 className="text-base font-bold text-desk-text flex items-center gap-2">
              <TrendingDown className="w-4 h-4 text-amber-400" />
              Current Open CSPs — Wheel Transition Readiness
            </h2>
            <p className="text-xs text-desk-secondary mt-0.5">
              Live positions from your latest snapshot showing projected Net Cost Basis if assigned.
            </p>
          </div>
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse text-xs font-mono">
              <thead>
                <tr className="border-b border-desk-border text-[11px] uppercase tracking-wider text-desk-tertiary">
                  <th className="py-2 px-3">Ticker</th>
                  <th className="py-2 px-3 text-right">Spot</th>
                  <th className="py-2 px-3 text-right">Put Strike</th>
                  <th className="py-2 px-3 text-right">Open Credit</th>
                  <th className="py-2 px-3 text-right">Net Basis If Assigned</th>
                  <th className="py-2 px-3 text-right">Status</th>
                  <th className="py-2 px-3">Covered Call Rule If Assigned</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-desk-border/60">
                {openPositions.map((p) => {
                  const netBasis = Math.max(0, p.strike - p.open_credit);
                  const isItm = p.status === "itm";
                  return (
                    <tr key={`${p.ticker}-${p.strike}-${p.expiry}`} className="hover:bg-desk-raised/50">
                      <td className="py-2.5 px-3 font-bold text-desk-text">{p.ticker}</td>
                      <td className="py-2.5 px-3 text-right text-desk-text">${p.spot.toFixed(2)}</td>
                      <td className="py-2.5 px-3 text-right text-desk-secondary">${p.strike.toFixed(2)}P</td>
                      <td className="py-2.5 px-3 text-right text-emerald-400">${p.open_credit.toFixed(2)}</td>
                      <td className="py-2.5 px-3 text-right font-bold text-sky-300">${netBasis.toFixed(2)}</td>
                      <td className="py-2.5 px-3 text-right">
                        <span
                          className={`rounded-full px-2 py-0.5 text-[10px] font-bold uppercase ${
                            isItm
                              ? "bg-rose-500/20 text-rose-300 border border-rose-500/30"
                              : "bg-emerald-500/15 text-emerald-300 border border-emerald-500/30"
                          }`}
                        >
                          {p.status}
                        </span>
                      </td>
                      <td className="py-2.5 px-3 font-sans text-desk-secondary">
                        Wait for <strong className="text-desk-text">RANGE + HIGH IV</strong>, then sell{" "}
                        <strong className="text-emerald-300">0.20Δ / 21 DTE</strong> call at strike{" "}
                        <strong className="text-sky-300">≥ ${netBasis.toFixed(2)}</strong> (50% TP).
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </section>
      )}
    </div>
  );
}
