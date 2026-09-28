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


GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


class GeminiAgentCouncil:
    """Async AI Agent Council powered by Google Gemini."""

    def __init__(
        self,
        api_key: str = "",
        model: str = "gemini-1.5-flash",
        timeout_sec: float = 1.5,
        enabled: bool = True,
    ) -> None:
        self.api_key = api_key or os.environ.get("GEMINI_API_KEY", "")
        self.model = model or os.environ.get("GEMINI_MODEL", "gemini-1.5-flash")
        self.timeout_sec = timeout_sec
        self.enabled = enabled and bool(self.api_key)
        self._client: httpx.AsyncClient | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=self.timeout_sec)
        return self._client

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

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
        """Evaluate a candidate entry signal using Gemini AI reasoning."""
        # Graceful fallback if disabled or no API key
        if not self.enabled or not self.api_key:
            return GeminiDecision(
                verdict="APPROVED",
                confidence=0.75,
                trap_risk="LOW",
                reason="Gemini council inactive (deterministic local rules active)",
                recommended_size_multiplier=1.0,
            )

        try:
            # Extract technical telemetry from dataframe
            telemetry = self._extract_entry_telemetry(
                signal, symbol, df, account_equity, spy_regime, spy_vwap_bias, prior_ticker_loss
            )
            prompt = self._build_entry_prompt(telemetry)

            url = f"{GEMINI_API_URL.format(model=self.model)}?key={self.api_key}"
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.1,
                    "responseMimeType": "application/json",
                },
            }

            client = await self._get_client()
            resp = await client.post(url, json=payload)
            if resp.status_code != 200:
                applog.warning("gemini_agent", f"Gemini API returned status {resp.status_code}: {resp.text[:120]}")
                return GeminiDecision(
                    verdict="APPROVED",
                    confidence=0.70,
                    trap_risk="LOW",
                    reason="Gemini API HTTP error (fail-safe approved)",
                    recommended_size_multiplier=1.0,
                )

            data = resp.json()
            candidates = data.get("candidates") or []
            if not candidates:
                return GeminiDecision("APPROVED", 0.70, "LOW", "Gemini empty candidate", 1.0)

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
            applog.warning("gemini_agent", f"{symbol}: Gemini evaluation error: {exc} -- fail-safe approving")
            return GeminiDecision("APPROVED", 0.70, "LOW", f"Gemini error fallback: {exc}", 1.0)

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
    ) -> GeminiExitDecision:
        """Evaluate whether a stalled or struggling trade should be scratched early."""
        if not self.enabled or not self.api_key:
            return GeminiExitDecision(should_exit=False, urgency="HOLD", confidence=0.5, reason="Gemini inactive")

        try:
            telemetry = self._extract_exit_telemetry(position, df, age_minutes, cur_r, peak_r)
            prompt = self._build_exit_prompt(telemetry)

            url = f"{GEMINI_API_URL.format(model=self.model)}?key={self.api_key}"
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.1,
                    "responseMimeType": "application/json",
                },
            }

            client = await self._get_client()
            resp = await client.post(url, json=payload)
            if resp.status_code != 200:
                return GeminiExitDecision(False, "HOLD", 0.5, "Gemini exit API error fallback")

            data = resp.json()
            raw_text = data.get("candidates", [{}])[0].get("content", {}).get("parts", [{}])[0].get("text", "{}")
            result = json.loads(raw_text)

            should_exit = bool(result.get("should_exit", False))
            urgency = str(result.get("urgency", "HOLD")).upper()
            conf = float(result.get("confidence", 0.8))
            reason = str(result.get("reason", "Position telemetry normal"))

            return GeminiExitDecision(should_exit=should_exit, urgency=urgency, confidence=conf, reason=reason)

        except Exception as exc:  # noqa: BLE001
            applog.debug("gemini_agent", f"{position.symbol}: Exit check failed: {exc}")
            return GeminiExitDecision(False, "HOLD", 0.5, "Gemini exit exception fallback")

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
    ) -> dict[str, Any]:
        last = df.iloc[-1] if not df.empty else {}
        close = float(last.get("close", pos.market_price))
        vwap = float(last.get("vwap", close))
        vol_z = float(last.get("vol_z", 0.0))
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
1. TRAP DETECTION:
   - Parabolic blow-off top: Longs extended > 2.5x ATR above VWAP with extreme RSI (>80) are exhaustion traps -> REJECT.
   - Low-volume fakeouts: Volume Z-score < 0.0 or fighting SPY broad market downtrend -> REJECT.
   - Falling knife / Dead-cat bounce: Shorting oversold bottom or buying into crashing market -> REJECT.
2. CONVICTION & DERISK:
   - High institutional conviction: Volume surging (Z > 1.5), clean pullback near VWAP (0.2-1.5 ATR), SPY alignment -> APPROVED (multiplier 1.0).
   - Moderate conviction: Setup is valid but has prior session ticker loss or minor market divergence -> DERISK (multiplier 0.5).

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
        return f"""You are an elite quantitative trade execution specialist managing live open positions.
Evaluate whether this open trade has broken its momentum thesis and should be scratched early to preserve capital.

Position Data:
- Symbol: {t['symbol']} | Direction: {t['direction']}
- Entry Price: ${t['entry_price']} | Current Price: ${t['current_price']} | VWAP: ${t['vwap']}
- Trade Age: {t['age_minutes']} minutes
- Current R: {t['current_r']}R | Peak Favorable Excursion: {t['peak_r']}R
- Volume Z-Score: {t['volume_z_score']}

Decision Rules:
- If a momentum trade has stalled for >= 8 minutes, never reached +0.30R, volume has collapsed, and price is slipping across VWAP:
  The thesis has failed -> should_exit = true, urgency = "SCRATCH_EARLY".
- If trade has healthy volume or is expanding toward targets -> should_exit = false, urgency = "HOLD".

Output STRICT JSON only:
{{
  "should_exit": <true or false>,
  "urgency": "HOLD" | "SCRATCH_EARLY" | "TAKE_PROFIT_NOW",
  "confidence": <float between 0.0 and 1.0>,
  "reason": "<1-sentence concise reason>"
}}"""
