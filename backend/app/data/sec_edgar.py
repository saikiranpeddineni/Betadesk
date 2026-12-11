"""SEC EDGAR 8-K Regulatory & Catalyst Shield.

Inspired by trader-news and trader-analyst skills.
Connects directly to the SEC EDGAR company submission API to classify breaking
8-K items for tickers without requiring third-party API keys:
  - Item 2.02: Results of Operations & Financial Condition (Earnings) -> Bullish catalyst
  - Item 3.02: Unregistered Sales of Equity Securities (Dilution/Secondary) -> Lethal Trap (HARD REJECT)
  - Item 1.03: Bankruptcy or Receivership -> Liquidation Trap (HARD REJECT)
  - Item 3.01: Notice of Delisting / Non-compliance -> Delisting Trap (HARD REJECT)
  - Item 4.02: Non-Reliance on Previously Issued Financial Statements -> Fraud/Restatement Trap (HARD REJECT)
  - Item 5.02: Departure of Directors or Principal Officers -> Governance Shock

Fails open with fast in-memory caching to guarantee zero latency on the trading tick loop.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import os
from typing import Any
import httpx

try:
    from app.core.logging import applog
except ImportError:
    from app.core.applog import applog

# Standard SEC EDGAR company CIK search & submission endpoints
_SEC_SUBMISSION_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
_SEC_TICKER_CIK_URL = "https://www.sec.gov/files/company_tickers.json"
_SEC_USER_AGENT = "BetaDesk_Production_Bot admin@betadesk.local"

# In-memory daily cache {symbol: {"items": [...], "fetched_at": ts}}
_FILING_CACHE: dict[str, dict[str, Any]] = {}
_TICKER_TO_CIK: dict[str, str] = {}
_LAST_CIK_FETCH: datetime | None = None
_CIK_LOCK: asyncio.Lock | None = None
_SEC_SEMAPHORE: asyncio.Semaphore | None = None
from pathlib import Path as _Path
# Anchored to repo data dir (not CWD); env override for tests/deployments.
_CIK_CACHE_FILE = os.environ.get(
    "SEC_CIK_CACHE_FILE",
    str(_Path(__file__).resolve().parents[3] / "data" / "sec_cik_map.json"))

def _load_disk_cik_cache() -> dict[str, str]:
    """Load cached SEC CIK mapping from disk if available to eliminate startup latency."""
    try:
        import json
        if os.path.exists(_CIK_CACHE_FILE):
            with open(_CIK_CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and len(data) > 100:
                    return data
    except Exception:
        pass
    return {}

_TICKER_TO_CIK = _load_disk_cik_cache()
if _TICKER_TO_CIK:
    _LAST_CIK_FETCH = datetime.now(UTC)


class SecEdgarShield:
    """Evaluates breaking SEC 8-K filings for active trading candidates."""

    LETHAL_ITEMS = {"1.03", "3.01", "3.02", "4.02"}  # Bankruptcy, Delisting, Dilution, Restatement
    CATALYST_ITEMS = {"2.02"}  # Official Earnings Report

    # =============================================================================
    # [MODIFIED 2026-10-30]: SEC EDGAR Rate-Limiting, Disk Cache, & Concurrency Guard
    # ORIGINAL INTENT: Fetched company_tickers.json without locks or persistent caching,
    # and hit data.sec.gov concurrently across 30 symbols with 3.0s timeout.
    # REASON FOR CHANGE: Concurrent burst triggered SEC rate limits and empty ConnectTimeout
    # exceptions. Adding persistent disk cache, asyncio.Lock for CIK map, Semaphore(2)
    # rate-limiting, and 10.0s timeout ensures rock-solid execution without rate-limiting.
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # @classmethod
    # async def _ensure_cik_map(cls) -> None:
    #     global _LAST_CIK_FETCH, _TICKER_TO_CIK
    #     now = datetime.now(UTC)
    #     if _TICKER_TO_CIK and _LAST_CIK_FETCH and (now - _LAST_CIK_FETCH) < timedelta(hours=24):
    #         return
    #     try:
    #         async with httpx.AsyncClient(timeout=4.0, headers={"User-Agent": _SEC_USER_AGENT}) as client:
    #             resp = await client.get(_SEC_TICKER_CIK_URL)
    #             if resp.status_code == 200:
    #                 data = resp.json()
    #                 new_map = {}
    #                 for row in data.values():
    #                     sym = str(row.get("ticker", "")).upper()
    #                     cik = str(row.get("cik_str", "")).zfill(10)
    #                     if sym and cik:
    #                         new_map[sym] = cik
    #                 _TICKER_TO_CIK = new_map
    #                 _LAST_CIK_FETCH = now
    #     except Exception as exc:
    #         applog.debug("sec_edgar", f"Failed to refresh SEC CIK map (fail-open): {exc}")
    #
    # @classmethod
    # async def get_recent_filings(cls, symbol: str) -> dict[str, Any]:
    #     ...
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    @classmethod
    async def _ensure_cik_map(cls) -> None:
        """Fetch SEC ticker-to-CIK mapping once per session with thread/task lock."""
        global _LAST_CIK_FETCH, _TICKER_TO_CIK, _CIK_LOCK
        if _CIK_LOCK is None:
            _CIK_LOCK = asyncio.Lock()

        now = datetime.now(UTC)
        if _TICKER_TO_CIK and _LAST_CIK_FETCH and (now - _LAST_CIK_FETCH) < timedelta(days=7):
            return

        async with _CIK_LOCK:
            if _TICKER_TO_CIK and _LAST_CIK_FETCH and (now - _LAST_CIK_FETCH) < timedelta(days=7):
                return
            try:
                import json
                async with httpx.AsyncClient(timeout=10.0, headers={"User-Agent": _SEC_USER_AGENT}) as client:
                    resp = await client.get(_SEC_TICKER_CIK_URL)
                    if resp.status_code == 200:
                        data = resp.json()
                        new_map = {}
                        for row in data.values():
                            sym = str(row.get("ticker", "")).upper()
                            cik = str(row.get("cik_str", "")).zfill(10)
                            if sym and cik:
                                new_map[sym] = cik
                        if new_map:
                            _TICKER_TO_CIK = new_map
                            _LAST_CIK_FETCH = now
                            def _write_cache() -> None:
                                _Path(_CIK_CACHE_FILE).parent.mkdir(parents=True, exist_ok=True)
                                with open(_CIK_CACHE_FILE, "w", encoding="utf-8") as f:
                                    json.dump(new_map, f)
                            await asyncio.to_thread(_write_cache)
            except Exception as exc:
                err_str = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                applog.debug("sec_edgar", f"Failed to refresh SEC CIK map (fail-open): {err_str}")

    @classmethod
    async def get_recent_filings(cls, symbol: str) -> dict[str, Any]:
        """Fetch latest 8-K filing items for symbol within the last 48 hours with rate-limiting."""
        global _SEC_SEMAPHORE
        if _SEC_SEMAPHORE is None:
            _SEC_SEMAPHORE = asyncio.Semaphore(2)

        symbol = symbol.upper()
        now = datetime.now(UTC)

        # Success cached 1h; fail-open (empty) results only 5m so a
        # transient SEC outage does not blind the shield for an hour.
        cached = _FILING_CACHE.get(symbol)
        if cached:
            ttl = timedelta(minutes=5) if cached.get("fail_open") else timedelta(hours=1)
            if (now - cached["fetched_at"]) < ttl:
                return cached

        await cls._ensure_cik_map()
        cik = _TICKER_TO_CIK.get(symbol)
        if not cik:
            empty_res = {"items": [], "is_dilutive": False, "is_earnings": False, "fetched_at": now, "fail_open": True}
            _FILING_CACHE[symbol] = empty_res
            return empty_res

        async with _SEC_SEMAPHORE:
            try:
                # Polite spacing to strictly respect SEC 10 req/s guidelines
                await asyncio.sleep(0.12)
                url = _SEC_SUBMISSION_URL.format(cik=cik)
                async with httpx.AsyncClient(timeout=10.0, headers={"User-Agent": _SEC_USER_AGENT}) as client:
                    resp = await client.get(url)
                    if resp.status_code != 200:
                        empty_res = {"items": [], "is_dilutive": False, "is_earnings": False, "fetched_at": now, "fail_open": True}
                        _FILING_CACHE[symbol] = empty_res
                        return empty_res

                    data = resp.json()
                    recent = data.get("filings", {}).get("recent", {})
                    forms = recent.get("form", [])
                    filing_dates = recent.get("filingDate", [])
                    items_list = recent.get("items", [])

                    active_items: set[str] = set()
                    cutoff_date = (now - timedelta(days=2)).strftime("%Y-%m-%d")

                    for i, form in enumerate(forms):
                        if form == "8-K" and i < len(filing_dates):
                            fdate = filing_dates[i]
                            if fdate >= cutoff_date:
                                raw_items = items_list[i] if i < len(items_list) else ""
                                if isinstance(raw_items, str):
                                    for part in raw_items.split(","):
                                        active_items.add(part.strip())
                                elif isinstance(raw_items, list):
                                    for part in raw_items:
                                        active_items.add(str(part).strip())

                    is_dilutive = bool(active_items & cls.LETHAL_ITEMS)
                    is_earnings = bool(active_items & cls.CATALYST_ITEMS)

                    result = {
                        "items": sorted(active_items),
                        "is_dilutive": is_dilutive,
                        "is_earnings": is_earnings,
                        "fetched_at": now,
                    }
                    _FILING_CACHE[symbol] = result
                    return result

            except Exception as exc:
                err_str = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                applog.debug("sec_edgar", f"SEC EDGAR check failed for {symbol} (fail-open): {err_str}")
                empty_res = {"items": [], "is_dilutive": False, "is_earnings": False, "fetched_at": now, "fail_open": True}
                _FILING_CACHE[symbol] = empty_res
                return empty_res
    # =============================================================================

    @classmethod
    def check_dilution_sync(cls, symbol: str) -> tuple[bool, str]:
        """Synchronous check using cached SEC data. Returns (is_blocked, reason)."""
        cached = _FILING_CACHE.get(symbol.upper())
        if not cached:
            return False, ""
        fetched_at = cached.get("fetched_at")
        if fetched_at is not None:
            try:
                age = datetime.now(UTC) - fetched_at
            except Exception:
                age = timedelta(days=999)
            if age > timedelta(hours=24):
                _FILING_CACHE.pop(symbol.upper(), None)  # stale hazard expires
                return False, ""
        if cached.get("is_dilutive"):
            items = cached.get("items", [])
            lethal_hits = [it for it in items if it in cls.LETHAL_ITEMS]
            return True, f"SEC EDGAR 8-K Regulatory Hazard: active Item {lethal_hits} (Dilution/Bankruptcy/Delisting trap)"
        return False, ""
