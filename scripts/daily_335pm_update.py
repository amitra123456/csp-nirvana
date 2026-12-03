"""
Daily 3:35 PM ET Automated Snapshot Pipeline for CSP-Nirvana
============================================================
Executes daily at 3:35 PM ET:
1. Ingests latest split-adjusted bars (Adjustment.ALL) via Alpaca API with configurable feed (SIP / IEX).
2. Indicators use completed daily bars only; spot = latest quote/trade with timestamp.
3. Runs candidate screener and passes data to core/derive.py (the single derivation source).
4. Strictly enforces the 7 Validation Gates, routing rejected tickers to held_back with reasons.
5. Ingests real portfolio positions from data/positions.csv (or Alpaca trading account if ALPACA_TRADING=1).
6. Executes candle-by-candle backtest simulation (labeled strictly 'Simulated').
7. Validates snapshot against Pydantic Snapshot model and publishes data/snapshots/latest.json & archive.
"""

from __future__ import annotations
import os
import sys
import json
import logging
from zoneinfo import ZoneInfo
from pathlib import Path
from datetime import datetime, timedelta
from typing import Dict, Any, List, Tuple
import pandas as pd
from dotenv import load_dotenv

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

DATA_DIR = PROJECT_ROOT / "data" / "daily"
SNAPSHOTS_DIR = PROJECT_ROOT / "data" / "snapshots"
DATA_DIR.mkdir(parents=True, exist_ok=True)
SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)

# Load environment variables
for env_path in [PROJECT_ROOT.parent / ".env", PROJECT_ROOT / ".env"]:
    if env_path.exists():
        load_dotenv(env_path)

from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.data.enums import Adjustment, DataFeed

from config.settings import ALL_108_CANDIDATES, DEFAULTS, get_company_name
from core.snapshot_models import (
    Snapshot, RunMetadata, RunError, RulesConfig, HeldBackModel,
    PositionModel, PortfolioModel, BacktestModel, MonthlyPnl
)
from core.derive import derive_setup, derive_position, derive_strike_ladder, held_position_blackout_reason
from core.portfolio_tracker import (
    run_candle_by_candle_population_sim,
    load_real_positions_ledger,
    get_candle_simulated_closed_trades,
    get_active_previous_signals
)
from core.options_scanner import run_screener

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

NY_TZ = ZoneInfo("America/New_York")

SIM_TRADES_FILE = PROJECT_ROOT / "data" / "sim_closed_trades.json"


def write_sim_closed_trades(closed_trades: List[Dict[str, Any]], as_of: str) -> None:
    """Save every simulated closed trade (compact) for the Signals page equity curve.
    P&L is per share; the web page multiplies by 100 for one contract."""
    rows = [{
        "ticker": t.get("ticker"),
        "entry_date": str(t.get("entry_date", ""))[:10],
        "close_date": str(t.get("close_date", ""))[:10],
        "strike": t.get("strike"),
        "rolls": int(t.get("rolls", 0) or 0),
        "realized_gain": round(float(t.get("realized_gain", 0.0) or 0.0), 4),
        "result": t.get("result"),
        "exit_type": t.get("exit_type"),
    } for t in closed_trades if t.get("close_date")]
    rows.sort(key=lambda r: (r["close_date"], r["ticker"] or ""))
    try:
        SIM_TRADES_FILE.write_text(json.dumps({
            "as_of": as_of,
            "label": "Simulated (Black-Scholes model prices, no bid/ask spreads)",
            "trades": rows,
        }), encoding="utf-8")
    except OSError as e:
        logging.error(f"Could not write {SIM_TRADES_FILE}: {e}")


def get_now_et() -> datetime:
    """Returns current localized New York datetime."""
    return datetime.now(NY_TZ)

def download_alpaca_daily(feed_type: str = "iex") -> Tuple[bool, int, str]:
    """
    Downloads split-adjusted daily bars from Alpaca for the population.
    Uses Adjustment.ALL and configurable feed.
    """
    key = os.getenv("ALPACA_API_KEY") or os.getenv("APCA_API_KEY_ID")
    sec = os.getenv("ALPACA_SECRET_KEY") or os.getenv("APCA_API_SECRET_KEY")

    if not key or not sec:
        logging.warning("Alpaca credentials missing; proceeding with existing warehouse data.")
        return False, 0, "Alpaca API credentials missing in environment"

    client = StockHistoricalDataClient(api_key=key, secret_key=sec)
    end_dt = datetime.now()
    start_dt = end_dt - timedelta(days=730)

    feed = DataFeed.SIP if feed_type.lower() == "sip" else DataFeed.IEX
    logging.info(f"Downloading Alpaca daily bars with Adjustment.ALL, feed={feed}...")

    batch_size = 25
    success_count = 0
    errors = []

    for i in range(0, len(ALL_108_CANDIDATES), batch_size):
        batch = ALL_108_CANDIDATES[i:i + batch_size]
        try:
            req = StockBarsRequest(
                symbol_or_symbols=batch,
                timeframe=TimeFrame.Day,
                start=start_dt,
                end=end_dt,
                adjustment=Adjustment.ALL,
                feed=feed
            )
            bars = client.get_stock_bars(req)
            if hasattr(bars, "df") and not bars.df.empty:
                df = bars.df.reset_index()
                for sym in batch:
                    sym_df = df[df["symbol"] == sym].copy()
                    if not sym_df.empty:
                        col_map = {c: c.capitalize() for c in sym_df.columns if c.lower() in ['open', 'high', 'low', 'close', 'volume', 'vwap']}
                        sym_df.rename(columns=col_map, inplace=True)
                        out_file = DATA_DIR / f"{sym}.csv"
                        sym_df.to_csv(out_file, index=False)
                        success_count += 1
        except Exception as e:
            err_msg = f"Batch {batch[:3]}.. error: {str(e)}"
            logging.error(err_msg)
            errors.append(err_msg)

    err_summary = "; ".join(errors) if errors else ""
    return success_count > 0, success_count, err_summary

def run_daily_pipeline(force_alpaca_fail: bool = False) -> Snapshot:
    """
    Executes the full CSP-Nirvana 3:35 PM ET snapshot generation pipeline.
    Validates with Pydantic and refuses to write an invalid snapshot.
    """
    now_et = get_now_et()
    as_of_et_str = now_et.isoformat()
    run_id = f"RUN_{now_et.strftime('%Y%m%dT%H%M%S')}"

    logging.info(f"=== Starting CSP-Nirvana Pipeline: run_id={run_id}, as_of={as_of_et_str} ===")

    feed_env = os.getenv("ALPACA_FEED", "iex").lower()
    sources = {
        "bars": f"alpaca:{feed_env}",
        "options": "alpaca:indicative",
        "fundamentals": "yfinance"
    }

    run_errors: List[RunError] = []
    held_back: List[HeldBackModel] = []
    setups_list = []

    # Step 1: Alpaca Ingestion
    if force_alpaca_fail:
        alpaca_ok, downloaded_count, alpaca_err = False, 0, "Forced Alpaca Failure for Testing"
    else:
        alpaca_ok, downloaded_count, alpaca_err = download_alpaca_daily(feed_type=feed_env)

    if not alpaca_ok:
        run_errors.append(RunError(ticker="ALL", stage="bars", message=alpaca_err or "Alpaca bar ingestion failed"))

    # Step 2: Ingest real positions from ledger (or Alpaca trading)
    raw_positions = load_real_positions_ledger(PROJECT_ROOT / "data" / "positions.csv")
    derived_positions = []
    open_collateral = 0.0
    open_credit_sum = 0.0
    unrealized_sum = 0.0
    out_of_rolls_count = 0
    itm_assignment_sum = 0.0

    # Fetch live Alpaca option quotes for open positions (never guess marks with a formula)
    live_pos_quotes: Dict[str, Dict[str, Any]] = {}
    if raw_positions and os.getenv("ALPACA_API_KEY") and os.getenv("ALPACA_SECRET_KEY"):
        try:
            from alpaca.data.historical.option import OptionHistoricalDataClient
            from alpaca.data.requests import OptionSnapshotRequest
            opt_client = OptionHistoricalDataClient(
                api_key=os.getenv("ALPACA_API_KEY"),
                secret_key=os.getenv("ALPACA_SECRET_KEY"),
            )
            occ_map: Dict[str, str] = {}
            for idx_p, pos_raw in enumerate(raw_positions):
                try:
                    tkr = str(pos_raw["ticker"]).upper().strip()
                    exp_dt = pd.to_datetime(pos_raw["expiry"]).strftime("%y%m%d")
                    stk_int = int(round(float(pos_raw["strike"]) * 1000))
                    occ_sym = f"{tkr}{exp_dt}P{stk_int:08d}"
                    occ_map[f"{idx_p}"] = occ_sym
                except Exception:
                    continue
            if occ_map:
                snaps = opt_client.get_option_snapshot(OptionSnapshotRequest(symbol_or_symbols=list(occ_map.values())))
                for idx_k, occ_sym in occ_map.items():
                    snap = snaps.get(occ_sym) if isinstance(snaps, dict) else None
                    if snap is not None and getattr(snap, "latest_quote", None) is not None:
                        q = snap.latest_quote
                        b_px = float(q.bid_price or 0.0)
                        a_px = float(q.ask_price or 0.0)
                        if b_px > 0 and a_px >= b_px:
                            live_pos_quotes[idx_k] = {
                                "bid": round(b_px, 2),
                                "ask": round(a_px, 2),
                                "source": "alpaca:live_option_quote",
                            }
        except Exception as e:
            logger.warning(f"Live option quote lookup for open positions failed: {e}")

    for idx_p, pos_raw in enumerate(raw_positions):
        sym = pos_raw['ticker']
        # Load daily bar for spot quote
        csv_file = DATA_DIR / f"{sym}.csv"
        spot_px = float(pos_raw.get('strike', 100.0))
        if csv_file.exists():
            try:
                df_b = pd.read_csv(csv_file)
                if not df_b.empty:
                    spot_px = float(df_b['Close'].iloc[-1])
            except Exception:
                pass

        quote_dict = {"price": spot_px}
        opt_quote = live_pos_quotes.get(
            f"{idx_p}",
            {"bid": 0.0, "ask": 0.0, "source": "quote_unavailable"},
        )
        p_derived = derive_position(pos_raw, quote_dict, opt_quote)
        derived_positions.append(p_derived)

        # Portfolio aggregations
        collat = p_derived.strike * 100.0 * p_derived.contracts
        open_collateral += collat
        open_credit_sum += p_derived.open_credit * 100.0 * p_derived.contracts
        unrealized_sum += p_derived.pnl
        if p_derived.rolls >= p_derived.rolls_max:
            out_of_rolls_count += 1
        if p_derived.status == "itm":
            itm_assignment_sum += collat

    portfolio_model = PortfolioModel(
        open_count=len(derived_positions),
        collateral=round(open_collateral, 2),
        credit_collected=round(open_credit_sum, 2),
        unrealized=round(unrealized_sum, 2),
        out_of_rolls=out_of_rolls_count,
        itm_assignment_value=round(itm_assignment_sum, 2)
    )

    # Step 3: Candidate Screener & Setup Derivation (Hard-block earnings 14d before to 7d after)
    scan_results, ohlcv_cache = run_screener(
        tickers=ALL_108_CANDIDATES,
        target_dte=DEFAULTS["target_dte"],
        cushion_pct=DEFAULTS["cushion_pct"],
        min_premium=DEFAULTS["min_premium"],
        min_roc_pct=DEFAULTS["min_roc_pct"],
        red_only=False,
        enforce_bear_cushion=True,
        exclude_critical_blackout=True
    )

    # Validation Gates Enforcement
    total_screened = len(ALL_108_CANDIDATES)
    failed_validation_count = 0

    for r in scan_results:
        ticker = r['ticker']
        sym_df = ohlcv_cache.get(ticker)

        # Hard Earnings Blackout Gate (14 days before to 7 days after earnings)
        if r.get("is_in_blackout"):
            held_back.append(HeldBackModel(
                ticker=ticker,
                reason=f"Earnings blackout ({r.get('earnings_date', 'upcoming')} — hard-blocked 14d before to 7d after)"
            ))
            continue

        # Blackout: no new setup on a stock within N trading days of opening a position on it
        blackout_reason = held_position_blackout_reason(
            ticker, raw_positions, now_et.date(), DEFAULTS.get("held_blackout_trading_days", 5)
        )
        if blackout_reason:
            held_back.append(HeldBackModel(ticker=ticker, reason=blackout_reason))
            continue

        # Gate 6: At least 200 adjusted daily bars for SMA200
        if sym_df is None or len(sym_df) < 200:
            held_back.append(HeldBackModel(
                ticker=ticker,
                reason=f"Insufficient bar history ({len(sym_df) if sym_df is not None else 0} bars < 200 required for SMA200)"
            ))
            failed_validation_count += 1
            continue

        spot_val = r['spot']
        bid_val = r['bid']
        ask_val = r.get('ask', bid_val)
        mid_val = round((bid_val + ask_val) / 2.0, 2)
        iv_val = r.get('iv', 0.40)
        oi_val = r.get('open_interest', 0)
        cushion_val = r['cushion_pct']

        # Gate 2: bid > 0, ask >= bid, spread <= 25% of mid, open interest >= min_open_interest (25)
        min_oi = DEFAULTS.get("min_open_interest", 25)
        if bid_val <= 0:
            held_back.append(HeldBackModel(ticker=ticker, reason="Unquoted bid (bid <= 0)"))
            failed_validation_count += 1
            continue
        if ask_val < bid_val:
            held_back.append(HeldBackModel(ticker=ticker, reason="Inverted market (ask < bid)"))
            failed_validation_count += 1
            continue
        if mid_val > 0 and ((ask_val - bid_val) / mid_val) > 0.25:
            held_back.append(HeldBackModel(ticker=ticker, reason=f"Excessive spread ({((ask_val - bid_val) / mid_val)*100.0:.1f}% > 25% of mid)"))
            failed_validation_count += 1
            continue
        if oi_val < min_oi:
            held_back.append(HeldBackModel(ticker=ticker, reason=f"Low liquidity (open interest {oi_val} < {min_oi})"))
            failed_validation_count += 1
            continue

        # Gate 3: Cushion between cushion_min_pct and 30%
        if cushion_val < DEFAULTS["cushion_pct"]:
            held_back.append(HeldBackModel(ticker=ticker, reason=f"Cushion {cushion_val:.1f}% below minimum {DEFAULTS['cushion_pct']:.1f}%"))
            failed_validation_count += 1
            continue
        if cushion_val > 30.0:
            held_back.append(HeldBackModel(ticker=ticker, reason=f"Strike {cushion_val:.1f}% below price — option chain looks stale"))
            failed_validation_count += 1
            continue

        # Gate 4: IV between 5% and 300%
        if iv_val < 0.05 or iv_val > 3.00:
            held_back.append(HeldBackModel(ticker=ticker, reason=f"Extreme IV ({iv_val*100.0:.1f}% outside 5%-300% bounds)"))
            failed_validation_count += 1
            continue

        # Gate 5: Spot vs. prior close move > 25%
        if len(sym_df) >= 2:
            prev_close = float(sym_df['Close'].iloc[-2])
            day_move = abs(spot_val - prev_close) / prev_close
            if day_move > 0.25:
                held_back.append(HeldBackModel(ticker=ticker, reason=f"Unresolved corporate action or >25% anomalous move ({day_move*100.0:.1f}%)"))
                failed_validation_count += 1
                continue

        # Check if held position exists in portfolio
        held_match = next((p for p in derived_positions if p.ticker == ticker), None)
        held_pos_dict = {"strike": held_match.strike, "expiry": held_match.expiry} if held_match else None

        # Build clean raw input dicts for pure derive_setup
        quote_input = {
            "ticker": ticker,
            "name": r.get('name') or get_company_name(ticker),
            "price": spot_val,
            "timestamp": as_of_et_str
        }
        chain_input = {
            "strike": r['strike'],
            "expiry": r['expiry'],
            "dte": r['dte'],
            "bid": bid_val,
            "ask": ask_val,
            "iv": iv_val,
            "delta": r.get('delta'),
            "open_interest": oi_val
        }
        news_input = {
            "odds_model_pct": r.get('prob_amp', {}).get('empirical_pos_otm', 90.0),
            "is_in_blackout": r.get('is_in_blackout', False),
            "earnings_date": r.get('earnings', {}).get('earnings_date'),
            "candle_score": 8.0
        }
        rules_input = {
            "cushion_min_pct": DEFAULTS["cushion_pct"],
            "target_dte": DEFAULTS["target_dte"],
            "min_credit": DEFAULTS["min_premium"],
            "min_roc_pct": DEFAULTS["min_roc_pct"]
        }

        setup_obj = derive_setup(
            quote=quote_input,
            chain_row=chain_input,
            bars=sym_df,
            fundamentals=r.get('lens1', {}),
            news=news_input,
            rules=rules_input,
            held_position=held_pos_dict
        )
        # Recommended strike plus the next 2 safer strikes (shown when a row is expanded on Signals)
        setup_obj.strike_ladder = derive_strike_ladder(
            spot=spot_val,
            dte=int(r['dte']),
            recommended_strike=float(r['strike']),
            chain_puts=r.get('chain_puts', []),
            recommended_delta=setup_obj.delta,
        )
        setups_list.append(setup_obj)

    # Rank setups by score
    setups_list.sort(key=lambda s: s.score, reverse=True)

    # Enrich top qualified setups with real FINRA TRF (exchange == 'D') off-exchange prints via Alpaca 15m-delayed SIP
    try:
        from core.dark_pool_engine import fetch_delayed_sip_off_exchange
        from core.snapshot_models import OffExchangeTelemetry
        for setup_obj in setups_list[:15]:
            oe = fetch_delayed_sip_off_exchange(setup_obj.ticker, max_trades=10000)
            if oe:
                setup_obj.off_exchange = OffExchangeTelemetry(**oe)
    except Exception as e:
        logger.warning(f"Delayed SIP FINRA TRF enrichment skipped: {e}")

    # Enrich top qualified setups with real multi-horizon news sentiment (Alpaca News / RSS — 0 score weight, user filter)
    try:
        from core.sentiment_engine import compute_multi_horizon_sentiment
        from core.snapshot_models import NewsSentimentTelemetry, NewsHeadline
        for setup_obj in setups_list[:15]:
            sent = compute_multi_horizon_sentiment(
                setup_obj.ticker,
                dark_pool_ratio_pct=None,
                is_accumulating=False,
                force_refresh=True,
            )
            if sent and sent.get("recent_headlines"):
                s5 = float(sent.get("score_5d", 0.0))
                s10 = float(sent.get("score_10d", 0.0))
                s21 = float(sent.get("score_21d", 0.0))
                mom = round(s5 - s21, 1)
                is_det = bool(mom <= -10.0 or s5 <= -15.0)
                tr_lbl = "deteriorating" if is_det else ("improving" if mom >= 10.0 else "stable")
                hl_list = [
                    NewsHeadline(
                        date=str(h.get("date", "")),
                        headline=str(h.get("headline", ""))[:160],
                        polarity=str(h.get("polarity", "Neutral")),
                    )
                    for h in sent.get("recent_headlines", [])[:3]
                ]
                setup_obj.news_sentiment = NewsSentimentTelemetry(
                    source="alpaca_news",
                    article_count_5d=int(sent.get("article_count_5d", len(hl_list))),
                    article_count_21d=int(sent.get("article_count_21d", len(hl_list))),
                    score_5d=s5,
                    score_10d=s10,
                    score_21d=s21,
                    momentum_delta=mom,
                    trend=tr_lbl,
                    is_deteriorating=is_det,
                    headlines=hl_list,
                )
    except Exception as e:
        logger.warning(f"News sentiment enrichment skipped: {e}")

    # Step 4: Backtest Simulation (strictly labeled 'Simulated')
    sim_data = run_candle_by_candle_population_sim(DATA_DIR)
    closed_trades = sim_data.get("closed_trades", [])
    write_sim_closed_trades(closed_trades, as_of_et_str)
    trades_count = len(closed_trades)
    wins = sum(1 for t in closed_trades if "WIN" in str(t.get("result", "")))
    win_rate = round((wins / trades_count) * 100.0, 1) if trades_count > 0 else 0.0
    
    gain_wins = [float(t['realized_gain']) * 100.0 for t in closed_trades if "WIN" in str(t.get("result", ""))]
    loss_trades = [float(t['realized_gain']) * 100.0 for t in closed_trades if "LOSS" in str(t.get("result", ""))]
    avg_win = round(float(sum(gain_wins) / len(gain_wins)), 1) if gain_wins else 0.0
    avg_loss = round(float(sum(loss_trades) / len(loss_trades)), 1) if loss_trades else 0.0
    net_pnl = round(sum(float(t['realized_gain']) * 100.0 for t in closed_trades), 2)
    be_wr = round((abs(avg_loss) / (abs(avg_loss) + avg_win)) * 100.0, 1) if (abs(avg_loss) + avg_win) > 0 else 50.0

    # Monthly PnL aggregation
    monthly_pnl_map: Dict[str, float] = {}
    for t in closed_trades:
        m_str = str(t.get("close_date", t.get("entry_date", "")))[:7]
        if m_str:
            monthly_pnl_map[m_str] = monthly_pnl_map.get(m_str, 0.0) + float(t.get('realized_gain', 0.0)) * 100.0
    
    monthly_pnl_list = [MonthlyPnl(month=k, pnl=round(v, 2)) for k, v in sorted(monthly_pnl_map.items())[-12:]]

    backtest_model = BacktestModel(
        as_of=as_of_et_str,
        label="Simulated",
        trades=trades_count,
        win_rate=win_rate,
        breakeven_win_rate=be_wr,
        avg_win=avg_win,
        avg_loss=avg_loss,
        net_pnl=net_pnl,
        monthly_pnl=monthly_pnl_list,
        score_quintiles=sim_data.get("score_quintiles")
    )

    # Step 5: Overall Status determination
    if force_alpaca_fail or len(run_errors) > 0 and len(setups_list) == 0:
        overall_status = "failed"
    elif failed_validation_count > (total_screened * 0.10) or len(run_errors) > 0:
        overall_status = "partial"
    else:
        overall_status = "ok"

    run_meta = RunMetadata(
        run_id=run_id,
        as_of_et=as_of_et_str,
        status=overall_status,
        sources=sources,
        errors=run_errors
    )

    rules_config = RulesConfig(
        preset="core",
        target_dte=DEFAULTS["target_dte"],
        cushion_min_pct=DEFAULTS["cushion_pct"],
        min_credit=DEFAULTS["min_premium"],
        min_roc_pct=DEFAULTS["min_roc_pct"]
    )

    # Get active signals and closed trades
    formatted_active = get_active_previous_signals()
    formatted_closed = get_candle_simulated_closed_trades(limit=100)

    snapshot_obj = Snapshot(
        run=run_meta,
        rules=rules_config,
        setups=setups_list,
        held_back=held_back,
        positions=derived_positions,
        portfolio=portfolio_model,
        backtest=backtest_model,
        active_signals=formatted_active,
        closed_trades=formatted_closed
    )

    # Step 6: Validate and Publish Snapshot
    # Pydantic validation guarantees schema compliance
    snapshot_json = snapshot_obj.model_dump_json(indent=2)
    
    if overall_status != "failed":
        latest_path = SNAPSHOTS_DIR / "latest.json"
        archive_name = f"{now_et.strftime('%Y-%m-%d_%H%M')}.json"
        archive_path = SNAPSHOTS_DIR / archive_name

        # Automatically enrich snapshot with lifecycle trees
        try:
            from scripts.enrich_trees import enrich_snapshot_lifecycle_trees
            snapshot_dict = json.loads(snapshot_json)
            snapshot_dict = enrich_snapshot_lifecycle_trees(snapshot_dict)
            snapshot_json = json.dumps(snapshot_dict, indent=2)
        except Exception as e:
            logging.warning(f"Could not run enrich_snapshot_lifecycle_trees: {e}")

        with open(latest_path, "w", encoding="utf-8") as f:
            f.write(snapshot_json)
        with open(archive_path, "w", encoding="utf-8") as f:
            f.write(snapshot_json)
        logging.info(f"Published verified snapshot to {latest_path} and {archive_path}")

        # Maintain backwards compatibility
        legacy_meta = {
            "last_updated": now_et.strftime("%Y-%m-%d %H:%M:%S EST"),
            "timestamp_raw": as_of_et_str,
            "status": "SUCCESS" if overall_status in ["ok", "partial"] else "FAILED",
            "total_population": len(ALL_108_CANDIDATES),
            "qualified_setups_count": len(setups_list),
            "active_positions_count": len(derived_positions),
            "closed_trades_count": trades_count,
            "next_scheduled_run": (now_et + timedelta(days=1)).strftime("%Y-%m-%d 15:35:00 EST")
        }
        with open(PROJECT_ROOT / "data" / "last_update.json", "w", encoding="utf-8") as f:
            json.dump(legacy_meta, f, indent=2)

    return snapshot_obj

if __name__ == "__main__":
    run_daily_pipeline()
