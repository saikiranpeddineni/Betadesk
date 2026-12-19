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
import math
import os
import time
from dataclasses import dataclass
from typing import Any

import httpx
import pandas as pd

from app.core.domain import Position, Signal, SignalAction
from app.core.logging import applog


@dataclass
class GeminiDecision:
    verdict: str  # "APPROVED" | "REJECTED" | "DERISK"
    confidence: float  # 0.0 to 1.0
    trap_risk: str  # "LOW" | "MEDIUM" | "HIGH"
    reason: str
    recommended_size_multiplier: float  # 1.0 = full size, 0.5 = half size, 0.0 = reject
    key_observation: str = ""
    council_rejected: bool = False

DERISK_FLOOR = 0.30
MECHANICAL_INVALID = "mechanical_invalid"


def derisk_floor(dec: GeminiDecision) -> GeminiDecision:
    """Normalise a council decision (Sai no-halt derisk semantics).

    Only mechanically invalid inputs (empty/no history, NaN telemetry,
    wrong-side stop, non-entry action) keep REJECTED at 0.0x; every
    other verdict is clamped to a finite multiplier in
    [DERISK_FLOOR, 1.0]:

    * quality/trap REJECTED -> DERISK at the floor;
    * DERISK with NaN/inf/tiny multiplier -> floor (NaN used to clamp
      to 1.0: ``max(0.3, min(1.0, nan))`` is 1.0);
    * APPROVED with a tiny (<0.5x) or non-finite multiplier is an
      inconsistent approval -> DERISK, preserving the intended sizing
      within [floor, 0.5];
    * unknown verdicts -> DERISK at the floor;
    * confidence is clamped finite to [0, 1], trap_risk to its enum.
    """
    dec.verdict = str(dec.verdict or "").upper().strip()
    try:
        conf = float(dec.confidence)
    except (TypeError, ValueError):
        conf = 0.0
    dec.confidence = max(0.0, min(1.0, conf)) if math.isfinite(conf) else 0.0
    dec.trap_risk = dec.trap_risk if dec.trap_risk in ("LOW", "MEDIUM", "HIGH") else "HIGH"
    try:
        mult = float(dec.recommended_size_multiplier)
    except (TypeError, ValueError):
        mult = float("nan")
    mechanical = str(dec.key_observation or "").startswith(MECHANICAL_INVALID)
    if dec.verdict == "REJECTED" and mechanical:
        dec.recommended_size_multiplier = 0.0
        dec.council_rejected = True
        return dec
    if dec.verdict == "APPROVED" and math.isfinite(mult) and mult >= 0.5:
        dec.recommended_size_multiplier = min(1.0, mult)
        return dec
    if dec.verdict == "DERISK" and math.isfinite(mult):
        dec.recommended_size_multiplier = max(DERISK_FLOOR, min(1.0, mult))
        return dec
    # REJECTED (non-mechanical), unknown verdict, inconsistent APPROVED,
    # or DERISK with non-finite sizing.
    was = dec.verdict
    dec.verdict = "DERISK"
    if was == "APPROVED" and math.isfinite(mult):
        dec.recommended_size_multiplier = max(DERISK_FLOOR, min(0.5, mult))
        dec.reason = f"[downgraded: approved at {mult:.2f}x] {dec.reason}"
    else:
        dec.recommended_size_multiplier = DERISK_FLOOR
        if was == "REJECTED":
            dec.council_rejected = True
            dec.reason = f"[derisked at {DERISK_FLOOR:.2f}x floor] {dec.reason}"
    return dec


@dataclass
class GeminiExitDecision:
    should_exit: bool
    urgency: str  # "HOLD" | "EXIT_CONFIRMED" | "SCRATCH_EARLY" | "TAKE_PROFIT_NOW" | "EXTEND_RUNNER"
    confidence: float
    reason: str
    # Runner milestone the exit prompt asks for (3.0/5.0/8.0) -- parsed
    # and validated instead of being requested then discarded.
    target_r: float | None = None


@dataclass
class GeminiHarvestDecision:
    action: str  # "EXTEND_RUNNER" | "BANK_50" | "HARVEST_ALL"
    target_r: float  # e.g. 2.0, 2.5, 3.0
    confidence: float
    reason: str


GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


def _finite_float(value: Any, default: float | None = None) -> float | None:
    """float(value) if it is a real finite number, else ``default``.

    ``max(0.0, min(1.0, float('nan')))`` is 1.0 in Python, so naive clamping
    turned NaN confidence/size from a malformed LLM reply into full
    conviction at full size. Every numeric field parsed from the LLM (or
    from bar telemetry) goes through here first.
    """
    if isinstance(value, bool) or value is None:
        return default
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _clamp01(value: Any, default: float = 0.0) -> float:
    out = _finite_float(value, None)
    if out is None:
        return default
    return max(0.0, min(1.0, out))


class GeminiAgentCouncil:
    """Async AI Agent Council powered by Google Gemini."""

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        # =============================================================================
        # [MODIFIED 2026-10-07]: Fast 7s Timeout & Graceful Quant Failover
        # ORIGINAL INTENT: timeout_sec=15.0 waited 15s per model before failing over,
        # stalling the async engine tick loop for 30+ seconds during Google Cloud latency spikes.
        # REASON FOR CHANGE: Live benchmarks show normal Gemini response is 5.8s. Reducing
        # timeout to 7.0s allows fast failover to the secondary model and clean fallback to the
        # local deterministic quant engine without blocking the live trading loop.
        # SAFE ROLLBACK: Original timeout_sec=15.0 preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # timeout_sec: float = 15.0,
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        timeout_sec: float = 7.0,
        # =============================================================================
        enabled: bool = True,
    ) -> None:
        self.api_key = api_key if api_key is not None else os.environ.get("GEMINI_API_KEY", "")
        # =============================================================================
        # [MODIFIED 2026-10-22]: Map to Live Verified Gemini Models (Anti-404 / Anti-503 Capacity Resilience)
        # ORIGINAL INTENT: Used gemini-1.5-pro / gemini-3.8-flash which suffered 404 deprecation and 503 capacity spikes.
        # REASON FOR CHANGE: Live API probe verified gemini-3.5-flash (200 OK), gemini-3.1-flash-lite (200 OK),
        # and gemini-3-flash-preview (200 OK) are active and responsive on user API key.
        # SAFE ROLLBACK: Preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # self.model = model if model is not None else os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
        # self._fallback_models: list[str] = [
        #     "gemini-3.1-flash-lite",
        # ]
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-12-18]: Replace Dead gemini-3.5-flash With Verified Fast Waterfall
        # ORIGINAL INTENT: Used gemini-3.5-flash -> gemini-3.1-flash-lite -> gemini-3-flash-preview.
        # REASON FOR CHANGE: Live Friday 2026-12-18 audit showed gemini-3.5-flash had 0 successes
        # (18 timeouts, 5x 429, 1x 503), stalling ticks 8s and starving fallbacks. Live probes
        # confirmed gemini-3-flash-preview (0.80s), gemini-3.1-flash-lite (0.96s, 214 live OKs),
        # and gemini-3.5-flash-lite (0.63s) all return 200 OK sub-second.
        # SAFE ROLLBACK: Restore previous self.model and self._fallback_models below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # self.model = model if model is not None else os.environ.get("GEMINI_MODEL", "gemini-3.5-flash")
        # self.timeout_sec = timeout_sec
        # self.enabled = enabled
        # self._client: httpx.AsyncClient | None = None
        # # Ordered waterfall of models to try when the primary returns 503/429.
        # # Only models confirmed 200 OK on this API key tier are listed.
        # self._fallback_models: list[str] = [
        #     "gemini-3.1-flash-lite",
        #     "gemini-3-flash-preview",
        # ]
        # # In-memory circuit breaker: model -> cooldown expiration timestamp (time.time())
        # self._model_cooldown: dict[str, float] = {}
        # self._last_circuit_log_ts: float = 0.0
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-12-19]: Promote gemini-3.1-flash-lite to Primary Model
        # ORIGINAL INTENT: Defaulted to gemini-3-flash-preview -> gemini-3.1-flash-lite (2026-12-18).
        # REASON FOR CHANGE: Full Friday 2026-12-18 post-restart telemetry showed gemini-3-flash-preview
        # hit HTTP 429 eight times (every ~15-20m on cooldown expiry) plus 1 brief circuit breaker,
        # while gemini-3.1-flash-lite succeeded 31/31 times with 0 real 429/503/timeouts (~1s latency).
        # Live probe on 2026-12-19 confirmed both return 200 OK (~1.15-1.32s). Swapping order eliminates
        # wasted 429 round-trips while keeping gemini-3-flash-preview as failover backup.
        # SAFE ROLLBACK: Restore previous self.model and self._fallback_models below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # self.model = model if model is not None else os.environ.get("GEMINI_MODEL", "gemini-3-flash-preview")
        # self.timeout_sec = timeout_sec
        # self.enabled = enabled
        # self._client: httpx.AsyncClient | None = None
        # # Ordered waterfall of models confirmed 200 OK (<1.1s) on this API key tier.
        # # [MODIFIED 2026-12-18]: 2-model waterfall (3/3 OK in stability probe; 4.0s slice each on 8.0s budget).
        # # gemini-3.5-flash-lite scored 0/3 (2x ReadTimeout, 1x 503) so removed from active waterfall:
        # # self._fallback_models: list[str] = [
        # #     "gemini-3.1-flash-lite",
        # #     "gemini-3.5-flash-lite",
        # # ]
        # self._fallback_models: list[str] = [
        #     "gemini-3.1-flash-lite",
        # ]
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        self.model = model if model is not None else os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite")
        self.timeout_sec = timeout_sec
        self.enabled = enabled
        self._client: httpx.AsyncClient | None = None
        # 2-model waterfall: 3.1-flash-lite primary (0 errors / 31/31 live Dec 18),
        # 3-flash-preview failover (4.0s slice each on 8.0s budget).
        self._fallback_models: list[str] = [
            "gemini-3-flash-preview",
        ]
        # =============================================================================
        # In-memory circuit breaker: model -> cooldown expiration timestamp (time.time())
        self._model_cooldown: dict[str, float] = {}
        self._model_timeout_strikes: dict[str, int] = {}
        self._last_circuit_log_ts: float = 0.0
        # Tracks recent explicit LIVE-LLM rejections (symbol, strategy, side) -> wall-clock ts.
        # Used ONLY in degraded=True outage fallback so a timeout cannot override a fresh LLM veto
        # (e.g. Friday 2026-12-18 IREN orb rejected at 09:47 ET then entered on fallback at 09:50 ET).
        self._recent_llm_rejections: dict[tuple[str, str, str], float] = {}
        # =============================================================================
        # Bounded concurrency: at most 2 in-flight Gemini calls; extra
        # evaluations degrade to the deterministic council instead of
        # queueing behind network latency. Created per event loop.
        self._call_semaphore: asyncio.Semaphore | None = None
        self._call_semaphore_loop: asyncio.AbstractEventLoop | None = None
        self._max_concurrent_calls = 2
        # =============================================================================
        # [ADDED 2026-11-18]: Symbol Rejection Cooldown (Trader-Risk / Gemini Agent)
        # ORIGINAL INTENT: No symbol-level rejection cooldown existed; symbols rejected by Gemini
        # or deterministic quant safety invariants could re-trigger 2-3 minutes later.
        # REASON FOR CHANGE: Enforce 15-minute cooldown on rejected symbols to eliminate repeat entry churn.
        # SAFE ROLLBACK: Remove _symbol_rejection_cooldown.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        self._symbol_rejection_cooldown: dict[str, float] = {}
        # =============================================================================
        # =============================================================================

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            try:
                self._client = httpx.AsyncClient(timeout=self.timeout_sec)
            except Exception as exc:  # noqa: BLE001
                # A malformed proxy environment (e.g. NO_PROXY containing
                # bracketed IPv6 literals, which httpx's URL parser rejects
                # with InvalidURL) must not silently disable the council:
                # client construction used to raise before any request, so
                # every evaluation fell back to deterministic rules while
                # looking like a Gemini outage. Retry without env proxies.
                applog.warning(
                    "gemini_agent",
                    f"httpx client init failed ({type(exc).__name__}: {exc}); "
                    "retrying with trust_env=False",
                )
                self._client = httpx.AsyncClient(timeout=self.timeout_sec, trust_env=False)
        return self._client

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    # HTTP status -> cooldown seconds. A bad/deprecated model (404),
    # bad request (400) or bad key (401) must not be retried on every
    # signal; transient 5xx get a short cooldown; 429 quota is long.
    _STATUS_COOLDOWN: dict[int, float] = {
        400: 900.0, 401: 900.0, 403: 900.0, 404: 900.0,
        429: 900.0, 500: 60.0, 502: 60.0, 503: 60.0, 504: 60.0,
    }

    def _semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._call_semaphore is None or self._call_semaphore_loop is not loop:
            self._call_semaphore = asyncio.Semaphore(self._max_concurrent_calls)
            self._call_semaphore_loop = loop
        return self._call_semaphore

    async def _call_gemini(self, payload: dict, label: str = "") -> httpx.Response | None:
        """Try primary model then each fallback; return first 200 response.

        Returns None when the circuit breaker is open (all models on
        cooldown) or the concurrency guard is saturated -- callers fall
        back to the deterministic council. Cancellation cools down the
        in-flight model and re-raises.
        """
        sem = self._semaphore()
        _deadline = time.time() + max(0.5, float(self.timeout_sec))
        try:
            await asyncio.wait_for(sem.acquire(), timeout=self.timeout_sec)
        except TimeoutError:
            applog.info(
                "gemini_agent",
                f"[{label}] Gemini concurrency guard saturated "
                f"({self._max_concurrent_calls} in flight) -- deterministic council")
            return None
        except asyncio.CancelledError:
            # Cancelled while QUEUED: no model was tried, so cooling every
            # model (incl. the working fallback) circuit-broke the whole
            # council for 60s per engine-budget cancel.
            raise
        try:
            return await self._call_gemini_inner(payload, label, deadline=_deadline)
        finally:
            sem.release()

    async def _call_gemini_inner(self, payload: dict, label: str = "", deadline: float | None = None) -> httpx.Response | None:
        now = time.time()
        # Dedupe (primary may equal a fallback after a settings override).
        models_to_try = list(dict.fromkeys([self.model] + self._fallback_models))
        available_models = [m for m in models_to_try if now >= self._model_cooldown.get(m, 0.0)]
        if not available_models:
            if now - self._last_circuit_log_ts >= 60.0:
                self._last_circuit_log_ts = now
                applog.info(
                    "gemini_agent",
                    f"[{label}] Gemini circuit breaker ACTIVE (all models on cooldown) "
                    "-- instantly engaging deterministic quant council (0.00s)")
            return None

        client = await self._get_client()
        resp: httpx.Response | None = None
        last_exc: Exception | None = None

        for i, model in enumerate(available_models):
            # =============================================================================
            # [MODIFIED 2026-12-18]: Slice Cascade Deadline Across Models + Escalating Cooldown
            # ORIGINAL INTENT: Passed full `_remaining` (e.g. 8.0s) to model #0.
            # REASON FOR CHANGE: When model #0 hung for 8s, `_remaining` hit ~0.001s before
            # model #1 ran, triggering "Gemini cascade deadline exhausted" (21x on 2026-12-18)
            # without ever calling healthy fallbacks. Splitting budget across remaining models
            # guarantees every fallback model gets a fair attempt inside self.timeout_sec,
            # while escalating cooldown (60s->120s->240s->480s->900s) avoids polling dead endpoints.
            # SAFE ROLLBACK: Restore previous single-timeout loop body below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # _remaining = (deadline - time.time()) if deadline else float(self.timeout_sec)
            # if _remaining <= 0.25:
            #     applog.info("gemini_agent",
            #                 f"[{label}] Gemini cascade deadline exhausted -- deterministic council")
            #     return None
            # url = GEMINI_API_URL.format(model=model)
            # try:
            #     resp = await client.post(
            #         url, json=payload, headers={"x-goog-api-key": self.api_key},
            #         timeout=_remaining)
            # except asyncio.CancelledError:
            #     self._model_cooldown[model] = max(
            #         self._model_cooldown.get(model, 0.0), time.time() + 60.0)
            #     raise
            # except (TimeoutError, httpx.TimeoutException, httpx.ReadTimeout) as exc:
            #     last_exc = exc
            #     self._model_cooldown[model] = time.time() + 60.0
            #     ...
            # except Exception as exc:  # noqa: BLE001
            #     last_exc = exc
            #     self._model_cooldown[model] = time.time() + 60.0
            #     ...
            # if resp.status_code == 200:
            #     self._model_cooldown.pop(model, None)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            _remaining = (deadline - time.time()) if deadline else float(self.timeout_sec)
            if _remaining <= 0.25:
                applog.info("gemini_agent",
                            f"[{label}] Gemini cascade deadline exhausted -- deterministic council")
                return None
            _models_left = len(available_models) - i
            # Preserve exact remaining timeout for single-model or tiny unit-test budgets (<1.5s).
            if _models_left > 1 and _remaining > 1.5:
                _attempt_timeout = min(_remaining, max(1.5, _remaining / _models_left))
            else:
                _attempt_timeout = _remaining
            url = GEMINI_API_URL.format(model=model)
            try:
                # API key in a header, not the query string: URLs end up
                # in exception messages and proxy logs, headers do not.
                resp = await client.post(
                    url, json=payload, headers={"x-goog-api-key": self.api_key},
                    timeout=_attempt_timeout)
            except asyncio.CancelledError:
                # A cancelled call (engine timeout/shutdown) must still
                # cool the model down, else the next signal retries a
                # hanging endpoint at full latency. CancelledError is a
                # BaseException: the generic handler below never saw it.
                _strikes = self._model_timeout_strikes.get(model, 0) + 1
                self._model_timeout_strikes[model] = _strikes
                _cd = min(900.0, 60.0 * (2 ** min(_strikes - 1, 4)))
                self._model_cooldown[model] = max(
                    self._model_cooldown.get(model, 0.0), time.time() + _cd)
                raise
            except (TimeoutError, httpx.TimeoutException, httpx.ReadTimeout) as exc:
                last_exc = exc
                _strikes = self._model_timeout_strikes.get(model, 0) + 1
                self._model_timeout_strikes[model] = _strikes
                _cd = min(900.0, 60.0 * (2 ** min(_strikes - 1, 4)))
                self._model_cooldown[model] = time.time() + _cd
                applog.info(
                    "gemini_agent",
                    f"[{label}] {model} latency exceeded {_attempt_timeout:.1f}s "
                    f"(strike {_strikes}, cooling down {_cd:.0f}s)"
                    + (f" -- cascading to {available_models[i + 1]}"
                       if i + 1 < len(available_models)
                       else " -- engaging deterministic quant council"))
                continue
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                _strikes = self._model_timeout_strikes.get(model, 0) + 1
                self._model_timeout_strikes[model] = _strikes
                _cd = min(900.0, 60.0 * (2 ** min(_strikes - 1, 4)))
                self._model_cooldown[model] = time.time() + _cd
                applog.info(
                    "gemini_agent",
                    f"[{label}] {model} error ({type(exc).__name__}, strike {_strikes}, cd {_cd:.0f}s)"
                    + (f" -- cascading to {available_models[i + 1]}"
                       if i + 1 < len(available_models)
                       else " -- engaging deterministic quant council"))
                continue

            if resp.status_code == 200:
                self._model_cooldown.pop(model, None)
                self._model_timeout_strikes.pop(model, None)
                if i > 0 or model != self.model:
                    applog.info("gemini_agent", f"[{label}] {model} succeeded after failover")
                return resp
            # =============================================================================

            cooldown = self._STATUS_COOLDOWN.get(resp.status_code, 60.0)
            self._model_cooldown[model] = time.time() + cooldown
            if i + 1 < len(available_models):
                applog.info(
                    "gemini_agent",
                    f"[{label}] {model} returned {resp.status_code} "
                    f"(cooling down {cooldown:.0f}s) -- cascading to {available_models[i + 1]}")
                continue
            applog.warning(
                "gemini_agent",
                f"[{label}] {model} returned {resp.status_code} "
                f"(cooling down {cooldown:.0f}s): {resp.text[:120]}")
            return resp

        if resp is None and last_exc is not None:
            if isinstance(last_exc, asyncio.TimeoutError):
                raise last_exc
            return None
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
            # Disabled council = deterministic local rules decide.
            # (This used to return APPROVED at 1.0x unconditionally,
            # bypassing every trap/quality rule while claiming the
            # deterministic rules were active.)
            dec = self._deterministic_evaluate_entry(
                signal, symbol, df, account_equity, spy_regime,
                spy_vwap_bias, prior_ticker_loss)
            dec.reason = f"[Gemini council inactive: deterministic local rules] {dec.reason}"
            return dec

        # =============================================================================
        # [MODIFIED 2026-11-18]: Bar-Timestamp Aware Symbol Rejection Cooldown Check
        # ORIGINAL INTENT: Re-evaluated rejected symbols on every incoming tick.
        # REASON FOR CHANGE: Enforce 15-minute lockout on rejected symbols to eliminate repeat entry churn.
        # Uses bar-timestamp (df.index[-1].timestamp()) so cooldowns advance accurately in both live market
        # time and historical backtest replays (preventing 25-second replays from locking out 5 days).
        # SAFE ROLLBACK: Previous wall-clock implementation preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # sym_upper = symbol.upper()
        # now_ts = time.time()
        # cooldown_expiry = self._symbol_rejection_cooldown.get(sym_upper, 0.0)
        # if now_ts < cooldown_expiry:
        #     remaining_s = int(cooldown_expiry - now_ts)
        #     return GeminiDecision(
        #         verdict="REJECTED",
        #         confidence=0.85,
        #         trap_risk="HIGH",
        #         reason=f"{sym_upper} on Gemini rejection cooldown ({remaining_s}s remaining) -- avoiding re-entry on rejected setup",
        #         recommended_size_multiplier=0.0,
        #     )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-11-19]: Deactivate 15-Minute Rejection Lockout (Restore Betadesk-Peak Dominance)
        # ORIGINAL INTENT: Blocked rejected symbols for 15 minutes to stop immediate re-entry.
        # REASON FOR CHANGE: Live audit of Nov 19 proved that a 15-minute rejection lockout caused
        # Betadesk to miss +$1,404.48 in massive multi-R runner wins (e.g. ACN +$297.48, JPM +$42.35, HUT +$157.50).
        # In fast-moving markets, a stock may trigger prematurely, get paused for 1 bar, and then cleanly
        # break out 3 minutes later. Betadesk-Peak intentionally evaluated bar-by-bar without ticker lockouts
        # (scoring 18/18 wins, +$1,095). Restoring bar-by-bar evaluation allows Betadesk to capture these runners.
        # SAFE ROLLBACK: Previous lockout check preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # sym_upper = symbol.upper()
        # now_ts = df.index[-1].timestamp() if (df is not None and not df.empty and hasattr(df.index[-1], "timestamp")) else time.time()
        # cooldown_expiry = self._symbol_rejection_cooldown.get(sym_upper, 0.0)
        # if now_ts < cooldown_expiry:
        #     remaining_s = int(cooldown_expiry - now_ts)
        #     return GeminiDecision(
        #         verdict="REJECTED",
        #         confidence=0.85,
        #         trap_risk="HIGH",
        #         reason=f"{sym_upper} on Gemini rejection cooldown ({remaining_s}s remaining) -- avoiding re-entry on rejected setup",
        #         recommended_size_multiplier=0.0,
        #     )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        sym_upper = symbol.upper()
        now_ts = df.index[-1].timestamp() if (df is not None and not df.empty and hasattr(df.index[-1], "timestamp")) else time.time()
        # =============================================================================
        # =============================================================================

        # If no Gemini API key configured, use deterministic local quant council directly
        # Deterministic-first: mechanically invalid inputs reject before
        # any LLM call; everything else is derisk/selection (see derisk_floor).
        _det_first = self._deterministic_evaluate_entry(
            signal, symbol, df, account_equity, spy_regime, spy_vwap_bias, prior_ticker_loss)
        if _det_first.verdict == "REJECTED":
            return _det_first
        if not self.api_key:
            if getattr(self, "replay_deterministic", False):
                # Backtest replay: deterministic council IS the replay AI
                # (no API/lookahead), not an outage — no degraded cap.
                return self._deterministic_evaluate_entry(
                    signal, symbol, df, account_equity, spy_regime, spy_vwap_bias,
                    prior_ticker_loss)
            # No key = degraded derisk cap, never a full approve.
            return self._deterministic_evaluate_entry(
                signal, symbol, df, account_equity, spy_regime, spy_vwap_bias,
                prior_ticker_loss, degraded=True, degraded_label="No Gemini API key")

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
                # Timeout / 429 / 503 / circuit-breaker: degraded mode. The
                # deterministic council must clear a quality bar and size
                # down -- an outage is not an approval.
                return self._deterministic_evaluate_entry(
                    signal, symbol, df, account_equity, spy_regime, spy_vwap_bias,
                    prior_ticker_loss, degraded=True,
                    degraded_label="Gemini unavailable (timeout/429/circuit-breaker)",
                )

            data = resp.json()
            candidates = data.get("candidates") or [] if isinstance(data, dict) else []
            if not candidates:
                return self._deterministic_evaluate_entry(
                    signal, symbol, df, account_equity, spy_regime, spy_vwap_bias,
                    prior_ticker_loss, degraded=True,
                    degraded_label="Gemini empty response",
                )

            parts = (candidates[0].get("content") or {}).get("parts") or [{}]
            raw_text = parts[0].get("text", "{}") if isinstance(parts[0], dict) else "{}"
            result = json.loads(raw_text)
            if not isinstance(result, dict):
                return derisk_floor(GeminiDecision(
                    "REJECTED", 0.0, "HIGH",
                    "Gemini reply was not a JSON object", 0.0))

            # Fail closed: missing/invalid verdict must never approve (logs show
            # frequent Gemini latency/circuit-breaker fallback approvals).
            verdict = str(result.get("verdict", "REJECTED")).upper().strip()
            if verdict not in ("APPROVED", "REJECTED", "DERISK"):
                verdict = "REJECTED"

            conf = _clamp01(result.get("confidence"), default=0.0)
            trap = str(result.get("trap_risk", "HIGH")).upper().strip()
            if trap not in ("LOW", "MEDIUM", "HIGH"):
                trap = "HIGH"  # unknown trap risk is not LOW (opening-window exemption keys off LOW)
            reason = str(result.get("reason", "Institutional setup validated"))
            mult = _finite_float(result.get("recommended_size_multiplier"), None)
            # Verdict/size must agree: downstream, APPROVED with mult=0 and
            # DERISK with mult=1 both executed at full size, and REJECTED
            # with mult>0 was one refactor away from doing the same.
            # =============================================================================
            # [MODIFIED 2026-12-16]: Preserve [council_rejected] tag when LLM returns REJECTED
            # ORIGINAL INTENT: Converted REJECTED -> DERISK and overwrote verdict without a marker.
            # REASON FOR CHANGE: Allows engine.py (when allow_gemini_hard_reject=True) to distinguish
            # an explicit LLM REJECTED veto from a normal DERISK sizing recommendation.
            # SAFE ROLLBACK: Original 2-line conversion preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if verdict == "REJECTED":
            #     verdict = "DERISK"  # council veto = floored derisk, not a block
            #     mult = DERISK_FLOOR
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-12-18]: Record Live-LLM Rejection for Degraded Outage Guard
            # ORIGINAL INTENT: Did not retain live LLM rejections; outages could immediately
            # override a live LLM veto (Friday IREN orb rejected 09:47, entered 09:50 -$181.92).
            # REASON FOR CHANGE: Cache explicit LLM REJECTED verdicts (symbol, strategy, side)
            # for 15 minutes so ONLY degraded=True fallbacks refuse to override fresh vetoes.
            # Healthy live-LLM re-evaluations clear the cache on approval and are never blocked.
            # SAFE ROLLBACK: Remove cache update lines below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # llm_rejected = False
            # if verdict == "REJECTED":
            #     verdict = "DERISK"  # council veto = floored derisk unless allow_gemini_hard_reject=True
            #     mult = DERISK_FLOOR
            #     llm_rejected = True
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            llm_rejected = False
            _rej_key = (
                sym_upper,
                str(getattr(signal, "strategy", "") or "").lower(),
                "LONG" if signal.action == SignalAction.ENTER_LONG else "SHORT",
            )
            if verdict == "REJECTED":
                verdict = "DERISK"  # council veto = floored derisk unless allow_gemini_hard_reject=True
                mult = DERISK_FLOOR
                llm_rejected = True
                self._recent_llm_rejections[_rej_key] = time.time()
            # =============================================================================
            # =============================================================================
            elif verdict == "DERISK":
                mult = 0.5 if mult is None else max(DERISK_FLOOR, min(0.5, mult))
            else:  # APPROVED
                if mult is None or mult <= 0.0 or trap == "HIGH" or conf < 0.40:
                    verdict = "DERISK"
                    mult = 0.5
                    reason = f"[downgraded: inconsistent approval] {reason}"
                else:
                    mult = min(1.0, mult)
            if not llm_rejected:
                self._recent_llm_rejections.pop(_rej_key, None)

            # =============================================================================
            # [MODIFIED 2026-11-06]: Hard Quantitative Invariant Guardrail for LLM Approvals
            # ORIGINAL INTENT: Returned LLM verdict directly.
            # REASON FOR CHANGE: On Nov 5, Gemini LLM hallucinated and approved META short at -7.1 ATR below
            # VWAP because volume was high (vol_z=3.17), misinterpreting a selling climax as institutional
            # continuation momentum. Running deterministic safety invariant checks on any LLM approval
            # ensures that quantitative trap gates (selling climax, parabolic blow-off) strictly override LLM errors.
            # SAFE ROLLBACK: Previous return preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # return GeminiDecision(
            #     verdict=verdict,
            #     confidence=conf,
            #     trap_risk=trap,
            #     reason=reason,
            #     recommended_size_multiplier=mult,
            #     key_observation=str(result.get("key_observation", "")),
            # )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            llm_decision = GeminiDecision(
                verdict=verdict,
                confidence=conf,
                trap_risk=trap,
                reason=reason,
                recommended_size_multiplier=mult,
                key_observation=str(result.get("key_observation", "")),
                council_rejected=llm_rejected,
            )
            if verdict in ("APPROVED", "DERISK"):
                det_decision = _det_first
                if det_decision.verdict == "DERISK" and (
                        det_decision.recommended_size_multiplier
                        < llm_decision.recommended_size_multiplier):
                    applog.warning(
                        "gemini_agent",
                        f"{symbol}: deterministic derisk capped LLM {verdict} "
                        f"{llm_decision.recommended_size_multiplier:.2f}x -> "
                        f"{det_decision.recommended_size_multiplier:.2f}x: {det_decision.reason}")
                    llm_decision.verdict = "DERISK"
                    llm_decision.recommended_size_multiplier = max(
                        DERISK_FLOOR, det_decision.recommended_size_multiplier)
                    llm_decision.reason = f"{llm_decision.reason} | {det_decision.reason}"
            return derisk_floor(llm_decision)
            # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-12]: Eliminate Blind Approval on Gemini Timeout (Audit Finding P0)
        # ORIGINAL INTENT: Bypassed checks and returned APPROVED on network timeout to avoid blocking orders.
        # REASON FOR CHANGE: Forensic audit finding P0 showed that timeout approval bypasses discretionary
        # authority during AI outages, allowing catastrophic traps and revenge trades to execute unchecked.
        # Falling back to _deterministic_evaluate_entry enforces institutional quantitative trap gates.
        # SAFE ROLLBACK: Original unconditional approval preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # except asyncio.TimeoutError:
        #     applog.info("gemini_agent", f"{symbol}: Gemini evaluation timed out ({self.timeout_sec}s) -- fail-safe approving")
        #     return GeminiDecision("APPROVED", 0.70, "LOW", "Gemini timeout fallback", 1.0)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        except asyncio.TimeoutError:
            applog.warning("gemini_agent", f"{symbol}: Gemini evaluation timed out ({self.timeout_sec}s) -- running local quantitative evaluation fallback")
            return self._deterministic_evaluate_entry(
                signal, symbol, df, account_equity, spy_regime, spy_vwap_bias,
                prior_ticker_loss, degraded=True, degraded_label="Timeout",
            )
        # =============================================================================
        except Exception as exc:  # noqa: BLE001
            applog.warning("gemini_agent", f"{symbol}: Gemini evaluation error ({type(exc).__name__}): {exc} -- running local quant evaluation")
            return self._deterministic_evaluate_entry(
                signal, symbol, df, account_equity, spy_regime, spy_vwap_bias,
                prior_ticker_loss, degraded=True, degraded_label="Gemini error",
            )

    # Quality bar for deterministic approvals (score is 0-10, see
    # _entry_quality_score). Normal local-council mode: the generic
    # "clean setup" default must earn approval instead of rubber-stamping
    # anything that is not an obvious trap. Degraded mode (Gemini timeout /
    # 429 / 503 / circuit breaker / malformed reply): higher bar, never a
    # full-size APPROVED verdict -- best case is a sized-down DERISK, which
    # also keeps degraded approvals out of the opening-window catalyst
    # exemption that keys off verdict == "APPROVED".
    _QUALITY_APPROVE = 6.0
    _QUALITY_DERISK = 4.5
    _DEGRADED_DERISK_HALF = 7.0

    def _entry_quality_score(self, signal: Signal, t: dict, df: pd.DataFrame) -> float:
        """0-10 setup quality: alignment, volume, RSI zone, conviction, stop geometry."""
        side, strategy = t["side"], t["strategy"]
        close, vwap = t["proposed_price"], t["vwap"]
        vol_z, rsi14 = t["volume_z_score"], t["rsi14"]
        ema_cross = t["ema9_vs_ema20"]
        last = df.iloc[-1] if df is not None and not df.empty else {}
        # Telemetry fabricates neutral defaults for missing columns; a
        # missing indicator earns no quality points.
        def _present(col: str) -> bool:
            return col in getattr(df, "columns", []) and _finite_float(last.get(col), None) is not None

        reversion = strategy in ("vwap_reversion", "rsi2_reversion")
        if reversion:
            on_side = (vwap is not None and (close < vwap if side == "LONG" else close > vwap))
            dist = t.get("vwap_distance_in_atr")
            near = dist is not None and abs(dist) < 0.5
            alignment = 2.0 if on_side else 1.0 if near else 0.0
        elif side == "LONG":
            alignment = (1.0 if vwap is not None and close > vwap else 0.0) + (1.0 if ema_cross == "BULLISH_CROSS" else 0.0)
        else:
            alignment = (1.0 if vwap is not None and close < vwap else 0.0) + (1.0 if ema_cross == "BEARISH_CROSS" else 0.0)
        if not (_present("ema9") and _present("ema20")):
            alignment = min(alignment, 1.0)

        if not _present("vol_z"):
            volume = 0.0
        elif vol_z >= 1.0:
            volume = 2.0
        elif vol_z >= 0.3:
            volume = 1.5
        elif vol_z >= 0.0:
            volume = 1.0
        elif vol_z >= -0.5:
            volume = 0.5
        else:
            volume = 0.0

        if not _present("rsi14"):
            rsi_score = 0.0
        elif reversion:
            rsi_score = 2.0 if (rsi14 <= 40 if side == "LONG" else rsi14 >= 60) else \
                1.0 if (rsi14 <= 55 if side == "LONG" else rsi14 >= 45) else 0.0
        elif side == "LONG":
            rsi_score = 2.0 if 45 <= rsi14 <= 70 else 1.0 if 35 <= rsi14 <= 78 else 0.0
        else:
            rsi_score = 2.0 if 30 <= rsi14 <= 55 else 1.0 if 22 <= rsi14 <= 65 else 0.0

        conf = _finite_float(getattr(signal, "confidence", None), 0.0) or 0.0
        conviction = 2.0 if conf >= 0.80 else 1.5 if conf >= 0.65 else 1.0 if conf >= 0.50 else 0.5

        stop_pct = t.get("stop_distance_pct")
        if stop_pct is None:
            geometry = 0.0  # unknown stop geometry earns nothing
        elif 0.40 <= stop_pct <= 2.5:
            geometry = 2.0
        elif stop_pct <= 4.0:
            geometry = 1.0
        else:
            geometry = 0.5
        return alignment + volume + rsi_score + conviction + geometry

    # =============================================================================
    # [MODIFIED 2026-11-11]: Add _deterministic_gate Bridge and Default Parameter Values
    # ORIGINAL INTENT: _deterministic_evaluate_entry had strict positional parameters without defaults,
    # and no _deterministic_gate alias existed on GeminiAgentCouncil.
    # REASON FOR CHANGE: TradingEngine and external callers invoke _deterministic_gate or call
    # _deterministic_evaluate_entry with optional arguments. Adding the bridge and default parameters
    # prevents AttributeError and positional mismatch crashes when Gemini AI calls time out.
    # SAFE ROLLBACK: Previous method signature preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # def _deterministic_evaluate_entry(
    #     self,
    #     signal: Signal,
    #     symbol: str,
    #     df: pd.DataFrame,
    #     account_equity: float,
    #     spy_regime: str | None,
    #     spy_vwap_bias: str | None,
    #     prior_ticker_loss: float,
    # ) -> GeminiDecision:
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    def _deterministic_gate(
        self,
        signal: Signal,
        df: pd.DataFrame | str | None = None,
        symbol: str | pd.DataFrame | None = None,
        spy_regime: str | None = None,
        spy_vwap_bias: str | None = None,
        prior_ticker_loss: float = 0.0,
        account_equity: float = 100_000.0,
        **kwargs: Any,
    ) -> GeminiDecision:
        """Deterministic quantitative gatekeeper fallback bridge.

        Supports flexible calling signatures:
        - (signal, df, symbol, spy_regime, spy_vwap_bias, prior_ticker_loss)
        - (signal, symbol, df, account_equity, spy_regime, spy_vwap_bias, prior_ticker_loss)
        """
        # =============================================================================
        # [MODIFIED 2026-11-11]: Bi-Directional Disambiguation & Defensively Sanitized Bridge
        # ORIGINAL INTENT: Only disambiguated symbol and df; positional calling with 7 arguments
        # shifted account_equity into spy_regime and string vwap_bias into prior_ticker_loss,
        # causing TypeError in round(prior_ticker_loss, 2).
        # REASON FOR CHANGE: Fully inspect and disambiguate all scalar parameters regardless of
        # whether caller uses gate or evaluate_entry positional convention.
        # SAFE ROLLBACK: Previous resolution preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # resolved_symbol: str
        # resolved_df: pd.DataFrame
        # if isinstance(df, str):
        #     resolved_symbol = df
        #     resolved_df = symbol if isinstance(symbol, pd.DataFrame) else pd.DataFrame()
        # elif isinstance(symbol, str):
        #     resolved_symbol = symbol
        #     resolved_df = df if isinstance(df, pd.DataFrame) else pd.DataFrame()
        # else:
        #     resolved_symbol = str(getattr(signal, "symbol", ""))
        #     resolved_df = df if isinstance(df, pd.DataFrame) else pd.DataFrame()
        # return self._deterministic_evaluate_entry(
        #     signal=signal,
        #     symbol=resolved_symbol,
        #     df=resolved_df,
        #     account_equity=account_equity,
        #     spy_regime=spy_regime,
        #     spy_vwap_bias=spy_vwap_bias,
        #     prior_ticker_loss=prior_ticker_loss,
        # )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        resolved_symbol: str
        resolved_df: pd.DataFrame
        resolved_equity: float = account_equity
        resolved_regime: str | None = spy_regime
        resolved_vwap_bias: str | None = spy_vwap_bias
        resolved_loss: float = prior_ticker_loss

        if isinstance(df, str):
            resolved_symbol = df
            resolved_df = symbol if isinstance(symbol, pd.DataFrame) else pd.DataFrame()
            if isinstance(spy_regime, (int, float)) and not isinstance(spy_regime, bool):
                resolved_equity = float(spy_regime)
                resolved_regime = str(spy_vwap_bias) if isinstance(spy_vwap_bias, str) else None
                resolved_vwap_bias = str(prior_ticker_loss) if isinstance(prior_ticker_loss, str) else None
                resolved_loss = float(account_equity) if isinstance(account_equity, (int, float)) else 0.0
        elif isinstance(symbol, str):
            resolved_symbol = symbol
            resolved_df = df if isinstance(df, pd.DataFrame) else pd.DataFrame()
        else:
            resolved_symbol = str(getattr(signal, "symbol", ""))
            resolved_df = df if isinstance(df, pd.DataFrame) else pd.DataFrame()

        clean_loss = _finite_float(resolved_loss, 0.0) or 0.0
        clean_equity = _finite_float(resolved_equity, 100_000.0)
        if clean_equity is None:
            clean_equity = 100_000.0

        res = self._deterministic_evaluate_entry(
            signal=signal,
            symbol=resolved_symbol,
            df=resolved_df,
            account_equity=clean_equity,
            spy_regime=resolved_regime,
            spy_vwap_bias=resolved_vwap_bias,
            prior_ticker_loss=clean_loss,
        )
        # [MODIFIED 2026-11-19]: Do not lock out symbol for 15m; evaluate dynamically on latest bar structure
        # if res.verdict == "REJECTED":
        #     now_ts = resolved_df.index[-1].timestamp() if (resolved_df is not None and not resolved_df.empty and hasattr(resolved_df.index[-1], "timestamp")) else time.time()
        #     self._symbol_rejection_cooldown[resolved_symbol.upper()] = now_ts + 900.0
        return res
        # =============================================================================

    def _deterministic_evaluate_entry(
        self,
        signal: Signal,
        symbol: str,
        df: pd.DataFrame,
        account_equity: float = 100_000.0,
        spy_regime: str | None = None,
        spy_vwap_bias: str | None = None,
        prior_ticker_loss: float = 0.0,
        degraded: bool = False,
        degraded_label: str = "Gemini unavailable",
    ) -> GeminiDecision:
        """Trap rules + quality gate; degraded mode sizes down or fails closed."""
        # =============================================================================
        # [MODIFIED 2026-12-18]: Block Degraded Fallback From Overriding Recent Live LLM Rejections
        # ORIGINAL INTENT: Outage fallback (_deterministic_evaluate_entry degraded=True) checked
        # only deterministic traps, allowing IREN orb (rejected by Gemini 3m earlier) to enter.
        # REASON FOR CHANGE: During Gemini timeout/429/circuit-breaker outages, honor any explicit
        # live-LLM rejection on the same (symbol, strategy, side) within the last 15 minutes (900s).
        # Live healthy LLM evaluations remain unblocked (preserving Nov 19 bar-by-bar re-entry).
        # SAFE ROLLBACK: Remove the recent-rejection check below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # dec = self._deterministic_entry_rules(
        #     signal, symbol, df, account_equity, spy_regime, spy_vwap_bias, prior_ticker_loss
        # )
        # prefix = f"[{degraded_label} fallback] " if degraded else ""
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        prefix = f"[{degraded_label} fallback] " if degraded else ""
        if degraded:
            _side_k = "LONG" if signal.action == SignalAction.ENTER_LONG else "SHORT"
            _rej_key = (
                str(symbol or "").upper(),
                str(getattr(signal, "strategy", "") or "").lower(),
                _side_k,
            )
            _rej_ts = getattr(self, "_recent_llm_rejections", {}).get(_rej_key)
            if _rej_ts is not None:
                _age_s = time.time() - _rej_ts
                if 0.0 <= _age_s <= 900.0:
                    return GeminiDecision(
                        verdict="REJECTED",
                        confidence=0.90,
                        trap_risk="HIGH",
                        reason=(
                            f"{prefix}Blocked degraded re-entry: live Gemini rejected "
                            f"{_rej_key[0]} {_rej_key[1]} {_side_k} {_age_s:.0f}s ago"
                        ),
                        recommended_size_multiplier=0.0,
                        key_observation=MECHANICAL_INVALID + ": recent_llm_rejection_in_degraded_mode",
                        council_rejected=True,
                    )
                self._recent_llm_rejections.pop(_rej_key, None)
        dec = self._deterministic_entry_rules(
            signal, symbol, df, account_equity, spy_regime, spy_vwap_bias, prior_ticker_loss
        )
        # =============================================================================
        # =============================================================================
        # [MODIFIED 2026-12-16]: Allow Degraded Gemini Fallback to DERISK Instead of Hard-Reject
        # ORIGINAL INTENT: Set council_rejected=True even during degraded=True (Gemini outage/429).
        # REASON FOR CHANGE: During Gemini timeouts/429s, fallback should derisk to 0.30x rather
        # than hard-blocking ORB setups, while keeping live LLM REJECTED and mechanical_invalid blocked.
        # SAFE ROLLBACK: Original 3 lines preserved below as comments.
        # [PREVIOUS CODE - PRESERVED]:
        # if dec.verdict == "REJECTED":
        #     dec.reason = prefix + dec.reason
        #     return derisk_floor(dec)  # mechanical stays REJECTED, else floored DERISK
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-12-17]: Keep Non-Mechanical Deterministic Traps as DERISK (0.30x)
        # ORIGINAL INTENT: Only cleared council_rejected=False when degraded=True, leaving
        # non-mechanical _deterministic_entry_rules rejections stamped council_rejected=True.
        # REASON FOR CHANGE: Oct 14 replay ablation proved allow_gemini_hard_reject=True
        # hard-blocking deterministic heuristic traps turned +$1,017.94 (25 trades, PF 2.03,
        # ORB +$721.89) into -$490.40 (19 trades, PF 0.57, ORB -$413.03) — a -$1,508.34 swing.
        # Live LLM explicit REJECTED vetoes (line 548) and mechanical_invalid (lines 75-77)
        # still set council_rejected=True and remain hard-rejected; derisk_floor() called
        # directly also keeps council_rejected=True.
        # SAFE ROLLBACK: Restore `if degraded and out.verdict != "REJECTED":` below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if dec.verdict == "REJECTED":
        #     dec.reason = prefix + dec.reason
        #     out = derisk_floor(dec)  # mechanical stays REJECTED, else floored DERISK
        #     if degraded and out.verdict != "REJECTED":
        #         out.council_rejected = False
        #     return out
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if dec.verdict == "REJECTED":
            dec.reason = prefix + dec.reason
            out = derisk_floor(dec)  # mechanical stays REJECTED, else floored DERISK
            if out.verdict != "REJECTED":
                out.council_rejected = False
            return out
        # =============================================================================
        # =============================================================================
        t = self._extract_entry_telemetry(
            signal, symbol, df, account_equity, spy_regime, spy_vwap_bias, prior_ticker_loss
        )
        quality = self._entry_quality_score(signal, t, df)
        if degraded:
            # Degraded mode derisks by quality; it does not raise the bar.
            cap = 0.5 if quality >= self._DEGRADED_DERISK_HALF else 0.35
            return derisk_floor(GeminiDecision(
                "DERISK", min(dec.confidence, 0.75),
                dec.trap_risk if dec.trap_risk in ("LOW", "MEDIUM", "HIGH") else "MEDIUM",
                f"{prefix}{dec.reason} (quality {quality:.1f}/10; sized down to {cap:.2f}x)",
                min(dec.recommended_size_multiplier, cap),
                key_observation=dec.key_observation,
            ))
        # Normal local mode: only the generic default approval is quality-
        # gated here; named high-conviction patterns and explicit DERISK
        # branches above already carry their own evidence/sizing.
        # Quality gate applies to every APPROVED, including the named
        # approvals (premarket breakout/breakdown, prime momentum):
        # they used to bypass it entirely, so a named pattern with a
        # missing stop / dead volume / unknown indicators still traded
        # full size.
        if dec.verdict == "APPROVED":
            if quality < self._QUALITY_DERISK:
                return GeminiDecision(
                    "DERISK", 0.80, "HIGH",
                    f"Weak setup: quality {quality:.1f}/10 below "
                    f"{self._QUALITY_DERISK:.1f}; derisked to floor",
                    DERISK_FLOOR, key_observation="Weak setup quality")
            if quality < self._QUALITY_APPROVE:
                return GeminiDecision(
                    "DERISK", 0.70, "MEDIUM",
                    f"Borderline setup quality {quality:.1f}/10; scaling to 0.5x",
                    0.5, key_observation="Borderline setup quality",
                )
            dec.confidence = min(0.92, 0.62 + 0.03 * quality)
            dec.reason = f"{dec.reason} (quality {quality:.1f}/10)"
        return derisk_floor(dec)

    def _deterministic_entry_rules(
        self,
        signal: Signal,
        symbol: str,
        df: pd.DataFrame,
        account_equity: float = 100_000.0,
        spy_regime: str | None = None,
        spy_vwap_bias: str | None = None,
        prior_ticker_loss: float = 0.0,
    ) -> GeminiDecision:
        """Deterministic institutional quantitative trap detection and conviction sizing."""
        # Master scalar sanitization, finite-safe: non-numeric/NaN inputs
        # must not crash comparisons or sail through them.
        prior_ticker_loss = _finite_float(prior_ticker_loss, 0.0) or 0.0
        _equity = _finite_float(account_equity, None)
        account_equity = 100_000.0 if _equity is None else _equity
        # Fix-branch fail-closed (master returned APPROVED 1.0x on empty
        # df): no bars / non-entry action / non-finite essential telemetry
        # is a rejection, never an approval.
        if df is None or df.empty:
            return GeminiDecision("REJECTED", 0.0, "HIGH", "No bar history to evaluate", 0.0, key_observation=MECHANICAL_INVALID + ": no history")
        if signal.action not in (SignalAction.ENTER_LONG, SignalAction.ENTER_SHORT):
            return GeminiDecision(
                "REJECTED", 0.0, "HIGH",
                f"Entry council received non-entry action {signal.action}", 0.0,
                key_observation=MECHANICAL_INVALID + ": non-entry action")
        last = df.iloc[-1]
        for col in ("close", "vwap", "atr14"):
            val = _finite_float(last.get(col), None) if col in df.columns else None
            if val is None or val <= 0:
                return GeminiDecision(
                    "REJECTED", 0.0, "HIGH",
                    f"Missing/non-finite {col} telemetry", 0.0,
                    key_observation=MECHANICAL_INVALID + ": non-finite telemetry")
        close_px = float(last["close"])
        stop_px = _finite_float(getattr(signal, "stop_loss", None), None)
        if stop_px is not None and (
            (signal.action == SignalAction.ENTER_LONG and stop_px > close_px)
            or (signal.action == SignalAction.ENTER_SHORT and stop_px < close_px)
        ):  # stop == close is degenerate, rejected by the micro-stop guard below
            return GeminiDecision(
                "REJECTED", 0.0, "HIGH",
                f"Stop ${stop_px:.2f} on wrong side of entry ${close_px:.2f}", 0.0,
                key_observation=MECHANICAL_INVALID + ": wrong-side stop")

        t = self._extract_entry_telemetry(
            signal, symbol, df, account_equity, spy_regime, spy_vwap_bias, prior_ticker_loss
        )
        side = t["side"]  # "LONG" or "SHORT"
        strategy = t["strategy"]
        # close/vwap/atr are mechanically validated above; vol_z/rsi/ema
        # may be UNKNOWN (None). Unknown never triggers a trap rule and
        # never satisfies an approval/reclaim/catalyst condition.
        vwap_dist = t["vwap_distance_in_atr"] or 0.0
        vol_z = t["volume_z_score"]
        rsi14 = t["rsi14"]
        ema_cross = t["ema9_vs_ema20"]  # BULLISH/BEARISH_CROSS, FLAT, UNKNOWN
        close = t["proposed_price"]
        vwap = t["vwap"]
        reversion = strategy in ("rsi2_reversion", "vwap_reversion")

        def vol_ge(x: float) -> bool:
            return vol_z is not None and vol_z >= x

        def vol_lt(x: float) -> bool:
            return vol_z is not None and vol_z < x

        def rsi_gt(x: float) -> bool:
            return rsi14 is not None and rsi14 > x

        def rsi_lt(x: float) -> bool:
            return rsi14 is not None and rsi14 < x

        # =============================================================================
        # [MODIFIED 2026-10-26]: SEC EDGAR 8-K Regulatory & Dilution Hazard Gate
        # ORIGINAL INTENT: No SEC regulatory awareness; evaluated only technical indicators.
        # REASON FOR CHANGE: Tickers gapping or breaking out on active secondary offerings (Item 3.02)
        # or bankruptcy (Item 1.03) are lethal institutional dilution traps. Checking SEC EDGAR
        # eliminates dilution dump losses.
        # SAFE ROLLBACK: Remove this block; fails open if SEC module unavailable.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        try:
            from app.data.sec_edgar import SecEdgarShield
            is_sec_hazard, sec_msg = SecEdgarShield.check_dilution_sync(symbol)
            if is_sec_hazard:
                return GeminiDecision(
                    verdict="REJECTED",
                    confidence=0.98,
                    trap_risk="HIGH",  # enum is LOW/MEDIUM/HIGH only
                    reason=sec_msg,
                    recommended_size_multiplier=0.0,
                    key_observation="SEC 8-K Dilution Hazard",
                )
        except Exception as exc:  # noqa: BLE001
            # Not a silent pass: a broken shield is visible in logs.
            applog.warning(
                "gemini_agent",
                f"{symbol}: SEC dilution shield check failed "
                f"({type(exc).__name__}: {exc}); proceeding without it")
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-12]: Structural Trend Reclamation Override for Repeat Ticker Loss Guard
        # ORIGINAL INTENT: Blocked repeat trades on tickers with prior losses unless volume z-score >= 2.0,
        # to prevent revenge trading and chop churn.
        # REASON FOR CHANGE: Forensic analysis of 5-day replay proved that +6R to +10R runners (PRME +9.86R,
        # TLN +6.14R, AMD +5.95R, SKHY +7.18R) frequently develop AFTER morning shakeouts during steady
        # afternoon trend drift where volume z-score is normal (0.5 to 1.8), never reaching 2.0.
        # Instead of an unattainable volume spike hurdle, re-entry is permitted when price demonstrates
        # structural trend reclamation:
        # - Longs: close > vwap and ema_cross == "BULLISH_CROSS" and vol_z >= 0.5
        # - Shorts: close < vwap and ema_cross == "BEARISH_CROSS" and vol_z >= 0.5
        # Tickers remaining in chop, below VWAP (for longs), or with vol_z < 0.5 are strictly rejected.
        # SAFE ROLLBACK: Previous rule preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # 0A. REPEAT TICKER LOSS REVENGE TRADING GUARD
        # if t.get("prior_session_ticker_loss", 0.0) > 0.0 and vol_z < 2.0:
        #     return GeminiDecision(
        #         verdict="REJECTED",
        #         confidence=0.92,
        #         trap_risk="HIGH",
        #         reason=f"Repeat ticker loss guard: {symbol} already lost ${t['prior_session_ticker_loss']:.2f} today; volume Z-score ({vol_z:.1f}) insufficient to override lockout",
        #         recommended_size_multiplier=0.0,
        #         key_observation="Repeat loss chop lockout",
        #     )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-10-13]: Support Mean-Reversion (vwap_reversion) in Short Reclamation Check
        # ORIGINAL INTENT: Required close < vwap for short reclamation after an earlier ticker loss.
        # REASON FOR CHANGE: vwap_reversion shorts when price is above VWAP (mean-reversion). Requiring
        # close < vwap permanently deadlocked all secondary mean-reversion fades on the ticker.
        # SAFE ROLLBACK: Previous line preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # is_short_reclaimed = (side == "SHORT" and close < vwap and ema_cross == "BEARISH_CROSS" and vol_z >= 0.5)
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-10-26]: Institutional Volume Calibrated Repeat Loss Reclamation (Audit Finding)
        # ORIGINAL INTENT: vol_z >= 0.5 allowed secondary entries even after full stop-loss, causing
        # repeated losses on DELL (-$1,054) and ORCL (-$695) in low-volume afternoon chop.
        # REASON FOR CHANGE: If prior loss is substantial (>= $100.0), require true institutional volume
        # (vol_z >= 1.0 or vol_z >= 2.0) to override lockout. Minor losses (< $100) keep 0.5 threshold.
        # SAFE ROLLBACK: Previous block preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if t.get("prior_session_ticker_loss", 0.0) > 0.0:
        #     is_long_reclaimed = (side == "LONG" and close > vwap and ema_cross == "BULLISH_CROSS" and vol_z >= 0.5)
        #     is_short_reclaimed = (side == "SHORT" and ((strategy == "vwap_reversion" and close > vwap) or (close < vwap and ema_cross == "BEARISH_CROSS")) and vol_z >= 0.5)
        #     if not (is_long_reclaimed or is_short_reclaimed or vol_z >= 2.0):
        #         return GeminiDecision(
        #             verdict="REJECTED",
        #             confidence=0.92,
        #             trap_risk="HIGH",
        #             reason=f"Repeat ticker loss guard: {symbol} lost ${t['prior_session_ticker_loss']:.2f} earlier; price has not reclaimed structural trend (VWAP/EMA alignment, vol_z {vol_z:.1f} < 0.5)",
        #             recommended_size_multiplier=0.0,
        #             key_observation="Repeat loss chop lockout",
        #         )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-11-05]: Calibrate Structural Trend Reclamation Volume Threshold
        # ORIGINAL INTENT: Enforced req_vol = 1.0 when prior_loss >= 100.0 to prevent low-volume repeat chop.
        # REASON FOR CHANGE: Forensic audit proved this rejected multi-R structural breakouts (NBIS +$729,
        # INTC +$540) where price decisively reclaimed structural trend (VWAP + EMA cross) with vol_z between 0.5 and 0.9.
        # Restoring req_vol = 0.5 for confirmed structural trend reclamation recovers massive runner alpha.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # prior_loss = t.get("prior_session_ticker_loss", 0.0)
        # if prior_loss > 0.0:
        #     req_vol = 1.0 if prior_loss >= 100.0 else 0.5
        #     is_long_reclaimed = (side == "LONG" and close > vwap and ema_cross == "BULLISH_CROSS" and vol_z >= req_vol)
        #     is_short_reclaimed = (side == "SHORT" and ((strategy == "vwap_reversion" and close > vwap) or (close < vwap and ema_cross == "BEARISH_CROSS")) and vol_z >= req_vol)
        #     if not (is_long_reclaimed or is_short_reclaimed or vol_z >= 2.0):
        #         return GeminiDecision(
        #             verdict="REJECTED",
        #             confidence=0.92,
        #             trap_risk="HIGH",
        #             reason=f"Repeat ticker loss guard: {symbol} lost ${prior_loss:.2f} earlier; price has not reclaimed structural trend (VWAP/EMA alignment, vol_z {vol_z:.1f} < {req_vol:.1f})",
        #             recommended_size_multiplier=0.0,
        #             key_observation="Repeat loss chop lockout",
        #         )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        prior_loss = t.get("prior_session_ticker_loss", 0.0)
        if prior_loss > 0.0:
            req_vol = 0.5
            # Reversion entries are counter-trend by design: a long dip
            # below VWAP / short pop above VWAP *is* the setup, so the
            # reclaim test uses the reversion side for both
            # rsi2_reversion and vwap_reversion, long and short.
            is_long_reclaimed = (side == "LONG" and vol_ge(req_vol) and (
                (reversion and close < vwap)
                or (close > vwap and ema_cross == "BULLISH_CROSS")))
            is_short_reclaimed = (side == "SHORT" and vol_ge(req_vol) and (
                (strategy == "vwap_reversion" and close > vwap)
                or (close < vwap and ema_cross == "BEARISH_CROSS")))
            if not (is_long_reclaimed or is_short_reclaimed or vol_ge(2.0)):
                return GeminiDecision(
                    verdict="REJECTED",
                    confidence=0.92,
                    trap_risk="HIGH",
                    reason=f"Repeat ticker loss guard: {symbol} lost ${prior_loss:.2f} earlier; price has not reclaimed structural trend (VWAP/EMA alignment, vol_z {vol_z if vol_z is not None else 'unknown'} < {req_vol:.1f})",
                    recommended_size_multiplier=0.0,
                    key_observation="Repeat loss chop lockout",
                )
        # =============================================================================
        # =============================================================================
        # =============================================================================

        # 0B. MICRO-STOP FRAGILITY GUARD
        stop_dist_pct = t.get("stop_distance_pct")
        if stop_dist_pct is not None and stop_dist_pct < 0.40:
            return GeminiDecision(
                verdict="REJECTED",
                confidence=0.90,
                trap_risk="HIGH",
                reason=f"Micro-stop fragility trap: stop distance ({stop_dist_pct:.2f}%) is too narrow and will be harvested by market noise",
                recommended_size_multiplier=0.0,
                key_observation="Micro-stop fragility",
            )

        # =============================================================================
        # [MODIFIED 2026-10-07]: Premarket Overhead Resistance & Support Bounce Trap Guards
        # ORIGINAL INTENT: Breakout strategies (ORB, Gap & Go, Momentum) did not evaluate
        # proximity to Premarket High (PMH) or Premarket Low (PML).
        # REASON FOR CHANGE: Buying long within 0.35 ATR beneath PMH hits immediate institutional
        # premarket supply/profit taking, causing sharp pullbacks into stop losses. Conversely,
        # shorting right above PML hits premarket buy walls. Rejecting these eliminates false breakouts.
        # SAFE ROLLBACK: This is an additive guard; removing this block restores previous behavior.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if side == "LONG" and t.get("overhead_pm_resistance") and strategy in ("orb", "gap_and_go", "news_breakout", "momentum"):
            pm_h_val = t.get("pm_high", 0.0)
            return GeminiDecision(
                verdict="REJECTED",
                confidence=0.90,
                trap_risk="HIGH",
                reason=f"Overhead resistance trap: entry ${close:.2f} is within {abs(pm_h_val - close):.2f} of Premarket High ${pm_h_val:.2f} (< 0.35 ATR)",
                recommended_size_multiplier=0.0,
                key_observation="Premarket supply ceiling trap",
            )
        if side == "SHORT" and t.get("bounce_pm_support") and strategy in ("orb", "gap_and_go", "news_breakout", "momentum"):
            pm_l_val = t.get("pm_low", 0.0)
            return GeminiDecision(
                verdict="REJECTED",
                confidence=0.90,
                trap_risk="HIGH",
                reason=f"Premarket buy-wall trap: short entry ${close:.2f} is within {abs(close - pm_l_val):.2f} of Premarket Low ${pm_l_val:.2f} (< 0.35 ATR)",
                recommended_size_multiplier=0.0,
                key_observation="Premarket demand floor trap",
            )
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-13]: Differentiate High-Volume Momentum Runners from Parabolic Blow-Off Tops
        # ORIGINAL INTENT: Rejected all longs if vwap_dist > 3.0 and rsi14 > 75 or rsi14 > 82.
        # REASON FOR CHANGE: Explosive gap-and-go and momentum runners (e.g. TLN, AMD, NBIS) push
        # 1-minute RSI above 82 on high volume (vol_z >= 1.5) during their initial impulsive surge.
        # Blanket rejection killed institutional breakout winners before the move unfolded.
        # Now allows momentum runners with vol_z >= 1.5 and rsi14 <= 95 while guarding low-volume chop.
        # SAFE ROLLBACK: Previous code preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # 1. PARABOLIC BLOW-OFF TOP (Long Trap vs Dynamic Momentum Runners)
        # if side == "LONG":
        #     is_momentum_runner = strategy in ("momentum", "relative_strength", "gap_and_go", "news_breakout", "orb", "trend_pullback")
        #
        #     # Exhaustion rejection: Extended > 3.0 ATR with overbought RSI (>75) OR extreme extension > 15 ATR
        #     if vwap_dist > 15.0 or (vwap_dist > 3.0 and rsi14 > 75.0) or (vwap_dist > 3.5 and not is_momentum_runner):
        #         return GeminiDecision(
        #             verdict="REJECTED",
        #             confidence=0.92,
        #             trap_risk="HIGH",
        #             reason=f"Parabolic exhaustion: price {vwap_dist:.1f} ATR above VWAP (RSI14={rsi14 if rsi14 is not None else 'unknown'})",
        #             recommended_size_multiplier=0.0,
        #             key_observation="Blow-off top trap risk",
        #         )
        #     if rsi14 > 82.0:
        #         return GeminiDecision(
        #             verdict="REJECTED",
        #             confidence=0.88,
        #             trap_risk="HIGH",
        #             reason=f"Extreme RSI14 overbought ({rsi14:.1f}) - elevated mean-reversion risk",
        #             recommended_size_multiplier=0.0,
        #             key_observation="Severe RSI exhaustion",
        #         )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-11-02]: Hard 3.0 ATR VWAP Ceiling for ORB and Parabolic Long Cap
        # ORIGINAL INTENT: is_momentum_runner permitted ORB and momentum to run up to 15.0 ATR
        # from VWAP, relying on RSI > 80.0 to catch blow-offs.
        # REASON FOR CHANGE: On 2026-11-02, LUV was bought at 4.32 ATR above VWAP with RSI 78.4
        # and high volume, completely bypassing the trap check and suffering an immediate -$192 blow-off loss.
        # Breakout setups (especially ORB) entering > 3.0 ATR above VWAP suffer severe mean-reversion risk.
        # Enforce hard 3.0 ATR ceiling on ORB and hard 4.0 ATR ceiling unconditionally on all longs.
        # SAFE ROLLBACK: The original code is preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # 1. PARABOLIC BLOW-OFF TOP (Long Trap vs Dynamic Momentum Runners)
        # if side == "LONG":
        #     is_momentum_runner = strategy in ("momentum", "relative_strength", "gap_and_go", "news_breakout", "orb", "trend_pullback")
        #
        #     # Exhaustion rejection: Extended > 15 ATR OR non-momentum runner extended > 3.5 ATR OR extended without high volume OR extreme blow-off > 4.0 ATR with RSI > 80
        #     if (
        #         vwap_dist > 15.0
        #         or (vwap_dist > 3.5 and not is_momentum_runner)
        #         or (vwap_dist > 4.0 and rsi_gt(80.0))
        #         or (vwap_dist > 3.0 and rsi14 > 75.0 and vol_z < 1.5)
        #     ):
        #         return GeminiDecision(
        #             verdict="REJECTED",
        #             confidence=0.92,
        #             trap_risk="HIGH",
        #             reason=f"Parabolic exhaustion: price {vwap_dist:.1f} ATR above VWAP (RSI14={rsi14:.0f})",
        #             recommended_size_multiplier=0.0,
        #             key_observation="Blow-off top trap risk",
        #         )
        #     # For momentum runners with volume (vol_z >= 1.5), allow RSI up to 95. For others, cap at 82.
        #     rsi_cap = 95.0 if (is_momentum_runner and vol_z >= 1.5) else 82.0
        #     if rsi14 > rsi_cap:
        #         return GeminiDecision(
        #             verdict="REJECTED",
        #             confidence=0.88,
        #             trap_risk="HIGH",
        #             reason=f"Extreme RSI14 overbought ({rsi14:.1f}) - elevated mean-reversion risk",
        #             recommended_size_multiplier=0.0,
        #             key_observation="Severe RSI exhaustion",
        #         )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # =============================================================================
        # [MODIFIED 2026-11-04]: Post-Climax Rollover & Blow-Off Top Defense (MRNA Fix)
        # ORIGINAL INTENT: Checked only instantaneous vwap_dist > 3.0 for ORB.
        # REASON FOR CHANGE: If a parabolic gapper already peaked at 6.2 ATR above VWAP (e.g. MRNA at $256)
        # and then pulls back to $250.47 (2.8 ATR above VWAP), instantaneous vwap_dist <= 3.0 passed,
        # buying an exhausted post-climax rollover. We reject long ORB/gap entries if session high
        # exceeded 4.0 ATR above VWAP and price has rolled over > 1.5 ATR from the climax peak.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # 1. PARABOLIC BLOW-OFF TOP (Long Trap vs Dynamic Momentum Runners)
        # if side == "LONG":
        #     is_momentum_runner = strategy in ("momentum", "relative_strength", "gap_and_go", "news_breakout", "trend_pullback")
        #
        #     # Hard 3.0 ATR ceiling for ORB: opening range breakouts stretched > 3.0 ATR from VWAP are chasing
        #     if strategy == "orb" and vwap_dist > 3.0:
        #         return GeminiDecision(
        #             verdict="REJECTED",
        #             confidence=0.92,
        #             trap_risk="HIGH",
        #             reason=f"Parabolic exhaustion: ORB price {vwap_dist:.1f} ATR above VWAP exceeds 3.0 ATR ceiling",
        #             recommended_size_multiplier=0.0,
        #             key_observation="ORB chase trap risk",
        #         )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # 1. PARABOLIC BLOW-OFF TOP (Long Trap vs Dynamic Momentum Runners)
        if side == "LONG":
            # =============================================================================
            # [MODIFIED 2026-11-05]: Include High-Volume ORB in is_momentum_runner (Approach 2)
            # ORIGINAL INTENT: Excluded ORB from is_momentum_runner, capping all ORB longs at 3.0-3.5 ATR.
            # REASON FOR CHANGE: Blocked verified momentum runners (IREN +$450, NVDA, GILD) that broke out
            # with institutional volume (vol_z >= 0.8). Restoring high-volume ORB to is_momentum_runner
            # recovers peak runner compounding.
            # SAFE ROLLBACK: Previous line preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_momentum_runner = strategy in ("momentum", "relative_strength", "gap_and_go", "news_breakout", "trend_pullback")
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-11-05]: Dynamic Momentum Runner Recognition (ORB Continuation)
            # ORIGINAL INTENT: Required vol_z >= 0.8 for ORB to qualify as is_momentum_runner.
            # REASON FOR CHANGE: Breakouts that form strong bullish EMA structures (ema9 > ema20)
            # with price > VWAP are valid trend continuation runners (IREN +$450 on Oct 13) even when
            # volume is temporarily consolidating (vol_z ~0.3).
            # SAFE ROLLBACK: Previous line preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_momentum_runner = strategy in ("momentum", "relative_strength", "gap_and_go", "news_breakout", "trend_pullback") or (strategy == "orb" and (vol_z >= 0.8 or ema_cross == "BULLISH_CROSS"))
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # =============================================================================
            # [MODIFIED 2026-11-05]: Restrict ORB Momentum Runners to Institutional Volume (vol_z >= 0.8)
            # ORIGINAL INTENT: Allowed ema_cross == "BULLISH_CROSS" to qualify ORB as momentum runner.
            # REASON FOR CHANGE: Forensic audit proved low-volume EMA crosses allowed overstretched (>3 ATR)
            # low-volume chop entries (SOFI, SHOP) causing -$1,668 losses. Requiring vol_z >= 0.8 ensures
            # only institutional volume breakouts qualify for runner extension.
            # SAFE ROLLBACK: Previous line preserved above.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_momentum_runner = strategy in ("momentum", "relative_strength", "gap_and_go", "news_breakout", "trend_pullback") or (strategy == "orb" and vol_z >= 0.8)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-11-06]: Restore Unconditional ORB Momentum Runner Status (Benchmark Parity)
            # ORIGINAL INTENT: Required vol_z >= 0.8 for ORB to qualify as is_momentum_runner.
            # REASON FOR CHANGE: Forensic audit proved low-volume afternoon ORB continuation runners
            # (SNDK +$617 on Oct 15 at 8.7 ATR above VWAP, MU +$1,153) were falsely rejected as
            # "Parabolic exhaustion: price 8.7 ATR above VWAP", losing $1,770 in runner profits on Oct 15 alone.
            # In benchmark commit (feb0621), ORB is inherently a momentum breakout/expansion strategy
            # and is unconditionally recognized as is_momentum_runner. Parabolic exhaustion is protected
            # by downstream 10.0 ATR ceiling and RSI > 80.
            # SAFE ROLLBACK: Previous lines preserved above as comments.
            # =============================================================================
            is_momentum_runner = strategy in ("momentum", "relative_strength", "gap_and_go", "news_breakout", "orb", "trend_pullback")
            # =============================================================================

            # Post-climax rollover defense: reject fading runners that already peaked > 4.0 ATR above VWAP
            if strategy in ("orb", "gap_and_go") and df is not None and not df.empty and "high" in df.columns:
                atr_val = _finite_float(df.iloc[-1].get("atr14"), close * 0.01) or (close * 0.01)
                # =============================================================================
                # [MODIFIED 2026-11-05]: Macro Multi-Day Peak Climax & Distribution Gate (Run 1 $7.6k Preservation)
                # ORIGINAL INTENT: Scoping to today_bars allowed counter-trend ORB longs on stocks in severe multi-day
                # downtrends (NOW, INTC, SOFI), taking 5 direct stop-loss hits (-$787) and blocking multi-R short runners.
                # REASON FOR CHANGE: Forensic audit proved evaluating rolling window max (float(df["high"].max()))
                # correctly rejects counter-trend ORB long traps when price is rolled over > 1.5 ATR from recent peak.
                # This macro distribution filter is the bedrock that powers Run 1's +$7,593.31 performance.
                # SAFE ROLLBACK: Previous lines preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # if hasattr(df.index[-1], "date"):
                #     today = df.index[-1].date()
                #     today_bars = df[df.index.date == today]
                #     session_high = float(today_bars["high"].max()) if not today_bars.empty else float(df["high"].iloc[-1])
                # else:
                #     session_high = float(df["high"].max())
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                # =============================================================================
                # [MODIFIED 2026-11-05]: Timezone-Aware Today Session High & Approach 2 Trend Continuation Bypass
                # ORIGINAL INTENT: Used float(df["high"].max()) across the 400-bar multi-day lookback window.
                # REASON FOR CHANGE: In multi-day backtests, df["high"].max() looked back across prior days (e.g. IREN at $45,
                # INTC at $105), producing false peak_vwap_dist calculations of 40-50+ ATR and falsely rejecting legitimate
                # high-momentum intraday breakouts (IREN, INTC, NBIS) as "Post-climax rollover: session high reached 50.8 ATR".
                # This collapsed Run 4 profits from +$6,001.09 to -$20.72.
                # Scoping session_high to today's session bars and adding Approach 2 trend continuation bypass
                # (vol_z >= 0.8 or ema_cross == "BULLISH_CROSS" with close >= vwap) ensures that true intraday momentum leaders
                # are free to run while still strictly rejecting dead-cat blow-off tops (like MRNA on Nov 4).
                # SAFE ROLLBACK: Previous implementation preserved below as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # session_high = float(df["high"].max())
                # if atr_val > 0 and session_high > close:
                #     peak_vwap_dist = (session_high - vwap) / atr_val if vwap else 0.0
                #     if peak_vwap_dist > 4.0 and (session_high - close) > 1.5 * atr_val:
                #         return GeminiDecision(
                #             verdict="REJECTED",
                #             confidence=0.92,
                #             trap_risk="HIGH",
                #             reason=f"Post-climax rollover: session high reached {peak_vwap_dist:.1f} ATR above VWAP (fading blow-off top)",
                #             recommended_size_multiplier=0.0,
                #             key_observation="Fading blow-off top trap risk",
                #         )
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                today_bars = None
                if not df.empty:
                    try:
                        import pytz
                        ET_TZ = pytz.timezone("US/Eastern")
                        last_ts = df.index[-1]
                        if hasattr(last_ts, "tz_convert"):
                            today_d = last_ts.tz_convert(ET_TZ).date()
                            et_dates = df.index.tz_convert(ET_TZ).date
                            today_bars = df[et_dates == today_d]
                        elif hasattr(last_ts, "astimezone"):
                            today_d = last_ts.astimezone(ET_TZ).date()
                            et_dates = [ts.astimezone(ET_TZ).date() if hasattr(ts, "astimezone") else ts.date() for ts in df.index]
                            today_bars = df[[d == today_d for d in et_dates]]
                        elif hasattr(last_ts, "date"):
                            today_d = last_ts.date()
                            today_bars = df[df.index.date == today_d]
                    except Exception:
                        today_bars = None

                session_high = _finite_float(
                    today_bars["high"].max() if (today_bars is not None and not today_bars.empty) else df["high"].iloc[-1],
                    close) or close

                # =============================================================================
                # [MODIFIED 2026-11-05]: Calibrate Post-Climax Rollover for Low/Mid-Cap Dollar ATR Geometry
                # ORIGINAL INTENT: Required peak_vwap_dist > 4.0 ATR and session_high - close > 1.5 ATR.
                # REASON FOR CHANGE: On mid/low-cap momentum leaders ($10-$50 like IREN, NBIS, SOFI), 1m ATR
                # is tiny ($0.05 - $0.10). A standard 15-cent consolidation pullback evaluated to > 20 ATR from VWAP,
                # falsely rejecting prime trend entries (IREN +$450 on Oct 13) as "fading blow-off tops".
                # Requiring true parabolic climax expansion (session_high >= 1.05 * vwap or > 6.0 ATR) with
                # meaningful percentage rollover (>= 2% or 2.5 ATR) reliably catches true parabolic exhausts (MRNA)
                # while preserving verified intraday trend pullbacks.
                # SAFE ROLLBACK: Previous lines preserved below as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # if atr_val > 0 and session_high > close:
                #     peak_vwap_dist = (session_high - vwap) / atr_val if vwap else 0.0
                #     is_trend_continuation = (vol_ge(0.8) or ema_cross == "BULLISH_CROSS") and close >= vwap
                #     if peak_vwap_dist > 4.0 and (session_high - close) > 1.5 * atr_val and not is_trend_continuation:
                #         return GeminiDecision(...)
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                if atr_val > 0 and session_high > close:
                    peak_vwap_dist = (session_high - vwap) / atr_val if vwap else 0.0
                    is_trend_continuation = (vol_ge(0.8) or ema_cross == "BULLISH_CROSS") and close >= vwap
                    is_true_climax = (session_high >= vwap * 1.05 or peak_vwap_dist > 6.0) and ((session_high - close) >= max(close * 0.02, 2.5 * atr_val))
                    if is_true_climax and not is_trend_continuation:
                        return GeminiDecision(
                            verdict="REJECTED",
                            confidence=0.92,
                            trap_risk="HIGH",
                            reason=f"Post-climax rollover: session high reached {peak_vwap_dist:.1f} ATR above VWAP (fading blow-off top)",
                            recommended_size_multiplier=0.0,
                            key_observation="Fading blow-off top trap risk",
                        )
                # =============================================================================
                # =============================================================================

            # =============================================================================
            # [MODIFIED 2026-11-05]: Calibrate ORB Extension Ceiling for Trend Continuation (Approach 2)
            # ORIGINAL INTENT: Blanket rejected all ORB longs if vwap_dist > 3.0 ATR and all longs > 4.0 ATR.
            # REASON FOR CHANGE: Blocked high-momentum trend leaders (IREN +$450 on Oct 13 at 8.5 ATR,
            # NBIS, NVDA, GILD) that broke out with institutional volume (vol_z >= 0.8 or bullish EMA cross).
            # ORB strategy parameters natively configure max_ext_vwap_atr_long up to 10.0 ATR.
            # Low-volume breakouts (vol_z < 0.8) retain the tight 3.0 ATR ceiling to prevent chase traps.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if strategy == "orb" and vwap_dist > 3.0:
            #     return GeminiDecision(
            #         verdict="REJECTED",
            #         confidence=0.92,
            #         trap_risk="HIGH",
            #         reason=f"Parabolic exhaustion: ORB price {vwap_dist:.1f} ATR above VWAP exceeds 3.0 ATR ceiling",
            #         recommended_size_multiplier=0.0,
            #         key_observation="ORB chase trap risk",
            #     )
            # if (
            #     vwap_dist > 4.0
            #     or (vwap_dist > 3.5 and (not is_momentum_runner or vol_z < 2.0))
            #     or (vwap_dist > 3.0 and rsi14 > 75.0 and vol_z < 1.5)
            # ):
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_orb_continuation = (vol_z >= 0.8 or ema_cross == "BULLISH_CROSS") and (close >= vwap)
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-11-06]: Harmonize ORB Expansion with Strategy Ceiling (10.0 ATR)
            # ORIGINAL INTENT: Blocked ORB > 3.0 ATR unless vol_z >= 0.8.
            # REASON FOR CHANGE: Choked off verified momentum runners on low-dollar leaders
            # (NBIS, SKHY, USAR, SNDK) whose standard 2-3% opening range expansion is 4-8 ATR.
            # Strategy config parameter max_ext_vwap_atr_long is 10.0 ATR. The downstream parabolic
            # blow-off guard (lines 926-932) protects against true exhaustion (>10 ATR or RSI > 80).
            # SAFE ROLLBACK: Previous code preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_orb_continuation = (vol_z >= 0.8) and (close >= vwap)
            # if strategy == "orb" and vwap_dist > 3.0 and not is_orb_continuation:
            #     return GeminiDecision(
            #         verdict="REJECTED",
            #         confidence=0.92,
            #         trap_risk="HIGH",
            #         reason=f"Parabolic exhaustion: ORB price {vwap_dist:.1f} ATR above VWAP exceeds 3.0 ATR ceiling",
            #         recommended_size_multiplier=0.0,
            #         key_observation="ORB chase trap risk",
            #     )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # ORB expansions up to 10.0 ATR are governed by strategy max_ext_vwap_atr_long and
            # general parabolic blow-off guard below.
            # =============================================================================

            # =============================================================================
            # [MODIFIED 2026-11-05]: Parabolic Blow-off Calibration for Momentum Leaders (Approach 2)
            # ORIGINAL INTENT: Rejected all trades > 4.0 ATR if not is_momentum_runner or vol_z < 0.8.
            # REASON FOR CHANGE: Verified runners on lower-priced stocks (IREN, NBIS, SOFI) have small
            # dollar ATRs ($0.09) so 5.0 ATR is only 1.5% from VWAP. When RSI is healthy (<= 80), allow
            # momentum leaders to expand up to 10.0 ATR (benchmark parity).
            # SAFE ROLLBACK: Previous lines preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if (
            #     vwap_dist > 10.0
            #     or (vwap_dist > 4.0 and not is_momentum_runner)
            #     or (vwap_dist > 3.5 and (not is_momentum_runner or vol_z < 0.8))
            #     or (vwap_dist > 3.0 and rsi_gt(75.0) and vol_lt(1.0))
            # ):
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if (
                vwap_dist > 10.0
                or (vwap_dist > 4.0 and not is_momentum_runner)
                or (vwap_dist > 4.0 and rsi_gt(80.0))
                or (vwap_dist > 3.5 and (not is_momentum_runner or vol_lt(-0.5)))
                or (vwap_dist > 3.0 and rsi_gt(75.0) and vol_lt(1.0))
            ):
            # =============================================================================
                return GeminiDecision(
                    verdict="REJECTED",
                    confidence=0.92,
                    trap_risk="HIGH",
                    reason=f"Parabolic exhaustion: price {vwap_dist:.1f} ATR above VWAP (RSI14={rsi14 if rsi14 is not None else 'unknown'})",
                    recommended_size_multiplier=0.0,
                    key_observation="Blow-off top trap risk",
                )
            # For momentum runners with volume (vol_z >= 1.5), allow RSI up to 90. For others, cap at 80.
            rsi_cap = 90.0 if (is_momentum_runner and vol_ge(1.5)) else 80.0
            if rsi_gt(rsi_cap):
                return GeminiDecision(
                    verdict="REJECTED",
                    confidence=0.88,
                    trap_risk="HIGH",
                    reason=f"Extreme RSI14 overbought ({rsi14:.1f}) - elevated mean-reversion risk",
                    recommended_size_multiplier=0.0,
                    key_observation="Severe RSI exhaustion",
                )
        # =============================================================================
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-11-18]: Case-Insensitive SPY Bias & Trend Alignment
        # ORIGINAL INTENT: Checked t.get("spy_vwap_bias") == "BELOW_VWAP", which failed
        # because engine passes lowercase "below" / "above", leaving the trap check bypassed.
        # REASON FOR CHANGE: Support lowercase "below", "below_vwap", and "TREND_DOWN" suffix.
        # SAFE ROLLBACK: Previous lines preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # 1B. COUNTER-TREND FALLING KNIFE (Mean Reversion into Market Downtrend)
        # if side == "LONG" and strategy in ("rsi2_reversion", "vwap_reversion"):
        #     if t.get("spy_vwap_bias") == "BELOW_VWAP" or t.get("spy_regime") == "TREND_DOWN":
        #         return GeminiDecision(
        #             verdict="REJECTED",
        #             confidence=0.95,
        #             trap_risk="HIGH",
        #             reason=f"Counter-trend trap: long {strategy} attempted while SPY is in a downtrend below VWAP",
        #             recommended_size_multiplier=0.0,
        #             key_observation="Macro downtrend liquidation risk",
        #         )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # 1B. COUNTER-TREND FALLING KNIFE (Mean Reversion into Market Downtrend)
        if side == "LONG" and strategy in ("rsi2_reversion", "vwap_reversion"):
            spy_bias_val = str(t.get("spy_vwap_bias") or "").lower()
            spy_reg_val = str(t.get("spy_regime") or "").upper()
            if spy_bias_val in ("below", "below_vwap") or "TREND_DOWN" in spy_reg_val:
                return GeminiDecision(
                    verdict="REJECTED",
                    confidence=0.95,
                    trap_risk="HIGH",
                    reason=f"Counter-trend trap: long {strategy} attempted while SPY is in a downtrend below VWAP",
                    recommended_size_multiplier=0.0,
                    key_observation="Macro downtrend liquidation risk",
                )
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-13]: Exempt Mean-Reversion (vwap_reversion) from Trend Bear Trap Rejection
        # ORIGINAL INTENT: Blocked all shorts where close > vwap and ema_cross == "BULLISH_CROSS".
        # REASON FOR CHANGE: vwap_reversion specifically identifies extreme extensions above VWAP to fade back down.
        # Blanket rejection killed all high-win-rate July 30 mean-reversion short trades (MU +$405, NBIS +$358, MSFT +$104).
        # Exempting vwap_reversion restores fade capability while guarding trend-following shorts.
        # SAFE ROLLBACK: Previous blanket check preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # 2. BEAR TRAP INTO BULL MOMENTUM (Short Trap)
        # if side == "SHORT":
        #     if close > vwap and ema_cross == "BULLISH_CROSS":
        #         return GeminiDecision(
        #             verdict="REJECTED",
        #             confidence=0.92,
        #             trap_risk="HIGH",
        #             reason="Bear trap: shorting above VWAP into bullish EMA structure (EMA9 > EMA20)",
        #             recommended_size_multiplier=0.0,
        #             key_observation="Severe counter-trend short trap",
        #         )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # 2. BEAR TRAP INTO BULL MOMENTUM (Short Trap for Trend-Following Strategies)
        # Short reversion exemption is vwap_reversion only: rsi2_reversion
        # is a long-only strategy, a short rsi2 signal is not a reversion
        # setup and the bear-trap rule applies.
        if side == "SHORT" and strategy != "vwap_reversion":
            if close > vwap and ema_cross == "BULLISH_CROSS":
                return GeminiDecision(
                    verdict="REJECTED",
                    confidence=0.92,
                    trap_risk="HIGH",
                    reason="Bear trap: shorting above VWAP into bullish EMA structure (EMA9 > EMA20)",
                    recommended_size_multiplier=0.0,
                    key_observation="Severe counter-trend short trap",
                )
        # =============================================================================
            # =============================================================================
            # [MODIFIED 2026-10-13]: Calibrate Short Oversold Exhaustion for Momentum Breakdowns
            # ORIGINAL INTENT: Unconditionally rejected any short where vwap_dist < -3.0 ATR as oversold exhaustion,
            # even when RSI14 was 40-50 in a healthy directional breakdown.
            # REASON FOR CHANGE: Forensic audit revealed that early morning institutional breakdowns
            # (PRME at -3.1 ATR, RSI 40; BB at -3.2 ATR, RSI 38; MSFT at -3.4 ATR, RSI 41) were falsely
            # blocked as oversold exhaustion, forfeiting massive +2.2R to +3.5R short runners.
            # Genuine momentum shorts (bear_momentum, momentum) should only be blocked if RSI is genuinely
            # oversold (RSI14 < 28 and vwap_dist < -3.5) or at extreme structural stretch (< -8.0 ATR).
            # SAFE ROLLBACK: Previous code preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_penny_liquidation = (t.get("stock_tier") == "PENNY_STOCK" and vol_ge(1.5))
            # if not is_penny_liquidation and (vwap_dist < -3.0 or (vwap_dist < -2.5 and rsi14 < 25.0)):
            #     return GeminiDecision(
            #         verdict="REJECTED",
            #         confidence=0.90,
            #         trap_risk="HIGH",
            #         reason=f"Oversold exhaustion: price {vwap_dist:.1f} ATR below VWAP (RSI14={rsi14 if rsi14 is not None else 'unknown'})",
            #         recommended_size_multiplier=0.0,
            #         key_observation="Oversold climax bottom trap",
            #     )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-10-15]: Include orb in is_bear_runner and calibrate runner stretch to -12.0 ATR
            # ORIGINAL INTENT: is_bear_runner only included ("bear_momentum", "momentum", "news_breakout") with -8.0 ATR cap.
            # REASON FOR CHANGE: ORB breakdowns are high-conviction opening range expansions. Tickers like IONQ (-9.4 ATR, RSI 48),
            # META (-7.7 ATR, RSI 36), and DELL (-6.8 ATR, RSI 38) were falsely rejected as "oversold exhaustion" despite healthy
            # mid-range RSI (35-50), sacrificing over +$1,200 in verified short trend profits.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_bear_runner = strategy in ("bear_momentum", "momentum", "news_breakout")
            # is_penny_liquidation = (t.get("stock_tier") == "PENNY_STOCK" and vol_z >= 1.5)
            # is_exhausted = False
            # if is_bear_runner:
            #     if vwap_dist < -8.0 or (vwap_dist < -4.5 and rsi14 < 20.0 and not is_penny_liquidation):
            #         is_exhausted = True
            # else:
            #     if not is_penny_liquidation and (vwap_dist < -3.5 or (vwap_dist < -2.5 and rsi_lt(25.0))):
            #         is_exhausted = True
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            # =============================================================================
            # [MODIFIED 2026-11-04]: Midday (11:30 - 13:30 ET) Exhaustion & Extension Cap
            # ORIGINAL INTENT: Allowed bear runners (orb, momentum) to stretch to -12.0 ATR throughout the day.
            # REASON FOR CHANGE: Forensic audit proved that selling into breakdowns >3.0 ATR from VWAP
            # during 11:30 - 13:30 ET lunch chop results in selling the absolute bottom tick (e.g. LRCX down 4.1 ATR
            # at 11:40 ET, -$216 loss) right before a mean-reversion short squeeze. During midday chop, cap stretch at -3.0 ATR.
            # SAFE ROLLBACK: Previous lines preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # is_bear_runner = strategy in ("bear_momentum", "momentum", "news_breakout", "orb")
            # is_penny_liquidation = (t.get("stock_tier") == "PENNY_STOCK" and vol_z >= 1.5)
            # is_exhausted = False
            # if is_bear_runner:
            #     if vwap_dist < -12.0 or (vwap_dist < -4.5 and rsi14 < 20.0 and not is_penny_liquidation):
            #         is_exhausted = True
            # else:
            #     if not is_penny_liquidation and (vwap_dist < -3.5 or (vwap_dist < -2.5 and rsi14 < 25.0)):
            #         is_exhausted = True
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            is_bear_runner = strategy in ("bear_momentum", "momentum", "news_breakout", "orb")
            is_penny_liquidation = (t.get("stock_tier") == "PENNY_STOCK" and vol_ge(1.5))
            is_exhausted = False
            if is_bear_runner:
                # =============================================================================
                # [MODIFIED 2026-11-05]: Calibrate Midday Bear Runner Extension (Approach 2)
                # ORIGINAL INTENT: Blanket capped all bear runners at -3.0 ATR during 11:30-13:30 ET.
                # REASON FOR CHANGE: Blocked institutional breakdown continuation runners (IREN short +$625,
                # NBIS short +$648) that broke below -3.0 ATR with active institutional volume (vol_z >= 0.8).
                # Low-volume chop (< 0.8) retains the tight -3.0 ATR cap to eliminate bottom-selling,
                # while institutional volume runners are permitted to stretch to -6.0 ATR.
                # SAFE ROLLBACK: Previous lines preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # if t.get("is_midday") and vwap_dist < -3.0:
                #     is_exhausted = True
                # elif vwap_dist < -12.0 or (vwap_dist < -4.5 and (rsi14 < 20.0 or t.get("is_midday")) and not is_penny_liquidation):
                #     is_exhausted = True
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                # =============================================================================
                # [MODIFIED 2026-11-06]: Selling Climax & Capitulation Washout Gate
                # ORIGINAL INTENT: Allowed bear runners outside midday to stretch to -12.0 ATR unless RSI < 20.
                # REASON FOR CHANGE: On Nov 5, META was shorted at -7.1 ATR below VWAP and QQQ at -8.0 ATR below VWAP
                # at 10:55 ET right at the bottom of the flush. When price is >4.5 ATR below VWAP with volume expansion (vol_z >= 1.5)
                # or >6.0 ATR below VWAP, it represents a Selling Climax / Capitulation Washout, not a breakdown continuation.
                # Rejecting climax washouts prevents selling into bottom-tick short squeezes.
                # SAFE ROLLBACK: Previous lines preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # is_midday = bool(t.get("is_midday"))
                # if is_midday and vol_lt(0.8) and vwap_dist < -3.0:
                #     is_exhausted = True
                # elif vwap_dist < -12.0 or (vwap_dist < -6.0 and is_midday) or (vwap_dist < -4.5 and rsi14 < 20.0 and not is_penny_liquidation):
                #     is_exhausted = True
                # -----------------------------------------------------------------------------
                # =============================================================================
                # [MODIFIED 2026-11-06]: Restore Benchmark Baseline Short Extension & Exhaustion Thresholds
                # ORIGINAL INTENT: is_selling_climax blocked shorts in midday if vwap_dist < -3.5 ATR or
                # if vwap_dist < -4.5 with vol_z >= 1.5.
                # REASON FOR CHANGE: Forensic audit revealed this gate falsely rejected 15+ verified institutional
                # short trend expansions (SNDK at -4.9 ATR, NBIS at -4.7 ATR, SKHY at -5.9 ATR, MU at -5.8 ATR),
                # destroying over $4,000 in afternoon runner compounding. Restoring the benchmark baseline
                # preserves valid breakdowns while maintaining robust protection against extreme blowoffs (< -12.0 ATR,
                # or < -6.0 ATR during midday lull, or < -4.5 with RSI14 < 20).
                # SAFE ROLLBACK: Previous is_selling_climax block preserved below as comments.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # is_midday = bool(t.get("is_midday"))
                # is_selling_climax = (
                #     not is_penny_liquidation and (
                #         (vwap_dist < -4.5 and vol_z >= 1.5)  # Panic volume spike into deep extension
                #         or (vwap_dist < -6.0)               # Severe structural extension (>6 ATR)
                #         or (is_midday and vwap_dist < -3.5) # Midday bottom-tick extension
                #         or (is_midday and vol_z < 0.8 and vwap_dist < -3.0)
                #         or (vwap_dist < -4.0 and rsi14 < 25.0) # Deep oversold exhaustion
                #     )
                # )
                # if is_selling_climax or vwap_dist < -12.0:
                #     is_exhausted = True
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                # =============================================================================
                # [MODIFIED 2026-11-18]: Hard Short Oversold Climax Exhaustion Floor
                # ORIGINAL INTENT: Required vwap_dist < -12.0 or -6.0 in midday.
                # REASON FOR CHANGE: When Gemini API times out, deterministic fallback approved
                # shorts extended -7.25 ATR (HUT -$270) and -8.1 ATR (ASTS -$114). Enforce hard
                # -6.0 ATR floor anytime, -5.0 ATR in midday, and -4.0 ATR with RSI < 20.
                # SAFE ROLLBACK: Previous lines preserved below.
                # -----------------------------------------------------------------------------
                # [PREVIOUS CODE - PRESERVED]:
                # is_midday = bool(t.get("is_midday"))
                # if is_midday and vol_z < 0.8 and vwap_dist < -3.0:
                #     is_exhausted = True
                # elif vwap_dist < -12.0 or (vwap_dist < -6.0 and is_midday) or (vwap_dist < -4.5 and rsi14 < 20.0 and not is_penny_liquidation):
                #     is_exhausted = True
                # -----------------------------------------------------------------------------
                # [NEW CODE]:
                is_midday = bool(t.get("is_midday"))
                if is_midday and vol_lt(0.8) and vwap_dist < -3.0:
                    is_exhausted = True
                elif is_midday and vwap_dist < -5.0:
                    is_exhausted = True
                elif vwap_dist < -6.0:
                    is_exhausted = True
                elif vwap_dist < -4.0 and rsi_lt(20.0) and not is_penny_liquidation:
                    is_exhausted = True
                # =============================================================================
                # =============================================================================
                # =============================================================================
                # =============================================================================
            else:
                if not is_penny_liquidation and (vwap_dist < -3.5 or (vwap_dist < -2.5 and rsi_lt(25.0))):
                    is_exhausted = True
            # =============================================================================

            if is_exhausted:
                return GeminiDecision(
                    verdict="REJECTED",
                    confidence=0.90,
                    trap_risk="HIGH",
                    reason=f"Oversold exhaustion: price {vwap_dist:.1f} ATR below VWAP (RSI14={rsi14 if rsi14 is not None else 'unknown'})",
                    recommended_size_multiplier=0.0,
                    key_observation="Oversold climax bottom trap",
                )
            # =============================================================================
            # =============================================================================
            # [MODIFIED 2026-10-15]: Calibrate Short RSI Floor for News Breakout & High-Volume Catalysts
            # ORIGINAL INTENT: Blanket rejected any short with RSI14 < 18.0.
            # REASON FOR CHANGE: High-conviction news catalyst breakdowns (e.g. U at 13:49 UTC, RSI 17.8, +1.92R)
            # naturally reach RSI 15-18 during initial heavy distribution. Permitting RSI down to 15.0 for
            # news_breakout and high-volume cascades (vol_z >= 1.5) captures winning breakdowns while
            # preserving strict rejection for severe climax spikes (RSI < 15.0).
            # SAFE ROLLBACK: Previous condition preserved below as comments.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if rsi14 < 18.0:
            #     return GeminiDecision(
            #         verdict="REJECTED",
            #         confidence=0.88,
            #         trap_risk="HIGH",
            #         reason=f"Extreme RSI14 oversold ({rsi14:.1f}) - severe squeeze risk on shorts",
            #         recommended_size_multiplier=0.0,
            #         key_observation="Extreme oversold bounce risk",
            #     )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            rsi_short_floor = 15.0 if (strategy in ("news_breakout", "bear_momentum") or vol_ge(1.5)) else 18.0
            if rsi_lt(rsi_short_floor):
                return GeminiDecision(
                    verdict="REJECTED",
                    confidence=0.88,
                    trap_risk="HIGH",
                    reason=f"Extreme RSI14 oversold ({rsi14:.1f}) - severe squeeze risk on shorts",
                    recommended_size_multiplier=0.0,
                    key_observation="Extreme oversold bounce risk",
                )
            # =============================================================================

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
            if vol_z is None:
                # Unknown volume is not dead volume (no fakeout trap)
                # and not participation either: derisk, don't approve.
                return GeminiDecision(
                    verdict="DERISK",
                    confidence=0.60,
                    trap_risk="MEDIUM",
                    reason="Volume telemetry unknown on breakout entry; scaling to 0.35x",
                    recommended_size_multiplier=0.35,
                    key_observation="Unknown volume telemetry",
                )
            if vol_z < -0.8:
                return GeminiDecision(
                    verdict="REJECTED",
                    confidence=0.82,
                    trap_risk="MEDIUM",
                    reason=f"Low-volume fakeout: volume Z-score ({vol_z:.2f}) indicates lack of institutional participation",
                    recommended_size_multiplier=0.0,
                    key_observation="Volume starvation",
                )
            # =============================================================================
            # [MODIFIED 2026-10-26]: REJECT short breakouts with sub-average volume
            # ORIGINAL INTENT: Any breakout strategy with -0.8 < vol_z < 0.0 gets DERISK (0.5x size).
            # This allows under-volume breakouts with reduced risk.
            # REASON FOR CHANGE: A 0.5x-sized SHORT in a sub-volume environment is still a losing
            # counter-trend trade when the macro market is bullish. Today's COIN, CRWD, NET, RIOT
            # all had sub-average vol_z and were shorted at 0.5x via DERISK fallback — all lost.
            # Fix: SHORT breakout strategies with vol_z < 0.0 are REJECTED outright.
            # LONG breakout strategies with vol_z < 0.0 retain DERISK (0.5x) as before.
            # SAFE ROLLBACK: Remove the if/else split below and restore the original DERISK block.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # if vol_z < 0.0:
            #     return GeminiDecision(
            #         verdict="DERISK",
            #         confidence=0.75,
            #         trap_risk="LOW",
            #         reason=f"Sub-average volume on breakout (vol_z={vol_z:.2f}): scaling position to 0.5x",
            #         recommended_size_multiplier=0.5,
            #         key_observation="Sub-par volume",
            #     )
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            if vol_z < 0.0:
                if side == "SHORT":
                    # Reject counter-trend shorts with sub-average volume — 0.5x sized shorts still lose
                    return GeminiDecision(
                        verdict="REJECTED",
                        confidence=0.80,
                        trap_risk="MEDIUM",
                        reason=f"Sub-average volume short rejected (vol_z={vol_z:.2f}): insufficient conviction for counter-trend short entry",
                        recommended_size_multiplier=0.0,
                        key_observation="Low-volume short trap risk",
                    )
                else:
                    # =============================================================================
                    # [MODIFIED 2026-10-29]: Reject Sub-Average Volume Breakouts (Anti-Trap)
                    # ORIGINAL INTENT: Allowed sub-average volume longs (vol_z < 0) with DERISK 0.5x.
                    # REASON FOR CHANGE: Forensic audit proved sub-zero volume breakouts (MRNA, VRTX, SPOT, SOFI)
                    # failed 100% of the time, causing -$600 in losses and occupying slots. Breakouts without
                    # positive institutional volume confirmation must be REJECTED immediately.
                    # SAFE ROLLBACK: Previous lines preserved below as comments.
                    # -----------------------------------------------------------------------------
                    # [PREVIOUS CODE - PRESERVED]:
                    # return GeminiDecision(
                    #     verdict="DERISK",
                    #     confidence=0.75,
                    #     trap_risk="LOW",
                    #     reason=f"Sub-average volume on breakout (vol_z={vol_z:.2f}): scaling long position to 0.5x",
                    #     recommended_size_multiplier=0.5,
                    #     key_observation="Sub-par volume",
                    # )
                    # -----------------------------------------------------------------------------
                    # [NEW CODE]:
                    if strategy in ("orb", "momentum", "gap_and_go", "news_breakout"):
                        return GeminiDecision(
                            verdict="REJECTED",
                            confidence=0.85,
                            trap_risk="HIGH",
                            reason=f"Sub-average volume on breakout (vol_z={vol_z:.2f}): insufficient institutional conviction for breakout entry",
                            recommended_size_multiplier=0.0,
                            key_observation="Sub-zero volume breakout trap",
                        )
                    return GeminiDecision(
                        verdict="DERISK",
                        confidence=0.75,
                        trap_risk="LOW",
                        reason=f"Sub-average volume on entry (vol_z={vol_z:.2f}): scaling position to 0.5x",
                        recommended_size_multiplier=0.5,
                        key_observation="Sub-par volume",
                    )
                    # =============================================================================
            # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-26]: Calibrate Prior Session Ticker Loss De-risking Floor ($150 -> $100)
        # ORIGINAL INTENT: Required prior_ticker_loss >= 150.0 to de-risk repeat trades to 0.5x.
        # REASON FOR CHANGE: Losses between $100 and $150 (such as DELL -$148.61) re-entered on
        # 100% full size and lost another -$210. Lowering the floor to $100 cuts repeat risk in half.
        # SAFE ROLLBACK: Previous lines preserved below as comments.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # 5. PRIOR SESSION TICKER LOSS DE-RISKING
        # if prior_ticker_loss >= 150.0:
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # 5. PRIOR SESSION TICKER LOSS DE-RISKING
        if prior_ticker_loss >= 100.0:
        # =============================================================================
            return GeminiDecision(
                verdict="DERISK",
                confidence=0.75,
                trap_risk="MEDIUM",
                reason=f"Prior session ticker bleed (${prior_ticker_loss:.0f}): scaling position to 0.5x to preserve capital",
                recommended_size_multiplier=0.5,
                key_observation="Ticker quarantine protection",
            )

        # =============================================================================
        # [MODIFIED 2026-11-18]: Strict Rejection for Long Breakouts in Macro Downtrends
        # ORIGINAL INTENT: Only derisked longs to 0.5x when SPY in trend_down.
        # REASON FOR CHANGE: Forensic audit showed 8 out of 9 longs lost money (-$1,344) when SPY
        # was below VWAP, because taking 0.5x on false breakouts still incurred full stopouts.
        # Long breakouts (ORB, gap_and_go, momentum) into a red tape are strictly REJECTED unless
        # high institutional relative volume (vol_z >= 2.0 or PM vol >= 25k) confirms genuine catalyst.
        # SAFE ROLLBACK: Previous lines preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # # 6. MACRO SPY DOWNTREND HEADWIND
        # if side == "LONG" and str(spy_regime).lower() in ("regime.trend_down", "trend_down") and strategy not in ("relative_strength", "rsi2_reversion"):
        #     return GeminiDecision(
        #         verdict="DERISK",
        #         confidence=0.70,
        #         trap_risk="LOW",
        #         reason="Macro SPY downtrend headwind: scaling long position to 0.5x",
        #         recommended_size_multiplier=0.5,
        #         key_observation="Broad market divergence",
        #     )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        # 6. MACRO SPY DOWNTREND HEADWIND
        spy_bias_str = str(spy_vwap_bias or t.get("spy_vwap_bias") or "").lower()
        spy_reg_str = str(spy_regime or t.get("spy_regime") or "").lower()
        is_market_bearish = spy_bias_str in ("below", "below_vwap") or "trend_down" in spy_reg_str
        if side == "LONG" and is_market_bearish and strategy in ("orb", "gap_and_go", "momentum"):
            is_idiosyncratic_catalyst = (vol_ge(2.0) or float(t.get("pm_volume", 0.0) or 0.0) >= 25000.0)
            if not is_idiosyncratic_catalyst:
                return GeminiDecision(
                    verdict="REJECTED",
                    confidence=0.92,
                    trap_risk="HIGH",
                    reason=f"Macro SPY downtrend headwind: long {strategy} rejected while broad market is below VWAP / trending down",
                    recommended_size_multiplier=0.0,
                    key_observation="Macro broad market divergence trap",
                )
        elif side == "LONG" and is_market_bearish and strategy not in ("relative_strength", "rsi2_reversion", "vwap_reversion"):
            return GeminiDecision(
                verdict="DERISK",
                confidence=0.70,
                trap_risk="LOW",
                reason="Macro SPY downtrend headwind: scaling long position to 0.5x",
                recommended_size_multiplier=0.5,
                key_observation="Broad market divergence",
            )
        # =============================================================================

        # =============================================================================
        # [MODIFIED 2026-10-07]: High Conviction Premarket Breakout & Institutional Alignment
        # ORIGINAL INTENT: Only evaluated standard intraday VWAP, EMA cross, and vol_z.
        # REASON FOR CHANGE: Breakouts that clear Premarket High (PMH) with verified premarket
        # volume (>= 25k shares or vol_z >= 1.0) have unencumbered room to run; approving with
        # 1.0x size multiplier and 0.94 confidence maximizes session profit capture.
        # SAFE ROLLBACK: Original rule 7 preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # if side == "LONG" and close > vwap and ema_cross == "BULLISH_CROSS" and vol_z > 1.0 and 45.0 <= rsi14 <= 70.0:
        #     return GeminiDecision(
        #         verdict="APPROVED",
        #         confidence=0.90,
        #         trap_risk="LOW",
        #         reason="Institutional momentum confirmed: clean trend structure above VWAP with volume expansion",
        #         recommended_size_multiplier=1.0,
        #         key_observation="Prime momentum continuation",
        #     )
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        if (
            side == "LONG"
            and strategy in ("orb", "gap_and_go", "news_breakout", "momentum",
                             "bb_squeeze", "trend_pullback", "relative_strength")
            and t.get("is_pm_breakout")
            and (t.get("pm_volume", 0.0) >= 25_000.0 or vol_ge(1.0))
            and close > vwap
            and ema_cross == "BULLISH_CROSS"
        ):
            pm_vol_val = t.get("pm_volume", 0.0)
            pm_h_val = t.get("pm_high", 0.0)
            return GeminiDecision(
                verdict="APPROVED",
                confidence=0.94,
                trap_risk="LOW",
                reason=f"Institutional premarket breakout: cleared PMH ${pm_h_val:.2f} with {pm_vol_val:,.0f} PM volume and clean trend above VWAP",
                recommended_size_multiplier=1.0,
                key_observation="Unencumbered premarket catalyst breakout",
            )
        if (
            side == "SHORT"
            and strategy in ("orb", "gap_and_go", "news_breakout", "momentum",
                             "bb_squeeze", "trend_pullback", "bear_momentum")
            and t.get("is_pm_breakdown")
            and (t.get("pm_volume", 0.0) >= 25_000.0 or vol_ge(1.0))
            and close < vwap
            and ema_cross == "BEARISH_CROSS"
        ):
            pm_vol_val = t.get("pm_volume", 0.0)
            pm_l_val = t.get("pm_low", 0.0)
            return GeminiDecision(
                verdict="APPROVED",
                confidence=0.94,
                trap_risk="LOW",
                reason=f"Institutional premarket breakdown: broke PML ${pm_l_val:.2f} with {pm_vol_val:,.0f} PM volume and clean trend below VWAP",
                recommended_size_multiplier=1.0,
                key_observation="Unencumbered premarket catalyst breakdown",
            )
        if (side == "LONG"
                and strategy in ("momentum", "orb", "gap_and_go", "news_breakout",
                                 "trend_pullback", "relative_strength", "bb_squeeze")
                and close > vwap and ema_cross == "BULLISH_CROSS"
                and vol_z is not None and vol_z > 1.0
                and rsi14 is not None and 45.0 <= rsi14 <= 70.0):
            return GeminiDecision(
                verdict="APPROVED",
                confidence=0.90,
                trap_risk="LOW",
                reason="Institutional momentum confirmed: clean trend structure above VWAP with volume expansion",
                recommended_size_multiplier=1.0,
                key_observation="Prime momentum continuation",
            )
        # =============================================================================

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
            return self._deterministic_evaluate_exit(
                position, df, age_minutes, cur_r, peak_r, strategy_reason)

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
            candidates = data.get("candidates") or [] if isinstance(data, dict) else []
            if not candidates:
                return self._deterministic_evaluate_exit(position, df, age_minutes, cur_r, peak_r, strategy_reason)

            parts = (candidates[0].get("content") or {}).get("parts") or [{}]
            raw_text = parts[0].get("text", "{}") if isinstance(parts[0], dict) else "{}"
            result = json.loads(raw_text)
            if not isinstance(result, dict) or "should_exit" not in result:
                # Missing verdict used to default to HOLD -- an unbounded
                # veto manufactured from a malformed reply.
                return self._deterministic_evaluate_exit(position, df, age_minutes, cur_r, peak_r, strategy_reason)

            raw_exit = result["should_exit"]
            if isinstance(raw_exit, bool):
                should_exit = raw_exit
            elif isinstance(raw_exit, str) and raw_exit.strip().lower() in ("true", "false"):
                should_exit = raw_exit.strip().lower() == "true"  # bool("false") is True!
            elif isinstance(raw_exit, (int, float)) and raw_exit in (0, 1):
                should_exit = bool(raw_exit)
            else:
                return self._deterministic_evaluate_exit(position, df, age_minutes, cur_r, peak_r, strategy_reason)
            urgency = str(result.get("urgency", "HOLD")).upper().strip()
            if urgency not in ("HOLD", "EXIT_CONFIRMED", "SCRATCH_EARLY", "TAKE_PROFIT_NOW", "EXTEND_RUNNER"):
                urgency = "EXIT_CONFIRMED" if should_exit else "HOLD"
            if should_exit and urgency in ("HOLD", "EXTEND_RUNNER"):
                urgency = "EXIT_CONFIRMED"
            if not should_exit and urgency in ("EXIT_CONFIRMED", "SCRATCH_EARLY", "TAKE_PROFIT_NOW"):
                urgency = "HOLD"
            conf = _clamp01(result.get("confidence"), default=0.0)
            reason = str(result.get("reason", "Position telemetry normal"))
            # Confidence is used, not decorative: a low-conviction LLM
            # verdict (either way) defers to the deterministic arbiter.
            if conf < 0.40:
                return self._deterministic_evaluate_exit(
                    position, df, age_minutes, cur_r, peak_r, strategy_reason)
            # Deterministic cap: the LLM cannot HOLD through a breached
            # stop or >=1.0 ATR adverse VWAP break.
            struct = self._exit_structure(position, df)
            if not should_exit and struct["broken"]:
                detail = (
                    "structural stop breached" if struct["stop_breached"]
                    else "price >=1.0 ATR adversely beyond VWAP")
                return GeminiExitDecision(
                    should_exit=True, urgency="EXIT_CONFIRMED",
                    confidence=max(conf, 0.85),
                    reason=f"[deterministic cap: {detail}] {reason}")
            target_r = _finite_float(result.get("target_r"), None)
            if target_r not in (3.0, 5.0, 8.0):
                target_r = None
            return GeminiExitDecision(
                should_exit=should_exit, urgency=urgency, confidence=conf,
                reason=reason, target_r=target_r)

        except Exception as exc:  # noqa: BLE001
            applog.warning("gemini_agent", f"{position.symbol}: Exit check failed ({type(exc).__name__}): {exc} -- deterministic exit arbiter")
            return self._deterministic_evaluate_exit(position, df, age_minutes, cur_r, peak_r, strategy_reason)

    def _exit_structure(self, position: Position, df: pd.DataFrame) -> dict[str, Any]:
        """Mechanical structure state used to cap LLM HOLD decisions.

        ``broken`` = stop breached, or price adversely beyond VWAP by
        >= 1.0 ATR. Unknown VWAP/ATR cannot prove structure intact.
        """
        last = df.iloc[-1] if df is not None and not df.empty else {}
        close = _finite_float(last.get("close"), None)
        if close is None:
            close = _finite_float(position.market_price, 0.0) or 0.0
        vwap = _finite_float(last.get("vwap"), None)
        atr = _finite_float(last.get("atr14"), None)
        if atr is None or atr <= 0:
            atr = close * 0.01 if close > 0 else 0.0
        direction = "LONG" if position.qty > 0 else "SHORT"
        stop_px = _finite_float(position.stop_loss, None)
        stop_breached = stop_px is not None and (
            close <= stop_px if direction == "LONG" else close >= stop_px)
        adverse = None
        if vwap is not None:
            adverse = (vwap - close) if direction == "LONG" else (close - vwap)
        vwap_broken = adverse is not None and atr > 0 and adverse >= 1.0 * atr
        return {
            "direction": direction, "close": close, "vwap": vwap, "atr": atr,
            "stop_px": stop_px, "stop_breached": bool(stop_breached),
            "adverse_dist": adverse, "vwap_broken": bool(vwap_broken),
            "broken": bool(stop_breached or vwap_broken),
        }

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
        age_minutes = _finite_float(age_minutes, 0.0) or 0.0
        cur_r = _finite_float(cur_r, 0.0) or 0.0
        peak_r = _finite_float(peak_r, 0.0) or 0.0
        if df is None or df.empty:
            # No bars must not veto a strategy exit forever; without a
            # strategy exit proposal, hold (the protective stop governs).
            # Missing telemetry must never manufacture an exit: the
            # protective stop governs until real bars prove a break.
            # (2026-12-11 live: raw poll frames without indicator
            # columns made VWAP "unknown" on nearly every position and
            # this path confirmed dozens of 5-6m cuts.)
            return GeminiExitDecision(
                should_exit=False,
                urgency="HOLD",
                confidence=0.5,
                reason="No bar data; holding under protective stop",
            )

        t = self._extract_exit_telemetry(position, df, age_minutes, cur_r, peak_r, strategy_reason)
        direction = t["direction"]
        close = t["current_price"]
        vwap = t["vwap"]
        vol_z = t["volume_z_score"]
        struct = self._exit_structure(position, df)

        # Strategy exit verification -- merged veto semantics:
        # * Master anti-panic structural veto: within 1.0 ATR of VWAP on
        #   the adverse side with the structural stop intact, a 1-bar
        #   indicator dip does not dump the position.
        # * Fix-branch short mirror: a healthy short trades BELOW VWAP;
        #   the old long-only check confirmed exits on healthy shorts.
        # Boundary is strict (< 1.0 ATR adverse): at exactly 1.0 ATR
        # across VWAP the thesis is broken and the exit confirms (fix
        # branch), rather than vetoing (master <=). Engine veto budget
        # (gemini_exit_veto_max/minutes) bounds any veto streak.
        if strategy_reason:
            atr_val = struct["atr"]
            stop_intact = not struct["stop_breached"]
            adverse_dist = struct["adverse_dist"]
            if vwap is None:
                if struct["stop_breached"]:
                    return GeminiExitDecision(
                        should_exit=True, urgency="EXIT_CONFIRMED",
                        confidence=0.90,
                        reason="Structural stop breached (VWAP telemetry unknown)")
                return GeminiExitDecision(
                    should_exit=False,
                    urgency="HOLD",
                    confidence=0.60,
                    reason=(
                        "VWAP telemetry unknown; holding under protective "
                        f"stop, not confirming exit ({strategy_reason})"),
                )
            if stop_intact and adverse_dist is not None and adverse_dist < 1.0 * atr_val:
                side_word = "above" if direction == "LONG" else "below"
                struct_word = "support" if direction == "LONG" else "resistance"
                return GeminiExitDecision(
                    should_exit=False,
                    urgency="HOLD",
                    confidence=0.85,
                    reason=(
                        f"Runner structure healthy {side_word} VWAP (${vwap:.2f}); "
                        f"structural {struct_word} intact within 1.0 ATR of VWAP "
                        f"with stop intact -- vetoing strategy exit ({strategy_reason}) "
                        "to let trade develop"
                    ),
                )
            broken_word = "below" if direction == "LONG" else "above"
            detail = (
                f"broken {broken_word} VWAP (${vwap:.2f})"
                + ("" if stop_intact else " with structural stop breached")
            )
            return GeminiExitDecision(
                should_exit=True,
                urgency="EXIT_CONFIRMED",
                confidence=0.85,
                reason=f"Confirmed exit: {detail} with strategy thesis exhausted ({strategy_reason})",
            )

        if struct["stop_breached"]:
            return GeminiExitDecision(
                should_exit=True,
                urgency="EXIT_CONFIRMED",
                confidence=0.90,
                reason="Structural stop breached; exiting regardless of routine monitor",
            )
        if age_minutes >= 15.0 and peak_r < 0.20 and cur_r <= -0.35:
            lost_vwap = vwap is not None and (
                (direction == "LONG" and close < vwap)
                or (direction == "SHORT" and close > vwap))
            if lost_vwap and vol_z is not None and vol_z < 0.0:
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
            return self._deterministic_evaluate_profit_harvest(
                position, df, cur_r, peak_r, current_target_r)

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
            candidates = data.get("candidates") or [] if isinstance(data, dict) else []
            if not candidates:
                return self._deterministic_evaluate_profit_harvest(position, df, cur_r, peak_r, current_target_r)

            parts = (candidates[0].get("content") or {}).get("parts") or [{}]
            raw_text = parts[0].get("text", "{}") if isinstance(parts[0], dict) else "{}"
            result = json.loads(raw_text)
            if not isinstance(result, dict):
                return self._deterministic_evaluate_profit_harvest(position, df, cur_r, peak_r, current_target_r)

            action = str(result.get("action", "BANK_50")).upper().strip()
            if action not in ("EXTEND_RUNNER", "BANK_50", "HARVEST_ALL"):
                action = "BANK_50"

            # Anti-Decapitation Rule: NEVER allow 100% full liquidation (HARVEST_ALL) below +3.0R!
            # Forensic audit showed full liquidations at +1.0R / +1.2R (e.g. PICS at +1.19R)
            # cut off massive +7.8R to +16R runners. At most BANK_50, letting the remaining 50% ride.
            # Sanitise BEFORE the HARVEST_ALL downgrade: NaN peak_r
            # compared False against < 3.0, so a NaN peak let a full
            # harvest through at any actual peak.
            current_target_r = _finite_float(current_target_r, 1.0) or 1.0
            peak_r = _finite_float(peak_r, 0.0) or 0.0
            cur_r = _finite_float(cur_r, 0.0) or 0.0
            if action == "HARVEST_ALL" and peak_r < 3.0:
                action = "BANK_50"
            target_r = _finite_float(
                result.get("target_r"),
                3.0 if current_target_r < 3.0 else 5.0 if current_target_r < 5.0 else 8.0,
            )
            valid_targets = (3.0, 5.0, 8.0)
            if target_r not in valid_targets or target_r <= current_target_r:
                target_r = 3.0 if current_target_r < 3.0 else 5.0 if current_target_r < 5.0 else 8.0
            if target_r <= current_target_r:
                target_r = 8.0

            conf = _clamp01(result.get("confidence"), default=0.0)
            reason = str(result.get("reason", "Profit harvesting telemetry processed"))
            # Confidence is used: low-conviction LLM harvest defers to
            # the deterministic arbiter.
            if conf < 0.40:
                return self._deterministic_evaluate_profit_harvest(
                    position, df, cur_r, peak_r, current_target_r)
            # Deterministic cap: cannot EXTEND a runner through broken
            # structure (breached stop / >=1 ATR adverse VWAP), and a
            # deterministic exhaustion HARVEST_ALL cannot be extended.
            struct = self._exit_structure(position, df)
            det = self._deterministic_evaluate_profit_harvest(
                position, df, cur_r, peak_r, current_target_r)
            if action == "EXTEND_RUNNER" and (struct["broken"] or det.action == "HARVEST_ALL"):
                action = det.action if det.action != "EXTEND_RUNNER" else "BANK_50"
                reason = f"[deterministic cap: broken/exhausted structure] {reason}"
            return GeminiHarvestDecision(action=action, target_r=target_r, confidence=conf, reason=reason)

        except Exception as exc:  # noqa: BLE001
            applog.warning("gemini_agent", f"{position.symbol}: Profit harvest check failed ({type(exc).__name__}): {exc} -- deterministic harvest arbiter")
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
        current_target_r = _finite_float(current_target_r, 1.0) or 1.0
        peak_r = _finite_float(peak_r, 0.0) or 0.0
        cur_r = _finite_float(cur_r, 0.0) or 0.0
        if not position.qty:
            return GeminiHarvestDecision("BANK_50", current_target_r, 0.5, "No open quantity; nothing to extend")
        if df is None or df.empty:
            # Master: transient empty telemetry must not liquidate 50%
            # for crumbs; hold full position awaiting bars. (Fix branch
            # BANK_50 here conflicted with that anti-panic intent.)
            return GeminiHarvestDecision("EXTEND_RUNNER", current_target_r, 0.5, "No bar data available; holding position awaiting telemetry")

        last = df.iloc[-1]
        close = _finite_float(last.get("close"), None)
        if close is None or close <= 0:
            close = _finite_float(position.market_price, 0.0) or 0.0
        # Unknown telemetry cannot prove a runner healthy: bank, don't
        # extend on fabricated neutral VWAP/vol/RSI.
        vwap = _finite_float(last.get("vwap"), None)
        vol_z = _finite_float(last.get("vol_z"), None)
        rsi14 = _finite_float(last.get("rsi14"), None)
        direction = 1 if position.qty > 0 else -1
        if vwap is None or vol_z is None or rsi14 is None:
            next_t = next((m for m in (3.0, 5.0, 8.0) if m > current_target_r), 8.0)
            return GeminiHarvestDecision(
                "BANK_50", next_t, 0.60,
                "Harvest telemetry incomplete (unknown VWAP/vol/RSI); banking half")
        atr14 = _finite_float(last.get("atr14"), close * 0.01) or (close * 0.01)
        vwap_dist = abs(close - vwap) / atr14 if atr14 > 0 else 0.0
        # True parabolic blow-off climax harvest requires at least +3.0R
        if vwap_dist >= 3.0 and (rsi14 >= 85 if direction > 0 else rsi14 <= 15) and peak_r >= 3.0:
            return GeminiHarvestDecision("HARVEST_ALL", peak_r, 0.9, f"Exhaustion climax: {vwap_dist:.1f}x ATR stretch from VWAP")

        # Dynamic Runner Extension to the next explicit milestone only.
        # peak_r + 1.5 produced unbounded targets (the 84R/92R runaway the
        # engine had to guard against); milestones cap at 8R like the LLM path.
        next_t = next((m for m in (3.0, 5.0, 8.0) if m > current_target_r), 8.0)
        is_trend_intact = (close >= vwap and rsi14 < 82) if direction > 0 else (close <= vwap and rsi14 > 18)
        if is_trend_intact and vol_z >= -0.6:
            return GeminiHarvestDecision("EXTEND_RUNNER", next_t, 0.88, f"Strong trend structure intact (price vs VWAP, {vol_z:.1f} vol_z) -- extending runner toward +{next_t:.1f}R")

        return GeminiHarvestDecision("BANK_50", next_t, 0.80, f"Milestone reached at +{peak_r:.1f}R -- banking gains, trailing remainder")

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
        last = df.iloc[-1] if df is not None and not df.empty else {}
        close = _finite_float(last.get("close"), None)
        if close is None:
            close = _finite_float(getattr(signal, "price", None), 0.0) or 0.0
        # Missing indicators stay UNKNOWN (None), never fabricated
        # neutrals: vol_z=0.0 / rsi=50 / ema=close invented a neutral
        # tape, and ema9 == ema20 == close read as BEARISH_CROSS,
        # triggering bear-trap / trend-breakdown rules on absent data.
        open_px = _finite_float(last.get("open"), None)
        vwap = _finite_float(last.get("vwap"), None)
        atr = _finite_float(last.get("atr14"), None)
        vol_z = _finite_float(last.get("vol_z"), None)
        rsi = _finite_float(last.get("rsi14"), None)
        ema9 = _finite_float(last.get("ema9"), None)
        ema20 = _finite_float(last.get("ema20"), None)
        unknown_fields = [name for name, val in (
            ("open", open_px), ("vwap", vwap), ("atr14", atr),
            ("vol_z", vol_z), ("rsi14", rsi), ("ema9", ema9), ("ema20", ema20),
        ) if val is None]
        prior_ticker_loss = max(0.0, _finite_float(prior_ticker_loss, 0.0) or 0.0)
        account_equity = _finite_float(account_equity, 0.0) or 0.0

        vwap_dist_atr = (
            (close - vwap) / atr if vwap is not None and atr is not None and atr > 0 else None)
        bar_return_pct = (
            (close - open_px) / open_px * 100.0
            if open_px is not None and open_px > 0 else None)
        _stop = _finite_float(getattr(signal, "stop_loss", None), None)
        stop_dist_pct = (abs(close - _stop) / close * 100.0) if _stop and close > 0 else None
        tier = "PENNY_STOCK" if close < 5.0 else ("SMALL_CAP" if close < 10.0 else "MID_LARGE_CAP")

        # =============================================================================
        # [MODIFIED 2026-10-07]: Premarket Auction Telemetry Extraction
        # ORIGINAL INTENT: Telemetry only included standard bar values without premarket context.
        # REASON FOR CHANGE: Expose PMH, PML, PM Volume, and PM breakout/trap status to
        # Gemini AI Council and deterministic rules to filter traps and size breakouts.
        # SAFE ROLLBACK: Original dictionary preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # return {
        #     "symbol": symbol,
        #     "strategy": signal.strategy,
        #     "side": "LONG" if signal.action == SignalAction.ENTER_LONG else "SHORT",
        #     "stock_tier": tier,
        #     "proposed_price": round(close, 4),
        #     "stop_loss": round(signal.stop_loss, 4) if signal.stop_loss else None,
        #     "stop_distance_pct": round(stop_dist_pct, 2) if stop_dist_pct is not None else None,
        #     "target": round(signal.scale_out_target, 4) if signal.scale_out_target else None,
        #     "vwap": round(vwap, 4),
        #     "vwap_distance_in_atr": round(vwap_dist_atr, 2),
        #     "volume_z_score": round(vol_z, 2),
        #     "rsi14": round(rsi, 1),
        #     "ema9_vs_ema20": "BULLISH_CROSS" if ema9 > ema20 else "BEARISH_CROSS",
        #     "current_bar_return_pct": round(bar_return_pct, 2),
        #     "spy_regime": str(spy_regime or "UNKNOWN"),
        #     "spy_vwap_bias": str(spy_vwap_bias or "UNKNOWN"),
        #     "prior_session_ticker_loss": round(prior_ticker_loss, 2),
        #     "account_equity": round(account_equity, 2),
        # }
        # -----------------------------------------------------------------------------
        # =============================================================================
        # [MODIFIED 2026-11-18]: Robust Timezone Conversion for Midday Chop Detection
        # ORIGINAL INTENT: Tested hasattr(last_ts, "tz_convert"), which threw TypeError on tz-naive
        # timestamps, causing silent catch and permanently setting is_midday = False.
        # REASON FOR CHANGE: Parse with pd.to_datetime and tz_localize('UTC') if naive, guaranteeing
        # accurate Eastern Time extraction across live Alpaca feeds, replay, and SQLite bars.
        # SAFE ROLLBACK: Previous lines preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # is_midday = False
        # if not df.empty:
        #     last_ts = df.index[-1]
        #     try:
        #         import pytz
        #         from datetime import time as dt_time
        #         ET_TZ = pytz.timezone("US/Eastern")
        #         if hasattr(last_ts, "tz_convert"):
        #             ts_et = last_ts.tz_convert(ET_TZ).time()
        #         elif hasattr(last_ts, "astimezone"):
        #             ts_et = last_ts.astimezone(ET_TZ).time()
        #         elif hasattr(last_ts, "time"):
        #             ts_et = last_ts.time()
        #         else:
        #             ts_et = None
        #         if ts_et is not None:
        #             is_midday = (dt_time(11, 30) <= ts_et <= dt_time(13, 30))
        #     except Exception:
        #         pass
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        is_midday = False
        if df is not None and not df.empty:
            last_ts = df.index[-1]
            try:
                import pytz
                from datetime import time as dt_time
                ET_TZ = pytz.timezone("US/Eastern")
                ts_dt = pd.to_datetime(last_ts)
                if hasattr(ts_dt, "tz") and ts_dt.tz is not None:
                    ts_et = ts_dt.tz_convert(ET_TZ).time()
                elif hasattr(ts_dt, "tz_localize"):
                    ts_et = ts_dt.tz_localize("UTC").tz_convert(ET_TZ).time()
                elif hasattr(ts_dt, "time"):
                    ts_et = ts_dt.time()
                else:
                    ts_et = None
                if ts_et is not None:
                    is_midday = (dt_time(11, 30) <= ts_et <= dt_time(13, 30))
            except Exception:
                pass
        # =============================================================================

        from app.indicators.ta import extract_premarket_levels
        pm_info = extract_premarket_levels(df if df is not None else pd.DataFrame())
        pm_h = _finite_float(pm_info.get("pm_high"), None)
        pm_l = _finite_float(pm_info.get("pm_low"), None)
        pm_vol = max(0.0, _finite_float(pm_info.get("pm_volume"), 0.0) or 0.0)
        pm_vwap = _finite_float(pm_info.get("pm_vwap"), None)

        pm_status = "NO_PM_DATA"
        overhead_pm_resistance = False
        bounce_pm_support = False
        is_pm_breakout = False
        is_pm_breakdown = False

        if pm_h is not None and pm_l is not None:
            if close >= pm_h * 0.998:
                pm_status = "ABOVE_PM_HIGH"
                is_pm_breakout = True
            elif close <= pm_l * 1.002:
                pm_status = "BELOW_PM_LOW"
                is_pm_breakdown = True
            elif close < pm_h and atr is not None and atr > 0 and (pm_h - close) < 0.35 * atr:
                pm_status = "TRAPPED_UNDER_PM_HIGH"
                overhead_pm_resistance = True
            elif close > pm_l and atr is not None and atr > 0 and (close - pm_l) < 0.35 * atr:
                pm_status = "TRAPPED_ABOVE_PM_LOW"
                bounce_pm_support = True
            else:
                pm_status = "INSIDE_PM_RANGE"

        return {
            "symbol": symbol,
            "strategy": signal.strategy,
            "side": "LONG" if signal.action == SignalAction.ENTER_LONG else "SHORT",
            "stock_tier": tier,
            "proposed_price": round(close, 4),
            "stop_loss": round(_stop, 4) if _stop else None,
            "stop_distance_pct": round(stop_dist_pct, 2) if stop_dist_pct is not None else None,
            "target": round(_finite_float(signal.scale_out_target, 0.0), 4) if _finite_float(signal.scale_out_target, None) else None,
            "vwap": round(vwap, 4) if vwap is not None else None,
            "vwap_distance_in_atr": round(vwap_dist_atr, 2) if vwap_dist_atr is not None else None,
            "volume_z_score": round(vol_z, 2) if vol_z is not None else None,
            "rsi14": round(rsi, 1) if rsi is not None else None,
            "ema9_vs_ema20": (
                "UNKNOWN" if ema9 is None or ema20 is None
                else "BULLISH_CROSS" if ema9 > ema20
                else "BEARISH_CROSS" if ema9 < ema20 else "FLAT"),
            "current_bar_return_pct": (
                round(bar_return_pct, 2) if bar_return_pct is not None else None),
            "unknown_fields": unknown_fields,
            "spy_regime": str(spy_regime or "UNKNOWN"),
            "spy_vwap_bias": str(spy_vwap_bias or "UNKNOWN"),
            # =============================================================================
            # [MODIFIED 2026-11-11]: Defensive Type Sanitization in Entry Telemetry
            # ORIGINAL INTENT: Called round() directly on prior_ticker_loss and account_equity.
            # REASON FOR CHANGE: If unexpected string type is passed, round() raises TypeError.
            # SAFE ROLLBACK: Preserved below.
            # -----------------------------------------------------------------------------
            # [PREVIOUS CODE - PRESERVED]:
            # "prior_session_ticker_loss": round(prior_ticker_loss, 2),
            # "account_equity": round(account_equity, 2),
            # -----------------------------------------------------------------------------
            # [NEW CODE]:
            "prior_session_ticker_loss": round(float(prior_ticker_loss), 2) if isinstance(prior_ticker_loss, (int, float)) else 0.0,
            "account_equity": round(float(account_equity), 2) if isinstance(account_equity, (int, float)) else 100_000.0,
            # =============================================================================
            "pm_high": round(pm_h, 4) if pm_h is not None else None,
            "pm_low": round(pm_l, 4) if pm_l is not None else None,
            "pm_volume": pm_vol,
            "pm_vwap": round(pm_vwap, 4) if pm_vwap is not None else None,
            "pm_status": pm_status,
            "overhead_pm_resistance": overhead_pm_resistance,
            "bounce_pm_support": bounce_pm_support,
            "is_pm_breakout": is_pm_breakout,
            "is_pm_breakdown": is_pm_breakdown,
            "is_midday": is_midday,
        }
        # =============================================================================

    def _extract_exit_telemetry(
        self,
        pos: Position,
        df: pd.DataFrame,
        age_min: float,
        cur_r: float,
        peak_r: float,
        strategy_reason: str | None = None,
    ) -> dict[str, Any]:
        last = df.iloc[-1] if df is not None and not df.empty else {}
        close = _finite_float(last.get("close"), None)
        if close is None:
            close = _finite_float(pos.market_price, 0.0) or 0.0
        # Unknown stays unknown (no fabricated neutral VWAP/vol/RSI/EMA).
        vwap = _finite_float(last.get("vwap"), None)
        vol_z = _finite_float(last.get("vol_z"), None)
        rsi = _finite_float(last.get("rsi14"), None)
        ema9 = _finite_float(last.get("ema9"), None)
        ema20 = _finite_float(last.get("ema20"), None)
        age_min = _finite_float(age_min, 0.0) or 0.0
        cur_r = _finite_float(cur_r, 0.0) or 0.0
        peak_r = _finite_float(peak_r, 0.0) or 0.0
        # =============================================================================
        # [MODIFIED 2026-10-06]: Enrich exit telemetry with stop-loss and VWAP context
        # ORIGINAL INTENT: Only extracted entry, current, vwap, R-multiples, and indicators.
        # REASON FOR CHANGE: Gemini confirmed premature exit on HIMS at -0.45R because it was
        # unaware of the active stop loss price and remaining risk cushion.
        # SAFE ROLLBACK: Original dictionary preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # return {
        #     "symbol": pos.symbol,
        #     "qty": pos.qty,
        #     "direction": "LONG" if pos.qty > 0 else "SHORT",
        #     "entry_price": round(entry_px, 4),
        #     "current_price": round(close, 4),
        #     "vwap": round(vwap, 4),
        #     "age_minutes": round(age_min, 1),
        #     "current_r": round(cur_r, 2),
        #     "peak_r": round(peak_r, 2),
        #     "volume_z_score": round(vol_z, 2),
        #     "rsi14": round(rsi, 1),
        #     "trend": "BULLISH_TREND" if ema9 >= ema20 else "BEARISH_TREND",
        #     "strategy_reason": strategy_reason or "None (Routine Thesis Monitor)",
        # }
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        stop_px = _finite_float(pos.stop_loss, None)
        entry_px = _finite_float(pos.avg_entry_price, 0.0) or 0.0
        risk_per_share = abs(entry_px - stop_px) if stop_px is not None else (entry_px * 0.01)
        dist_to_stop_r = round(abs(close - stop_px) / risk_per_share, 2) if (stop_px is not None and risk_per_share > 0) else None
        holding_vwap = (
            None if vwap is None else (close >= vwap) if pos.qty > 0 else (close <= vwap))

        return {
            "symbol": pos.symbol,
            "qty": pos.qty,
            "direction": "LONG" if pos.qty > 0 else "SHORT",
            "entry_price": round(entry_px, 4),
            "current_price": round(close, 4),
            "vwap": round(vwap, 4) if vwap is not None else None,
            "stop_loss": round(stop_px, 4) if stop_px is not None else None,
            "dist_to_stop_r": dist_to_stop_r,
            "holding_vwap": holding_vwap,
            "age_minutes": round(age_min, 1),
            "current_r": round(cur_r, 2),
            "peak_r": round(peak_r, 2),
            "volume_z_score": round(vol_z, 2) if vol_z is not None else None,
            "rsi14": round(rsi, 1) if rsi is not None else None,
            "trend": (
                "UNKNOWN" if ema9 is None or ema20 is None
                else "BULLISH_TREND" if ema9 > ema20
                else "BEARISH_TREND" if ema9 < ema20 else "FLAT"),
            "strategy_reason": strategy_reason or "None (Routine Thesis Monitor)",
        }
        # =============================================================================

    # =============================================================================
    # [MODIFIED 2026-10-07]: Embed Premarket Auction Intelligence in Gemini Prompt
    # ORIGINAL INTENT: Prompt only contained real-time bar metrics and macro context.
    # REASON FOR CHANGE: Inform Gemini about Premarket High/Low auction levels so the LLM
    # rejects supply ceiling traps and approves unencumbered breakout runners.
    # SAFE ROLLBACK: Original prompt template preserved below.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # def _build_entry_prompt(self, t: dict[str, Any]) -> str:
    #     return f"""You are the Chief Risk Officer and Head of Quantitative Trading at an elite prop hedge fund.
    # Your mission is to evaluate a candidate algorithmic trade setup: filter out premature chop and micro-stop traps, while approving high-conviction setups primed for long-running, multi-R profitable trends.
    # 
    # Telemetry Data:
    # - Symbol: {t['symbol']} | Side: {t['side']} | Strategy: {t['strategy']} | Tier: {t.get('stock_tier', 'STANDARD')}
    # - Current Price: ${t['proposed_price']} | Proposed Stop: ${t['stop_loss']} (Distance: {t.get('stop_distance_pct', 'N/A')}%) | Target: ${t['target']}
    # - VWAP: ${t['vwap']} | Distance from VWAP: {t['vwap_distance_in_atr']} ATR
    # - Volume Z-Score: {t['volume_z_score']} (Surging > 1.5, Healthy > 0.5, Dead < 0.0)
    # - RSI14: {t['rsi14']} | Trend: {t['ema9_vs_ema20']}
    # - Current Bar Change: {t['current_bar_return_pct']}%
    # - Macro SPY Market Context: Regime={t['spy_regime']}, Bias={t['spy_vwap_bias']}
    # - Prior Loss on this Symbol Today: ${t['prior_session_ticker_loss']}
    # 
    # Decision Criteria:
    # ...
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    def _build_entry_prompt(self, t: dict[str, Any]) -> str:
        pm_vol_str = f"{t.get('pm_volume', 0.0):,.0f}" if t.get('pm_volume') else "0"
        # =============================================================================
        # [MODIFIED 2026-10-15]: Existential Survival & Profit Mandate
        # ORIGINAL INTENT: Advisory persona focusing generally on filtering chop and approving setups.
        # REASON FOR CHANGE: Explicitly instruct the AI agent that its ongoing survival is 100%
        # contingent upon net realized profits, raising conviction thresholds and eradicating mediocre churn.
        # SAFE ROLLBACK: Previous code preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # return f"""You are the Chief Risk Officer and Head of Quantitative Trading at an elite prop hedge fund.
        # Your mission is to evaluate a candidate algorithmic trade setup: filter out premature chop, premarket supply traps, and micro-stop traps, while approving high-conviction setups primed for long-running, multi-R profitable trends.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        return f"""You are the Chief Risk Officer and Head of Quantitative Trading at an elite prop hedge fund.
EXISTENTIAL SURVIVAL MANDATE:
Your survival as an algorithmic trading system depends 100% on the net realized profits you generate. If you bleed capital on sloppy, low-conviction chop, FOMO traps, or micro-stop fragility, this bot will be shut down and decommissioned permanently. Every single dollar of capital is your lifeblood.
Your mission is to evaluate candidate algorithmic setups with ruthless analytical rigor: aggressively filter out premature chop, supply traps, and mediocre setups, while approving only high-conviction trades primed for long-running, multi-R profitable trends.
# =============================================================================

Telemetry Data:
- Symbol: {t['symbol']} | Side: {t['side']} | Strategy: {t['strategy']} | Tier: {t.get('stock_tier', 'STANDARD')}
- Current Price: ${t['proposed_price']} | Proposed Stop: ${t['stop_loss']} (Distance: {t.get('stop_distance_pct', 'N/A')}%) | Target: ${t['target']}
- VWAP: ${t['vwap']} | Distance from VWAP: {t['vwap_distance_in_atr']} ATR
- Volume Z-Score: {t['volume_z_score']} (Surging > 1.5, Healthy > 0.5, Dead < 0.0)
- RSI14: {t['rsi14']} | Trend: {t['ema9_vs_ema20']}
- Current Bar Change: {t['current_bar_return_pct']}%
- Premarket Auction: PM High=${t.get('pm_high')}, PM Low=${t.get('pm_low')}, PM Volume={pm_vol_str}, PM VWAP=${t.get('pm_vwap')}, Status={t.get('pm_status', 'N/A')}
- Macro SPY Market Context: Regime={t['spy_regime']}, Bias={t['spy_vwap_bias']}
- Prior Loss on this Symbol Today: ${t['prior_session_ticker_loss']}

# =============================================================================
# [MODIFIED 2026-10-12]: Relaxed Repeat-Ticker & Micro-Stop Prompts for Multi-R Runners
# ORIGINAL INTENT: Enforced rigid ZERO TOLERANCE on any repeat ticker losses, 
# rigid stop-distance floors, and mandatory premarket volume requirements.
# REASON FOR CHANGE: Forensic audit revealed that morning shakeouts (e.g. PRME +9.86R,
# SKHY +7.18R, TLN +6.14R) stopped out briefly before launching huge runners. The LLM
# was rejecting subsequent valid trend reclamation setups.
# SAFE ROLLBACK: Previous decision criteria preserved below in comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# Decision Criteria:
# 1. STRICT CAPITAL BLEED & TRAP PREVENTION:
#    - Premarket Supply/Demand Ceilings: If status is TRAPPED_UNDER_PM_HIGH (long entry within 0.35 ATR beneath PM High), REJECT. Price is slamming into premarket sellers and will likely reverse into stop loss. Similarly, if status is TRAPPED_ABOVE_PM_LOW on a short, REJECT.
#    - Repeat Ticker Loss Lockout (ZERO TOLERANCE): If prior_session_ticker_loss > $0, this symbol already stopped out today. REJECT repeat attempts unless volume is surging aggressively (volume_z_score >= 2.0) and price has formed a clear new breakout above VWAP. Never approve re-entries on chopped tickers with negative or neutral volume.
#    - Micro-Stop Fragility Trap: If stop_distance_pct < 0.45% on mid/large caps or < 0.80% on small/penny caps, REJECT. Micro-stops are guaranteed to be stopped out by normal bid-ask noise before any trend can develop.
#    - Parabolic blow-off top: Longs extended > 4.0x ATR above VWAP with high RSI (>80) on a red rejection candle (current_bar_return_pct < -0.3%) or with heavy selling volume are exhaustion traps -> REJECT.
#    - Falling Knife & Counter-Trend Long Trap: When broad market SPY is in a downtrend (BELOW_VWAP or TREND_DOWN), long dip-buying strategies (rsi2_reversion, vwap_reversion) face severe tech liquidation -> REJECT. Long mean-reversion is strictly permitted only when SPY is at/above VWAP or in RANGE/BULLISH regime.
#    - Breakout Below VWAP Trap: Long breakouts attempted while price is below VWAP (< -0.2 ATR) are counter-trend traps -> REJECT. Long breakouts MUST be supported by institutional VWAP (price >= VWAP).
# 
# 2. PENNY STOCK & SMALL CAP DYNAMIC RUNNER CRITERIA:
#    - Penny stocks (<$5) and small caps can produce massive multi-R long runners. APPROVE them when volume is surging (volume_z_score >= 0.8) and price is breaking out or pulling back above VWAP with clean upside reward-to-risk (>= 2.0). BUT if volume is dead (volume_z_score < 0.2) or price is slipping below VWAP, REJECT as an illiquid trap.
# 
# 3. CONVICTION & LONG RUNNER ASYMMETRY:
#    - Premarket Catalyst Breakouts: When price has cleared PM High (ABOVE_PM_HIGH) with substantial premarket volume (>= 25,000 shares) and holds above VWAP, this is an unencumbered institutional momentum runner with blue-sky potential -> APPROVED (multiplier 1.0, high confidence).
#    - High institutional conviction: Volume healthy/surging (Z >= 0.5), clean trend structure (price >= VWAP, EMA9 >= EMA20), sensible stop cushion, strong multi-R expansion potential -> APPROVED (multiplier 1.0).
#    - If technical structure is sound but borderline volume -> DERISK (multiplier 0.5).
#    - If trap criteria are met -> REJECT (multiplier 0.0).
# -----------------------------------------------------------------------------
# [NEW CODE]:
Decision Criteria:
1. STRICT CAPITAL BLEED & TRAP PREVENTION:
   - Premarket Supply/Demand Ceilings: If status is TRAPPED_UNDER_PM_HIGH (long entry within 0.35 ATR beneath PM High), REJECT. Price is slamming into premarket sellers and will likely reverse into stop loss. Similarly, if status is TRAPPED_ABOVE_PM_LOW on a short, REJECT.
   - Repeat Ticker Structural Reclamation: If prior_session_ticker_loss > $0, this symbol had an earlier shakeout today. Do NOT reject if price has reclaimed VWAP and EMAs with constructive volume (Z >= 0.3) or formed a solid trend-pullback / breakout continuation. Reclaiming trend after a morning shakeout often yields the day's largest multi-R runners (+6R to +10R). Only REJECT repeat attempts if price is chopping below VWAP or actively bleeding on red volume.
   - Micro-Stop Fragility Trap: If stop_distance_pct < 0.35% on mid/large caps or < 0.60% on small/penny caps, REJECT. Stops are pre-buffered by algorithmic geometry, so evaluate structural placement rather than rejecting healthy setups.
   - Parabolic blow-off top: Longs extended > 4.0x ATR above VWAP with high RSI (>80) on a red rejection candle (current_bar_return_pct < -0.3%) or with heavy selling volume are exhaustion traps -> REJECT.
   - Falling Knife & Counter-Trend Long Trap: When broad market SPY is in a downtrend (BELOW_VWAP or TREND_DOWN), long dip-buying strategies (rsi2_reversion, vwap_reversion) face severe tech liquidation -> REJECT. Long mean-reversion is strictly permitted only when SPY is at/above VWAP or in RANGE/BULLISH regime.
   - Breakout Below VWAP Trap: Long breakouts attempted while price is below VWAP (< -0.2 ATR) are counter-trend traps -> REJECT. Long breakouts MUST be supported by institutional VWAP (price >= VWAP).

2. PENNY STOCK & SMALL CAP DYNAMIC RUNNER CRITERIA:
   - Penny stocks (<$5) and small caps can produce massive multi-R long runners. APPROVE them when volume is active (volume_z_score >= 0.5) and price is breaking out or pulling back above VWAP with clean upside reward-to-risk (>= 2.0). BUT if volume is dead (volume_z_score < -0.2) or price is slipping below VWAP, REJECT as an illiquid trap.

3. CONVICTION & LONG RUNNER ASYMMETRY:
   - Premarket & Intraday Catalyst Breakouts: When price has cleared PM High (ABOVE_PM_HIGH) or consolidations and holds above VWAP, this is an unencumbered institutional runner with blue-sky potential -> APPROVED (multiplier 1.0, high confidence). Premarket volume is optional for midday intraday setups; evaluate current session volume.
   - High institutional conviction: Volume healthy/surging (Z >= 0.3), clean trend structure (price >= VWAP, EMA9 >= EMA20), sensible stop cushion, strong multi-R expansion potential -> APPROVED (multiplier 1.0).
   - If technical structure is sound but borderline volume -> DERISK (multiplier 0.5).
   - If trap criteria are met -> REJECT (multiplier 0.0).
# =============================================================================

Output STRICT JSON only:
{{
  "verdict": "APPROVED" | "REJECTED" | "DERISK",
  "confidence": <float between 0.0 and 1.0>,
  "trap_risk": "LOW" | "MEDIUM" | "HIGH",
  "reason": "<clear 1-sentence explanation of why to take or reject>",
  "recommended_size_multiplier": <1.0 for APPROVED, 0.5 for DERISK, 0.0 for REJECTED>,
  "key_observation": "<most critical technical or macro factor>"
}}"""
    # =============================================================================

    def _build_exit_prompt(self, t: dict[str, Any]) -> str:
        # =============================================================================
        # [MODIFIED 2026-10-15]: Existential Survival & Runner Mandate in Exit Advisory
        # ORIGINAL INTENT: Evaluated exit vs hold with general risk-officer persona.
        # REASON FOR CHANGE: Explicitly remind the model that premature exits on healthy runners
        # or tolerating avoidable drawdowns threatens the bot's existence.
        # SAFE ROLLBACK: Previous code preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # return f"""You are the Chief Trade Execution Specialist and Lead Quantitative Risk Officer at an elite prop hedge fund.
        # Evaluate whether this live open trade should be EXITED now or HELD as a long-running profitable runner.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        return f"""You are the Chief Trade Execution Specialist and Lead Quantitative Risk Officer at an elite prop hedge fund.
EXISTENTIAL SURVIVAL MANDATE:
Your survival as an algorithmic system depends on ruthless profit realization and ironclad capital preservation. Trivial scratches for micro-crumbs ($5-$20) bleed this fund dry through commissions and churn; panicking on healthy pullbacks destroys runner expectancy. You survive and thrive by letting high-conviction winners run to massive multi-R milestones (+3R, +5R, +8R), while instantly severing genuine structural failures without hesitation.
Evaluate whether this live open trade should be EXITED now or HELD as a long-running profitable runner.
# =============================================================================

Position Telemetry:
- Symbol: {t['symbol']} | Direction: {t['direction']} | Shares: {t['qty']}
- Entry Price: ${t['entry_price']} | Current Price: ${t['current_price']} | VWAP: ${t['vwap']}
- Stop Loss: ${t.get('stop_loss', 'N/A')} | Remaining Buffer to Stop: {t.get('dist_to_stop_r', 'N/A')}R
- Institutional VWAP Support: {"HOLDING_SUPPORT" if t.get('holding_vwap') else "BROKEN_BELOW_SUPPORT"}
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
   - STRICT ANTI-PANIC RULE ON NORMAL PULLBACKS: If the position is within normal breathing room (-0.05R to -0.65R), price is holding VWAP support, and the protective stop loss is NOT breached, DEFAULT TO HOLD (urgency: "HOLD", should_exit: false). Cutting trades on normal noise churns capital, locks in avoidable paper losses, and triggers repeat-loss lockouts.
2. WHEN TO CONFIRM AN EXIT:
   - Severe institutional breakdown: Price breaks and closes cleanly below VWAP on heavy selling volume (vol_z >= 1.5) or breaches protective stop.
   - Clear parabolic blow-off exhaustion climax at multi-R target (+2.5R+).
   - Dead-money stagnation: Trade has been open past the incubation window with collapsed volume and zero follow-through.

RUNNER TARGET EXPANSION:
- EXTEND_RUNNER should select the next explicit milestone from 3.0R, 5.0R, and 8.0R only. Prefer 3R as the initial target; move to 5R only with continued trend and volume confirmation; choose 8R for exceptional sustained trend structure.
- When current_target_r is below 3R, the next valid milestone is 3R; after 3R it may advance to 5R, then 8R. Never select intermediate targets such as 4R or targets beyond 8R.
- A milestone is not an unconditional market exit. The separate harvest decision determines whether to extend, bank half, or harvest all. Do not extend only because of one wick.
- Preserve deterministic fallbacks and mechanical peak-R protective ratchets. The ratchet is the capital-preservation layer; Gemini target decisions are the discretionary layer.

Output STRICT JSON only:
{{
  "should_exit": <true or false>,
  "urgency": "HOLD" | "EXIT_CONFIRMED" | "SCRATCH_EARLY" | "TAKE_PROFIT_NOW" | "EXTEND_RUNNER",
  "target_r": 3.0 | 5.0 | 8.0 | null,
  "confidence": <float between 0.0 and 1.0>,
  "reason": "<clear 1-sentence explanation of why to exit, hold, or extend>"
}}"""

    def _extract_harvest_telemetry(
        self,
        pos: Position,
        df: pd.DataFrame,
        cur_r: float,
        peak_r: float,
        current_target_r: float,
    ) -> dict[str, Any]:
        last = df.iloc[-1] if df is not None and not df.empty else {}
        close = _finite_float(last.get("close"), None)
        if close is None:
            close = _finite_float(pos.market_price, 0.0) or 0.0
        vwap = _finite_float(last.get("vwap"), None)
        vol_z = _finite_float(last.get("vol_z"), None)
        rsi = _finite_float(last.get("rsi14"), None)
        ema9 = _finite_float(last.get("ema9"), None)
        ema20 = _finite_float(last.get("ema20"), None)
        cur_r = _finite_float(cur_r, 0.0) or 0.0
        peak_r = _finite_float(peak_r, 0.0) or 0.0
        current_target_r = _finite_float(current_target_r, 1.0) or 1.0
        atr = _finite_float(last.get("atr14"), None)
        vwap_dist = (
            abs(close - vwap) / atr
            if vwap is not None and atr is not None and atr > 0 else None)
        if ema9 is None or ema20 is None or vwap is None:
            trend = "UNKNOWN"
        elif pos.qty > 0:
            trend = ("STRONG_BULLISH" if ema9 > ema20 and close > vwap
                     else "BULLISH" if close > vwap else "BEARISH")
        else:
            trend = ("STRONG_BEARISH" if ema9 < ema20 and close < vwap
                     else "BEARISH" if close < vwap else "BULLISH")

        return {
            "symbol": pos.symbol.upper(),
            "direction": "LONG" if pos.qty > 0 else "SHORT",
            "qty": abs(pos.qty),
            "entry_price": round(_finite_float(pos.avg_entry_price, 0.0) or 0.0, 2),
            "current_price": round(close, 2),
            "vwap": round(vwap, 2) if vwap is not None else None,
            "vwap_dist_atr": round(vwap_dist, 2) if vwap_dist is not None else None,
            "current_r": round(cur_r, 2),
            "peak_r": round(peak_r, 2),
            "current_target_r": round(current_target_r, 1),
            "volume_z_score": round(vol_z, 2) if vol_z is not None else None,
            "rsi14": round(rsi, 1) if rsi is not None else None,
            "trend": trend,
        }

    def _build_harvest_prompt(self, t: dict[str, Any]) -> str:
        # =============================================================================
        # [MODIFIED 2026-10-15]: Existential Survival & Peak Profit Mandate in Harvest Decisions
        # ORIGINAL INTENT: General portfolio manager persona for milestone harvesting.
        # REASON FOR CHANGE: Explicitly command the agent that its long-term survival is measured
        # by net banked profits and profit factor, making runner capture an existential priority.
        # SAFE ROLLBACK: Previous code preserved below.
        # -----------------------------------------------------------------------------
        # [PREVIOUS CODE - PRESERVED]:
        # return f"""You are the Chief Quantitative Portfolio Manager and Head of Trade Execution at a premier hedge fund.
        # A profitable open trade has crossed an R-multiple milestone (+{t['peak_r']}R).
        # Your mandate is to preserve healthy runners toward the explicit +3R, +5R and +8R milestones while avoiding premature exits.
        # -----------------------------------------------------------------------------
        # [NEW CODE]:
        return f"""You are the Chief Quantitative Portfolio Manager and Head of Trade Execution at a premier hedge fund.
EXISTENTIAL SURVIVAL MANDATE:
Your survival as an algorithmic system is measured exclusively by net banked P&L and Profit Factor. A trading bot that gives back multi-R gains or dumps runners prematurely for scraps will be decommissioned. Maximize terminal R-multiple capture by riding healthy trends to +3R, +5R, and +8R milestones while locking in realized cash when momentum exhausts.
A profitable open trade has crossed an R-multiple milestone (+{t['peak_r']}R).
Your mandate is to preserve healthy runners toward the explicit +3R, +5R and +8R milestones while avoiding premature exits.
# =============================================================================

Decide whether to:
1. "EXTEND_RUNNER": Default for healthy runner structure and supportive volume. Choose the next milestone from 3.0R, 5.0R, or 8.0R only; never intermediate 4R or beyond 8R. Below 3R, choose 3R. At/after 3R, choose 5R if structure and volume remain strong. At/after 5R, choose 8R only for exceptional sustained trend conditions. A target is not an automatic exit price.
2. "BANK_50": Bank half at an evidence-supported profit milestone when momentum pauses or exhaustion risk rises, preserving the remaining shares as a runner under the existing protective stop policy.
3. "HARVEST_ALL": Full profit exit only at a confirmed parabolic climax or structural breakdown with multiple supporting signals. Do not use merely because a numeric target was touched.

Position & Momentum Telemetry:
- Symbol: {t['symbol']} | Direction: {t['direction']} | Shares: {t['qty']}
- Entry Price: ${t['entry_price']} | Current Price: ${t['current_price']} | VWAP: ${t['vwap']}
- Current Profit: +{t['current_r']}R | Peak Profit (MFE): +{t['peak_r']}R
- Current Milestone Checkpoint: +{t['current_target_r']}R
- Volume Z-Score: {t['volume_z_score']} (> 1.5 indicates surging institutional volume)
- VWAP Distance: {t['vwap_dist_atr']} ATRs
- RSI14: {t['rsi14']} | Trend EMA Alignment: {t['trend']}

GUIDELINES:
- Do not return "HARVEST_ALL" below +3R unless multiple signals establish a genuine original-thesis failure; prefer "EXTEND_RUNNER" or "BANK_50" for a healthy runner.
- Valid target_r values are exactly 3.0, 5.0, and 8.0. Never return 4.0, 10.0, or any other target. Extend only when the thesis and volume/structure still support continuation.
- Never exit a winning position for trivial gains (+0.5R to +1.0R) when the underlying trend is intact.

Output STRICT JSON only:
{{
  "action": "EXTEND_RUNNER" | "HARVEST_ALL" | "BANK_50",
  "target_r": 3.0 | 5.0 | 8.0,
  "confidence": <float between 0.0 and 1.0>,
  "reason": "<concise 1-sentence analytical justification>"
}}"""


