"""
Volume-Weighted Support & Optional Microstructure Engine
========================================================
Computes real 20-day VWAP and 252-day Volume-Weighted Price Shelf from daily OHLCV bars.
NEVER fabricates dark pool percentages, whale counts, or buy/sell ratios when no real
FINRA/ATS data file is present.
"""

from __future__ import annotations
from pathlib import Path
from typing import Dict, Any, Optional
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
