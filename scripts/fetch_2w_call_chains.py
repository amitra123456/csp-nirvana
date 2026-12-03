"""
Real Alpaca Live 2-Week Covered Call Chain Fetcher (10Δ, 20Δ, 30Δ)
==================================================================
Queries Alpaca's live option chain snapshots (ContractType.CALL) for the
nearest ~2-week expiration (7–21 DTE, closest to 14 DTE) and next roll
expiration (~28 DTE), extracting exact live strikes, expirations, bid/ask/mid
prices, deltas, IV, and annualized yields for 10Δ, 20Δ, and 30Δ calls.

ZERO synthetic or Black-Scholes fabricated prices. If a delta bucket has no
live bid/quote, it is returned as None.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import pandas as pd
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

for env_path in [PROJECT_ROOT / ".env", PROJECT_ROOT.parent / ".env"]:
    if env_path.exists():
        load_dotenv(env_path)

DATA_DIR = PROJECT_ROOT / "data" / "daily"
OUT_PATH = PROJECT_ROOT / "data" / "call_chains_latest.json"

DEFAULT_WATCHLIST = [
    "INTC", "NOW", "HOOD", "NVDA", "MRVL",
    "TSM", "META", "TSLA", "PLTR", "AMD",
    "AAPL", "MSFT", "AMZN", "GOOGL", "AVGO", "MU", "ORCL",
]


def _parse_occ_call(occ: str) -> Optional[Dict[str, Any]]:
    """Parse standard OCC call symbol e.g. NVDA261218C00165000."""
    try:
        # Find the C before the 8-digit strike
        if len(occ) < 16 or occ[-9] != "C":
            return None
        strike = int(occ[-8:]) / 1000.0
        exp_str = occ[-15:-9]
        exp_dt = datetime.strptime(exp_str, "%y%m%d").date()
        return {"expiry": exp_dt.isoformat(), "exp_date": exp_dt, "strike": strike}
    except Exception:
        return None


def _pick_nearest_delta(contracts: List[Dict[str, Any]], target_delta: float, max_diff: float = 0.08) -> Optional[Dict[str, Any]]:
    """Pick the live call contract whose delta is closest to target_delta."""
    valid = [c for c in contracts if c["delta"] is not None and abs(c["delta"] - target_delta) <= max_diff]
    if not valid:
        # Fallback: pick closest available positive OTM delta within 0.12
        valid = [c for c in contracts if c["delta"] is not None and abs(c["delta"] - target_delta) <= 0.12]
    if not valid:
        return None
    best = min(valid, key=lambda c: abs(c["delta"] - target_delta))
    return best


def fetch_2w_call_chains(tickers: Optional[List[str]] = None) -> Dict[str, Any]:
    key = os.getenv("ALPACA_API_KEY") or os.getenv("APCA_API_KEY_ID")
    sec = os.getenv("ALPACA_SECRET_KEY") or os.getenv("APCA_API_SECRET_KEY")
    now_et = datetime.now(ZoneInfo("America/New_York"))
    today = now_et.date()

    # Combine held positions + latest snapshot setups + default watchlist (deduped, preserving order)
    sym_order: List[str] = []
    held_map: Dict[str, Dict[str, Any]] = {}

    pos_csv = PROJECT_ROOT / "data" / "positions.csv"
    if pos_csv.exists():
        try:
            df_p = pd.read_csv(pos_csv)
            for _, row in df_p.iterrows():
                t = str(row.get("ticker", "")).strip().upper()
                if t:
                    if t not in sym_order:
                        sym_order.append(t)
                    stk = float(row.get("strike", 0.0) or 0.0)
                    cred = float(row.get("open_credit", 0.0) or 0.0)
                    held_map[t] = {
                        "put_strike": stk,
                        "open_credit": cred,
                        "net_basis": round(max(0.0, stk - cred), 2),
                    }
        except Exception:
            pass

    snap_path = PROJECT_ROOT / "data" / "snapshots" / "latest.json"
    if snap_path.exists():
        try:
            snap = json.loads(snap_path.read_text(encoding="utf-8"))
            for s in snap.get("setups", []):
                t = str(s.get("ticker", "")).strip().upper()
                if t and t not in sym_order:
                    sym_order.append(t)
        except Exception:
            pass

    for t in (tickers or DEFAULT_WATCHLIST):
        tu = t.strip().upper()
        if tu and tu not in sym_order:
            sym_order.append(tu)

    rows: List[Dict[str, Any]] = []
    if not key or not sec:
        return {
            "as_of_et": now_et.isoformat(),
            "source": "alpaca:option_chain",
            "error": "Missing Alpaca credentials",
            "rows": rows,
        }

    from alpaca.data.historical.option import OptionHistoricalDataClient
    from alpaca.data.requests import OptionChainRequest
    from alpaca.trading.enums import ContractType

    opt_client = OptionHistoricalDataClient(api_key=key, secret_key=sec)

    exp_gte = (today + timedelta(days=7)).isoformat()
    exp_lte = (today + timedelta(days=36)).isoformat()

    for sym in sym_order:
        # Latest spot from daily CSV
        spot = 0.0
        csv_p = DATA_DIR / f"{sym}.csv"
        if csv_p.exists():
            try:
                dfb = pd.read_csv(csv_p)
                if not dfb.empty:
                    spot = float(dfb["Close"].iloc[-1])
            except Exception:
                pass

        try:
            req = OptionChainRequest(
                underlying_symbol=sym,
                type=ContractType.CALL,
                expiration_date_gte=exp_gte,
                expiration_date_lte=exp_lte,
            )
            chain = opt_client.get_option_chain(req)
        except Exception:
            continue

        if not isinstance(chain, dict) or not chain:
            continue

        # Group live calls by expiration date
        by_exp: Dict[date, List[Dict[str, Any]]] = {}
        for occ, snap_obj in chain.items():
            parsed = _parse_occ_call(occ)
            if not parsed:
                continue
            exp_d = parsed["exp_date"]
            dte = (exp_d - today).days
            if dte < 7:
                continue

            q = getattr(snap_obj, "latest_quote", None)
            g = getattr(snap_obj, "greeks", None)
            bid = float(getattr(q, "bid_price", 0.0) or 0.0) if q is not None else 0.0
            ask = float(getattr(q, "ask_price", 0.0) or 0.0) if q is not None else 0.0
            if bid <= 0 or ask < bid:
                continue
            mid = round((bid + ask) / 2.0, 2)
            delta = float(getattr(g, "delta", 0.0)) if (g is not None and getattr(g, "delta", None) is not None) else None
            iv = float(getattr(snap_obj, "implied_volatility", 0.0) or 0.0)
            # Only OTM calls (strike >= spot) with valid positive delta
            if spot > 0 and parsed["strike"] < spot * 0.99:
                continue

            ann_yield = round((bid / spot) * (365.0 / dte) * 100.0, 1) if (spot > 0 and dte > 0) else 0.0
            by_exp.setdefault(exp_d, []).append({
                "occ": occ,
                "strike": round(parsed["strike"], 2),
                "expiry": parsed["expiry"],
                "dte": dte,
                "bid": round(bid, 2),
                "ask": round(ask, 2),
                "mid": mid,
                "delta": round(delta, 3) if delta is not None else None,
                "iv_pct": round(iv * 100.0, 1) if iv > 0 else None,
                "ann_yield_pct": ann_yield,
            })

        if not by_exp:
            continue

        # Nearest ~2-week expiration: closest to 14 DTE within 7–21 DTE (fallback to closest overall)
        two_week_exps = [d for d in by_exp.keys() if 7 <= (d - today).days <= 21]
        if two_week_exps:
            primary_exp = min(two_week_exps, key=lambda d: abs((d - today).days - 14))
        else:
            primary_exp = min(by_exp.keys(), key=lambda d: abs((d - today).days - 14))

        # Next roll expiration (~14 days after primary_exp)
        roll_candidates = [d for d in by_exp.keys() if (d - primary_exp).days >= 7]
        roll_exp = min(roll_candidates, key=lambda d: abs((d - primary_exp).days - 14)) if roll_candidates else None

        primary_calls = by_exp[primary_exp]
        c10 = _pick_nearest_delta(primary_calls, 0.10)
        c20 = _pick_nearest_delta(primary_calls, 0.20)
        c30 = _pick_nearest_delta(primary_calls, 0.30)

        roll_10 = _pick_nearest_delta(by_exp[roll_exp], 0.10) if roll_exp else None

        rows.append({
            "ticker": sym,
            "spot": round(spot, 2),
            "is_held": sym in held_map,
            "net_basis": held_map[sym]["net_basis"] if sym in held_map else None,
            "expiry": primary_exp.isoformat(),
            "dte": (primary_exp - today).days,
            "delta_10": c10,
            "delta_20": c20,
            "delta_30": c30,
            "roll_expiry": roll_exp.isoformat() if roll_exp else None,
            "roll_dte": (roll_exp - today).days if roll_exp else None,
            "roll_10": roll_10,
        })

    payload = {
        "as_of_et": now_et.isoformat(),
        "source": "alpaca:option_chain",
        "count": len(rows),
        "rows": rows,
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


if __name__ == "__main__":
    res = fetch_2w_call_chains()
    print(f"Saved {res['count']} live 2-week call chains to {OUT_PATH} (as_of={res['as_of_et']})")
    for r in res["rows"][:8]:
        def _fmt(c):
            return f"${c['strike']} @ ${c['bid']}/${c['ask']}" if c else "-"
        print(
            f"  {r['ticker']:5s} (Spot ${r['spot']:7.2f}, Exp {r['expiry']} {r['dte']}d) | "
            f"10D: {_fmt(r['delta_10']):20s} | "
            f"20D: {_fmt(r['delta_20']):20s} | "
            f"30D: {_fmt(r['delta_30']):20s}"
        )
