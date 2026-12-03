"""
Snapshot Pydantic Contract & Validation Models
==============================================
Defines the strict schema for CSP-Nirvana snapshots (data/snapshots/latest.json).
Refuses to publish invalid snapshots.
"""

from __future__ import annotations
from typing import List, Dict, Optional, Any, Literal
from pydantic import BaseModel, Field, model_validator

class RunError(BaseModel):
    ticker: str
    stage: str
    message: str

class RunMetadata(BaseModel):
    run_id: str
    as_of_et: str
    status: Literal["ok", "partial", "failed"]
    sources: Dict[str, str]
    errors: List[RunError] = Field(default_factory=list)

class RulesConfig(BaseModel):
    preset: str = "core"
    target_dte: int = 35
    cushion_min_pct: float = 12.0
    min_credit: float = 1.50
    min_roc_pct: float = 1.2

class Levels(BaseModel):
    sma50: Optional[float] = None
    sma200: Optional[float] = None
    avwap: Optional[float] = None
    vwap20: Optional[float] = None
    ote_618: Optional[float] = None
    ote_786: Optional[float] = None
    swing_low_252: Optional[float] = None
    macro_support: Optional[float] = None
    macro_vpoc: Optional[float] = None
    is_near_macro_support: Optional[bool] = False

class HeldPositionSummary(BaseModel):
    strike: float
    expiry: str
    itm: bool

class WatchoutItem(BaseModel):
    severity: Literal["high", "medium", "low"]
    title: str
    detail: str

class TradePlan(BaseModel):
    tp50: float
    tp60: float
    roll_trigger_price: float
    stress_drop_pct: float = 30.0
    stress_loss: float

class LadderStrike(BaseModel):
    """One put strike in a setup's strike ladder (recommended strike plus safer, lower strikes)."""
    strike: float
    role: Literal["recommended", "safer"]
    bid: float
    ask: float
    mid: float
    cushion_pct: float        # % the stock must fall to reach the strike
    roi_cycle_pct: float      # mid / strike, for this expiry
    roi_annual_pct: float
    pos_pct: float            # market-implied probability of expiring out of the money (1 - |delta|)
    breakeven: float          # strike - mid
    open_interest: int = 0
    iv: float = 0.0

class OffExchangeBlock(BaseModel):
    size: int
    price: float
    timestamp: str


class OffExchangeTelemetry(BaseModel):
    """Real FINRA TRF (exchange == 'D') off-exchange tape telemetry from Alpaca 15m-delayed SIP."""
    source: str = "alpaca:sip_delayed_15m"
    window_label: str
    sampled_trades: int
    total_sampled_volume: int
    trf_volume: int
    trf_pct: float
    trf_vwap: Optional[float] = None
    block_prints_10k: int = 0
    largest_trf_block: Optional[OffExchangeBlock] = None


class NewsHeadline(BaseModel):
    date: str
    headline: str
    polarity: str = "Neutral"


class NewsSentimentTelemetry(BaseModel):
    """Real multi-horizon news sentiment from Alpaca News / RSS (0 score weight; user-selectable filter)."""
    source: str = "alpaca_news"
    article_count_5d: int = 0
    article_count_21d: int = 0
    score_5d: float = 0.0
    score_10d: float = 0.0
    score_21d: float = 0.0
    momentum_delta: float = 0.0
    trend: Literal["deteriorating", "improving", "stable"] = "stable"
    is_deteriorating: bool = False
    headlines: List[NewsHeadline] = Field(default_factory=list)


class SetupModel(BaseModel):
    ticker: str
    name: str
    spot: float
    spot_ts: str
    expiry: str
    dte: int
    strike: float
    bid: float
    ask: float
    mid: float
    iv: float
    delta: float
    open_interest: int
    cushion_pct: float
    credit: float
    collateral: float
    roc_cycle_pct: float
    roc_annual_pct: float
    cost_basis: float
    odds_otm_market_pct: float
    odds_touch_market_pct: float
    odds_model_pct: float
    one_sigma_low: float
    sizing_tier: str = "1x"
    sizing_reason: str = "Standard 1X allocation"
    recommended_contracts: int = 1
    levels: Levels
    score: float
    score_parts: Dict[str, List[float]]
    trend: Literal["downtrend", "pullback", "test_200", "range", "breakout"]
    held_position: Optional[HeldPositionSummary] = None
    watchouts: List[WatchoutItem] = Field(default_factory=list)
    plan: TradePlan
    strike_ladder: List[LadderStrike] = Field(default_factory=list)
    off_exchange: Optional[OffExchangeTelemetry] = None
    news_sentiment: Optional[NewsSentimentTelemetry] = None

class HeldBackModel(BaseModel):
    ticker: str
    reason: str

class PositionModel(BaseModel):
    ticker: str
    strike: float
    expiry: str
    dte: int
    contracts: int
    rolls: int = 0
    rolls_max: int = 2
    open_credit: float
    mark_bid: float
    mark_ask: float
    mark_mid: float
    mark_source: str = "alpaca:indicative"
    spot: float
    spot_vs_strike_pct: float
    pnl: float
    status: Literal["itm", "near", "otm"]
    next_step: Literal["decide", "hold", "plan_assignment"]

class PortfolioModel(BaseModel):
    open_count: int
    collateral: float
    credit_collected: float
    unrealized: float
    out_of_rolls: int
    itm_assignment_value: float

class MonthlyPnl(BaseModel):
    month: str
    pnl: float

class BacktestModel(BaseModel):
    as_of: str
    label: str = "Simulated"
    trades: int
    win_rate: float
    breakeven_win_rate: float
    avg_win: float
    avg_loss: float
    net_pnl: float
    monthly_pnl: List[MonthlyPnl] = Field(default_factory=list)
    score_quintiles: Optional[Any] = None

class Snapshot(BaseModel):
    run: RunMetadata
    rules: RulesConfig
    setups: List[SetupModel] = Field(default_factory=list)
    held_back: List[HeldBackModel] = Field(default_factory=list)
    positions: List[PositionModel] = Field(default_factory=list)
    portfolio: PortfolioModel
    backtest: BacktestModel
    active_signals: List[Dict[str, Any]] = Field(default_factory=list)
    closed_trades: List[Dict[str, Any]] = Field(default_factory=list)
