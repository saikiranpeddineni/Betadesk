"""Gemini AI Agent Council for Intraday Trade Decisions.

Provides the sole discretionary entry/exit decisions using Google Gemini via the
asynchronous REST API with structured JSON output.

Strategies propose candidates; Gemini approves/rejects entries and decides discretionary
position exits. There is deliberately no local-heuristic approval fallback: unavailable
Gemini means no new entries and no discretionary exit. Broker protective stops, account
loss/drawdown halts, broker constraints, and end-of-day flattening remain independent
non-overridable safety controls.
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
        self.enabled = enabled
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
        """Return Gemini's entry verdict; fail closed if Gemini cannot decide."""
        # Gemini is the sole discretionary entry authority. Never substitute local
        # heuristics or silently approve an entry when Gemini is disabled/unavailable.
        if not self.enabled:
            return GeminiDecision(
                verdict="REJECTED", confidence=0.0, trap_risk="HIGH",
                reason="Gemini primary authority is disabled; entry failed closed",
                recommended_size_multiplier=0.0,
            )
        if not self.api_key:
            return GeminiDecision(
                verdict="REJECTED", confidence=0.0, trap_risk="HIGH",
                reason="Gemini API key unavailable; entry failed closed",
                recommended_size_multiplier=0.0,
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
                    verdict="REJECTED", confidence=0.0, trap_risk="HIGH",
                    reason=f"Gemini API returned HTTP {resp.status_code}; entry failed closed",
                    recommended_size_multiplier=0.0,
                )

            data = resp.json()
            candidates = data.get("candidates") or []
            if not candidates:
                return GeminiDecision(
                    verdict="REJECTED", confidence=0.0, trap_risk="HIGH",
                    reason="Gemini returned no decision candidate; entry failed closed",
                    recommended_size_multiplier=0.0,
                )

            raw_text = candidates[0].get("content", {}).get("parts", [{}])[0].get("text", "{}")
            result = json.loads(raw_text)

            verdict = str(result.get("verdict", "REJECTED")).upper().strip()
            if verdict not in ("APPROVED", "REJECTED", "DERISK"):
                return GeminiDecision(
                    verdict="REJECTED", confidence=0.0, trap_risk="HIGH",
                    reason="Gemini returned an invalid verdict; entry failed closed",
                    recommended_size_multiplier=0.0,
                )

            conf = max(0.0, min(1.0, float(result.get("confidence", 0.80))))
            trap = str(result.get("trap_risk", "LOW")).upper().strip()
            if trap not in ("LOW", "MEDIUM", "HIGH"):
                trap = "MEDIUM"
            reason = str(result.get("reason", "Gemini decision returned without a reason")).strip()
            mult = max(0.0, min(1.0, float(result.get("recommended_size_multiplier", 1.0 if verdict == "APPROVED" else 0.5 if verdict == "DERISK" else 0.0))))
            if verdict == "REJECTED":
                mult = 0.0
            elif verdict == "DERISK" and mult <= 0.0:
                verdict = "REJECTED"
                reason = f"{reason} (invalid zero-size DERISK response)"
                mult = 0.0

            return GeminiDecision(
                verdict=verdict,
                confidence=conf,
                trap_risk=trap,
                reason=reason,
                recommended_size_multiplier=mult,
                key_observation=str(result.get("key_observation", "")),
            )

        except asyncio.TimeoutError:
            applog.warning("gemini_agent", f"{symbol}: Gemini evaluation timed out ({self.timeout_sec}s) -- entry failed closed")
            return GeminiDecision("REJECTED", 0.0, "HIGH", "Gemini timeout; entry failed closed", 0.0)
        except Exception as exc:  # noqa: BLE001
            applog.warning("gemini_agent", f"{symbol}: Gemini evaluation error: {exc} -- entry failed closed")
            return GeminiDecision("REJECTED", 0.0, "HIGH", f"Gemini evaluation error: {type(exc).__name__}; entry failed closed", 0.0)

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
        """Return Gemini's discretionary exit decision; unavailable Gemini means HOLD."""
        # Gemini owns discretionary exits too. If it is unavailable, HOLD and
        # leave the broker-side protective stop / account-level kill switches active.
        if not self.enabled:
            return GeminiExitDecision(False, "HOLD", 0.0, "Gemini primary authority disabled; no discretionary exit")
        if not self.api_key:
            return GeminiExitDecision(False, "HOLD", 0.0, "Gemini API key unavailable; no discretionary exit")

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
                return GeminiExitDecision(False, "HOLD", 0.0, f"Gemini API HTTP {resp.status_code}; protective stop remains active")

            data = resp.json()
            candidates = data.get("candidates") or []
            if not candidates:
                return GeminiExitDecision(False, "HOLD", 0.0, "Gemini returned no exit decision; protective stop remains active")
            raw_text = candidates[0].get("content", {}).get("parts", [{}])[0].get("text", "{}")
            result = json.loads(raw_text)

            should_exit = bool(result.get("should_exit", False))
            urgency = str(result.get("urgency", "HOLD")).upper()
            conf = float(result.get("confidence", 0.8))
            reason = str(result.get("reason", "Position telemetry normal"))

            if urgency not in ("HOLD", "SCRATCH_EARLY", "TAKE_PROFIT_NOW"):
                return GeminiExitDecision(False, "HOLD", 0.0, "Gemini returned invalid exit urgency; holding under protective stop")
            return GeminiExitDecision(should_exit=should_exit, urgency=urgency, confidence=conf, reason=reason)

        except Exception as exc:  # noqa: BLE001
            applog.warning("gemini_agent", f"{position.symbol}: Gemini exit check failed: {type(exc).__name__}; holding under protective stop")
            return GeminiExitDecision(False, "HOLD", 0.0, f"Gemini unavailable ({type(exc).__name__}); protective stop remains active")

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
            "target": round(signal.scale_out_target or signal.take_profit, 4) if (signal.scale_out_target or signal.take_profit) else None,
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
        atr = float(last.get("atr14", close * 0.01))
        rsi14 = float(last.get("rsi14", 50.0))
        rsi2 = float(last.get("rsi2", 50.0))
        ema9 = float(last.get("ema9", close))
        ema20 = float(last.get("ema20", close))
        initial_qty = abs(float(getattr(pos, "initial_qty", pos.qty) or pos.qty))
        is_runner = abs(float(pos.qty)) < initial_qty
        return {
            "symbol": pos.symbol,
            "strategy": getattr(pos, "strategy", "unknown"),
            "qty": pos.qty,
            "is_runner": is_runner,
            "direction": "LONG" if pos.qty > 0 else "SHORT",
            "entry_price": round(pos.avg_entry_price, 4),
            "current_price": round(close, 4),
            "vwap": round(vwap, 4),
            "vwap_distance_atr": round((close - vwap) / atr, 2) if atr > 0 else 0.0,
            "rsi14": round(rsi14, 1),
            "rsi2": round(rsi2, 1),
            "ema_structure": "BULLISH" if ema9 > ema20 else "BEARISH",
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
1. Make the final discretionary entry decision yourself. Strategy signals are candidate ideas, not orders.
2. Evaluate the candidate in its strategy context using price structure, momentum, relative strength, VWAP, volatility, volume, market regime, stop placement, and realistic reward potential.
3. Do not treat a single indicator, ordinary low volume, a modest VWAP extension, or a prior ticker loss as an automatic veto. Weigh evidence together; favor valid opportunities when the setup is not clearly broken.
4. REJECT only when there is a clear, material trap, invalid thesis, or poor risk/reward. APPROVE valid setups; use DERISK for a valid but meaningfully uncertain setup rather than rejecting it by default.
5. Avoid over-filtering. The objective is more quality opportunities and asymmetric multi-R winners, not maximizing the number of reasons to say no.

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
        return f"""You are the sole discretionary exit decision-maker for this trading system. The strategy that opened the position is not allowed to close it directly; its signals are context only. You must choose HOLD unless there is a clear, evidence-backed reason to exit or take profit.
Protect long-running winners: do not panic-exit on ordinary pullbacks, one weak bar, short-term noise, or simply because a trade has not moved yet. Consider current R, peak R, VWAP, volume, and whether the original thesis is genuinely invalidated. For strong runners, prefer HOLD unless momentum/exhaustion evidence justifies banking profit. Never recommend an exit merely to create a small trade.

Position Data:
- Symbol: {t['symbol']} | Strategy: {t['strategy']} | Direction: {t['direction']} | Qty: {t['qty']} | Existing runner: {t['is_runner']}
- Entry Price: ${t['entry_price']} | Current Price: ${t['current_price']} | VWAP: ${t['vwap']}
- VWAP Distance: {t['vwap_distance_atr']} ATR | RSI14: {t['rsi14']} | RSI2: {t['rsi2']} | EMA Structure: {t['ema_structure']}
- Trade Age: {t['age_minutes']} minutes
- Current R: {t['current_r']}R | Peak Favorable Excursion: {t['peak_r']}R
- Volume Z-Score: {t['volume_z_score']}

Decision Rules:
- EXIT / SCRATCH_EARLY only when multiple pieces of evidence show the original thesis has failed; do not use age alone.
- TAKE_PROFIT_NOW authorizes one half-position scale-out; it does not authorize full liquidation. If this position is already a runner (Existing runner: true), prefer HOLD unless the thesis has broken.
- If peak_r is materially positive and structure remains intact, prefer HOLD and allow the multi-R runner to develop through normal pullbacks.
- SCRATCH_EARLY authorizes closing the full position only when multiple pieces of evidence show the thesis has failed.
- A strategy exit request is a proposal, not an order. You have final authority over discretionary position exits.
- Protective stop-losses, broker execution constraints, daily loss halts, maximum drawdown halts, and end-of-day flattening are independent non-overridable safety mechanisms.
- If evidence is mixed, missing, or inconclusive, choose HOLD.

Output STRICT JSON only:
{{
  "should_exit": <true or false>,
  "urgency": "HOLD" | "SCRATCH_EARLY" | "TAKE_PROFIT_NOW" (TAKE_PROFIT_NOW means scale out half; SCRATCH_EARLY means close full position),
  "confidence": <float between 0.0 and 1.0>,
  "reason": "<1-sentence concise reason>"
}}"""
