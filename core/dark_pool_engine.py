"""
Volume-Weighted Support & Optional Microstructure Engine
========================================================
Computes real 20-day VWAP and 252-day Volume-Weighted Price Shelf from daily OHLCV bars.
NEVER fabricates dark pool percentages, whale counts, or buy/sell ratios when no real
FINRA/ATS data file is present.
"""

from __future__ import annotations
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Any, Optional
from zoneinfo import ZoneInfo
import pandas as pd
import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent.parent
POSSIBLE_DATA_DIRS = [
    PROJECT_ROOT.parent / "data",
    PROJECT_ROOT / "data",
    Path.cwd() / "data",
]


def load_microstructure_data(ticker: str) -> Optional[pd.DataFrame]:
    """Loads real FINRA/ATS microstructure CSV if explicitly provided in local data warehouse."""
    sym = ticker.lower()
    for d in POSSIBLE_DATA_DIRS:
        csv_path = d / f"{sym}_advanced_microstructure_features.csv"
        if csv_path.exists():
            try:
                return pd.read_csv(csv_path)
            except Exception:
                continue
    return None


def compute_dark_pool_telemetry(ticker: str, df_ohlcv: pd.DataFrame) -> Dict[str, Any]:
    """
    Computes real 20-day VWAP and 252-day Volume-Weighted Price Shelf from daily OHLCV bars.
    Returns None for all dark-pool fields unless a real local FINRA/ATS CSV exists.
    """
    try:
        dp_df = load_microstructure_data(ticker)

        if dp_df is not None and not dp_df.empty:
            latest = dp_df.iloc[-1]
            dp_ratio = float(latest["dark_pool_ratio_pct"]) if pd.notna(latest.get("dark_pool_ratio_pct")) else None
            whale_count = int(latest["whale_count"]) if pd.notna(latest.get("whale_count")) else None
            whale_vol_pct = float(latest["whale_volume_share_pct"]) if pd.notna(latest.get("whale_volume_share_pct")) else None
            iso_net_buy = float(latest["iso_net_buy_pct"]) if pd.notna(latest.get("iso_net_buy_pct")) else None
            has_real_dp = dp_ratio is not None
        else:
            dp_ratio = None
            whale_count = None
            whale_vol_pct = None
            iso_net_buy = None
            has_real_dp = False

        # Real OHLCV volume-weighted average prices (NOT dark pool data)
        vwap_20d = float(df_ohlcv["Close"].iloc[-1]) if (df_ohlcv is not None and len(df_ohlcv) > 0) else 100.0
        macro_shelf = vwap_20d
        if df_ohlcv is not None and len(df_ohlcv) > 0 and "Volume" in df_ohlcv.columns:
            recent_20 = df_ohlcv.iloc[-20:] if len(df_ohlcv) >= 20 else df_ohlcv
            typical_prices = (recent_20["High"] + recent_20["Low"] + recent_20["Close"]) / 3.0
            vol_sum = float(recent_20["Volume"].sum())
            if vol_sum > 0:
                vwap_20d = float(np.average(typical_prices, weights=recent_20["Volume"]))
            else:
                vwap_20d = float(typical_prices.mean())

            recent_252 = df_ohlcv.iloc[-252:] if len(df_ohlcv) >= 252 else df_ohlcv
            typ_252 = (recent_252["High"] + recent_252["Low"] + recent_252["Close"]) / 3.0
            vol_252 = float(recent_252["Volume"].sum())
            if vol_252 > 0:
                macro_shelf = float(np.average(typ_252, weights=recent_252["Volume"]))
            else:
                macro_shelf = vwap_20d

        is_accumulating = bool(
            has_real_dp
            and dp_ratio is not None
            and iso_net_buy is not None
            and dp_ratio >= 42.0
            and iso_net_buy >= 50.0
        )

        return {
            "has_real_dark_pool_data": has_real_dp,
            "dark_pool_ratio_pct": dp_ratio,
            "is_accumulating": is_accumulating,
            "whale_count": whale_count,
            "whale_volume_share_pct": whale_vol_pct,
            "iso_net_buy_pct": iso_net_buy,
            "vwap_20d_price": float(vwap_20d),
            "dark_pool_shelf_price": float(vwap_20d),
            "macro_volume_shelf_price": float(macro_shelf),
        }
    except Exception:
        last_px = float(df_ohlcv["Close"].iloc[-1]) if (df_ohlcv is not None and len(df_ohlcv) > 0) else 100.0
        return {
            "has_real_dark_pool_data": False,
            "dark_pool_ratio_pct": None,
            "is_accumulating": False,
            "whale_count": None,
            "whale_volume_share_pct": None,
            "iso_net_buy_pct": None,
            "vwap_20d_price": last_px,
            "dark_pool_shelf_price": last_px,
            "macro_volume_shelf_price": last_px,
        }


def fetch_delayed_sip_off_exchange(
    ticker: str,
    max_trades: int = 10000,
    api_key: Optional[str] = None,
    secret_key: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Fetches real consolidated SIP trades (>15 min delayed) from Alpaca and extracts
    genuine FINRA TRF off-exchange prints (exchange == 'D').

    Returns None cleanly if credentials are missing or the API call fails.
    NEVER fabricates dark pool or buy/sell numbers.
    """
    key = api_key or os.getenv("ALPACA_API_KEY") or os.getenv("APCA_API_KEY_ID")
    sec = secret_key or os.getenv("ALPACA_SECRET_KEY") or os.getenv("APCA_API_SECRET_KEY")
    if not key or not sec:
        return None

    try:
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.data.requests import StockTradesRequest
        from alpaca.data.enums import DataFeed
    except Exception:
        return None

    et_tz = ZoneInfo("America/New_York")
    now_et = datetime.now(et_tz)
    delayed_et = now_et - timedelta(minutes=16)

    # Determine the most recent regular-hours window that is >= 16 minutes old
    market_open_today = now_et.replace(hour=9, minute=30, second=0, microsecond=0)
    market_close_today = now_et.replace(hour=16, minute=0, second=0, microsecond=0)

    if now_et.weekday() < 5 and delayed_et >= market_open_today + timedelta(minutes=5):
        end_et = min(delayed_et, market_close_today)
        start_et = max(market_open_today, end_et - timedelta(hours=2))
    else:
        # Step back to the most recent weekday's final 2 regular-session hours (14:00-16:00 ET)
        d = now_et.date() - timedelta(days=1)
        while d.weekday() >= 5:
            d -= timedelta(days=1)
        start_et = datetime(d.year, d.month, d.day, 14, 0, tzinfo=et_tz)
        end_et = datetime(d.year, d.month, d.day, 16, 0, tzinfo=et_tz)

    start_utc = start_et.astimezone(timezone.utc)
    end_utc = end_et.astimezone(timezone.utc)
    window_label = f"{start_et.strftime('%Y-%m-%d %H:%M')}–{end_et.strftime('%H:%M ET')}"

    try:
        client = StockHistoricalDataClient(key, sec)
        req = StockTradesRequest(
            symbol_or_symbols=ticker.upper(),
            start=start_utc,
            end=end_utc,
            feed=DataFeed.SIP,
            limit=max_trades,
        )
        trades = client.get_stock_trades(req)
        tlist = trades.data.get(ticker.upper(), []) if hasattr(trades, "data") else []
        if not tlist:
            return None

        total_vol = 0
        trf_vol = 0
        trf_pv = 0.0
        block_10k = 0
        largest_block = None

        for t in tlist:
            sz = int(getattr(t, "size", 0) or 0)
            px = float(getattr(t, "price", 0.0) or 0.0)
            ex = str(getattr(t, "exchange", "") or "")
            if sz <= 0 or px <= 0:
                continue
            total_vol += sz
            if ex == "D":
                trf_vol += sz
                trf_pv += sz * px
                if sz >= 10000:
                    block_10k += 1
                if largest_block is None or sz > largest_block["size"]:
                    ts = getattr(t, "timestamp", None)
                    ts_str = ts.astimezone(et_tz).strftime("%Y-%m-%d %H:%M:%S ET") if ts is not None else ""
                    largest_block = {
                        "size": sz,
                        "price": round(px, 2),
                        "timestamp": ts_str,
                    }

        if total_vol <= 0:
            return None

        trf_pct = round((trf_vol / total_vol) * 100.0, 1)
        trf_vwap = round(trf_pv / trf_vol, 2) if trf_vol > 0 else None

        return {
            "source": "alpaca:sip_delayed_15m",
            "window_label": window_label,
            "sampled_trades": len(tlist),
            "total_sampled_volume": total_vol,
            "trf_volume": trf_vol,
            "trf_pct": trf_pct,
            "trf_vwap": trf_vwap,
            "block_prints_10k": block_10k,
            "largest_trf_block": largest_block,
        }
    except Exception:
        return None
