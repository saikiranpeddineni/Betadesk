"""Application configuration.

All settings come from environment variables / .env with safe defaults so the
platform boots fully offline (demo mode) with zero configuration. Risk and
engine parameters are runtime-tunable copies persisted through the settings
API; the values here are the boot defaults.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "data"
MODELS_DIR = DATA_DIR / "models"
FRONTEND_DIST = REPO_ROOT / "frontend" / "dist"

VALID_MODES = ("demo", "paper", "live")
VALID_PROVIDERS = ("auto", "synthetic", "yahoo", "alpaca")
VALID_BROKERS = ("paper_sim", "alpaca")


class RiskConfig(BaseModel):
    """Runtime-tunable risk parameters. Defaults favor capital preservation.

    Hard ceilings encode standing policy: risk settings may be tightened at
    will but can never exceed these caps -- API updates, stored configs and
    tuning sweeps are all clamped silently-with-warning.
    """

    # --- Order Execution ---
    entry_order_type: str = Field("market", pattern="^(market|limit)$")

    # --- Core Risk ---
    risk_per_trade_pct: float = Field(0.5, ge=0.01, le=5.0)
    max_position_pct: float = Field(100.0, ge=1.0, le=100.0)
    max_open_positions: int = Field(20, ge=1, le=1000)
    max_daily_loss_pct: float = Field(25.0, ge=0.1, le=100.0)
    max_drawdown_pct: float = Field(10.0, ge=1.0, le=100.0)

    # --- Cooldowns (global + per-symbol + per-strategy) ---
    consecutive_loss_limit: int = Field(3, ge=1, le=20)
    cooldown_minutes: int = Field(30, ge=1, le=390)
    symbol_cooldown_minutes: int = Field(30, ge=0, le=390)       # per-ticker cooldown after a loss
    symbol_cooldown_escalation: bool = Field(True)               # double cooldown per repeat loss
    strategy_consecutive_loss_limit: int = Field(3, ge=1, le=20) # per-strategy consecutive loss limit
    strategy_cooldown_minutes: int = Field(30, ge=0, le=390)     # per-strategy pause duration
    max_daily_trades: int = Field(50, ge=1, le=200)                # hard cap on total entries per session

    # --- Session Windows ---
    no_entry_minutes_before_close: int = Field(30, ge=0, le=180)
    flatten_minutes_before_close: int = Field(5, ge=0, le=60)
    # ET windows where new entries are blocked, e.g. "10:05-10:40,15:00-15:30"
    entry_block_windows: str = Field("", max_length=200)

    # --- Instrument Quality ---
    min_price: float = Field(5.0, ge=0.0)
    min_avg_dollar_volume: float = Field(1_000_000.0, ge=0.0)
    min_stop_pct: float = Field(0.0, ge=0.0, le=5.0)  # 0 = original behavior (no minimum enforced)
    # Stop distance floored at this % of the session's traded range so stops can't
    # sit inside ordinary noise. 0 = disabled. Addresses "noise-tight stop" deaths
    # measured in the 2026-08-24 post-mortem (stops of 0.2-0.9% on 3-5% range days).
    min_stop_range_pct: float = Field(0.0, ge=0.0, le=50.0)
    # Stop distance CEILING in units of intraday ATR14: an entry whose stop is
    # farther than k noise-units away has no nearby invalidation point and
    # historically resolves as a full-R donation on failed breakouts.
    # 0 = disabled.
    max_stop_atr_mult: float = Field(0.0, ge=0.0, le=50.0)

    # --- ML Gate ---
    ml_confidence_threshold: float = Field(0.55, ge=0.0, le=1.0)

    model_config = {"validate_assignment": True}

    def model_post_init(self, __context) -> None:
        """Clamp risk settings to standing policy ceilings (never-increase).

        Tightening is always allowed; values above the caps are silently
        lowered-with-warning so API updates, stored configs and tuning sweeps
        can never exceed policy (restores the guardrail that was live on
        2026-08-25 -- without it a mid-session UI edit could raise exposure
        unchecked).
        """
        try:
            from app.core.logging import applog

            ceilings = risk_ceilings()
            for field_name in (
                "risk_per_trade_pct",
                "max_position_pct",
                "max_open_positions",
                "max_daily_loss_pct",
                "max_drawdown_pct",
            ):
                cap = ceilings.get(field_name)
                if cap is None:
                    continue
                val = getattr(self, field_name)
                if val > cap:
                    applog.warning(
                        "config",
                        f"Risk ceilings applied (policy: minimal risk): "
                        f"{field_name} {val} -> {cap}",
                    )
                    setattr(self, field_name, cap)
        except Exception:  # noqa: BLE001 - bootstrap before Settings exists
            pass


# Bootstrap fallbacks used only when Settings is unavailable (first import);
# live values always come from Settings / .env -- never edit these to raise risk.
DEFAULT_RISK_CEILINGS: dict = {
    "risk_per_trade_pct": 1.0,
    "max_position_pct": 25.0,
    "max_open_positions": 4,
    "max_daily_loss_pct": 1.0,
    "max_drawdown_pct": 20.0,
}


def risk_ceilings() -> dict:
    """Policy ceilings for risk values, configurable via RISK_CEILING_* env vars."""
    try:
        s = get_settings()
        return {
            "risk_per_trade_pct": s.risk_ceiling_per_trade_pct,
            "max_position_pct": s.risk_ceiling_max_position_pct,
            "max_open_positions": s.risk_ceiling_max_open_positions,
            "max_daily_loss_pct": s.risk_ceiling_max_daily_loss_pct,
            "max_drawdown_pct": s.risk_ceiling_max_drawdown_pct,
        }
    except Exception:  # noqa: BLE001 - bootstrap before Settings exists
        return dict(DEFAULT_RISK_CEILINGS)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(REPO_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Server
    host: str = Field("127.0.0.1", validation_alias=AliasChoices("ALPHADESK_HOST", "HOST"))
    port: int = Field(8742, validation_alias=AliasChoices("ALPHADESK_PORT", "PORT"))

    # Mode / integrations
    mode: str = Field("demo", validation_alias=AliasChoices("ALPHADESK_MODE", "MODE"))
    data_provider: str = Field("auto", validation_alias="DATA_PROVIDER")
    broker: str = Field("paper_sim", validation_alias="BROKER")

    alpaca_api_key: str = Field("", validation_alias="ALPACA_API_KEY")
    alpaca_api_secret: str = Field("", validation_alias="ALPACA_API_SECRET")
    alpaca_paper: bool = Field(True, validation_alias="ALPACA_PAPER")

    enable_live_trading: bool = Field(False, validation_alias="ENABLE_LIVE_TRADING")

    # Risk defaults (seed RiskConfig)
    risk_per_trade_pct: float = Field(0.5, validation_alias="RISK_PER_TRADE_PCT")
    max_position_pct: float = Field(20.0, validation_alias="MAX_POSITION_PCT")
    max_open_positions: int = Field(20, validation_alias="MAX_OPEN_POSITIONS")
    max_daily_loss_pct: float = Field(25.0, validation_alias="MAX_DAILY_LOSS_PCT")
    max_drawdown_pct: float = Field(10.0, validation_alias="MAX_DRAWDOWN_PCT")
    consecutive_loss_limit: int = Field(3, validation_alias="CONSECUTIVE_LOSS_LIMIT")
    cooldown_minutes: int = Field(30, validation_alias="COOLDOWN_MINUTES")
    symbol_cooldown_minutes: int = Field(30, validation_alias="SYMBOL_COOLDOWN_MINUTES")
    strategy_consecutive_loss_limit: int = Field(3, validation_alias="STRATEGY_CONSECUTIVE_LOSS_LIMIT")
    strategy_cooldown_minutes: int = Field(30, validation_alias="STRATEGY_COOLDOWN_MINUTES")
    max_daily_trades: int = Field(50, validation_alias="MAX_DAILY_TRADES")
    no_entry_minutes_before_close: int = Field(30, validation_alias="NO_ENTRY_MINUTES_BEFORE_CLOSE")
    entry_order_type: str = Field("market", validation_alias="ENTRY_ORDER_TYPE")
    min_stop_pct: float = Field(0.0, validation_alias="MIN_STOP_PCT")
    max_stop_atr_mult: float = Field(0.0, validation_alias="MAX_STOP_ATR_MULT")
    flatten_minutes_before_close: int = Field(5, validation_alias="FLATTEN_MINUTES_BEFORE_CLOSE")

    # Paper simulator
    paper_starting_cash: float = Field(100_000.0, validation_alias="PAPER_STARTING_CASH")
    paper_slippage_bps: float = Field(2.0, validation_alias="PAPER_SLIPPAGE_BPS")
    paper_commission_per_share: float = Field(0.0, validation_alias="PAPER_COMMISSION_PER_SHARE")

    # Engine
    poll_interval_sec: float = Field(5.0, validation_alias="POLL_INTERVAL_SEC")
    demo_bar_seconds: float = Field(5.0, validation_alias="DEMO_BAR_SECONDS")
    default_watchlist: str = Field(
        "SPY,QQQ,AAPL,NVDA,TSLA,MSFT,AMD,META", validation_alias="DEFAULT_WATCHLIST"
    )
    scanner_refresh_minutes: int = Field(15, validation_alias="SCANNER_REFRESH_MINUTES")
    # Live top-mover injection into the watchlist. Disable for closer
    # backtest/live parity (backtests never see screener-driven symbols).
    enable_mover_screener: bool = Field(True, validation_alias="ENABLE_MOVER_SCREENER")

    # ---- Risk policy ceilings (never-increase guardrail, tunable via .env) ----
    risk_ceiling_per_trade_pct: float = Field(1.0, validation_alias="RISK_CEILING_PER_TRADE_PCT")
    risk_ceiling_max_position_pct: float = Field(25.0, validation_alias="RISK_CEILING_MAX_POSITION_PCT")
    risk_ceiling_max_open_positions: int = Field(4, validation_alias="RISK_CEILING_MAX_OPEN_POSITIONS")
    risk_ceiling_max_daily_loss_pct: float = Field(1.0, validation_alias="RISK_CEILING_MAX_DAILY_LOSS_PCT")
    risk_ceiling_max_drawdown_pct: float = Field(20.0, validation_alias="RISK_CEILING_MAX_DRAWDOWN_PCT")


    # AI
    ml_confidence_threshold: float = Field(0.55, validation_alias="ML_CONFIDENCE_THRESHOLD")
    ml_horizon_bars: int = Field(15, validation_alias="ML_HORIZON_BARS")
    anthropic_api_key: str = Field("", validation_alias="ANTHROPIC_API_KEY")

    # Storage
    db_path: str = Field("", validation_alias="ALPHADESK_DB_PATH")

    def model_post_init(self, __context) -> None:  # noqa: ANN001
        if self.mode not in VALID_MODES:
            raise ValueError(f"ALPHADESK_MODE must be one of {VALID_MODES}, got {self.mode!r}")
        if self.data_provider not in VALID_PROVIDERS:
            raise ValueError(f"DATA_PROVIDER must be one of {VALID_PROVIDERS}, got {self.data_provider!r}")
        if self.broker not in VALID_BROKERS:
            raise ValueError(f"BROKER must be one of {VALID_BROKERS}, got {self.broker!r}")

    @property
    def has_alpaca_keys(self) -> bool:
        return bool(self.alpaca_api_key and self.alpaca_api_secret)

    @property
    def resolved_db_path(self) -> Path:
        return Path(self.db_path) if self.db_path else DATA_DIR / "alphadesk.db"

    def resolve_data_provider(self, mode: str | None = None) -> str:
        """Pick the concrete provider for a trading mode."""
        mode = mode or self.mode
        if mode == "demo":
            return "synthetic"
        if self.data_provider != "auto":
            return self.data_provider
        if self.has_alpaca_keys:
            return "alpaca"
        return "yahoo"

    def watchlist_symbols(self) -> list[str]:
        return [s.strip().upper() for s in self.default_watchlist.split(",") if s.strip()]

    def risk_config(self) -> RiskConfig:
        return RiskConfig(
            entry_order_type=self.entry_order_type,
            risk_per_trade_pct=self.risk_per_trade_pct,
            max_position_pct=self.max_position_pct,
            max_open_positions=self.max_open_positions,
            max_daily_loss_pct=self.max_daily_loss_pct,
            max_drawdown_pct=self.max_drawdown_pct,
            consecutive_loss_limit=self.consecutive_loss_limit,
            cooldown_minutes=self.cooldown_minutes,
            symbol_cooldown_minutes=self.symbol_cooldown_minutes,
            strategy_consecutive_loss_limit=self.strategy_consecutive_loss_limit,
            strategy_cooldown_minutes=self.strategy_cooldown_minutes,
            no_entry_minutes_before_close=self.no_entry_minutes_before_close,
            flatten_minutes_before_close=self.flatten_minutes_before_close,
            min_stop_pct=self.min_stop_pct,
            max_stop_atr_mult=self.max_stop_atr_mult,
            ml_confidence_threshold=self.ml_confidence_threshold,
        )


@lru_cache
def get_settings() -> Settings:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    return Settings()
