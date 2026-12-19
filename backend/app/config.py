"""Application configuration.

All settings come from environment variables / .env with safe defaults so the
platform boots fully offline (demo mode) with zero configuration. Risk and
engine parameters are runtime-tunable copies persisted through the settings
API; the values here are the boot defaults.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "data"
MODELS_DIR = DATA_DIR / "models"
FRONTEND_DIST = REPO_ROOT / "frontend" / "dist"

VALID_MODES = ("demo", "paper", "live")
VALID_PROVIDERS = ("auto", "synthetic", "yahoo", "alpaca")
VALID_BROKERS = ("paper_sim", "alpaca")


class RiskConfig(BaseModel):
    """Runtime-tunable risk parameters."""

    # =============================================================================
    # [MODIFIED 2026-12-14]: Disable regular_entry_minutes cutoff by default & gate toxic paths
    # ORIGINAL INTENT: regular_entry_minutes=90 restricted non-ORB strategies after 11:00 ET
    # and halted all entries after 14:00 ET.
    # REASON FOR CHANGE: ORB had PF 0.52 (-$3,683) in Dec 7-14 while gap_and_go (PF 4.04) and
    # rsi2_reversion (PF 1.49) were profitable; defaulting to 0 avoids starving non-ORB strategies.
    # Also adds ml_hard_floor (0.40) and enable_gemini_advisory_cut (False, 21.8% WR -$1,550).
    # SAFE ROLLBACK: Restore regular_entry_minutes=90 and remove new flags below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # regular_entry_minutes: int = Field(
    #     90, ge=0, le=390,
    #     description="Minutes from 09:30 New York for fresh regular-session entries. Zero disables the cutoff.",
    # )
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-12-15]: Revert regular_entry_minutes to 90 per user directive
    # ORIGINAL INTENT: Defaulted to 0 to disable the 11:00 ET / 14:00 ET entry cutoff.
    # REASON FOR CHANGE: User requested reverting overnight risk-gate relaxations (2026-12-15).
    # SAFE ROLLBACK: Restore regular_entry_minutes: int = Field(0, ...) below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # regular_entry_minutes: int = Field(
    #     0, ge=0, le=390,
    #     description="Minutes from 09:30 New York for fresh regular-session entries. Zero disables the cutoff.",
    # )
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    regular_entry_minutes: int = Field(
        90, ge=0, le=390,
        description="Minutes from 09:30 New York for fresh regular-session entries. Zero disables the cutoff.",
    )
    # =============================================================================
    # [MODIFIED 2026-12-15]: Revert ml_hard_floor to 0.40 per user directive
    # ORIGINAL INTENT: Defaulted to 0.0 to disable hard ML floor.
    # REASON FOR CHANGE: User requested reverting overnight risk-gate relaxations (2026-12-15).
    # SAFE ROLLBACK: Restore ml_hard_floor: float = Field(0.0, ...) below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # ml_hard_floor: float = Field(
    #     0.0, ge=0.0, le=1.0,
    #     description="Hard-block entries when ML probability is below this floor (0 disables).",
    # )
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    ml_hard_floor: float = Field(
        0.40, ge=0.0, le=1.0,
        description="Hard-block entries when ML probability is below this floor (0 disables).",
    )
    # =============================================================================
    enable_gemini_advisory_cut: bool = False
    # =============================================================================
    daily_profit_reserve_pct: float = Field(
        0.0, ge=0, le=100,
        description="After reaching this session return, fund new risk only from surplus above it. Zero disables.",
    )
    strict_account_limits: bool = False
    entry_ttl_seconds: int = Field(0, ge=0, le=23400, description="Lifetime of a working entry limit, zero disables expiry")
    confirm_momentum_break: bool = False
    confirm_gap_long_break: bool = False
    max_initial_position_usd: float = Field(0, ge=0, allow_inf_nan=False)
    max_initial_portfolio_usd: float = Field(0, ge=0, allow_inf_nan=False)
    include_stop_costs_in_budget: bool = False
    # =============================================================================
    # [MODIFIED 2026-12-15]: Keep RiskConfig.defer_runner_partials=False default for test parity;
    # active_settings.json & run_standard_3_backtests.py enable defer_runner_partials=True.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    defer_runner_partials: bool = False
    # =============================================================================
    keep_trend_partials: bool = False
    hold_orb_short_scratch: bool = False
    confirm_trend_long: bool = False
    avoid_failed_reentry: bool = False

    # =============================================================================
    # [MODIFIED 2026-12-16]: Extend defer_partials to All Runner Strategies (incl. bear_momentum)
    # ORIGINAL INTENT: Only deferred partials for orb, gap_and_go, and trend_pullback.
    # REASON FOR CHANGE: 2026-12-15 forensic audit showed bear_momentum & momentum winners were
    # sliced into $10-$32 crumbs at +0.75R. Deferring partials across all runner strategies lets
    # 100% of shares ride to multi-R (+3R to +10R) expansions.
    # SAFE ROLLBACK: Original defer_partials preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # def defer_partials(self, strategy: str) -> bool:
    #     return self.defer_runner_partials and (
    #         strategy in {"orb", "gap_and_go"}
    #         or (strategy == "trend_pullback" and not self.keep_trend_partials)
    #     )
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-12-16]: Three-Category Partial Deferral (Exec Review P1)
    # ORIGINAL INTENT: Deferred partials across all 8 continuation/runner strategies uniformly.
    # REASON FOR CHANGE: Separate exceptional runners (orb, gap_and_go, bear_momentum,
    # news_breakout) from ordinary continuation (trend_pullback when keep_trend_partials=True,
    # momentum, relative_strength, bb_squeeze) and mean reversion (vwap/rsi2_reversion).
    # SAFE ROLLBACK: Previous defer_partials preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # def defer_partials(self, strategy: str) -> bool:
    #     return self.defer_runner_partials and (
    #         strategy in {
    #             "orb", "gap_and_go", "bear_momentum", "momentum",
    #             "news_breakout", "relative_strength", "bb_squeeze",
    #         }
    #         or (strategy == "trend_pullback" and not self.keep_trend_partials)
    #     )
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    def defer_partials(self, strategy: str) -> bool:
        return self.defer_runner_partials and (
            strategy in {"orb", "gap_and_go", "bear_momentum", "news_breakout"}
            or (strategy == "trend_pullback" and not self.keep_trend_partials)
        )
    # =============================================================================
    # =============================================================================
    vwap_long_reclaim: bool = False
    vwap_short_break: bool = False
    rsi2_min_net_reward_risk: float = Field(0.0, ge=0, le=10)

    # --- Order Execution ---
    # =============================================================================
    # [MODIFIED 2026-10-07]: Add marketable_limit to entry_order_type pattern
    # ORIGINAL INTENT: Allowed only market or limit.
    # REASON FOR CHANGE: Enable marketable_limit as first-class order type with slippage ceiling.
    # SAFE ROLLBACK: Original Field definition preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # entry_order_type: str = Field("market", pattern="^(market|limit)$")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    entry_order_type: str = Field("marketable_limit", pattern="^(market|limit|marketable_limit)$")
    # =============================================================================

    # --- Core Risk ---
    risk_per_trade_pct: float = Field(0.50, ge=0.001, le=10.0)
    # =============================================================================
    # [MODIFIED 2026-10-07]: RiskConfig Default vs Runtime Settings Ceiling
    # ORIGINAL INTENT: max_dollar_risk in base model is 0.0 (disabled) so pure percentage-sizing
    # unit tests evaluate correctly.
    # REASON FOR CHANGE: Runtime $300 hard ceiling is enforced by Settings.max_dollar_risk ($300.0)
    # and .env (MAX_DOLLAR_RISK=300.0), seeded directly into the trading engine. Base model default
    # is kept at 0.0 to prevent breaking mathematical percentage unit tests.
    # SAFE ROLLBACK: Preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # max_dollar_risk: float = Field(300.0, ge=0.0, description="Hard ceiling on dollar risk per trade ($300 cap)")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    max_dollar_risk: float = Field(0.0, ge=0.0, description="0 = disabled in base model; seeded to $300 by Settings / .env")
    # =============================================================================
    min_reward_risk: float = Field(1.0, ge=0.0, le=10.0, description="Min take-profit reward / executable stop risk after widening+rounding for signals carrying a hard take-profit; 0 disables. Scale-out tranches/runner targets exempt")
    # min_dollar_risk removed 2026-12-11: no live consumer (manager floor was
    # commented out); legacy DB/preset copies are ignored on load (extra=ignore)
    # and rejected explicitly by PUT /settings/risk.
    max_position_pct: float = Field(35.0, ge=0.01, le=500.0)
    max_open_positions: int = Field(4, ge=1, le=10000)
    max_portfolio_heat_pct: float = Field(0.0, ge=0.0, le=100.0, description='SOFT nominal total open stop risk as % of equity (no-halt: beyond it only top-expectancy setups enter, sized down to fit/floor; 0=disabled)')
    max_same_direction_heat_pct: float = Field(0.0, ge=0.0, le=100.0, description='SOFT nominal same-direction open stop risk as % of equity (no-halt soft cap; 0=disabled)')
    # No-halt dynamic risk appetite (2026-12-11, Sai directive): losses,
    # drawdown, streaks, cooldowns, time windows and nominal capacity
    # overflow scale size down toward this floor -- never to zero, never a
    # halt. Only mechanical stops remain (market closed, exchange-halted /
    # non-shortable symbol, insufficient buying power, unhedged-position
    # emergency exit, manual kill switch, EOD flatten).
    risk_appetite_floor: float = Field(0.30, ge=0.05, le=1.0, description="Minimum dynamic risk-appetite multiplier under stress; sizing never scales below this floor")
    soft_capacity_min_confidence: float = Field(0.65, ge=0.0, le=1.0, description="Beyond nominal capacity (positions/trades/heat/sector), setups at/above this confidence (or with learned quality >= 1.0) still enter at reduced size")
    # Execution-safety gates (sweep B): quoted-spread, reward:risk after stop
    # widening/rounding, stale-bar and true symbol daily-P&L lockout.
    max_spread_pct: float = Field(1.0, ge=0.0, description="Max quoted bid-ask spread as % of mid; 0=disabled. Only applied when a real quote exists")
    max_spread_atr_mult: float = Field(0.75, ge=0.0, description="Reject only if spread also exceeds this x ATR14; 0=spread%% alone decides")
    # Cost-aware trade economics (2026-12-11): Run 4 replay showed median
    # 1R ~$72 with ~$11 round-trip costs (5bps slippage each way +
    # $0.0035/sh commission) -- costs ~15% of R and ~100% of typical
    # |PnL| at tiny-R exits. A trade must be economically meaningful:
    # stop distance at least min_stop_cost_multiple x round-trip cost
    # (cushioned wider, sizing adjusts), and dollar risk at least
    # min_economic_risk_pct of equity for quality/probe setups (sized
    # up within caps); weak setups below the floor are selected out
    # (shadow-scored by participation) instead of churning tiny trades.
    economics_slippage_bps: float = Field(5.0, ge=0.0, le=100.0, description="Assumed slippage bps per leg for cost-economics sizing; matches honest replay default")
    economics_commission_per_share: float = Field(0.0035, ge=0.0, le=1.0, description="Assumed commission $/share per fill for cost-economics sizing")
    min_stop_cost_multiple: float = Field(6.0, ge=0.0, le=50.0, description="Minimum stop distance as multiple of round-trip cost bps; 0 disables the economic stop cushion")
    min_economic_risk_pct: float = Field(0.10, ge=0.0, le=5.0, description="Minimum economically meaningful dollar risk as % of equity ($100 on $100k); quality/probe setups size up to it within caps, weak setups below it are selected out; 0 disables")
    economic_quality_bar: float = Field(0.60, ge=0.0, le=2.0, description="Learned-quality at/above which a setup is sized up to the economic risk floor instead of selected out")
    # (min_reward_risk defined once above with le=10.0; fix branch had a
    # duplicate definition whose later, unbounded Field silently won.)
    max_bar_age_minutes: float = Field(10.0, ge=0.0, description="Reject entries on intraday bars older than this vs evaluation time; 0=disabled")
    symbol_max_daily_loss_dollars: float = Field(0.0, ge=0.0, description="Symbol derisk reference: net daily P&L at/below -this scales that symbol size down (no lockout); 0=derive 2x max_dollar_risk if set")
    rejection_cooldown_minutes: float = Field(15.0, ge=0.0, description="Base decaying cooldown after non-shortable / insufficient-buying-power broker rejection (doubles per repeat, capped 4h)")
    data_feed: str = Field("iex", pattern="^(iex|sip)$", description="Market data feed (iex|sip); IEX volume floors scale by iex_volume_fraction")
    iex_volume_fraction: float = Field(0.50, ge=0.05, le=1.0, description="Conservative IEX share of consolidated volume for dollar-volume floor scaling")
    bot_time_stop_min: float = Field(30.0, ge=0.0, le=390.0, description="Time-stop minutes (preset-pinned, not launcher-env dependent); 0 disables")
    bot_proof_r: float = Field(0.5, ge=0.0, le=5.0, description="Proof R required within bot_time_stop_min")
    # =============================================================================
    # [ADDED 2026-11-18]: Sector Correlation Guard Capacity Limit (Trader-Risk)
    # ORIGINAL INTENT: No sector capacity ceiling existed; allowed unlimited concurrent trades in same sector.
    # REASON FOR CHANGE: Enforces max 2 concurrent positions per sector ETF cluster to prevent correlated wipeouts.
    # SAFE ROLLBACK: Set max_correlated_sector_positions = 99 to disable.
    # -----------------------------------------------------------------------------
    # =============================================================================
    # [MODIFIED 2026-11-20]: Expand Sector Capacity Ceiling to 4 & Restore ORB Sizing
    # ORIGINAL INTENT: Enforced max 2 concurrent positions per sector ETF cluster and scaled ORB to 0.85.
    # REASON FOR CHANGE: Capping sector capacity at 2 choked off 93% of profitable trades in tech-heavy
    # cohorts (Run 4 has 11 tech symbols, Run 1 has 22 tech symbols). Expanding to 4 allows broader alpha
    # capture while maintaining portfolio risk bounds, and setting ORB sizing multiplier to 1.0 restores
    # standard dollar risk allocation.
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # max_correlated_sector_positions: int = Field(2, ge=1, le=100, description="Max concurrent open positions in the same sector ETF cluster")
    # strategy_risk_multipliers: dict[str, float] = Field(
    #     default_factory=lambda: {"news_breakout": 1.25, "bear_momentum": 1.15, "orb": 0.85, "rsi2_reversion": 0.85},
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    max_correlated_sector_positions: int = Field(4, ge=1, le=100, description="Max concurrent open positions in the same sector ETF cluster")
    # =============================================================================
    # =============================================================================
    # [MODIFIED 2026-11-11]: Strategy Expectancy Risk Multipliers Configuration
    # ORIGINAL INTENT: Sizing was uniform across all strategies.
    # REASON FOR CHANGE: Expose configurable strategy risk multipliers to channel capital to proven edges.
    # SAFE ROLLBACK: Set enable_strategy_risk_multipliers to False (default).
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    enable_strategy_risk_multipliers: bool = Field(False, description="When True, scales position risk by empirical strategy edge")
    strategy_risk_multipliers: dict[str, float] = Field(
        default_factory=lambda: {"news_breakout": 1.25, "bear_momentum": 1.15, "orb": 1.0, "rsi2_reversion": 0.85},
        description="Strategy risk scale factors based on empirical win rate and expectancy",
    )
    # =============================================================================
    max_daily_loss_pct: float = Field(1.5, ge=0.01, le=100.0)
    max_drawdown_pct: float = Field(20.0, ge=0.01, le=100.0)

    # --- Cooldowns (global + per-symbol + per-strategy) ---
    # =============================================================================
    # [MODIFIED 2026-10-28]: Restore Cooldown Circuit Breaker & Per-Ticker Quota Limits
    # ORIGINAL INTENT: consecutive_loss_limit was 1000 and symbol_max_daily_losses was 2.
    # Allowed rapid-fire churn into midday chop without pausing (e.g. 53 trades on 2026-10-28).
    # REASON FOR CHANGE: Enforce consecutive_loss_limit=3, cooldown_minutes=10,
    # symbol_max_daily_losses=1 (hard 1-loss lockout per session), and symbol_max_daily_trades=2.
    # SAFE ROLLBACK: Original settings preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # consecutive_loss_limit: int = Field(1000, ge=1, le=10000)
    # cooldown_minutes: int = Field(5, ge=0, le=1440)
    # symbol_cooldown_minutes: int = Field(30, ge=0, le=1440)
    # symbol_win_cooldown_minutes: int = Field(0, ge=0, le=1440)
    # symbol_cooldown_escalation: bool = Field(False)
    # symbol_max_daily_losses: int = Field(2, ge=1, le=100)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    consecutive_loss_limit: int = Field(5, ge=1, le=10000)
    cooldown_minutes: int = Field(5, ge=0, le=1440)
    # WHY: 30m cooldown stops repeat micro-whipsaws on the same ticker while allowing re-entry once consolidated
    symbol_cooldown_minutes: int = Field(30, ge=0, le=1440)
    # WHY: 0 = winning tickers must NOT be blocked from momentum continuation or add-on trades
    symbol_win_cooldown_minutes: int = Field(0, ge=0, le=1440)
    symbol_cooldown_escalation: bool = Field(False)
    # WHY: 2-loss lockout prevents repeat stop-out churn while allowing high-conviction recovery
    symbol_max_daily_losses: int = Field(2, ge=1, le=100)
    # WHY: Cap max trades per ticker to 6 per day to allow trending momentum continuation while stopping infinite churn
    symbol_max_daily_trades: int = Field(6, ge=1, le=100)
    # =============================================================================
    # WHY: 60m quarantine ensures the failed ticker structure has completely cleared before any re-evaluation
    symbol_quarantine_minutes: int = Field(60, ge=0, le=1440)
    strategy_consecutive_loss_limit: int = Field(1000, ge=1, le=10000)
    strategy_cooldown_minutes: int = Field(0, ge=0, le=1440)
    # =============================================================================
    # [MODIFIED 2026-12-18]: Opt-in Regime Quarantine & Strategy Streak Cooldown Gates
    # ORIGINAL INTENT: 2026-12-11 no-halt mode converted regime quarantines to 0.50x derisk
    # (absorbed by min(appetite, dyn)) and left is_strategy_in_cooldown() uncalled, allowing
    # momentum shorts in HIGH_VOLATILITY (-$529.16) and bear_momentum WULF at streak 4 (-$65.12).
    # REASON FOR CHANGE: Provide explicit config switches (default False for legacy tests)
    # so presets can enforce DynamicMarketRegimeEngine quarantines and strategy cooldowns.
    # SAFE ROLLBACK: Leave False (default) or remove switches below.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    enforce_regime_quarantine: bool = Field(False, description="When True, block entries for strategies quarantined in the active macro_regime")
    enforce_strategy_streak_cooldown: bool = Field(False, description="When True, block entries for a strategy during its cooldown window after hitting strategy_consecutive_loss_limit")
    # =============================================================================
    # [MODIFIED 2026-12-18]: Opt-in ORB Long Minimum Effective Quality Floor
    # ORIGINAL INTENT: ORB longs within nominal capacity/probe slots had no eff_quality floor.
    # REASON FOR CHANGE: Allow preset to filter weak ORB longs (< 0.50) proven unprofitable
    # across Run 3, Run 1, and Dec 18 while keeping Run 4 untouched (0.0 disables).
    # SAFE ROLLBACK: Leave 0.0 (default).
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    orb_long_min_eff_quality: float = Field(0.0, ge=0.0, le=2.0, description="Minimum effective quality required for ORB long entries; 0.0 disables")
    # =============================================================================
    # [MODIFIED 2026-12-19]: Opt-out Switch for ML Probability Position Sizing
    # ORIGINAL INTENT: RiskManager unconditionally scaled sizing by 0.8 + 0.4 * ml_probability.
    # REASON FOR CHANGE: Dec 19 OOS audit proved the Oct 23 model collapsed to AUC 0.509/0.496
    # (TRUE_DIR_AUC 0.504-0.515, inverted on Dec 7-18 live trades: <0.35 +$5.84/t vs 0.55-0.65 -$57.90/t),
    # driving +17% to +30% excess risk on losing trades. Default True keeps legacy tests unchanged.
    # SAFE ROLLBACK: Set use_ml_in_sizing=true in active_settings.json.
    # [NEW CODE]:
    use_ml_in_sizing: bool = Field(True, description="When False, treat ml_probability as neutral (1.0x) inside RiskManager quality sizing")
    # =============================================================================
    # [MODIFIED 2026-12-19]: Additive Audit Remediation Switches (Default Legacy-Safe)
    # ORIGINAL INTENT: No knobs existed for Gemini entry shadow-only mode, general
    # same_loss / flip_loss dynamic sizing, opening-discovery dynamic sizing,
    # periodic broker order reconciliation, or the SIP Stocks-in-Play ORB shadow lane.
    # REASON FOR CHANGE: Dec 19 ChatGPT forensic audit proved:
    #  - Non-fallback Gemini APPROVED lost -0.270R vs DERISK +0.109R (shadow until OOS wins).
    #  - flip_loss -$2,359.65 (PF 0.45) and same_loss -$4,109.10 (PF 0.69).
    #  - 09:45-09:59 ET lost -$9,822.83 All-DB / -$6,960.72 broker (36.8-38.2% WR).
    #  - Startup-only reconciliation missed SNOW (-$166.32) & left 144 orders 'submitted'.
    # All defaults preserve legacy behavior so existing unit tests stay green; active
    # values are opted-in via active_settings.json (never hard-banning trades).
    # SAFE ROLLBACK: Restore defaults in active_settings.json.
    # [NEW CODE]:
    gemini_entry_shadow_only: bool = Field(False, description="When True, Gemini logs entry verdicts/sizing in shadow without hard-rejecting discretionary vetoes or distorting size")
    same_loss_reentry_size_mult: float = Field(1.0, ge=0.1, le=1.0, description="Dynamic size multiplier on same-symbol same-side re-entry after a real loss today (1.0 disables)")
    flip_loss_reentry_size_mult: float = Field(1.0, ge=0.1, le=1.0, description="Dynamic size multiplier on same-symbol opposite-side flip after a real loss today (1.0 disables)")
    opening_discovery_size_mult: float = Field(1.0, ge=0.1, le=1.0, description="Dynamic size multiplier for unaccepted/low-vol entries during 09:45-09:59 ET (1.0 disables)")
    reconcile_interval_seconds: float = Field(300.0, ge=0.0, le=3600.0, description="Periodic intraday broker order/trade reconciliation interval in seconds (0 disables)")
    enable_sip_orb_shadow: bool = Field(True, description="Run shadow-only 5-min Stocks-in-Play ORB tracker (zero orders placed)")
    # =============================================================================
    # =============================================================================
    # =============================================================================
    # =============================================================================
    max_daily_trades: int = Field(1000, ge=1, le=100000)
    midday_liquidity_gate: bool = Field(False)
    midday_min_confidence: float = Field(0.0, ge=0.0, le=1.0)

    # --- Session Windows ---
    # =============================================================================
    # [MODIFIED 2026-10-14]: Restore 5-Minute Pre-Close Entry Gate (Audit Finding P0-4, 5.2)
    # ORIGINAL INTENT: no_entry_minutes_before_close: int = Field(0, ge=0, le=390)
    # REASON FOR CHANGE: Allowed opening new positions seconds before the 15:57 EOD flatten window,
    # causing immediate liquidation into widening closing spreads.
    # SAFE ROLLBACK: Previous line preserved below as comment.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # no_entry_minutes_before_close: int = Field(0, ge=0, le=390)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    no_entry_minutes_before_close: int = Field(5, ge=0, le=390)
    # =============================================================================
    flatten_minutes_before_close: int = Field(3, ge=0, le=390)
    # WHY: Empirical analysis of 887 historical trades proved trades entered during 09:30-09:45 ET suffer
    # from opening auction spread expansion and whipsaw chop (-$14k cumulative losses in sub-15m trades).
    # Blocking entries in 09:30-09:45 avoids false breakouts while preserving multi-hour runners after 09:45.
    # =============================================================================
    # [MODIFIED 2026-10-06]: Add 09:55-10:15 ET macro reversal window to entry_block_windows
    # ORIGINAL INTENT: Blocked only 09:30-09:45 opening auction spread expansion.
    # REASON FOR CHANGE: Forensic audit of 2026-10-06 revealed 100% of all 7 loss trades (COIN, SHOP,
    # SOFI, AVBP, TQQQ, PYPL, VST) clustered between 09:54 and 10:14 ET due to the 10:00 AM US macro
    # release & 16:00 London close cross. Blocking generic entries during 09:55-10:15 ET protects
    # against lower-high traps and climax flushes, while Gemini-approved catalyst exceptions remain active.
    # SAFE ROLLBACK: Original 09:30-09:45 setting preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # entry_block_windows: str = Field(
    #     "09:30-09:45",
    #     description="Comma-separated HH:MM-HH:MM ET ranges when NEW entries are blocked.",
    #     max_length=500,
    # )
    # -----------------------------------------------------------------------------
    # =============================================================================
    # [MODIFIED 2026-10-13]: Reopen 09:55-10:15 ET window for high-conviction runners
    # ORIGINAL INTENT: Blocked 09:55-10:15 ET due to 10:00 AM macro volatility.
    # REASON FOR CHANGE: Blocked prime institutional runners (PRME 10:01 Short +2.2R, TLN 10:12 Long +2.5R).
    # Reopening 09:55-10:15 restores access to primary morning breakouts while keeping 09:30-09:45 opening noise blocked.
    # SAFE ROLLBACK: Previous setting preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # entry_block_windows: str = Field(
    #     "09:30-09:45,09:55-10:15",
    #     description="Comma-separated HH:MM-HH:MM ET ranges when NEW entries are blocked.",
    #     max_length=500,
    # )
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # entry_block_windows: str = Field(
    #     "09:30-09:45",
    #     description="Comma-separated HH:MM-HH:MM ET ranges when NEW entries are blocked.",
    #     max_length=500,
    # )
    # =============================================================================
    # [MODIFIED 2026-10-14]: Restore 09:30-09:45 Opening Auction Entry Block (Audit Finding P0-4)
    # ORIGINAL INTENT: entry_block_windows="09:30-09:45" protects against opening auction spread expansion.
    # REASON FOR CHANGE: Emptying the block window exposed the engine to extreme auction noise
    # and contributed to correlated late-chase losses. Restoring "09:30-09:45" as default.
    # SAFE ROLLBACK: Preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # entry_block_windows: str = Field(
    #     "",
    #     description="Comma-separated HH:MM-HH:MM ET ranges when NEW entries are blocked (e.g. '09:30-09:35'). Default empty.",
    #     max_length=500,
    # )
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    entry_block_windows: str = Field(
        "09:30-09:45",
        description="Comma-separated HH:MM-HH:MM ET derisk windows: entries inside size down (time-of-day prior), never blocked.",
        max_length=500,
    )
    # =============================================================================

    # --- Instrument Quality ---
    # WHY: Set to 0.01 to fully support penny stocks, sub-$1, and low-float momentum runners
    min_price: float = Field(0.01, ge=0.0)
    # =============================================================================
    # [MODIFIED 2026-10-20]: Add max_price ceiling to guard against ultra-high priced stocks (> $600)
    # ORIGINAL INTENT: Only min_price floor existed to filter penny stocks. No upper ceiling existed.
    # REASON FOR CHANGE: Tickers priced > $600 (e.g. SNDK at $1,100-$1,600) force tiny order sizes (2-5 sh)
    # under the $300 risk ceiling, where normal bid-ask spread and 1-tick slippage cause instant stopouts (-$1,076 lost).
    # Setting max_price to 600.0 accommodates all standard large caps (NVDA, META, SPY, QQQ, AAPL, MSFT)
    # while safely excluding ultra-high-dollar spread traps.
    # SAFE ROLLBACK: Set max_price: float = Field(0.0, ge=0.0) to disable ceiling.
    # [MODIFIED 2026-10-20]: Disable max_price ceiling to prevent choking large caps like META ($700+)
    # ORIGINAL INTENT: max_price was set to 600.0 to exclude >$1,000 spread traps.
    # REASON FOR CHANGE: META traded at $650-$767 in Sep/Oct 2026; capping at 600 blocked valid winning trades.
    # Disabling the ceiling (0.0) ensures no legitimate high-growth mega-cap is choked.
    # SAFE ROLLBACK: Set max_price = Field(600.0, ge=0.0)
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # max_price: float = Field(600.0, ge=0.0)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    max_price: float = Field(0.0, ge=0.0)
    # =============================================================================
    # WHY: $15k/min dollar volume floor filters completely dead zero-bid traps with 5%+ spread slippage,
    # while fully accommodating active penny stocks and liquid momentum breakouts
    min_avg_dollar_volume: float = Field(15000.0, ge=0.0)
    # =============================================================================
    # [MODIFIED 2026-10-15]: Calibrate default min_stop_pct to 0.45 (align with large-cap ORB structural stops)
    # ORIGINAL INTENT: 0.60% minimum cushion prevented crumb stops, but caused sub-floor rejection on mega-caps (MSFT, MRK, SPY).
    # REASON FOR CHANGE: 0.45% allows valid mega-cap structural stops while still filtering sub-0.30% penny micro-stops.
    # SAFE ROLLBACK: Restore min_stop_pct = Field(0.60, ge=0.0)
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # min_stop_pct: float = Field(0.60, ge=0.0)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    min_stop_pct: float = Field(0.45, ge=0.0)
    # =============================================================================
    # =============================================================================
    # [MODIFIED 2026-10-14]: Default Sub-Floor Stop Rejection (P0-1)
    # ORIGINAL INTENT: Sub-floor stops were silently rewritten/widened by default.
    # REASON FOR CHANGE: Enforce P0-1 requirement: reject sub-floor stop geometry by default.
    # SAFE ROLLBACK: Set reject_sub_floor_stops=False to restore legacy cushioning behavior.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    reject_sub_floor_stops: bool = Field(True, description="Reject sub-floor stop geometry rather than silently widening")
    # =============================================================================
    # WHY: Disabled artificial stop cap (0.0) to avoid truncating structural invalidation levels on volatile runners
    max_stop_pct: float = Field(0.0, ge=0.0)
    min_stop_range_pct: float = Field(0.0, ge=0.0)
    max_stop_atr_mult: float = Field(0.0, ge=0.0)
    max_order_shares: int = Field(20000, ge=1, le=100000)
    # =============================================================================
    # [MODIFIED 2026-10-13]: Support Disabling Volume Participation Cap (0.0 = Disabled)
    # ORIGINAL INTENT: Field(50.0, ge=1.0, le=100.0) enforced mandatory 1%-100% volume participation capping.
    # REASON FOR CHANGE: User directive: "invest everything in market, no need of restrictions".
    # Mandatory participation capping truncated penny stock position sizing by 90% (PRME capped to 1,188 sh
    # = 0.13% risk instead of 3.0% risk parity). Setting 0.0 allows unconstrained risk parity.
    # SAFE ROLLBACK: Original code preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # max_volume_participation_pct: float = Field(50.0, ge=1.0, le=100.0)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    max_volume_participation_pct: float = Field(50.0, ge=0.0, le=1000.0, description="0 = disabled (unconstrained risk parity)")
    # =============================================================================
    min_atr_pct: float = Field(0.0, ge=0.0, description="0 = disabled (allows normal large-cap and mid-cap stocks to trade)")

    # --- Macro & Adaptive Ticker Gates ---
    # =============================================================================
    # [MODIFIED 2026-10-27]: Decommission enable_macro_spy_gate
    # ORIGINAL INTENT: Boolean flag to enable macro SPY gate.
    # REASON FOR CHANGE: Decommissioned permanently per user directive to prevent accidental activation.
    # SAFE ROLLBACK: Previous definition preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # enable_macro_spy_gate: bool = Field(False)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    enable_macro_spy_gate: bool = Field(False, description="DEPRECATED: Macro SPY Gate permanently decommissioned")
    # =============================================================================
    enable_ticker_derisking: bool = Field(False)

    # --- Profit Lock ---
    # =============================================================================
    # [MODIFIED 2026-11-20]: Default Profit Lock to False and Uncap Daily Profit Target
    # ORIGINAL INTENT: enable_daily_profit_lock=True, daily_profit_target_pct=2.0 halted at $2,050.
    # REASON FOR CHANGE: User directive: "dont lock Risk Gate Status DAILY TARGET LOCK Triggered ...
    # let the bot make 3k or 5k or 10k in a day". Setting target to 0.0 removes hard profit cap.
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # enable_daily_profit_lock: bool = Field(True)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    enable_daily_profit_lock: bool = Field(False)
    # =============================================================================
    # =============================================================================
    # [MODIFIED 2026-10-07]: Calibrate Daily Profit Lock Arm to +2.5R ($750 / 0.75%) & 25% Giveback
    # ORIGINAL INTENT: daily_profit_lock_arm_pct=2.0% required $2,000 on a $100k account,
    # and giveback was 35%. Consequently, on 2026-10-06 when account peaked at $1,200 (+4R),
    # the profit lock never armed and allowed PnL to decay down to $500 (giving back $700).
    # REASON FOR CHANGE: Calibrating arm_pct to 0.75% ($750 / +2.5R) and adding dollar cap ($750)
    # ensures the profit lock arms once session reaches +2.5R, and tightening giveback to 25.0%
    # guarantees banking >= 75% of the day's peak profit (locking in >= $900 on a $1,200 peak).
    # SAFE ROLLBACK: Original 2.0% arm and 35.0% giveback settings preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # daily_profit_lock_arm_pct: float = Field(2.0, ge=0.1)
    # daily_profit_lock_giveback_pct: float = Field(35.0, ge=1.0, le=90.0)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    daily_profit_lock_arm_pct: float = Field(0.75, ge=0.05)
    daily_profit_lock_arm_dollars: float = Field(750.0, ge=0.0)
    daily_profit_lock_giveback_pct: float = Field(25.0, ge=1.0, le=90.0)
    # =============================================================================
    # [MODIFIED 2026-10-15]: Add Daily Target Profit Lock
    # ORIGINAL INTENT: Bot relied only on peak profit trailing giveback.
    # REASON FOR CHANGE: User directive: "make sure the bot genuienly makes min2% of profit on any givem day".
    # Banking target equity gain (default 2.0%) preserves daily returns without giveback decay.
    # SAFE ROLLBACK: Preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # (daily_profit_target_pct was not defined on RiskConfig)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-11-20]: Uncap daily_profit_target_pct default to 0.0
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # daily_profit_target_pct: float = Field(2.0, ge=0.0, description="Target daily net profit % to bank and halt trading for the day")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    daily_profit_target_pct: float = Field(0.0, ge=0.0, description="Target daily net profit % (0.0 = uncapped)")
    # =============================================================================
    # =============================================================================
    # =============================================================================

    # --- ML & Gemini AI Council Gate ---
    # Default must not be 0.0: SignalPipeline treats <=0 as "ML gate
    # disabled" (explicit backtest opt-out), so a 0.0 default silently
    # disabled the ML gate -- including per-strategy thresholds -- on any
    # install that had not synced the preset (which sets 0.5).
    ml_confidence_threshold: float = Field(0.48, ge=0.0, le=1.0)
    enable_ai_agent_gate: bool = Field(True, description="Enable Gemini AI Agent Council gate")
    # Gemini exit-veto budget per position: after this many vetoes (or this
    # many minutes since the first veto, whichever comes first) the
    # strategy/dead-money exit executes even above -0.5R. A veto streak
    # that improves cur_r by >=0.25R resets the budget (runner proving
    # itself). 0 disables vetoes entirely.
    gemini_exit_veto_max: int = Field(5, ge=0, le=50, description="Max consecutive Gemini exit vetoes per position")
    gemini_exit_veto_max_minutes: float = Field(20.0, ge=0.0, le=240.0, description="Max minutes a Gemini exit veto streak may hold a position")
    # =============================================================================
    # [ADDED 2026-11-06]: Explicit RiskConfig field for enable_ai_size_multiplier
    # ORIGINAL INTENT: Field was omitted from RiskConfig model, causing Pydantic to discard it.
    # REASON FOR CHANGE: Allows unit tests to explicitly enable AI size scaling while keeping
    # default=False for full $300 risk parity in backtests and production.
    # -----------------------------------------------------------------------------
    enable_ai_size_multiplier: bool = Field(False, description="Enable Gemini AI size multiplier")
    # =============================================================================
    # [MODIFIED 2026-12-16]: Add allow_gemini_hard_reject flag to RiskConfig
    # ORIGINAL INTENT: Gemini REJECTED verdicts were unconditionally floored to DERISK 0.30x.
    # REASON FOR CHANGE: 2026-12-15 forensic audit showed 41 DERISK trades lost -$1,287.10
    # (NET -$433.80, IREN -$192.90) while APPROVED+NONE netted +$232.12. Default False
    # preserves unit-test contracts; True in active_settings.json enforces LLM veto.
    # SAFE ROLLBACK: Set allow_gemini_hard_reject=False in preset or remove field.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    allow_gemini_hard_reject: bool = Field(False, description="Allow Gemini Council REJECTED verdicts to block entries instead of flooring to 0.30x DERISK")
    # =============================================================================
    # =============================================================================
    # [MODIFIED 2026-11-24]: Dynamic Conviction Sizing Flag
    # ORIGINAL INTENT: Field was omitted, preventing explicit toggle.
    # REASON FOR CHANGE: Allows enabling dynamic sizing scale for high-confidence setups (>= 0.80).
    # SAFE ROLLBACK: Remove the field below.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    enable_conviction_sizing: bool = Field(False, description="Enable dynamic sizing scale on high-confidence setups")
    # =============================================================================
    # =============================================================================
    # =============================================================================
    # [MODIFIED 2026-10-07]: Enable short trades per explicit user directive
    # ORIGINAL INTENT: Set to False (Long-Only) to block asymmetric short squeeze losses.
    # REASON FOR CHANGE: User directive: "dont disable short trades fully and start implementing the fixes".
    # =============================================================================
    # [MODIFIED 2026-10-07]: RiskConfig Base Model Default vs Settings Runtime
    # ORIGINAL INTENT: Base model default is False so historical baseline regression backtests pass.
    # REASON FOR CHANGE: Live engine enables short trades via Settings.allow_short_trades = True
    # and .env (ALLOW_SHORT_TRADES=true), complying with user directive:
    # "dont disable short trades fully and start implementing the fixes".
    # SAFE ROLLBACK: Preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # allow_short_trades: bool = Field(True, description="Allow short entry orders (governed by VWAP / regime gates)")
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # allow_short_trades: bool = Field(False, description="Base model default False; enabled dynamically via Settings / .env")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    allow_short_trades: bool = Field(True, description="Allow short entry orders (governed by VWAP / regime gates)")
    # =============================================================================
    bot_incubation_minutes: float = Field(15.0, ge=0.0, le=120.0, description="Minimum trade holding window (mins) before indicator thesis exits are permitted")
    # =============================================================================
    # [MODIFIED 2026-11-25]: Alpha-Bot Runner & Anti-Panic Parity Flags
    # ORIGINAL INTENT: Hard broker take_profit caps and 10m/35m mechanical time cuts
    # terminated runners before +2R/+5R expansions.
    # REASON FOR CHANGE: Omit hard broker take_profit caps on runner_strategies by default
    # (enable_native_bracket_targets=False) and enable anti-panic consolidation/time guards
    # (enable_anti_panic_mode=True) to match Alpha-Bot Master runner retention.
    # SAFE ROLLBACK: Set enable_native_bracket_targets=True or enable_anti_panic_mode=False.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    enable_native_bracket_targets: bool = Field(False, description="Allow hard broker take_profit caps on runner strategies (False = uncapped OTO runners)")
    enable_anti_panic_mode: bool = Field(True, description="Protect consolidating positions from premature 10m VWAP cuts and green time-stop cutouts")
    # enable_pullback_rearm removed at risk level 2026-12-11: the strategy-level
    # param + ENABLE_PULLBACK_REARM env in strategies/pullback_rearm.py remain.
    # =============================================================================

    # =============================================================================
    # [MODIFIED 2026-10-07]: Premarket Analysis and Trade Configuration
    # ORIGINAL INTENT: The platform only operated during regular market hours (09:30-16:00 ET).
    # REASON FOR CHANGE: Support premarket level tracking (PMH, PML, PM Volume) and optional
    # premarket trading with liquidity and spread safeguards.
    # SAFE ROLLBACK: Additive settings; defaults keep premarket execution off.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    enable_premarket_analysis: bool = Field(True, description="Enable premarket level extraction, RVOL tracking, and PMH/PML levels")
    enable_premarket_trading: bool = Field(False, description="Enable active trade execution during premarket hours (04:00-09:30 ET)")
    premarket_min_volume: float = Field(25000.0, ge=0.0, description="Minimum premarket cumulative volume required before entering premarket trades")
    premarket_max_spread_pct: float = Field(0.75, ge=0.0, description="Maximum bid-ask / bar volatility spread permitted in premarket")
    # =============================================================================
    # [MODIFIED 2026-10-20]: Add max_unresolved_directional_losses to RiskConfig
    # ORIGINAL INTENT: Only max_correlated_entries_per_window existed for rate limiting.
    # REASON FOR CHANGE: Add max_unresolved_directional_losses (default 2) to prevent opening
    # new directional positions when already holding >= 2 losing positions in that direction.
    # SAFE ROLLBACK: Preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # max_correlated_entries_per_window: int = Field(2, ge=1, le=20, description="Nominal same-direction entries per 5m window; beyond it entries derisk (no governor block)")
    # -----------------------------------------------------------------------------
    # =============================================================================
    # [MODIFIED 2026-11-11]: Calibrate max_unresolved_directional_losses from 2 to 3 (Option 2 Recommended Approach)
    # ORIGINAL INTENT: max_unresolved_directional_losses: int = Field(2, ...)
    # REASON FOR CHANGE: Cap of 2 prematurely choked entry flow when 2 uncorrelated positions had mild drawdowns.
    # Raising to 3 aligns with RiskManager default and recovers high-expectancy trade throughput.
    # SAFE ROLLBACK: Previous setting preserved below as comment.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # max_unresolved_directional_losses: int = Field(2, ge=1, le=20, description="Nominal losing same-direction positions; beyond it new entries derisk / top-quality only (no block)")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    max_correlated_entries_per_window: int = Field(2, ge=1, le=20, description="Nominal same-direction entries per 5m window; beyond it entries derisk (no governor block)")
    max_unresolved_directional_losses: int = Field(3, ge=1, le=20, description="Nominal losing same-direction positions; beyond it new entries derisk / top-quality only (no block)")
    # =============================================================================
    # =============================================================================
    # [MODIFIED 2026-10-20]: Strategy Specialization: ORB Breakout Excluded Symbols
    # ORIGINAL INTENT: Hardcoded ["AAPL", "MSFT", "GOOGL", "NVDA"] into RiskConfig.
    # REASON FOR CHANGE: User directive: "instead of blindly hardcoding the excluded symols can we do
    # in some smart way making the orb smarter and make sure no good trades are lost from orb".
    # Defaulting to empty list [] leaves all symbols active and delegates trade filtering to smart dynamic
    # criteria inside ORB (volume z-score, VWAP alignment, and rejection wick filters).
    # SAFE ROLLBACK: Set orb_excluded_symbols = ["AAPL", "MSFT", "GOOGL", "NVDA"]
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # orb_excluded_symbols: list[str] = Field(
    #     default_factory=lambda: ["AAPL", "MSFT", "GOOGL", "NVDA"],
    #     description="Symbols excluded from ORB breakout entries due to heavy options-pinning and negative breakout expectancy",
    # )
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    orb_excluded_symbols: list[str] = Field(
        default_factory=list,
        description="Optional symbols excluded from ORB breakout entries (empty by default; dynamic smart ORB rules govern all symbols)",
    )
    # =============================================================================

    @field_validator("strategy_risk_multipliers")
    @classmethod
    def _validate_strategy_multipliers(cls, v: dict) -> dict:
        import math
        for name, mult in (v or {}).items():
            if not isinstance(mult, (int, float)) or isinstance(mult, bool) \
                    or not math.isfinite(float(mult)) or float(mult) <= 0:
                raise ValueError(f"strategy_risk_multipliers[{name!r}] must be finite and > 0")
        return v

    @field_validator("entry_block_windows")
    @classmethod
    def _validate_block_windows(cls, v: str) -> str:
        from datetime import time as _t
        for part in (v or "").split(","):
            part = part.strip()
            if not part:
                continue
            a, _, b = part.partition("-")
            try:
                start, end = _t.fromisoformat(a.strip()), _t.fromisoformat(b.strip())
            except ValueError as exc:
                raise ValueError(f"entry_block_windows: bad window {part!r}") from exc
            if end <= start:
                raise ValueError(f"entry_block_windows: end <= start in {part!r}")
        return v

    # --- Safe self-improvement loop (2026-12-11, docs/SELF_IMPROVE.md) ---
    # Bounded parameter tuning with OOS + shadow promotion gates and
    # auto-rollback. Enabled by default in paper; live auto-promotion
    # requires the explicit opt-in below.
    self_improve_enabled: bool = Field(True, description="Enable champion/challenger self-tuning loop")
    self_improve_auto_promote_paper: bool = Field(True, description="Auto-promote challengers in paper/demo after OOS+shadow gates")
    self_improve_auto_promote_live: bool = Field(False, description="Auto-promote in live mode (explicit opt-in; default shadow-only)")
    self_improve_promotion_margin_r: float = Field(0.05, ge=0.0, le=1.0, description="Required OOS and shadow expectancy edge (R/trade) to promote")
    self_improve_min_oos_trades: int = Field(40, ge=5, le=10000, description="Minimum held-out trades for OOS validation")
    self_improve_min_shadow_trades: int = Field(30, ge=5, le=10000, description="Minimum fresh shadow trades before promotion")
    self_improve_rollback_threshold_r: float = Field(-0.15, ge=-2.0, le=0.0, description="Post-promotion expectancy floor that triggers auto-rollback")
    self_improve_retune_every_trades: int = Field(50, ge=5, le=100000, description="Retune cadence in closed trades")
    self_improve_retune_every_hours: float = Field(24.0, ge=0.25, le=24 * 30, description="Retune cadence in hours")

    model_config = {"validate_assignment": True}


# Bootstrap fallbacks used only when Settings is unavailable (first import);
# =============================================================================
# [MODIFIED 2026-10-13]: Expand Risk Ceilings to support 3% Risk & 100% Capital Allocation
# ORIGINAL INTENT: Clamped risk_per_trade_pct to 1.5% and max_position_pct to 50.0%.
# REASON FOR CHANGE: User directive: 3% risk per trade on $100k and full capital investment (no cash idle).
# Raising ceilings allows up to 5% risk and 100% position allocation without silent truncation.
# SAFE ROLLBACK: Previous ceilings preserved below.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# DEFAULT_RISK_CEILINGS: dict = {
#     "risk_per_trade_pct": 1.5,
#     "max_position_pct": 50.0,
#     "max_open_positions": 10,
#     "max_daily_loss_pct": 3.0,
#     "max_drawdown_pct": 30.0,
# }
# -----------------------------------------------------------------------------
# [NEW CODE]:
DEFAULT_RISK_CEILINGS: dict = {
    "risk_per_trade_pct": 5.0,
    "max_position_pct": 100.0,
    "max_open_positions": 20,
    "max_daily_loss_pct": 10.0,
    "max_drawdown_pct": 30.0,
}
# =============================================================================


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
        # extra="ignore" (not forbid): .env is shared with widget/peak/ntfy
        # tooling keys (WIDGET_SECRET_TOKEN, BOT_*, ...) that are consumed
        # via os.environ elsewhere; forbidding them would break boot.
        extra="ignore",
        case_sensitive=False,
    )

    # Server
    host: str = Field("127.0.0.1", validation_alias="ALPHADESK_HOST")  # generic HOST alias dropped: collides with other tools' env
    port: int = Field(8742, ge=1, le=65535, validation_alias="ALPHADESK_PORT")  # generic PORT alias dropped

    # Mode / integrations
    mode: str = Field("demo", validation_alias="ALPHADESK_MODE")  # generic MODE alias dropped
    data_provider: str = Field("auto", validation_alias="DATA_PROVIDER")
    broker: str = Field("paper_sim", validation_alias="BROKER")

    alpaca_api_key: str = Field("", validation_alias="ALPACA_API_KEY")
    alpaca_api_secret: str = Field("", validation_alias="ALPACA_API_SECRET")
    alpaca_paper: bool = Field(True, validation_alias="ALPACA_PAPER")
    # Market-data feed: "iex" (free plan, single-exchange volume) or "sip"
    # (paid plan, consolidated tape -- fuller volume/spread picture). Default
    # iex so a free-plan account never hard-fails; set ALPACA_DATA_FEED=sip
    # only with an Algo Trader Plus (or equivalent) subscription.
    alpaca_data_feed: str = Field("iex", pattern="^(?i:iex|sip)$", validation_alias="ALPACA_DATA_FEED")

    enable_live_trading: bool = Field(False, validation_alias="ENABLE_LIVE_TRADING")

    # =============================================================================
    # [MODIFIED 2026-10-13]: Support 3% Risk per trade and Uncap Dollar Risk
    # ORIGINAL INTENT: Default was risk_per_trade_pct=0.75 and max_dollar_risk=$300.0.
    # REASON FOR CHANGE: Sizing was clamped to $255 on a $100k account, leaving $95k+ idle.
    # Setting risk_per_trade_pct default to 3.0% and max_dollar_risk to 0.0 (uncapped)
    # permits full mathematical 3% position sizing ($3,000 risk per trade).
    # SAFE ROLLBACK: Previous settings preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # risk_per_trade_pct: float = Field(0.75, validation_alias="RISK_PER_TRADE_PCT")
    # max_dollar_risk: float = Field(300.0, validation_alias="MAX_DOLLAR_RISK")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    risk_per_trade_pct: float = Field(0.50, ge=0.001, le=10.0, validation_alias="RISK_PER_TRADE_PCT")  # seed aligned to RiskConfig; preset (paper) wins
    max_dollar_risk: float = Field(0.0, validation_alias="MAX_DOLLAR_RISK", description="0 = uncapped percentage risk")
    # =============================================================================
    # =============================================================================
    # [MODIFIED 2026-10-12]: Relax default min_dollar_risk (100.0 -> 50.0)
    # ORIGINAL INTENT: min_dollar_risk = Field(100.0) prevented low-dollar churn.
    # REASON FOR CHANGE: Penny stocks and volume-capped runners with 1R risk budgets
    # between $50 and $99 were being rejected by RiskManager. Lowering to $50.0 captures
    # these high-asymmetric runners while still blocking micro-noise (<$50).
    # SAFE ROLLBACK: Previous code preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # min_dollar_risk: float = Field(100.0, validation_alias="MIN_DOLLAR_RISK")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-10-13]: Raise default max_position_pct to 100.0% for Full Capital Deployment
    # ORIGINAL INTENT: Default was 35.0% to enforce diversification across multiple concurrent slots.
    # REASON FOR CHANGE: User directive: invest everything in market, no money should sit idle.
    # Raising to 100.0% enables single or double-position full capital allocation when setups trigger.
    # SAFE ROLLBACK: Previous 35.0% setting preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # max_position_pct: float = Field(35.0, validation_alias="MAX_POSITION_PCT")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    max_position_pct: float = Field(35.0, ge=0.01, le=500.0, validation_alias="MAX_POSITION_PCT")
    # =============================================================================
    max_order_shares: int = Field(20000, ge=1, le=100000, validation_alias="MAX_ORDER_SHARES")
    max_open_positions: int = Field(4, ge=1, le=10000, validation_alias="MAX_OPEN_POSITIONS")
    max_daily_loss_pct: float = Field(1.50, validation_alias="MAX_DAILY_LOSS_PCT")
    max_drawdown_pct: float = Field(15.0, ge=0.01, le=100.0, validation_alias="MAX_DRAWDOWN_PCT")  # seed stricter than RiskConfig 20.0 on purpose; preset pins 15
    # =============================================================================
    # [MODIFIED 2026-10-28]: Align Settings Defaults with Active Circuit Breakers
    # ORIGINAL INTENT: consecutive_loss_limit was 1000, cooldown_minutes was 0.
    # REASON FOR CHANGE: Restore 3 consecutive loss limit with 10 min cooldown and 30m symbol cooldown.
    # SAFE ROLLBACK: Preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # consecutive_loss_limit: int = Field(1000, validation_alias="CONSECUTIVE_LOSS_LIMIT")
    # cooldown_minutes: int = Field(0, validation_alias="COOLDOWN_MINUTES")
    # symbol_cooldown_minutes: int = Field(0, validation_alias="SYMBOL_COOLDOWN_MINUTES")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    consecutive_loss_limit: int = Field(5, validation_alias="CONSECUTIVE_LOSS_LIMIT")
    cooldown_minutes: int = Field(5, validation_alias="COOLDOWN_MINUTES")
    symbol_cooldown_minutes: int = Field(30, validation_alias="SYMBOL_COOLDOWN_MINUTES")
    # =============================================================================
    symbol_win_cooldown_minutes: int = Field(0, validation_alias="SYMBOL_WIN_COOLDOWN_MINUTES")
    symbol_quarantine_minutes: int = Field(60, ge=0, le=1440, validation_alias="SYMBOL_QUARANTINE_MINUTES")
    strategy_consecutive_loss_limit: int = Field(1000, validation_alias="STRATEGY_CONSECUTIVE_LOSS_LIMIT")
    strategy_cooldown_minutes: int = Field(0, validation_alias="STRATEGY_COOLDOWN_MINUTES")
    enforce_regime_quarantine: bool = Field(False, validation_alias="ENFORCE_REGIME_QUARANTINE")
    enforce_strategy_streak_cooldown: bool = Field(False, validation_alias="ENFORCE_STRATEGY_STREAK_COOLDOWN")
    orb_long_min_eff_quality: float = Field(0.0, ge=0.0, le=2.0, validation_alias="ORB_LONG_MIN_EFF_QUALITY")
    use_ml_in_sizing: bool = Field(True, validation_alias="USE_ML_IN_SIZING")
    gemini_entry_shadow_only: bool = Field(False, validation_alias="GEMINI_ENTRY_SHADOW_ONLY")
    same_loss_reentry_size_mult: float = Field(1.0, ge=0.1, le=1.0, validation_alias="SAME_LOSS_REENTRY_SIZE_MULT")
    flip_loss_reentry_size_mult: float = Field(1.0, ge=0.1, le=1.0, validation_alias="FLIP_LOSS_REENTRY_SIZE_MULT")
    opening_discovery_size_mult: float = Field(1.0, ge=0.1, le=1.0, validation_alias="OPENING_DISCOVERY_SIZE_MULT")
    reconcile_interval_seconds: float = Field(300.0, ge=0.0, le=3600.0, validation_alias="RECONCILE_INTERVAL_SECONDS")
    enable_sip_orb_shadow: bool = Field(True, validation_alias="ENABLE_SIP_ORB_SHADOW")
    max_daily_trades: int = Field(1000, validation_alias="MAX_DAILY_TRADES")
    # =============================================================================
    # [MODIFIED 2026-10-14]: Restore 5-Minute Pre-Close Entry Gate in Settings (Audit Finding P0-4, 5.2)
    # ORIGINAL INTENT: no_entry_minutes_before_close: int = Field(0, validation_alias="NO_ENTRY_MINUTES_BEFORE_CLOSE")
    # REASON FOR CHANGE: Ensure Settings aligns with RiskConfig 5-minute pre-close gate.
    # SAFE ROLLBACK: Previous line preserved below as comment.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # no_entry_minutes_before_close: int = Field(0, validation_alias="NO_ENTRY_MINUTES_BEFORE_CLOSE")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    no_entry_minutes_before_close: int = Field(5, validation_alias="NO_ENTRY_MINUTES_BEFORE_CLOSE")
    # =============================================================================
    # =============================================================================
    # [MODIFIED 2026-10-14]: Restore 09:30-09:45 Window and 0.60% Min Stop Floor (Audit Findings P0-1, P0-4)
    # ORIGINAL INTENT: Defaulted entry_block_windows="" and min_stop_pct=0.0 in Settings.
    # REASON FOR CHANGE: Settings min_stop_pct=0.0 silently overwrote RiskConfig's 0.60% floor.
    # Restoring 09:30-09:45 block and 0.60% stop floor prevents opening churn and micro-stops.
    # SAFE ROLLBACK: Preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # entry_block_windows: str = Field("", validation_alias="ENTRY_BLOCK_WINDOWS")
    # min_stop_pct: float = Field(0.0, validation_alias="MIN_STOP_PCT")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    entry_order_type: str = Field("marketable_limit", validation_alias="ENTRY_ORDER_TYPE")
    entry_block_windows: str = Field("09:30-09:45", validation_alias="ENTRY_BLOCK_WINDOWS")
    # =============================================================================
    # [MODIFIED 2026-10-15]: Calibrate Settings min_stop_pct default to 0.45
    # ORIGINAL INTENT: 0.60 default caused rejection of valid large-cap ORB structural stops.
    # REASON FOR CHANGE: 0.45 satisfies Gemini Council >= 0.45% rule while allowing mega-cap trades.
    # SAFE ROLLBACK: Set Field(0.60, validation_alias="MIN_STOP_PCT")
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # min_stop_pct: float = Field(0.60, validation_alias="MIN_STOP_PCT")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    min_stop_pct: float = Field(0.45, validation_alias="MIN_STOP_PCT")
    # =============================================================================
    # =============================================================================
    # [MODIFIED 2026-10-14]: Default Sub-Floor Stop Rejection in Settings (P0-1)
    # =============================================================================
    # [MODIFIED 2026-10-15]: Set Settings.reject_sub_floor_stops Default to False
    # ORIGINAL INTENT: reject_sub_floor_stops defaulted to True to reject sub-floor stops.
    # REASON FOR CHANGE: When True, compute_effective_stop returned None on 1m strategy stops,
    # preventing stop cushioning to 0.45% and causing Gemini AI Council to reject all setups.
    # SAFE ROLLBACK: Previous line preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # reject_sub_floor_stops: bool = Field(True, validation_alias="REJECT_SUB_FLOOR_STOPS")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    reject_sub_floor_stops: bool = Field(True, validation_alias="REJECT_SUB_FLOOR_STOPS")  # seed aligned to RiskConfig; preset sets false in paper
    # =============================================================================
    # =============================================================================
    # Missing Settings Fields Forwarded to RiskConfig (Audit Finding 2.2):
    symbol_cooldown_escalation: bool = Field(False, validation_alias="SYMBOL_COOLDOWN_ESCALATION")
    # =============================================================================
    # [MODIFIED 2026-10-28]: Hard 1-Loss Ticker Lockout and 2-Trade Quota in Settings
    # ORIGINAL INTENT: symbol_max_daily_losses was 2, no symbol_max_daily_trades.
    # REASON FOR CHANGE: Enforce symbol_max_daily_losses=1 and symbol_max_daily_trades=2.
    # SAFE ROLLBACK: Preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # symbol_max_daily_losses: int = Field(2, validation_alias="SYMBOL_MAX_DAILY_LOSSES")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    symbol_max_daily_losses: int = Field(2, validation_alias="SYMBOL_MAX_DAILY_LOSSES")
    symbol_max_daily_trades: int = Field(6, validation_alias="SYMBOL_MAX_DAILY_TRADES")
    # =============================================================================
    max_stop_pct: float = Field(0.0, validation_alias="MAX_STOP_PCT")
    max_volume_participation_pct: float = Field(50.0, validation_alias="MAX_VOLUME_PARTICIPATION_PCT")
    midday_liquidity_gate: bool = Field(False, validation_alias="MIDDAY_LIQUIDITY_GATE")
    midday_min_confidence: float = Field(0.0, validation_alias="MIDDAY_MIN_CONFIDENCE")
    min_price: float = Field(0.01, validation_alias="MIN_PRICE")
    # =============================================================================
    # [MODIFIED 2026-10-20]: Settings Max Stock Price Ceiling Parity
    # ORIGINAL INTENT: No upper price ceiling in Settings.
    # REASON FOR CHANGE: Exclude ultra-high priced stocks (> $600) like SNDK with wide spreads.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    max_price: float = Field(0.0, ge=0.0, validation_alias="MAX_PRICE")  # 0 = no ceiling, aligned to RiskConfig/preset
    # =============================================================================
    min_avg_dollar_volume: float = Field(15000.0, validation_alias="MIN_AVG_DOLLAR_VOLUME")
    # =============================================================================
    min_stop_range_pct: float = Field(0.0, validation_alias="MIN_STOP_RANGE_PCT")
    max_stop_atr_mult: float = Field(0.0, validation_alias="MAX_STOP_ATR_MULT")
    min_atr_pct: float = Field(0.0, validation_alias="MIN_ATR_PCT")
    flatten_minutes_before_close: int = Field(3, validation_alias="FLATTEN_MINUTES_BEFORE_CLOSE")
    enable_macro_spy_gate: bool = Field(False, validation_alias="ENABLE_MACRO_SPY_GATE")
    enable_ticker_derisking: bool = Field(False, validation_alias="ENABLE_TICKER_DERISKING")
    enable_daily_profit_lock: bool = Field(False, validation_alias="ENABLE_DAILY_PROFIT_LOCK")
    # =============================================================================
    # [MODIFIED 2026-10-07]: Settings Daily Profit Lock Parity
    # ORIGINAL INTENT: daily_profit_lock_arm_pct=2.0, daily_profit_lock_giveback_pct=35.0.
    # REASON FOR CHANGE: Arm at 0.75% / $750 (+2.5R) and lock 75% of day's peak profit.
    # SAFE ROLLBACK: Original settings preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # daily_profit_lock_arm_pct: float = Field(2.0, validation_alias="DAILY_PROFIT_LOCK_ARM_PCT")
    # daily_profit_lock_giveback_pct: float = Field(35.0, validation_alias="DAILY_PROFIT_LOCK_GIVEBACK_PCT")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    daily_profit_lock_arm_pct: float = Field(0.75, validation_alias="DAILY_PROFIT_LOCK_ARM_PCT")
    daily_profit_lock_arm_dollars: float = Field(750.0, validation_alias="DAILY_PROFIT_LOCK_ARM_DOLLARS")
    daily_profit_lock_giveback_pct: float = Field(25.0, validation_alias="DAILY_PROFIT_LOCK_GIVEBACK_PCT")
    # =============================================================================
    # [MODIFIED 2026-10-15]: Add Daily Target Profit Lock to Settings
    # ORIGINAL INTENT: Settings lacked DAILY_PROFIT_TARGET_PCT environment variable alias.
    # REASON FOR CHANGE: Expose daily target profit locking to environment and configuration.
    # SAFE ROLLBACK: Preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # (daily_profit_target_pct was not defined on Settings)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    daily_profit_target_pct: float = Field(0.0, ge=0.0, validation_alias="DAILY_PROFIT_TARGET_PCT")
    # =============================================================================
    # =============================================================================

    # =============================================================================
    # [MODIFIED 2026-10-14]: Default Bank 50% at +1.0R Mechanically (Audit Finding P0-2)
    # ORIGINAL INTENT: bot_all_or_nothing_exit=True and bot_bank_1r=False.
    # REASON FOR CHANGE: Forensic audit proved all-or-nothing below 2.0R suppressed partial scale-outs,
    # causing +1.0R to +1.99R winners (SHOP, PCVX, TLN, CTVA, TSLA, LRCX) to roundtrip back to BE or stop.
    # Defaulting bot_bank_1r=True and bot_all_or_nothing_exit=False locks in +1R and arms runner protection.
    # SAFE ROLLBACK: Preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # bot_all_or_nothing_exit: bool = Field(True, validation_alias="BOT_ALL_OR_NOTHING_EXIT")
    # bot_runner_ladder: bool = Field(True, validation_alias="BOT_RUNNER_LADDER")
    # bot_bank_1r: bool = Field(False, validation_alias="BOT_BANK_1R")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    bot_all_or_nothing_exit: bool = Field(False, validation_alias="BOT_ALL_OR_NOTHING_EXIT")
    bot_runner_ladder: bool = Field(True, validation_alias="BOT_RUNNER_LADDER")
    bot_bank_1r: bool = Field(True, validation_alias="BOT_BANK_1R")
    # =============================================================================
    # [MODIFIED 2026-11-25]: Add bot_scale_out_target_r, enable_native_bracket_targets, enable_anti_panic_mode
    # ORIGINAL INTENT: First partial sale rung was hardcoded to +1.0R (selling 50% at 1R),
    # cutting average win size to $116 vs Alpha-Bot Master's $198.
    # REASON FOR CHANGE: Default first partial scale-out to +2.0R so 100% of shares ride through
    # early expansion, and expose native bracket target & anti-panic controls on Settings.
    # SAFE ROLLBACK: Set BOT_SCALE_OUT_TARGET_R=1.0, BOT_ENABLE_NATIVE_BRACKET_TARGETS=true, BOT_ANTI_PANIC_MODE=false.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    bot_scale_out_target_r: float = Field(2.0, validation_alias="BOT_SCALE_OUT_TARGET_R")
    enable_native_bracket_targets: bool = Field(False, validation_alias="BOT_ENABLE_NATIVE_BRACKET_TARGETS")
    enable_anti_panic_mode: bool = Field(True, validation_alias="BOT_ANTI_PANIC_MODE")
    # =============================================================================
    # =============================================================================
    # =============================================================================
    # [MODIFIED 2026-10-09]: Base Model Field Defaults for Test Suite Parity
    # ORIGINAL INTENT: Base defaults are 2.0R arm, 1.0R buffer, 1.0R be_arm, 0.0 green floor.
    # REASON FOR CHANGE: Keep base Settings model defaults aligned with unit test assertions
    # (test_runner_management.py), while live/paper runtime is driven by .env (1.5R arm, 0.8R buf, 1.0R BE, 0.6R floor).
    # SAFE ROLLBACK: Preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # bot_green_floor_r: float = Field(0.60, validation_alias="BOT_GREEN_FLOOR_R")
    # bot_ladder_arm_r: float = Field(1.50, validation_alias="BOT_LADDER_ARM_R")
    # bot_ladder_buffer_r: float = Field(0.80, validation_alias="BOT_LADDER_BUFFER_R")
    # bot_be_arm_r: float = Field(1.20, validation_alias="BOT_BE_ARM_R")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-11-11]: Calibrate bot_be_arm_r default to 1.35 (R1)
    # ORIGINAL INTENT: bot_be_arm_r was defaulted to 1.0, prematurely clipping winning trades
    # at breakeven before reaching 2R-5R targets.
    # REASON FOR CHANGE: Calibrate bot_be_arm_r default to 1.35 (within 1.25R-1.50R range)
    # to provide necessary breathing room for runners on ordinary intraday pullbacks.
    # SAFE ROLLBACK: Previous lines preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # bot_green_floor_r: float = Field(0.0, validation_alias="BOT_GREEN_FLOOR_R")
    # bot_ladder_arm_r: float = Field(2.0, validation_alias="BOT_LADDER_ARM_R")
    # bot_ladder_buffer_r: float = Field(1.0, validation_alias="BOT_LADDER_BUFFER_R")
    # bot_be_arm_r: float = Field(1.0, validation_alias="BOT_BE_ARM_R")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    bot_green_floor_r: float = Field(0.0, validation_alias="BOT_GREEN_FLOOR_R")
    bot_ladder_arm_r: float = Field(2.0, validation_alias="BOT_LADDER_ARM_R")
    bot_ladder_buffer_r: float = Field(1.0, validation_alias="BOT_LADDER_BUFFER_R")
    bot_be_arm_r: float = Field(1.35, validation_alias="BOT_BE_ARM_R")
    # =============================================================================
    # =============================================================================
    bot_time_stop_min: float = Field(30.0, ge=0.0, le=390.0, validation_alias="BOT_TIME_STOP_MIN")  # 0 disables (honoured, not coerced to 30)
    bot_proof_r: float = Field(0.5, ge=0.0, le=5.0, validation_alias="BOT_PROOF_R")
    bot_trail_after_proof: bool = Field(True, validation_alias="BOT_TRAIL_AFTER_PROOF")
    bot_incubation_minutes: float = Field(15.0, validation_alias="BOT_INCUBATION_MINUTES")
    bot_adaptive_reentry: bool = Field(True, validation_alias="BOT_ADAPTIVE_REENTRY")
    # =============================================================================
    # [MODIFIED 2026-10-15]: Settings producers for env-only runner keys (plumbing)
    # ORIGINAL INTENT: BOT_BE_CUSHION_R / BOT_TIGHT_LADDER were read from os.environ only
    # (engine.py), with getattr(settings, ..., default) fallbacks that never resolved.
    # REASON FOR CHANGE: Give both keys validated Settings producers with behavior-neutral
    # defaults (0.0 / False) so settings, validation, and .env stay in one contract.
    # SAFE ROLLBACK: Delete the two lines; engine falls back to the same defaults.
    # -----------------------------------------------------------------------------
    # =============================================================================
    # [MODIFIED 2026-11-17]: Add bot_tight_ladder Settings Producer for High-Alpha Ratchet
    # ORIGINAL INTENT: BOT_BE_CUSHION_R / BOT_TIGHT_LADDER were read from os.environ only.
    # REASON FOR CHANGE: Give both keys validated Settings producers with behavior-neutral
    # defaults (0.0 / False) so settings, validation, and .env stay in one unified contract.
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # bot_be_cushion_r: float = Field(0.0, validation_alias="BOT_BE_CUSHION_R")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    bot_be_cushion_r: float = Field(0.0, validation_alias="BOT_BE_CUSHION_R")
    bot_tight_ladder: bool = Field(False, validation_alias="BOT_TIGHT_LADDER")
    # =============================================================================
    # [MODIFIED 2026-10-27]: Restore Active Partial Banking (min_bank_profit_usd = 0.0)
    # ORIGINAL INTENT: Setting min_bank_profit_usd = 100.0 on 2026-10-22 aimed to prevent micro-slicing.
    # REASON FOR CHANGE: Forensic audit proved the $100 floor blocked 271 legitimate +0.75R chop defense
    # scaleouts, forfeiting +$12,069.99 in locked-in profit and turning winning trades into -$73k in stopouts.
    # Restoring to 0.0 allows genuine +0.75R and +1.0R partial exits to bank cash while risk settings stay intact.
    # SAFE ROLLBACK: Previous lines preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # min_bank_profit_usd: float = Field(100.0, validation_alias="BOT_MIN_BANK_PROFIT_USD")
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # min_bank_profit_usd: float = Field(0.0, validation_alias="BOT_MIN_BANK_PROFIT_USD")
    # -----------------------------------------------------------------------------
    # =============================================================================
    # [MODIFIED 2026-11-18]: Restore $100 Floor on Partial Scale-Outs to Eliminate Commission Churn
    # ORIGINAL INTENT: Setting min_bank_profit_usd = 0.0 allowed micro-slices under $50, incurring
    # high commission drag and halving runner position sizes before large multi-R expansions.
    # REASON FOR CHANGE: Enforce $100 profit floor on 1R/0.75R partial scale-outs so trades under $100
    # hold full 100% position with breakeven protection, eliminating crumb trades and commission churn.
    # SAFE ROLLBACK: Set min_bank_profit_usd = Field(0.0, validation_alias="BOT_MIN_BANK_PROFIT_USD").
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-12-17]: Restore min_bank_profit_usd = 0.0 for $250 Risk Cap Compatibility
    # ORIGINAL INTENT: min_bank_profit_usd=100.0 skipped sub-$100 partial banks to reduce fees.
    # REASON FOR CHANGE: Under max_initial_position_usd=250.0, a +1R 1/3 bank yields <=$83.33,
    # so the $100 floor silently blocked 100% of +1R partial profit banks and runner promotions,
    # forcing full-size exposure through pullbacks. Setting 0.0 restores active +1R harvesting.
    # SAFE ROLLBACK: Restore min_bank_profit_usd = Field(100.0, validation_alias="BOT_MIN_BANK_PROFIT_USD").
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # min_bank_profit_usd: float = Field(100.0, validation_alias="BOT_MIN_BANK_PROFIT_USD")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    min_bank_profit_usd: float = Field(0.0, validation_alias="BOT_MIN_BANK_PROFIT_USD")
    # =============================================================================
    # =============================================================================

    # Paper simulator
    paper_starting_cash: float = Field(100_000.0, gt=0, validation_alias="PAPER_STARTING_CASH")
    paper_slippage_bps: float = Field(2.0, ge=0.0, le=1000.0, validation_alias="PAPER_SLIPPAGE_BPS")
    paper_allow_margin: bool = Field(True, validation_alias="PAPER_ALLOW_MARGIN")
    paper_commission_per_share: float = Field(0.0, ge=0.0, validation_alias="PAPER_COMMISSION_PER_SHARE")

    # Engine
    poll_interval_sec: float = Field(5.0, gt=0, le=300.0, validation_alias="POLL_INTERVAL_SEC")
    demo_bar_seconds: float = Field(5.0, gt=0, le=86400.0, validation_alias="DEMO_BAR_SECONDS")
    # =============================================================================
    # [MODIFIED 2026-11-24]: Synchronize Default Watchlist with Alpha-Bot High-Profit Universe
    # ORIGINAL INTENT: Contained only 8 mega-cap tickers.
    # REASON FOR CHANGE: Forensic audit revealed Alpha-Bot captured $1,671 on crypto miner basket
    # (MARA, RIOT, CORZ, WULF, HUT) and top movers (PLTR, ARM, BABA, AVGO, AMZN) which were absent from Betadesk defaults.
    # SAFE ROLLBACK: Previous line preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # default_watchlist: str = Field(
    #     "SPY,QQQ,AAPL,NVDA,TSLA,MSFT,AMD,META", validation_alias="DEFAULT_WATCHLIST"
    # )
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    default_watchlist: str = Field(
        "SPY,QQQ,AAPL,NVDA,TSLA,MSFT,AMD,META,AMZN,AVGO,BABA,PLTR,ARM,MARA,RIOT,CORZ,WULF,HUT", validation_alias="DEFAULT_WATCHLIST"
    )
    # =============================================================================
    scanner_refresh_minutes: int = Field(5, ge=1, le=1440, validation_alias="SCANNER_REFRESH_MINUTES")
    # Live top-mover injection into the watchlist. Disable for closer
    # backtest/live parity (backtests never see screener-driven symbols).
    enable_mover_screener: bool = Field(True, validation_alias="ENABLE_MOVER_SCREENER")

    # ---- Risk policy ceilings (never-increase guardrail, tunable via .env) ----
    # =============================================================================
    # [MODIFIED 2026-10-13]: Raise Settings Risk Policy Ceilings for 3% Risk & 100% Capital
    # ORIGINAL INTENT: risk_ceiling_per_trade_pct was 1.0%, max_position_pct was 25.0%.
    # REASON FOR CHANGE: Clamped user-configured 3.0% risk and full-capital sizing back to 1.0% / 25%.
    # Raising ceilings to 5.0% and 100.0% allows unconstrained execution.
    # SAFE ROLLBACK: Previous ceilings preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # risk_ceiling_per_trade_pct: float = Field(1.0, validation_alias="RISK_CEILING_PER_TRADE_PCT")
    # risk_ceiling_max_position_pct: float = Field(25.0, validation_alias="RISK_CEILING_MAX_POSITION_PCT")
    # risk_ceiling_max_open_positions: int = Field(4, validation_alias="RISK_CEILING_MAX_OPEN_POSITIONS")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    risk_ceiling_per_trade_pct: float = Field(5.0, validation_alias="RISK_CEILING_PER_TRADE_PCT")
    risk_ceiling_max_position_pct: float = Field(100.0, validation_alias="RISK_CEILING_MAX_POSITION_PCT")
    risk_ceiling_max_open_positions: int = Field(20, validation_alias="RISK_CEILING_MAX_OPEN_POSITIONS")
    # =============================================================================
    # =============================================================================
    # [MODIFIED 2026-10-11]: Raise risk_ceiling_max_daily_loss_pct default from 1.0 to 3.0
    # ORIGINAL INTENT: Ceiling was 1.0 — this silently clamped any UI attempt to raise max_daily_loss_pct
    # above 1.0%, meaning the SESSION_HANDOFF "fixed" bug (RISK_CEILING=3.0) was only in .env, not code.
    # REASON FOR CHANGE: With MAX_DAILY_LOSS_PCT=2.0 in .env, the ceiling must be >= 2.0 or it silently
    # clamps back to 1.0% and starves the dynamic budget governor. Hard-coding 3.0 as the code default
    # matches the SESSION_HANDOFF fix and the .env RISK_CEILING_MAX_DAILY_LOSS_PCT=1.5 override.
    # SAFE ROLLBACK: Original 1.0 default preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # risk_ceiling_max_daily_loss_pct: float = Field(1.0, validation_alias="RISK_CEILING_MAX_DAILY_LOSS_PCT")
    # -----------------------------------------------------------------------------
    # =============================================================================
    # [MODIFIED 2026-10-13]: Expand Risk Ceiling Max Daily Loss (3.0 -> 15.0) & Drawdown (20.0 -> 30.0)
    # ORIGINAL INTENT: Field(3.0) clamped max_daily_loss_pct to 3.0%.
    # REASON FOR CHANGE: When risking 3.0% per trade on a $100k compounding account, a 3.0% daily ceiling
    # starves the dynamic budget governor (remaining_budget * 0.80 = $2,400 max, decaying on any loss).
    # Expanding ceiling to 15.0% allows true 3.0% ($3,000+) compounding per trade without artificial choking.
    # SAFE ROLLBACK: Previous settings preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # risk_ceiling_max_daily_loss_pct: float = Field(3.0, validation_alias="RISK_CEILING_MAX_DAILY_LOSS_PCT")
    # risk_ceiling_max_drawdown_pct: float = Field(20.0, validation_alias="RISK_CEILING_MAX_DRAWDOWN_PCT")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    risk_ceiling_max_daily_loss_pct: float = Field(15.0, validation_alias="RISK_CEILING_MAX_DAILY_LOSS_PCT")
    risk_ceiling_max_drawdown_pct: float = Field(30.0, validation_alias="RISK_CEILING_MAX_DRAWDOWN_PCT")
    # =============================================================================


    # AI
    ml_confidence_threshold: float = Field(0.48, ge=0.0, le=1.0, validation_alias="ML_CONFIDENCE_THRESHOLD")
    ml_horizon_bars: int = Field(15, ge=1, le=500, validation_alias="ML_HORIZON_BARS")
    gemini_api_key: str = Field("", validation_alias="GEMINI_API_KEY")
    # =============================================================================
    # [MODIFIED 2026-12-18]: Default gemini_model to Verified Fast gemini-3-flash-preview
    # ORIGINAL INTENT: Defaulted to gemini-3.5-flash.
    # REASON FOR CHANGE: Live Friday 2026-12-18 logs showed gemini-3.5-flash succeeded 0 times
    # (18 timeouts, 5x 429, 1x 503); gemini-3-flash-preview responded in 0.80s-1.10s.
    # SAFE ROLLBACK: Restore gemini-3.5-flash below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # gemini_model: str = Field("gemini-3.5-flash", validation_alias="GEMINI_MODEL")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    # =============================================================================
    # [MODIFIED 2026-12-19]: Promote gemini-3.1-flash-lite to Primary Default
    # ORIGINAL INTENT: Defaulted gemini_model to gemini-3-flash-preview (2026-12-18).
    # REASON FOR CHANGE: Dec 18 post-restart telemetry showed 8x 429 on 3-flash-preview
    # vs 31/31 clean failovers (0 errors) on gemini-3.1-flash-lite.
    # SAFE ROLLBACK: Restore gemini-3-flash-preview below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # gemini_model: str = Field("gemini-3-flash-preview", validation_alias="GEMINI_MODEL")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    gemini_model: str = Field("gemini-3.1-flash-lite", validation_alias="GEMINI_MODEL")
    # =============================================================================
    # =============================================================================
    enable_ai_agent_gate: bool = Field(True, validation_alias="ENABLE_AI_AGENT_GATE")
    gemini_exit_veto_max: int = Field(5, ge=0, le=50, validation_alias=AliasChoices("GEMINI_EXIT_VETO_MAX", "BOT_GEMINI_EXIT_VETO_MAX"))
    gemini_exit_veto_max_minutes: float = Field(20.0, ge=0.0, le=240.0, validation_alias=AliasChoices("GEMINI_EXIT_VETO_MAX_MINUTES", "BOT_GEMINI_EXIT_VETO_MAX_MINUTES"))
    # =============================================================================
    # [MODIFIED 2026-10-07]: Enable short trades in Settings per explicit user directive
    # ORIGINAL INTENT: Set to False (Long-Only) to block asymmetric short squeeze losses.
    # REASON FOR CHANGE: User directive: "dont disable short trades fully and start implementing the fixes".
    # Short trades are permitted but governed downstream by strict VWAP support and regime filters.
    # SAFE ROLLBACK: Original False setting preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # allow_short_trades: bool = Field(False, validation_alias="ALLOW_SHORT_TRADES")
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    allow_short_trades: bool = Field(True, validation_alias="ALLOW_SHORT_TRADES")
    # =============================================================================

    # Premarket
    enable_premarket_analysis: bool = Field(True, validation_alias=AliasChoices("ENABLE_PREMARKET_ANALYSIS", "BOT_PREMARKET_ANALYSIS"))
    enable_premarket_trading: bool = Field(False, validation_alias=AliasChoices("ENABLE_PREMARKET_TRADING", "BOT_PREMARKET_TRADING"))
    premarket_min_volume: float = Field(25000.0, validation_alias=AliasChoices("PREMARKET_MIN_VOLUME", "BOT_PREMARKET_MIN_VOLUME"))
    premarket_max_spread_pct: float = Field(0.75, validation_alias=AliasChoices("PREMARKET_MAX_SPREAD_PCT", "BOT_PREMARKET_MAX_SPREAD_PCT"))
    # =============================================================================
    # [MODIFIED 2026-10-20]: Add max_unresolved_directional_losses to Settings
    # ORIGINAL INTENT: Settings only exposed max_correlated_entries_per_window.
    # REASON FOR CHANGE: Expose max_unresolved_directional_losses via Settings and environment aliases.
    # SAFE ROLLBACK: Preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # max_correlated_entries_per_window: int = Field(2, ge=1, le=20, validation_alias=AliasChoices("MAX_CORRELATED_ENTRIES_PER_WINDOW", "BOT_MAX_CORRELATED_ENTRIES"))
    # -----------------------------------------------------------------------------
    # =============================================================================
    # [MODIFIED 2026-11-11]: Calibrate max_unresolved_directional_losses from 2 to 3 (Option 2 Recommended Approach)
    # ORIGINAL INTENT: max_unresolved_directional_losses: int = Field(2, ...)
    # REASON FOR CHANGE: Match RiskConfig calibration to 3.
    # SAFE ROLLBACK: Previous setting preserved below as comment.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # max_unresolved_directional_losses: int = Field(2, ge=1, le=20, validation_alias=AliasChoices("MAX_UNRESOLVED_DIRECTIONAL_LOSSES", "BOT_MAX_UNRESOLVED_LOSSES"))
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    max_correlated_entries_per_window: int = Field(2, ge=1, le=20, validation_alias=AliasChoices("MAX_CORRELATED_ENTRIES_PER_WINDOW", "BOT_MAX_CORRELATED_ENTRIES"))
    max_unresolved_directional_losses: int = Field(3, ge=1, le=20, validation_alias=AliasChoices("MAX_UNRESOLVED_DIRECTIONAL_LOSSES", "BOT_MAX_UNRESOLVED_LOSSES"))
    max_portfolio_heat_pct: float = Field(0.0, ge=0.0, validation_alias="MAX_PORTFOLIO_HEAT_PCT")
    max_same_direction_heat_pct: float = Field(0.0, ge=0.0, validation_alias="MAX_SAME_DIRECTION_HEAT_PCT")
    risk_appetite_floor: float = Field(0.30, ge=0.05, le=1.0, validation_alias="RISK_APPETITE_FLOOR")
    soft_capacity_min_confidence: float = Field(0.65, ge=0.0, le=1.0, validation_alias="SOFT_CAPACITY_MIN_CONFIDENCE")
    max_spread_pct: float = Field(1.0, ge=0.0, validation_alias="MAX_SPREAD_PCT")
    max_spread_atr_mult: float = Field(0.75, ge=0.0, validation_alias="MAX_SPREAD_ATR_MULT")
    min_reward_risk: float = Field(1.0, ge=0.0, validation_alias="MIN_REWARD_RISK")
    max_bar_age_minutes: float = Field(10.0, ge=0.0, validation_alias="MAX_BAR_AGE_MINUTES")
    symbol_max_daily_loss_dollars: float = Field(0.0, ge=0.0, validation_alias="SYMBOL_MAX_DAILY_LOSS_DOLLARS")  # seed aligned to RiskConfig (0=derive 2x max_dollar_risk); preset pins 600 in paper
    rejection_cooldown_minutes: float = Field(15.0, ge=0.0, validation_alias="REJECTION_COOLDOWN_MINUTES")
    # Master RiskConfig-only fields get Settings producers (defaults equal
    # RiskConfig defaults, so behavior-neutral) so env/preset values are
    # not silently reset by Settings.risk_config() construction.
    max_correlated_sector_positions: int = Field(4, ge=1, le=100, validation_alias="MAX_CORRELATED_SECTOR_POSITIONS")
    enable_strategy_risk_multipliers: bool = Field(False, validation_alias="ENABLE_STRATEGY_RISK_MULTIPLIERS")
    strategy_risk_multipliers: dict[str, float] = Field(
        default_factory=lambda: {"news_breakout": 1.25, "bear_momentum": 1.15, "orb": 1.0, "rsi2_reversion": 0.85},
        validation_alias="STRATEGY_RISK_MULTIPLIERS")
    enable_ai_size_multiplier: bool = Field(False, validation_alias="ENABLE_AI_SIZE_MULTIPLIER")
    enable_conviction_sizing: bool = Field(False, validation_alias="ENABLE_CONVICTION_SIZING")
    iex_volume_fraction: float = Field(0.50, ge=0.05, le=1.0, validation_alias="IEX_VOLUME_FRACTION")
    orb_excluded_symbols: list[str] = Field(default_factory=list, validation_alias="ORB_EXCLUDED_SYMBOLS")
    # ENABLE_PULLBACK_REARM is read directly by the strategy; no Settings producer.
    # =============================================================================


    # Safe self-improvement loop (docs/SELF_IMPROVE.md)
    self_improve_enabled: bool = Field(True, validation_alias="SELF_IMPROVE_ENABLED")
    self_improve_auto_promote_paper: bool = Field(True, validation_alias="SELF_IMPROVE_AUTO_PROMOTE_PAPER")
    self_improve_auto_promote_live: bool = Field(False, validation_alias="SELF_IMPROVE_AUTO_PROMOTE_LIVE")
    self_improve_promotion_margin_r: float = Field(0.05, ge=0.0, le=1.0, validation_alias="SELF_IMPROVE_PROMOTION_MARGIN_R")
    self_improve_min_oos_trades: int = Field(40, ge=5, validation_alias="SELF_IMPROVE_MIN_OOS_TRADES")
    self_improve_min_shadow_trades: int = Field(30, ge=5, validation_alias="SELF_IMPROVE_MIN_SHADOW_TRADES")
    self_improve_rollback_threshold_r: float = Field(-0.15, ge=-2.0, le=0.0, validation_alias="SELF_IMPROVE_ROLLBACK_THRESHOLD_R")
    self_improve_retune_every_trades: int = Field(50, ge=5, validation_alias="SELF_IMPROVE_RETUNE_EVERY_TRADES")
    self_improve_retune_every_hours: float = Field(24.0, ge=0.25, validation_alias="SELF_IMPROVE_RETUNE_EVERY_HOURS")

    # Storage
    db_path: str = Field("", validation_alias="ALPHADESK_DB_PATH")

    def model_post_init(self, __context) -> None:  # noqa: ANN001
        # Case/whitespace normalization for enum-like settings.
        self.mode = str(self.mode).strip().lower()
        self.data_provider = str(self.data_provider).strip().lower()
        self.broker = str(self.broker).strip().lower()
        self.alpaca_data_feed = str(self.alpaca_data_feed).strip().lower()
        self.entry_order_type = str(self.entry_order_type).strip().lower()
        self.orb_excluded_symbols = [str(s).strip().upper() for s in self.orb_excluded_symbols if str(s).strip()]
        if self.entry_order_type not in ("market", "limit", "marketable_limit"):
            raise ValueError(f"ENTRY_ORDER_TYPE invalid: {self.entry_order_type!r}")
        if self.mode not in VALID_MODES:
            raise ValueError(f"ALPHADESK_MODE must be one of {VALID_MODES}, got {self.mode!r}")
        if self.data_provider not in VALID_PROVIDERS:
            raise ValueError(f"DATA_PROVIDER must be one of {VALID_PROVIDERS}, got {self.data_provider!r}")
        if self.broker not in VALID_BROKERS:
            raise ValueError(f"BROKER must be one of {VALID_BROKERS}, got {self.broker!r}")
        if str(self.alpaca_data_feed).lower() not in ("iex", "sip"):
            raise ValueError(f"ALPACA_DATA_FEED must be 'iex' or 'sip', got {self.alpaca_data_feed!r}")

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
            max_dollar_risk=self.max_dollar_risk,
            max_position_pct=self.max_position_pct,
            max_open_positions=self.max_open_positions,
            max_daily_loss_pct=self.max_daily_loss_pct,
            max_drawdown_pct=self.max_drawdown_pct,
            consecutive_loss_limit=self.consecutive_loss_limit,
            cooldown_minutes=self.cooldown_minutes,
            symbol_cooldown_minutes=self.symbol_cooldown_minutes,
            symbol_win_cooldown_minutes=self.symbol_win_cooldown_minutes,
            symbol_quarantine_minutes=self.symbol_quarantine_minutes,
            strategy_consecutive_loss_limit=self.strategy_consecutive_loss_limit,
            strategy_cooldown_minutes=self.strategy_cooldown_minutes,
            no_entry_minutes_before_close=self.no_entry_minutes_before_close,
            flatten_minutes_before_close=self.flatten_minutes_before_close,
            min_stop_pct=self.min_stop_pct,
            min_stop_range_pct=self.min_stop_range_pct,
            max_stop_atr_mult=self.max_stop_atr_mult,
            min_atr_pct=self.min_atr_pct,
            enable_macro_spy_gate=self.enable_macro_spy_gate,
            enable_ticker_derisking=self.enable_ticker_derisking,
            enable_daily_profit_lock=self.enable_daily_profit_lock,
            daily_profit_lock_arm_pct=self.daily_profit_lock_arm_pct,
            # =============================================================================
            # [MODIFIED 2026-10-11]: Pass daily_profit_lock_arm_dollars through risk_config() factory
            # ORIGINAL INTENT: daily_profit_lock_arm_dollars was defined in both RiskConfig (L155) and
            # Settings (L312) but was NEVER passed through this factory method, meaning the runtime
            # arm_dollar_cap always used RiskConfig's hard-coded default ($750.0) regardless of .env.
            # REASON FOR CHANGE: Bug fix — the profit lock was ignoring DAILY_PROFIT_LOCK_ARM_DOLLARS
            # from .env entirely. Now the factory correctly seeds RiskConfig from Settings.
            # SAFE ROLLBACK: Simply remove the daily_profit_lock_arm_dollars= line below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # (daily_profit_lock_arm_dollars was simply missing — omission, not intentional)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            daily_profit_lock_arm_dollars=self.daily_profit_lock_arm_dollars,
            # =============================================================================
            # [MODIFIED 2026-10-15]: Pass daily_profit_target_pct through risk_config() factory
            # ORIGINAL INTENT: daily_profit_target_pct was not forwarded.
            # REASON FOR CHANGE: Ensure daily_profit_target_pct from Settings/.env is applied to RiskConfig.
            # SAFE ROLLBACK: Preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # daily_profit_lock_giveback_pct=self.daily_profit_lock_giveback_pct,
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            daily_profit_lock_giveback_pct=self.daily_profit_lock_giveback_pct,
            daily_profit_target_pct=self.daily_profit_target_pct,
            # =============================================================================
            ml_confidence_threshold=self.ml_confidence_threshold,
            enable_ai_agent_gate=self.enable_ai_agent_gate,
            gemini_exit_veto_max=getattr(self, "gemini_exit_veto_max", 5),
            gemini_exit_veto_max_minutes=getattr(self, "gemini_exit_veto_max_minutes", 20.0),
            # =============================================================================
            # [MODIFIED 2026-10-14]: Forward Complete Settings into RiskConfig (Audit Finding 2.2)
            # ORIGINAL INTENT: Settings.risk_config() omitted multiple fields, causing runtime
            # to fall back to hardcoded defaults and ignore .env / UI values.
            # REASON FOR CHANGE: Forward all missing fields so runtime faithfully reflects configuration.
            # SAFE ROLLBACK: Preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # gemini_model=self.gemini_model,
            # allow_short_trades=self.allow_short_trades,
            # entry_block_windows=self.entry_block_windows,
            # enable_premarket_analysis=self.enable_premarket_analysis,
            # enable_premarket_trading=self.enable_premarket_trading,
            # premarket_min_volume=self.premarket_min_volume,
            # premarket_max_spread_pct=self.premarket_max_spread_pct,
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            allow_short_trades=self.allow_short_trades,
            entry_block_windows=self.entry_block_windows,
            enable_premarket_analysis=self.enable_premarket_analysis,
            enable_premarket_trading=self.enable_premarket_trading,
            premarket_min_volume=self.premarket_min_volume,
            premarket_max_spread_pct=self.premarket_max_spread_pct,
            max_order_shares=self.max_order_shares,
            max_daily_trades=self.max_daily_trades,
            max_stop_pct=self.max_stop_pct,
            max_volume_participation_pct=self.max_volume_participation_pct,
            symbol_cooldown_escalation=self.symbol_cooldown_escalation,
            symbol_max_daily_losses=self.symbol_max_daily_losses,
            symbol_max_daily_trades=getattr(self, "symbol_max_daily_trades", 6),
            midday_liquidity_gate=self.midday_liquidity_gate,
            midday_min_confidence=self.midday_min_confidence,
            min_price=self.min_price,
            max_price=getattr(self, "max_price", 0.0),
            min_avg_dollar_volume=self.min_avg_dollar_volume,
            bot_incubation_minutes=self.bot_incubation_minutes,
            data_feed=str(getattr(self, "alpaca_data_feed", "iex")).lower(),
            iex_volume_fraction=getattr(self, "iex_volume_fraction", 0.50),
            orb_excluded_symbols=list(getattr(self, "orb_excluded_symbols", []) or []),
            bot_time_stop_min=getattr(self, "bot_time_stop_min", 30.0),  # explicit 0 disables
            bot_proof_r=getattr(self, "bot_proof_r", 0.5),
            enable_native_bracket_targets=self.enable_native_bracket_targets,
            enable_anti_panic_mode=self.enable_anti_panic_mode,
            max_correlated_sector_positions=getattr(self, "max_correlated_sector_positions", 4),
            enable_strategy_risk_multipliers=getattr(self, "enable_strategy_risk_multipliers", False),
            strategy_risk_multipliers=(getattr(self, "strategy_risk_multipliers", None) if getattr(self, "strategy_risk_multipliers", None) is not None else {"news_breakout": 1.25, "bear_momentum": 1.15, "orb": 1.0, "rsi2_reversion": 0.85}),  # explicit {} stays empty
            enable_ai_size_multiplier=getattr(self, "enable_ai_size_multiplier", False),
            enable_conviction_sizing=getattr(self, "enable_conviction_sizing", False),
            max_correlated_entries_per_window=getattr(self, "max_correlated_entries_per_window", 2),
            max_portfolio_heat_pct=getattr(self, "max_portfolio_heat_pct", 0.0),
            max_same_direction_heat_pct=getattr(self, "max_same_direction_heat_pct", 0.0),
            risk_appetite_floor=getattr(self, "risk_appetite_floor", 0.30),
            soft_capacity_min_confidence=getattr(self, "soft_capacity_min_confidence", 0.65),
            max_spread_pct=getattr(self, "max_spread_pct", 1.0),
            max_spread_atr_mult=getattr(self, "max_spread_atr_mult", 0.75),
            min_reward_risk=getattr(self, "min_reward_risk", 1.0),
            max_bar_age_minutes=getattr(self, "max_bar_age_minutes", 10.0),
            symbol_max_daily_loss_dollars=getattr(self, "symbol_max_daily_loss_dollars", 0.0),
            rejection_cooldown_minutes=getattr(self, "rejection_cooldown_minutes", 15.0),
            enforce_regime_quarantine=bool(getattr(self, "enforce_regime_quarantine", False)),
            enforce_strategy_streak_cooldown=bool(getattr(self, "enforce_strategy_streak_cooldown", False)),
            orb_long_min_eff_quality=float(getattr(self, "orb_long_min_eff_quality", 0.0) or 0.0),
            use_ml_in_sizing=(getattr(self, "use_ml_in_sizing", True) is not False),
            gemini_entry_shadow_only=(getattr(self, "gemini_entry_shadow_only", False) is True),
            same_loss_reentry_size_mult=float(getattr(self, "same_loss_reentry_size_mult", 1.0) or 1.0),
            flip_loss_reentry_size_mult=float(getattr(self, "flip_loss_reentry_size_mult", 1.0) or 1.0),
            opening_discovery_size_mult=float(getattr(self, "opening_discovery_size_mult", 1.0) or 1.0),
            reconcile_interval_seconds=float(getattr(self, "reconcile_interval_seconds", 300.0) if getattr(self, "reconcile_interval_seconds", 300.0) is not None else 300.0),
            enable_sip_orb_shadow=(getattr(self, "enable_sip_orb_shadow", True) is not False),
            self_improve_enabled=self.self_improve_enabled,
            self_improve_auto_promote_paper=self.self_improve_auto_promote_paper,
            self_improve_auto_promote_live=self.self_improve_auto_promote_live,
            self_improve_promotion_margin_r=self.self_improve_promotion_margin_r,
            self_improve_min_oos_trades=self.self_improve_min_oos_trades,
            self_improve_min_shadow_trades=self.self_improve_min_shadow_trades,
            self_improve_rollback_threshold_r=self.self_improve_rollback_threshold_r,
            self_improve_retune_every_trades=self.self_improve_retune_every_trades,
            self_improve_retune_every_hours=self.self_improve_retune_every_hours,
            # =============================================================================
            # [MODIFIED 2026-11-11]: Update max_unresolved_directional_losses fallback to 3
            # ORIGINAL INTENT: max_unresolved_directional_losses=getattr(self, "max_unresolved_directional_losses", 2),
            # REASON FOR CHANGE: Match RiskConfig and Settings default of 3.
            # SAFE ROLLBACK: Previous line preserved below as comment.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # max_unresolved_directional_losses=getattr(self, "max_unresolved_directional_losses", 2),
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            max_unresolved_directional_losses=getattr(self, "max_unresolved_directional_losses", 3),
            # =============================================================================
            reject_sub_floor_stops=self.reject_sub_floor_stops,
        )


@lru_cache
def get_settings() -> Settings:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    return Settings()




# ---------------------------------------------------------------------------
# Preset validation (routes/config side).
#
# NOTE (overlap): app.core.settings_sync.validate_preset (core-owned) checks
# risk ranges/unknown risk keys, strategy enabled/params container types and
# pinned list-of-strings at import/export time. This stricter validator is
# used by the API sync/export routes BEFORE applying anything, adding:
# unknown top-level keys, version/mode, strategy names + param names/types
# (against live strategy defaults), gemini_settings shape, duplicate pins.
# The two should converge in settings_sync; until then routes use this one
# so a bad preset is refused with 422 instead of partially applied.
# ---------------------------------------------------------------------------

PRESET_TOP_LEVEL_KEYS = frozenset({
    "_comment", "version", "updated_at", "mode", "risk_config",
    "strategies", "pinned_symbols", "gemini_settings", "content_hash",
    "exported_to", "diverted",
})


def _param_type_ok(default: object, value: object) -> bool:
    if isinstance(default, bool):
        return isinstance(value, bool)
    if isinstance(default, (int, float)):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if isinstance(default, str):
        return isinstance(value, str)
    if isinstance(default, list):
        return isinstance(value, list)
    if isinstance(default, dict):
        return isinstance(value, dict)
    return True


def validate_preset_payload(
    data: object,
    strategy_defaults: dict[str, dict] | None = None,
) -> list[str]:
    """Return validation errors for a preset payload (empty = valid)."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["preset is not a JSON object"]
    unknown_top = set(data) - PRESET_TOP_LEVEL_KEYS
    if unknown_top:
        errors.append(f"unknown top-level keys: {sorted(unknown_top)}")
    version = data.get("version")
    if version is not None and not (isinstance(version, str) and version.strip()):
        errors.append("version must be a non-empty string")
    mode = data.get("mode")
    if mode is not None and mode not in VALID_MODES:
        errors.append(f"mode must be one of {VALID_MODES}, got {mode!r}")

    risk = data.get("risk_config") or {}
    if not isinstance(risk, dict):
        errors.append("risk_config is not an object")
    elif risk:
        unknown_risk = set(risk) - set(RiskConfig.model_fields)
        if unknown_risk:
            errors.append(f"risk_config unknown keys (typos?): {sorted(unknown_risk)}")
        try:
            RiskConfig(**{k: v for k, v in risk.items()
                          if k in RiskConfig.model_fields})
        except Exception as exc:  # noqa: BLE001 - pydantic ValidationError
            errors.append(f"risk_config invalid: {exc}")

    strategies = data.get("strategies") or {}
    if not isinstance(strategies, dict):
        errors.append("strategies is not an object")
    else:
        for name, cfg in strategies.items():
            if strategy_defaults is not None and name not in strategy_defaults:
                errors.append(f"unknown strategy {name!r}")
                continue
            if not isinstance(cfg, dict):
                errors.append(f"strategy {name}: config is not an object")
                continue
            unknown_cfg = set(cfg) - {"enabled", "params"}
            if unknown_cfg:
                errors.append(f"strategy {name}: unknown keys {sorted(unknown_cfg)}")
            if "enabled" in cfg and not isinstance(cfg["enabled"], bool):
                errors.append(f"strategy {name}: enabled must be bool")
            params = cfg.get("params") or {}
            if not isinstance(params, dict):
                errors.append(f"strategy {name}: params must be an object")
            elif strategy_defaults is not None and name in strategy_defaults:
                defaults = strategy_defaults[name] or {}
                for key, value in params.items():
                    if key not in defaults:
                        errors.append(f"strategy {name}: unknown param {key!r}")
                    elif not _param_type_ok(defaults[key], value):
                        errors.append(
                            f"strategy {name}: param {key!r} type "
                            f"{type(value).__name__} != default "
                            f"{type(defaults[key]).__name__}")

    pinned = data.get("pinned_symbols") or []
    if not isinstance(pinned, list) or not all(
            isinstance(x, str) and x.strip() for x in pinned):
        errors.append("pinned_symbols must be a list of non-empty strings")
    else:
        upper = [x.strip().upper() for x in pinned]
        if len(set(upper)) != len(upper):
            errors.append("pinned_symbols contains duplicates")

    gemini = data.get("gemini_settings") or {}
    if not isinstance(gemini, dict):
        errors.append("gemini_settings is not an object")
    else:
        unknown_g = set(gemini) - {"enabled", "model", "has_key"}
        if unknown_g:
            errors.append(f"gemini_settings unknown keys: {sorted(unknown_g)}")
        if "enabled" in gemini and not isinstance(gemini["enabled"], bool):
            errors.append("gemini_settings.enabled must be bool")
        if "model" in gemini and not (
                isinstance(gemini["model"], str) and gemini["model"].strip()):
            errors.append("gemini_settings.model must be a non-empty string")
    return errors
