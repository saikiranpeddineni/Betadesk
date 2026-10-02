"""Gemini AI Agent Council for Intraday Trade Decisions.

Provides institutional-grade LLM reasoning at entry and exit gates using
Google Gemini (via asynchronous REST API with structured JSON output).

Role in Architecture:
  1. Entry Gatekeeper: Devil's advocate against bull/bear traps, parabolic climax tops,
     and false breakouts before real orders reach the broker.
  2. Exit Advisory Reviewer: Evaluates open positions for momentum velocity decay,
     tape exhaustion, and stalled theses to trigger early scratches before stops are hit.
  3. Strict Fail-Safe: Always falls back to deterministic local rules on timeout or if
     the GEMINI_API_KEY is not configured. Hard stops NEVER depend on remote network calls.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from typing import Any

import httpx
import pandas as pd

from app.core.domain import OrderSide, Position, Signal, SignalAction
from app.core.logging import applog


@dataclass
class GeminiDecision:
    verdict: str  # "APPROVED" | "REJECTED" | "DERISK"
    confidence: float  # 0.0 to 1.0
    trap_risk: str  # "LOW" | "MEDIUM" | "HIGH"
    reason: str
    recommended_size_multiplier: float  # 1.0 = full size, 0.5 = half size, 0.0 = reject
    key_observation: str = ""


@dataclass
class GeminiExitDecision:
    should_exit: bool
    urgency: str  # "HOLD" | "SCRATCH_EARLY" | "TAKE_PROFIT_NOW"
    confidence: float
    reason: str


@dataclass
class GeminiHarvestDecision:
    action: str  # "EXTEND_RUNNER" | "BANK_50" | "HARVEST_ALL"
    target_r: float  # e.g. 2.0, 2.5, 3.0
    confidence: float
    reason: str


GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


class GeminiAgentCouncil:
    """Async AI Agent Council powered by Google Gemini."""

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        timeout_sec: float = 15.0,
        enabled: bool = True,
    ) -> None:
        self.api_key = api_key if api_key is not None else os.environ.get("GEMINI_API_KEY", "")
        self.model = model if model is not None else os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
        self.timeout_sec = timeout_sec
        self.enabled = enabled
        self._client: httpx.AsyncClient | None = None
        # Ordered waterfall of models to try when the primary returns 503/429.
        # Only models confirmed accessible on this API key tier are listed.
        # gemini-3.1-flash-lite: verified 200 OK — separate capacity pool from 3.5-flash-lite
        self._fallback_models: list[str] = [
            "gemini-3.1-flash-lite",
        ]

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=self.timeout_sec)
        return self._client

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def _call_gemini(self, payload: dict, label: str = "") -> httpx.Response:
        """Try primary model then each fallback in order; return first 200-OK response.

        Args:
            payload: The JSON body to POST to the Gemini API.
            label:   Short tag used in log messages (e.g. "entry", "exit", "harvest").

        Returns:
            The first response with status_code 200, or the last response received
            if all models are exhausted (caller must handle non-200 gracefully).
        """
        client = await self._get_client()
        models_to_try = [self.model] + self._fallback_models
        resp: httpx.Response | None = None
        last_exc: Exception | None = None

        for i, model in enumerate(models_to_try):
            url = f"{GEMINI_API_URL.format(model=model)}?key={self.api_key}"
            try:
                resp = await client.post(url, json=payload)
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                applog.warning("gemini_agent", f"[{label}] {model} connection error ({type(exc).__name__}): {exc}")
                continue

            if resp.status_code == 200:
                if i > 0:
                    applog.info("gemini_agent", f"[{label}] {model} succeeded after {i} failover(s)")
                return resp

            if resp.status_code in (503, 429):
                next_model = models_to_try[i + 1] if i + 1 < len(models_to_try) else None
                if next_model:
                    applog.info(
                        "gemini_agent",
                        f"[{label}] {model} returned {resp.status_code} (capacity spike) "
                        f"-- cascading to {next_model}",
                    )
                    continue
                # All models exhausted
                applog.warning("gemini_agent", f"[{label}] All Gemini models exhausted ({resp.status_code}) -- deterministic fallback")
                return resp

            # Any other non-200 (400, 401, etc.) — no point retrying other models
            applog.warning("gemini_agent", f"[{label}] {model} returned {resp.status_code}: {resp.text[:120]}")
            return resp

        if resp is None and last_exc is not None:
            raise last_exc
        return resp

    # ------------------------------------------------------------------
    # Entry Evaluation
    # ------------------------------------------------------------------

    async def evaluate_entry(
        self,
        signal: Signal,
        symbol: str,
        df: pd.DataFrame,
        account_equity: float = 100_000.0,
        spy_regime: str | None = None,
        spy_vwap_bias: str | None = None,
        prior_ticker_loss: float = 0.0,
    ) -> GeminiDecision:
        """Evaluate a candidate entry signal using Gemini AI or deterministic quant reasoning."""
        if not self.enabled:
            return GeminiDecision(
                verdict="APPROVED",
                confidence=0.75,
                trap_risk="LOW",
                reason="Gemini council inactive (deterministic local rules active)",
                recommended_size_multiplier=1.0,
            )

        # If no Gemini API key configured, use deterministic local quant council directly
        if not self.api_key:
            return self._deterministic_evaluate_entry(
                signal, symbol, df, account_equity, spy_regime, spy_vwap_bias, prior_ticker_loss
            )

        try:
            # Extract technical telemetry from dataframe
            telemetry = self._extract_entry_telemetry(
                signal, symbol, df, account_equity, spy_regime, spy_vwap_bias, prior_ticker_loss
            )
            prompt = self._build_entry_prompt(telemetry)

            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.1,
                    "responseMimeType": "application/json",
                },
            }

            resp = await self._call_gemini(payload, label="entry")

            if resp is None or resp.status_code != 200:
                return self._deterministic_evaluate_entry(
                    signal, symbol, df, account_equity, spy_regime, spy_vwap_bias, prior_ticker_loss
                )

            data = resp.json()
            candidates = data.get("candidates") or []
            if not candidates:
                return self._deterministic_evaluate_entry(
                    signal, symbol, df, account_equity, spy_regime, spy_vwap_bias, prior_ticker_loss
                )

            raw_text = candidates[0].get("content", {}).get("parts", [{}])[0].get("text", "{}")
            result = json.loads(raw_text)

            verdict = str(result.get("verdict", "APPROVED")).upper().strip()
            if verdict not in ("APPROVED", "REJECTED", "DERISK"):
                verdict = "APPROVED"

            conf = float(result.get("confidence", 0.80))
            trap = str(result.get("trap_risk", "LOW")).upper().strip()
            reason = str(result.get("reason", "Institutional setup validated"))
            mult = float(result.get("recommended_size_multiplier", 1.0 if verdict == "APPROVED" else 0.5 if verdict == "DERISK" else 0.0))

            return GeminiDecision(
                verdict=verdict,
                confidence=conf,
                trap_risk=trap,
                reason=reason,
                recommended_size_multiplier=mult,
                key_observation=str(result.get("key_observation", "")),
            )

        except asyncio.TimeoutError:
            applog.info("gemini_agent", f"{symbol}: Gemini evaluation timed out ({self.timeout_sec}s) -- fail-safe approving")
            return GeminiDecision("APPROVED", 0.70, "LOW", "Gemini timeout fallback", 1.0)
        except Exception as exc:  # noqa: BLE001
            applog.warning("gemini_agent", f"{symbol}: Gemini evaluation error ({type(exc).__name__}): {exc} -- running local quant evaluation")
            return self._deterministic_evaluate_entry(
                signal, symbol, df, account_equity, spy_regime, spy_vwap_bias, prior_ticker_loss
            )

    def _deterministic_evaluate_entry(
        self,
        signal: Signal,
        symbol: str,
        df: pd.DataFrame,
        account_equity: float,
        spy_regime: str | None,
        spy_vwap_bias: str | None,
        prior_ticker_loss: float,
    ) -> GeminiDecision:
        """Deterministic institutional quantitative trap detection and conviction sizing."""
        if df.empty:
            return GeminiDecision("APPROVED", 0.75, "LOW", "No bar history to evaluate; fail-safe approved", 1.0)

        t = self._extract_entry_telemetry(
            signal, symbol, df, account_equity, spy_regime, spy_vwap_bias, prior_ticker_loss
        )
        side = t["side"]  # "LONG" or "SHORT"
        strategy = t["strategy"]
        vwap_dist = t["vwap_distance_in_atr"]
        vol_z = t["volume_z_score"]
        rsi14 = t["rsi14"]
        ema_cross = t["ema9_vs_ema20"]  # "BULLISH_CROSS" or "BEARISH_CROSS"
        close = t["proposed_price"]
        vwap = t["vwap"]

        # 1. PARABOLIC BLOW-OFF TOP (Long Trap vs Dynamic Momentum Runners)
        if side == "LONG":
            is_momentum_runner = strategy in ("momentum", "relative_strength", "gap_and_go", "news_breakout", "orb", "trend_pullback")

            # Exhaustion rejection: Extended > 3.0 ATR with overbought RSI (>75) OR extreme extension > 15 ATR
            if vwap_dist > 15.0 or (vwap_dist > 3.0 and rsi14 > 75.0) or (vwap_dist > 3.5 and not is_momentum_runner):
                return GeminiDecision(
                    verdict="REJECTED",
                    confidence=0.92,
                    trap_risk="HIGH",
                    reason=f"Parabolic exhaustion: price {vwap_dist:.1f} ATR above VWAP (RSI14={rsi14:.0f})",
                    recommended_size_multiplier=0.0,
                    key_observation="Blow-off top trap risk",
                )
            if rsi14 > 82.0:
                return GeminiDecision(
                    verdict="REJECTED",
                    confidence=0.88,
                    trap_risk="HIGH",
                    reason=f"Extreme RSI14 overbought ({rsi14:.1f}) - elevated mean-reversion risk",
                    recommended_size_multiplier=0.0,
                    key_observation="Severe RSI exhaustion",
                )

        # 1B. COUNTER-TREND FALLING KNIFE (Mean Reversion into Market Downtrend)
        if side == "LONG" and strategy in ("rsi2_reversion", "vwap_reversion"):
            if t.get("spy_vwap_bias") == "BELOW_VWAP" or t.get("spy_regime") == "TREND_DOWN":
                return GeminiDecision(
                    verdict="REJECTED",
                    confidence=0.95,
                    trap_risk="HIGH",
                    reason=f"Counter-trend trap: long {strategy} attempted while SPY is in a downtrend below VWAP",
                    recommended_size_multiplier=0.0,
                    key_observation="Macro downtrend liquidation risk",
                )

        # 2. BEAR TRAP INTO BULL MOMENTUM (Short Trap)
        if side == "SHORT":
            if close > vwap and ema_cross == "BULLISH_CROSS":
                return GeminiDecision(
                    verdict="REJECTED",
                    confidence=0.92,
                    trap_risk="HIGH",
                    reason="Bear trap: shorting above VWAP into bullish EMA structure (EMA9 > EMA20)",
                    recommended_size_multiplier=0.0,
                    key_observation="Severe counter-trend short trap",
                )
            if vwap_dist < -3.0 or (vwap_dist < -2.5 and rsi14 < 25.0):
                return GeminiDecision(
                    verdict="REJECTED",
                    confidence=0.90,
                    trap_risk="HIGH",
                    reason=f"Oversold exhaustion: price {vwap_dist:.1f} ATR below VWAP (RSI14={rsi14:.0f})",
                    recommended_size_multiplier=0.0,
                    key_observation="Oversold climax bottom trap",
                )
            if rsi14 < 18.0:
                return GeminiDecision(
                    verdict="REJECTED",
                    confidence=0.88,
                    trap_risk="HIGH",
                    reason=f"Extreme RSI14 oversold ({rsi14:.1f}) - severe squeeze risk on shorts",
                    recommended_size_multiplier=0.0,
                    key_observation="Extreme oversold bounce risk",
                )

        # 3. FALLING KNIFE BREAKOUT LONG TRAP
        if side == "LONG" and strategy in ("momentum", "orb", "gap_and_go", "trend_pullback", "news_breakout", "bb_squeeze"):
            if close < vwap and ema_cross == "BEARISH_CROSS" and vwap_dist < -1.5:
                return GeminiDecision(
                    verdict="REJECTED",
                    confidence=0.88,
                    trap_risk="HIGH",
                    reason="Trend breakdown: breakout long attempted below VWAP with bearish EMA alignment",
                    recommended_size_multiplier=0.0,
                    key_observation="Falling knife trap",
                )

        # 4. VOLUME QUALITY (Fakeout Guard on Breakouts)
        if strategy in ("orb", "gap_and_go", "news_breakout", "bb_squeeze"):
            if vol_z < -0.8:
                return GeminiDecision(
                    verdict="REJECTED",
                    confidence=0.82,
                    trap_risk="MEDIUM",
                    reason=f"Low-volume fakeout: volume Z-score ({vol_z:.2f}) indicates lack of institutional participation",
                    recommended_size_multiplier=0.0,
                    key_observation="Volume starvation",
                )
            if vol_z < 0.0:
                return GeminiDecision(
                    verdict="DERISK",
                    confidence=0.75,
                    trap_risk="LOW",
                    reason=f"Sub-average volume on breakout (vol_z={vol_z:.2f}): scaling position to 0.5x",
                    recommended_size_multiplier=0.5,
                    key_observation="Sub-par volume",
                )

        # 5. PRIOR SESSION TICKER LOSS DE-RISKING
        if prior_ticker_loss >= 150.0:
            return GeminiDecision(
                verdict="DERISK",
                confidence=0.75,
                trap_risk="MEDIUM",
                reason=f"Prior session ticker bleed (${prior_ticker_loss:.0f}): scaling position to 0.5x to preserve capital",
                recommended_size_multiplier=0.5,
                key_observation="Ticker quarantine protection",
            )

        # 6. MACRO SPY DOWNTREND HEADWIND
        if side == "LONG" and str(spy_regime).lower() in ("regime.trend_down", "trend_down") and strategy not in ("relative_strength", "rsi2_reversion"):
            return GeminiDecision(
                verdict="DERISK",
                confidence=0.70,
                trap_risk="LOW",
                reason="Macro SPY downtrend headwind: scaling long position to 0.5x",
                recommended_size_multiplier=0.5,
                key_observation="Broad market divergence",
            )

        # 7. HIGH CONVICTION INSTITUTIONAL ALIGNMENT
        if side == "LONG" and close > vwap and ema_cross == "BULLISH_CROSS" and vol_z > 1.0 and 45.0 <= rsi14 <= 70.0:
            return GeminiDecision(
                verdict="APPROVED",
                confidence=0.90,
                trap_risk="LOW",
                reason="Institutional momentum confirmed: clean trend structure above VWAP with volume expansion",
                recommended_size_multiplier=1.0,
                key_observation="Prime momentum continuation",
            )

        # 8. DEFAULT CLEAN SETUP
        return GeminiDecision(
            verdict="APPROVED",
            confidence=0.82,
            trap_risk="LOW",
            reason="Deterministic quant council: setup parameters validated",
            recommended_size_multiplier=1.0,
            key_observation="Technical validation passed",
        )

    # ------------------------------------------------------------------
    # Exit Evaluation
    # ------------------------------------------------------------------

    async def evaluate_exit(
        self,
        position: Position,
        df: pd.DataFrame,
        age_minutes: float,
        cur_r: float,
        peak_r: float,
        strategy_reason: str | None = None,
    ) -> GeminiExitDecision:
        """Evaluate whether a trade should be exited now or held as a profitable runner."""
        if not self.enabled:
            return GeminiExitDecision(
                should_exit=True if strategy_reason else False,
                urgency="EXIT_CONFIRMED" if strategy_reason else "HOLD",
                confidence=0.5,
                reason="Gemini inactive",
            )

        if not self.api_key:
            return self._deterministic_evaluate_exit(position, df, age_minutes, cur_r, peak_r, strategy_reason)

        try:
            telemetry = self._extract_exit_telemetry(position, df, age_minutes, cur_r, peak_r, strategy_reason)
            prompt = self._build_exit_prompt(telemetry)

            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.1,
                    "responseMimeType": "application/json",
                },
            }

            resp = await self._call_gemini(payload, label="exit")

            if resp is None or resp.status_code != 200:
                return self._deterministic_evaluate_exit(position, df, age_minutes, cur_r, peak_r, strategy_reason)

            data = resp.json()
            candidates = data.get("candidates") or []
            if not candidates:
                return self._deterministic_evaluate_exit(position, df, age_minutes, cur_r, peak_r, strategy_reason)

            raw_text = candidates[0].get("content", {}).get("parts", [{}])[0].get("text", "{}")
            result = json.loads(raw_text)

            should_exit = bool(result.get("should_exit", False))
            urgency = str(result.get("urgency", "HOLD")).upper()
            conf = float(result.get("confidence", 0.8))
            reason = str(result.get("reason", "Position telemetry normal"))

            return GeminiExitDecision(should_exit=should_exit, urgency=urgency, confidence=conf, reason=reason)

        except Exception as exc:  # noqa: BLE001
            applog.debug("gemini_agent", f"{position.symbol}: Exit check failed ({type(exc).__name__}): {exc}")
            return self._deterministic_evaluate_exit(position, df, age_minutes, cur_r, peak_r, strategy_reason)

    def _deterministic_evaluate_exit(
        self,
        position: Position,
        df: pd.DataFrame,
        age_minutes: float,
        cur_r: float,
        peak_r: float,
        strategy_reason: str | None = None,
    ) -> GeminiExitDecision:
        """Deterministic institutional position thesis monitor and exit arbiter."""
        if df.empty:
            return GeminiExitDecision(should_exit=False, urgency="HOLD", confidence=0.5, reason="No bar data")

        t = self._extract_exit_telemetry(position, df, age_minutes, cur_r, peak_r, strategy_reason)
        direction = t["direction"]
        close = t["current_price"]
        vwap = t["vwap"]
        vol_z = t["volume_z_score"]

        # Strategy exit verification:
        if strategy_reason:
            # If price is still healthy above VWAP with normal volume, veto premature exits
            if direction == "LONG" and close >= vwap and vol_z >= -1.0:
                return GeminiExitDecision(
                    should_exit=False,
                    urgency="HOLD",
                    confidence=0.85,
                    reason=f"Runner structure healthy above VWAP (${vwap:.2f}) -- vetoing strategy exit ({strategy_reason}) to maximize profit",
                )
            # If broken below VWAP, confirm strategy exit
            return GeminiExitDecision(
                should_exit=True,
                urgency="EXIT_CONFIRMED",
                confidence=0.85,
                reason=f"Confirmed exit: broken below VWAP (${vwap:.2f}) with strategy thesis exhausted ({strategy_reason})",
            )

        # Stalled thesis failure cut: stalled momentum trade that broke across VWAP with collapsed volume
        if age_minutes >= 8.0 and peak_r < 0.20:
            lost_vwap = (direction == "LONG" and close < vwap) or (direction == "SHORT" and close > vwap)
            if lost_vwap and vol_z < 0.0:
                return GeminiExitDecision(
                    should_exit=True,
                    urgency="SCRATCH_EARLY",
                    confidence=0.85,
                    reason=f"Thesis failed: stalled {age_minutes:.0f}m across VWAP with declining volume (cur_r={cur_r:.2f}R, vol_z={vol_z:.1f})",
                )

        return GeminiExitDecision(
            should_exit=False,
            urgency="HOLD",
            confidence=0.80,
            reason="Position structure intact, holding for target/trail",
        )

    # ------------------------------------------------------------------
    # Dynamic Profit Harvesting & Runner Extension
    # ------------------------------------------------------------------

    async def evaluate_profit_harvest(
        self,
        position: Position,
        df: pd.DataFrame,
        cur_r: float,
        peak_r: float,
        current_target_r: float = 1.0,
    ) -> GeminiHarvestDecision:
        """Evaluate whether to extend the runner to higher R-targets, bank 50%, or harvest 100% at peak."""
        if not self.enabled:
            return GeminiHarvestDecision(
                action="BANK_50",
                target_r=current_target_r + 1.0,
                confidence=0.5,
                reason="Gemini inactive -- fallback to standard bank",
            )

        if not self.api_key:
            return self._deterministic_evaluate_profit_harvest(position, df, cur_r, peak_r, current_target_r)

        try:
            telemetry = self._extract_harvest_telemetry(position, df, cur_r, peak_r, current_target_r)
            prompt = self._build_harvest_prompt(telemetry)

            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.1,
                    "responseMimeType": "application/json",
                },
            }

            resp = await self._call_gemini(payload, label="harvest")

            if resp is None or resp.status_code != 200:
                return self._deterministic_evaluate_profit_harvest(position, df, cur_r, peak_r, current_target_r)

            data = resp.json()
            candidates = data.get("candidates") or []
            if not candidates:
                return self._deterministic_evaluate_profit_harvest(position, df, cur_r, peak_r, current_target_r)

            raw_text = candidates[0].get("content", {}).get("parts", [{}])[0].get("text", "{}")
            result = json.loads(raw_text)

            action = str(result.get("action", "BANK_50")).upper().strip()
            if action not in ("EXTEND_RUNNER", "BANK_50", "HARVEST_ALL"):
                action = "BANK_50"

            target_r = float(result.get("target_r", current_target_r + 1.0))
            if target_r <= current_target_r:
                target_r = current_target_r + 1.0

            conf = float(result.get("confidence", 0.8))
            reason = str(result.get("reason", "Profit harvesting telemetry processed"))

            return GeminiHarvestDecision(action=action, target_r=target_r, confidence=conf, reason=reason)

        except Exception as exc:  # noqa: BLE001
            applog.debug("gemini_agent", f"{position.symbol}: Profit harvest check failed ({type(exc).__name__}): {exc}")
            return self._deterministic_evaluate_profit_harvest(position, df, cur_r, peak_r, current_target_r)

    def _deterministic_evaluate_profit_harvest(
        self,
        position: Position,
        df: pd.DataFrame,
        cur_r: float,
        peak_r: float,
        current_target_r: float = 1.0,
    ) -> GeminiHarvestDecision:
        """Deterministic institutional profit harvest arbiter."""
        if df.empty:
            return GeminiHarvestDecision("BANK_50", current_target_r + 1.0, 0.6, "No bar data, banking standard 50%")

        last = df.iloc[-1]
        close = float(last.get("close", position.market_price))
        vwap = float(last.get("vwap", close))
        vol_z = float(last.get("vol_z", 0.0))
        rsi14 = float(last.get("rsi14", 50.0))
        direction = 1 if position.qty > 0 else -1

        atr14 = float(last.get("atr14", close * 0.01))
        vwap_dist = abs(close - vwap) / atr14 if atr14 > 0 else 0.0
        if vwap_dist >= 2.5 and (rsi14 >= 80 if direction > 0 else rsi14 <= 20):
            return GeminiHarvestDecision("HARVEST_ALL", peak_r, 0.9, f"Exhaustion climax: {vwap_dist:.1f}x ATR stretch from VWAP")

        if cur_r < 1.8 and vol_z >= 1.0 and (close > vwap if direction > 0 else close < vwap) and (rsi14 < 72 if direction > 0 else rsi14 > 28):
            next_t = max(2.0, current_target_r + 1.0)
            return GeminiHarvestDecision("EXTEND_RUNNER", next_t, 0.85, f"Strong momentum (vol_z={vol_z:.1f}) -- letting 100% position run toward +{next_t:.1f}R")

        next_t = max(current_target_r + 1.0, peak_r + 1.0)
        return GeminiHarvestDecision("BANK_50", next_t, 0.80, f"Milestone reached at +{peak_r:.1f}R -- banking 50% cash flow, trailing remainder")

    # ------------------------------------------------------------------
    # Telemetry & Prompt Engineering
    # ------------------------------------------------------------------

    def _extract_entry_telemetry(
        self,
        signal: Signal,
        symbol: str,
        df: pd.DataFrame,
        account_equity: float,
        spy_regime: str | None,
        spy_vwap_bias: str | None,
        prior_ticker_loss: float,
    ) -> dict[str, Any]:
        last = df.iloc[-1] if not df.empty else {}
        close = float(last.get("close", signal.price or 0.0))
        open_px = float(last.get("open", close))
        vwap = float(last.get("vwap", close))
        atr = float(last.get("atr14", close * 0.01))
        vol_z = float(last.get("vol_z", 0.0))
        rsi = float(last.get("rsi14", 50.0))
        ema9 = float(last.get("ema9", close))
        ema20 = float(last.get("ema20", close))

        vwap_dist_atr = (close - vwap) / atr if atr > 0 else 0.0
        bar_return_pct = (close - open_px) / open_px * 100.0 if open_px > 0 else 0.0

        return {
            "symbol": symbol,
            "strategy": signal.strategy,
            "side": "LONG" if signal.action == SignalAction.ENTER_LONG else "SHORT",
            "proposed_price": round(close, 4),
            "stop_loss": round(signal.stop_loss, 4) if signal.stop_loss else None,
            "target": round(signal.scale_out_target, 4) if signal.scale_out_target else None,
            "vwap": round(vwap, 4),
            "vwap_distance_in_atr": round(vwap_dist_atr, 2),
            "volume_z_score": round(vol_z, 2),
            "rsi14": round(rsi, 1),
            "ema9_vs_ema20": "BULLISH_CROSS" if ema9 > ema20 else "BEARISH_CROSS",
            "current_bar_return_pct": round(bar_return_pct, 2),
            "spy_regime": str(spy_regime or "UNKNOWN"),
            "spy_vwap_bias": str(spy_vwap_bias or "UNKNOWN"),
            "prior_session_ticker_loss": round(prior_ticker_loss, 2),
            "account_equity": round(account_equity, 2),
        }

    def _extract_exit_telemetry(
        self,
        pos: Position,
        df: pd.DataFrame,
        age_min: float,
        cur_r: float,
        peak_r: float,
        strategy_reason: str | None = None,
    ) -> dict[str, Any]:
        last = df.iloc[-1] if not df.empty else {}
        close = float(last.get("close", pos.market_price))
        vwap = float(last.get("vwap", close))
        vol_z = float(last.get("vol_z", 0.0))
        rsi = float(last.get("rsi14", 50.0))
        ema9 = float(last.get("ema9", close))
        ema20 = float(last.get("ema20", close))
        return {
            "symbol": pos.symbol,
            "qty": pos.qty,
            "direction": "LONG" if pos.qty > 0 else "SHORT",
            "entry_price": round(pos.avg_entry_price, 4),
            "current_price": round(close, 4),
            "vwap": round(vwap, 4),
            "age_minutes": round(age_min, 1),
            "current_r": round(cur_r, 2),
            "peak_r": round(peak_r, 2),
            "volume_z_score": round(vol_z, 2),
            "rsi14": round(rsi, 1),
            "trend": "BULLISH_TREND" if ema9 >= ema20 else "BEARISH_TREND",
            "strategy_reason": strategy_reason or "None (Routine Thesis Monitor)",
        }

    def _build_entry_prompt(self, t: dict[str, Any]) -> str:
        return f"""You are the Chief Risk Officer and Head of Quantitative Trading at an elite prop hedge fund.
Your mission is to evaluate a candidate algorithmic trade setup and act as a ruthless trap detector to maximize net profit and prevent capital bleed.

Telemetry Data:
- Symbol: {t['symbol']} | Side: {t['side']} | Strategy: {t['strategy']}
- Current Price: ${t['proposed_price']} | Proposed Stop: ${t['stop_loss']} | Target: ${t['target']}
- VWAP: ${t['vwap']} | Distance from VWAP: {t['vwap_distance_in_atr']} ATR
- Volume Z-Score: {t['volume_z_score']} (Surging > 1.5, Dead < 0.0)
- RSI14: {t['rsi14']} | Trend: {t['ema9_vs_ema20']}
- Current Bar Change: {t['current_bar_return_pct']}%
- Macro SPY Market Context: Regime={t['spy_regime']}, Bias={t['spy_vwap_bias']}
- Prior Loss on this Symbol Today: ${t['prior_session_ticker_loss']}

Decision Criteria:
1. TRAP DETECTION & CAPITAL BLEED PREVENTION:
   - Parabolic blow-off top: Longs extended > 4.0x ATR above VWAP with high RSI (>80) on a red rejection candle (current_bar_return_pct < -0.3%) or with heavy selling volume are exhaustion traps -> REJECT.
   - Dynamic Momentum Runners (DO NOT MISS WINNERS): For leading momentum, relative_strength, gap_and_go, news_breakout, orb, and trend_pullback setups with strong trend structure (EMA9 > EMA20), higher RSI (70-88) and VWAP distance up to 15.0 ATR is institutional momentum continuation -> DO NOT REJECT as exhaustion; APPROVE.
   - Bull-Flag Pullback Consolidations (DO NOT MISS WINNERS): When price is holding above VWAP or EMA9/EMA20, a slight negative 1-minute volume Z-score (-0.50 to 0.0) represents normal healthy order-book absorption -> DO NOT REJECT as a fakeout; APPROVE if trend is intact. True low-volume fakeouts require collapsed volume (vol_z < -0.80) while failing at resistance or breaking below VWAP.
   - Falling Knife & Counter-Trend Long Trap (AVOID LOSSES): When broad market SPY context indicates a downtrend (spy_vwap_bias == "BELOW_VWAP" or spy_regime == "TREND_DOWN"), long dip-buying strategies (rsi2_reversion, vwap_reversion) face severe tech liquidation -> RUTHLESSLY REJECT. Long mean-reversion is strictly permitted only when SPY is at/above VWAP or in RANGE/BULLISH regime.
   - Breakout Below VWAP Trap: For breakout strategies (orb, gap_and_go, news_breakout, momentum), a LONG breakout attempted while price is below VWAP (< -0.2 ATR) is a severe counter-trend trap -> REJECT. Long breakouts MUST be supported by institutional VWAP (price >= VWAP).
   - Falling knife / Dead-cat bounce: Shorting oversold bottom or buying into crashing market -> REJECT.
2. CONVICTION & LONG RUNNER ASYMMETRY:
   - High institutional conviction: Volume surging (Z > 1.0), clean trend structure, SPY alignment, strong upside expansion potential (reward-to-risk >= 2.0) -> APPROVED (multiplier 1.0).
3. DIRECTIONAL SETUP CRITERIA (LONG & SHORT):
   - LONG TRADES: Valid on bullish pullback or breakout at or above VWAP with volume expansion -> APPROVED.
   - SHORT TRADES: Valid on clean breakdown below VWAP with bearish EMA alignment and selling volume. BUT shorting an oversold stock (> 2.0x ATR below VWAP or RSI < 30) into support has extreme squeeze risk -> REJECT.

Output STRICT JSON only:
{{
  "verdict": "APPROVED" | "REJECTED" | "DERISK",
  "confidence": <float between 0.0 and 1.0>,
  "trap_risk": "LOW" | "MEDIUM" | "HIGH",
  "reason": "<clear 1-sentence explanation of why to take or reject>",
  "recommended_size_multiplier": <1.0 for APPROVED, 0.5 for DERISK, 0.0 for REJECTED>,
  "key_observation": "<most critical technical or macro factor>"
}}"""

    def _build_exit_prompt(self, t: dict[str, Any]) -> str:
        return f"""You are the Chief Trade Execution Specialist and Lead Quantitative Risk Officer at an elite prop hedge fund.
Evaluate whether this live open trade should be EXITED now or HELD as a long-running profitable runner.

Position Telemetry:
- Symbol: {t['symbol']} | Direction: {t['direction']} | Shares: {t['qty']}
- Entry Price: ${t['entry_price']} | Current Price: ${t['current_price']} | VWAP: ${t['vwap']}
- Trade Age: {t['age_minutes']} minutes
- Current Profit: {t['current_r']}R | Peak Profit (MFE): {t['peak_r']}R
- Volume Z-Score: {t['volume_z_score']} (Surging > 1.5, Dead < 0.0)
- RSI14: {t['rsi14']} | Trend Structure: {t['trend']}
- Strategy Exit Signal Reason: {t['strategy_reason']}

CORE TRADING PHILOSOPHY:
1. MAXIMIZE RUNNER PROFITS & STRICTLY FORBID PREMATURE / PANIC EXITS:
   - Routine pullbacks to EMA20 or VWAP with normal/declining volume are HEALTHY CONSOLIDATIONS, NOT exit signals. Default to HOLD.
   - Do NOT exit on minor indicator dips, temporary red bars, or micro fluctuations if the broader trend is holding.
   - NEVER confirm an exit for trivial micro-profits (+0.1R to +0.3R / $2-$20) when the trade setup is still intact. Give winners room to reach peak R.
2. WHEN TO CONFIRM AN EXIT:
   - Severe institutional breakdown: Price breaks and closes cleanly below VWAP on heavy selling volume (vol_z >= 1.5).
   - Clear parabolic blow-off exhaustion climax at multi-R target (+2.5R+).
   - Dead-money stagnation: Trade has been open past the incubation window with collapsed volume and zero follow-through.

Output STRICT JSON only:
{{
  "should_exit": <true or false>,
  "urgency": "HOLD" | "EXIT_CONFIRMED" | "SCRATCH_EARLY" | "TAKE_PROFIT_NOW",
  "confidence": <float between 0.0 and 1.0>,
  "reason": "<clear 1-sentence explanation of why to exit or hold>"
}}"""

    def _extract_harvest_telemetry(
        self,
        pos: Position,
        df: pd.DataFrame,
        cur_r: float,
        peak_r: float,
        current_target_r: float,
    ) -> dict[str, Any]:
        last = df.iloc[-1] if not df.empty else {}
        close = float(last.get("close", pos.market_price))
        vwap = float(last.get("vwap", close))
        vol_z = float(last.get("vol_z", 0.0))
        rsi = float(last.get("rsi14", 50.0))
        ema9 = float(last.get("ema9", close))
        ema20 = float(last.get("ema20", close))
        atr = float(last.get("atr14", close * 0.01))
        vwap_dist = abs(close - vwap) / atr if atr > 0 else 0.0

        return {
            "symbol": pos.symbol.upper(),
            "direction": "LONG" if pos.qty > 0 else "SHORT",
            "qty": abs(pos.qty),
            "entry_price": round(pos.avg_entry_price, 2),
            "current_price": round(close, 2),
            "vwap": round(vwap, 2),
            "vwap_dist_atr": round(vwap_dist, 2),
            "current_r": round(cur_r, 2),
            "peak_r": round(peak_r, 2),
            "current_target_r": round(current_target_r, 1),
            "volume_z_score": round(vol_z, 2),
            "rsi14": round(rsi, 1),
            "trend": "STRONG_BULLISH" if ema9 > ema20 and close > vwap else "BULLISH" if close > vwap else "BEARISH",
        }

    def _build_harvest_prompt(self, t: dict[str, Any]) -> str:
        return f"""You are the Chief Quantitative Portfolio Manager and Head of Trade Execution at a premier hedge fund.
A profitable open trade has crossed an R-multiple milestone (+{t['peak_r']}R).
Your mandate is ALL-OR-NOTHING PEAK PROFIT HARVESTING (no tiny partial bits and pieces).

Decide whether to:
1. "EXTEND_RUNNER": Momentum is strong, volume is healthy, or structure is intact. DO NOT exit yet. Let 100% of the position ride to capture a massive +2.0R to +5.0R peak runner.
2. "HARVEST_ALL": The position has reached peak R expansion, hit multi-R target (+2.0R+), or exhibits clear parabolic climax / exhaustion. Close 100% of the position immediately in one clean trade to lock in maximum peak profit.
3. "BANK_50": Only if intermediate scale-out is strictly needed; otherwise choose HARVEST_ALL when peak profit is achieved.

Position & Momentum Telemetry:
- Symbol: {t['symbol']} | Direction: {t['direction']} | Shares: {t['qty']}
- Entry Price: ${t['entry_price']} | Current Price: ${t['current_price']} | VWAP: ${t['vwap']}
- Current Profit: +{t['current_r']}R | Peak Profit (MFE): +{t['peak_r']}R
- Current Milestone Checkpoint: +{t['current_target_r']}R
- Volume Z-Score: {t['volume_z_score']} (> 1.5 indicates surging institutional volume)
- VWAP Distance: {t['vwap_dist_atr']} ATRs
- RSI14: {t['rsi14']} | Trend EMA Alignment: {t['trend']}

GUIDELINES:
- If Volume Z-Score is >= 1.0, trend alignment is strong, and price is not at a blow-off extreme, ALWAYS choose "EXTEND_RUNNER" with a higher target_r (e.g. 2.0, 2.5, 3.0, 4.0) so we capture the full explosive move.
- When peak profit is reached (+2R to +4R+) or volume rolls over with clear exhaustion, choose "HARVEST_ALL" to lock in the full win in one shot.

Output STRICT JSON only:
{{
  "action": "EXTEND_RUNNER" | "HARVEST_ALL" | "BANK_50",
  "target_r": <float for next milestone target, e.g. 2.0, 2.5, 3.0, 4.0>,
  "confidence": <float between 0.0 and 1.0>,
  "reason": "<concise 1-sentence analytical justification>"
}}"""


