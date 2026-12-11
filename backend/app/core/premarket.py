"""BetaDesk Pre-Market Analysis & Autonomous Decision Engine.

Inspired by trader-scanner, trader-news, trader-exit, and trader-budget skills.
Executes an institutional pre-market briefing before 09:30 AM ET:
  1. Ingests pre-market auction bars (PMH, PML, PM Vol, PM VWAP, Gap %).
  2. Cross-references breaking SEC EDGAR 8-K filings (Dilution & Earnings).
  3. Classifies candidates into Focus Tiers:
       - Tier 1 (A+ Leaders): Priority execution & margin allocation
       - Tier 2 (Secondary/Watchlist): Conditional execution
       - Tier 3 / Blacklist: Trap setups (offering dump, buyout flatline)
  4. Sizes every candidate to account budget:
       - Exact Entry Price, Stop-Loss, Target Price
       - Share Count, Total Capital Cost ($), and Max Dollar Risk ($)
  5. Outputs the Daily Pre-Market Trade Card.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, time
from typing import Any
from zoneinfo import ZoneInfo
import pandas as pd
from pydantic import BaseModel, Field

try:
    from app.core.logging import applog
except ImportError:
    from app.core.applog import applog

from app.data.sec_edgar import SecEdgarShield
from app.indicators.ta import extract_premarket_levels

ET = ZoneInfo("America/New_York")


def _prior_session_close(df: pd.DataFrame, session_date) -> float | None:
    """Last close BEFORE `session_date` (ET). The first bar of the frame
    is usually today's 04:00 premarket print, not yesterday's close --
    using it understated every gap. None when no prior-session bar exists
    (gap unknown, not zero-by-fabrication from the first print)."""
    try:
        idx = df.index
        if not isinstance(idx, pd.DatetimeIndex) or df.empty:
            return None
        idx_et = (idx.tz_localize("UTC") if idx.tz is None else idx).tz_convert(ET)
        prior = df[idx_et.date < session_date]
        if prior.empty:
            return None
        close = float(prior["close"].iloc[-1])
        return close if close > 0 else None
    except Exception:  # noqa: BLE001 - gap reference must never crash briefing
        return None


class PremarketTradePlan(BaseModel):
    symbol: str
    tier: str = "TIER_2"  # TIER_1 (A+ Focus), TIER_2 (Secondary), BLACKLIST
    price: float
    gap_pct: float
    pm_high: float | None = None
    pm_low: float | None = None
    pm_volume: float = 0.0
    pm_vwap: float | None = None
    catalyst: str = "Technical Momentum"
    planned_entry: float
    planned_stop: float
    planned_target: float
    planned_shares: int = 0
    capital_cost: float = 0.0
    max_risk_dollars: float = 0.0
    thesis: str = ""


class PremarketBriefingResult(BaseModel):
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    macro_regime: str = "NEUTRAL"
    spy_gap_pct: float = 0.0
    focus_tier_1: list[PremarketTradePlan] = Field(default_factory=list)
    secondary_tier_2: list[PremarketTradePlan] = Field(default_factory=list)
    blacklisted: list[str] = Field(default_factory=list)
    total_allocated_capital: float = 0.0
    total_max_risk: float = 0.0


class PremarketEngine:
    """Autonomous Pre-Market Analysis & Selection Engine."""

    def __init__(self, data_manager: Any, risk_config: Any = None) -> None:
        self.data = data_manager
        self.risk_config = risk_config
        self.last_briefing: PremarketBriefingResult | None = None

    async def analyze_candidates(
        self,
        symbols: list[str],
        account_equity: float = 100_000.0,
        as_of: datetime | None = None,
        bars_dict: dict[str, pd.DataFrame] | None = None,
    ) -> PremarketBriefingResult:
        """Run deep premarket analysis across all candidate symbols."""
        now = as_of or datetime.now(UTC)
        now_et = now.astimezone(ET)

        max_dollar_risk = float(getattr(self.risk_config, "max_dollar_risk", 300.0) or 300.0)
        risk_pct = float(getattr(self.risk_config, "risk_per_trade_pct", 1.5) or 1.5)
        target_risk = min(max_dollar_risk * 0.85, account_equity * (risk_pct / 100.0))

        # Check macro SPY gap
        spy_gap = 0.0
        # =============================================================================
        # [MODIFIED 2026-10-27]: Fall back to DataManager.frame when bars_dict is None
        # ORIGINAL INTENT: Required explicit bars_dict mapping; if omitted, skipped SPY and all candidates.
        # REASON FOR CHANGE: Allow PremarketEngine to run autonomously from DataManager in live engine.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # spy_df = bars_dict.get("SPY") if bars_dict else None
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        spy_df = bars_dict.get("SPY") if bars_dict else None
        if spy_df is None and getattr(self, "data", None) is not None:
            # `df or fallback` raises on DataFrame truthiness; is-None only.
            spy_df = self.data.frame("SPY", "1Min")
        # =============================================================================
        if spy_df is not None and not spy_df.empty:
            pm_spy = extract_premarket_levels(spy_df, now_et.date())
            prev_close = _prior_session_close(spy_df, now_et.date())
            if pm_spy.get("pm_vwap") and prev_close:
                spy_gap = (float(pm_spy["pm_vwap"]) - prev_close) / prev_close * 100.0

        macro_regime = "BULLISH" if spy_gap >= 0.25 else ("BEARISH" if spy_gap <= -0.25 else "NEUTRAL")

        plans: list[PremarketTradePlan] = []
        blacklisted: list[str] = []

        for sym in symbols:
            sym_clean = sym.upper()
            # 1. Check SEC 8-K Regulatory Shield
            sec_info = await SecEdgarShield.get_recent_filings(sym_clean)
            if sec_info.get("is_dilutive"):
                blacklisted.append(sym_clean)
                applog.warning("premarket", f"Premarket Blacklist {sym_clean}: Active SEC Dilution/Bankruptcy 8-K")
                continue

            # 2. Extract Pre-market auction levels
            # =============================================================================
            # [MODIFIED 2026-10-27]: Fall back to DataManager.frame for candidate analysis
            # ORIGINAL INTENT: Skipped candidate if bars_dict was None.
            # REASON FOR CHANGE: Enable direct evaluation from live DataManager cache.
            # SAFE ROLLBACK: Previous line preserved below as comment.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # df = bars_dict.get(sym_clean) if bars_dict else None
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            df = bars_dict.get(sym_clean) if bars_dict else None
            if df is None and getattr(self, "data", None) is not None:
                df = self.data.frame(sym_clean, "1Min")
            # =============================================================================
            if df is None or df.empty:
                continue

            pm_info = extract_premarket_levels(df, now_et.date())
            pm_high = pm_info.get("pm_high")
            pm_low = pm_info.get("pm_low")
            pm_vol = float(pm_info.get("pm_volume", 0.0) or 0.0)
            pm_vwap = pm_info.get("pm_vwap")

            curr_price = float(df["close"].iloc[-1])
            prev_close = _prior_session_close(df, now_et.date())
            gap_pct = ((curr_price - prev_close) / prev_close * 100.0
                       if prev_close else 0.0)

            # Catalyst classification
            catalyst = "SEC Earnings 8-K (Item 2.02)" if sec_info.get("is_earnings") else ("Pre-market Gap Mover" if abs(gap_pct) >= 1.0 else "Technical Setup")

            # Entry, Stop, Target Geometry
            # For ORB / Gap continuation: Planned Entry = PMH + 0.05, Stop = PM VWAP or PM Midpoint
            # Geometry mirrors with gap direction: a negative-gap plan is
            # a short breakdown (entry below PM low, stop above, target
            # below). The old code kept long entry/stop and only flipped
            # the target, producing stop < entry and target < entry.
            is_short_plan = gap_pct < 0
            if pm_high and pm_low and pm_high > pm_low:
                midpoint = (pm_high + pm_low) / 2.0
                buffer = max(curr_price * 0.001, 0.05)
                if is_short_plan:
                    planned_entry = round(pm_low - buffer, 2)
                    planned_stop = round(max(pm_vwap or midpoint, midpoint), 2)
                    risk_per_share = max(planned_stop - planned_entry,
                                         curr_price * 0.0045)
                else:
                    planned_entry = round(pm_high + buffer, 2)
                    planned_stop = round(min(pm_vwap or midpoint, midpoint), 2)
                    risk_per_share = max(planned_entry - planned_stop,
                                         curr_price * 0.0045)
            else:
                planned_entry = curr_price
                risk_per_share = max(curr_price * 0.01, 0.20)
                planned_stop = round(
                    curr_price + risk_per_share if is_short_plan
                    else curr_price - risk_per_share, 2)

            # =============================================================================
            # [MODIFIED 2026-10-28]: Macro Daily ATR Target Geometry for High-Margin Setups
            # ORIGINAL INTENT: Hardcoded planned_target = round(planned_entry + (risk_per_share * 2.5), 2).
            # REASON FOR CHANGE: On tight stops ($0.80), fixed 2.5R capped NVDA target at $222.71 instead of
            # the macro expected move ($230.00). Anchoring to max(2.5R, 0.85 Daily ATR) sets high-margin targets.
            # SAFE ROLLBACK: Preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # planned_target = round(planned_entry + (risk_per_share * 2.5), 2)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            daily_atr_est = max(risk_per_share * 2.5, curr_price * 0.04)
            target_dist = max(risk_per_share * 2.5, daily_atr_est * 0.85)
            planned_target = round(planned_entry + (target_dist if gap_pct >= 0 else -target_dist), 2)
            # =============================================================================

            # Sizing inside target risk
            shares = int(target_risk / risk_per_share) if risk_per_share > 0 else 0
            # Cap at 25% account notional
            max_shares_notional = int((account_equity * 0.25) / planned_entry) if planned_entry > 0 else 0
            shares = min(shares, max_shares_notional)
            capital_cost = round(shares * planned_entry, 2)
            max_risk = round(shares * risk_per_share, 2)

            # Focus Tier Classification:
            # Tier 1 (A+ Focus): Significant PM Volume (>= 25k shares), positive gap, and no dilution
            is_tier_1 = (
                (pm_vol >= 25_000.0 or abs(gap_pct) >= 1.5)
                and (sec_info.get("is_earnings") or abs(gap_pct) >= 1.0)
                and shares > 0
            )

            tier = "TIER_1" if is_tier_1 else "TIER_2"
            thesis = f"{catalyst} | Gap: {gap_pct:+.1f}% | PM Vol: {pm_vol:,.0f} | Risk/Sh: ${risk_per_share:.2f}"

            plans.append(
                PremarketTradePlan(
                    symbol=sym_clean,
                    tier=tier,
                    price=curr_price,
                    gap_pct=gap_pct,
                    pm_high=pm_high,
                    pm_low=pm_low,
                    pm_volume=pm_vol,
                    pm_vwap=pm_vwap,
                    catalyst=catalyst,
                    planned_entry=planned_entry,
                    planned_stop=planned_stop,
                    planned_target=planned_target,
                    planned_shares=shares,
                    capital_cost=capital_cost,
                    max_risk_dollars=max_risk,
                    thesis=thesis,
                )
            )

        # Sort Tier 1 by PM volume & gap magnitude
        t1 = sorted(
            [p for p in plans if p.tier == "TIER_1"],
            key=lambda p: (p.pm_volume, abs(p.gap_pct)),
            reverse=True,
        )[:5]  # Cap Top 5 A+ Leaders

        # Remaining become Tier 2
        t1_syms = {p.symbol for p in t1}
        t2 = [p for p in plans if p.symbol not in t1_syms and p.symbol not in blacklisted]

        total_cap = sum(p.capital_cost for p in t1)
        total_risk = sum(p.max_risk_dollars for p in t1)

        result = PremarketBriefingResult(
            timestamp=now,
            macro_regime=macro_regime,
            spy_gap_pct=spy_gap,
            focus_tier_1=t1,
            secondary_tier_2=t2,
            blacklisted=blacklisted,
            total_allocated_capital=total_cap,
            total_max_risk=total_risk,
        )

        self.last_briefing = result

        # Log Pre-Market Briefing Card
        applog.info(
            "premarket",
            f"[Premarket Briefing] Macro: {macro_regime} (SPY {spy_gap:+.2f}%) | "
            f"Tier 1 Focus ({len(t1)}): {[p.symbol for p in t1]} | "
            f"Blacklist: {blacklisted} | Allocated Capital: ${total_cap:,.2f}"
        )

        return result
