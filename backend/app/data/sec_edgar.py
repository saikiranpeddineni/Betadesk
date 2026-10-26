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


class SecEdgarShield:
    """Evaluates breaking SEC 8-K filings for active trading candidates."""

    LETHAL_ITEMS = {"1.03", "3.01", "3.02", "4.02"}  # Bankruptcy, Delisting, Dilution, Restatement
    CATALYST_ITEMS = {"2.02"}  # Official Earnings Report

    @classmethod
    async def _ensure_cik_map(cls) -> None:
        """Fetch SEC ticker-to-CIK mapping once per session."""
        global _LAST_CIK_FETCH, _TICKER_TO_CIK
        now = datetime.now(UTC)
        if _TICKER_TO_CIK and _LAST_CIK_FETCH and (now - _LAST_CIK_FETCH) < timedelta(hours=24):
            return

        try:
            async with httpx.AsyncClient(timeout=4.0, headers={"User-Agent": _SEC_USER_AGENT}) as client:
                resp = await client.get(_SEC_TICKER_CIK_URL)
                if resp.status_code == 200:
                    data = resp.json()
                    new_map = {}
                    for row in data.values():
                        sym = str(row.get("ticker", "")).upper()
                        cik = str(row.get("cik_str", "")).zfill(10)
                        if sym and cik:
                            new_map[sym] = cik
                    _TICKER_TO_CIK = new_map
                    _LAST_CIK_FETCH = now
        except Exception as exc:
            applog.debug("sec_edgar", f"Failed to refresh SEC CIK map (fail-open): {exc}")

    @classmethod
    async def get_recent_filings(cls, symbol: str) -> dict[str, Any]:
        """Fetch latest 8-K filing items for symbol within the last 48 hours."""
        symbol = symbol.upper()
        now = datetime.now(UTC)

        # Check cache (1 hour TTL)
        cached = _FILING_CACHE.get(symbol)
        if cached and (now - cached["fetched_at"]) < timedelta(hours=1):
            return cached

        await cls._ensure_cik_map()
        cik = _TICKER_TO_CIK.get(symbol)
        if not cik:
            return {"items": [], "is_dilutive": False, "is_earnings": False, "fetched_at": now}

        try:
            url = _SEC_SUBMISSION_URL.format(cik=cik)
            async with httpx.AsyncClient(timeout=3.0, headers={"User-Agent": _SEC_USER_AGENT}) as client:
                resp = await client.get(url)
                if resp.status_code != 200:
                    return {"items": [], "is_dilutive": False, "is_earnings": False, "fetched_at": now}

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
                            # Items can be comma-separated string, e.g. "2.02,9.01" or list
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
            applog.debug("sec_edgar", f"SEC EDGAR check failed for {symbol} (fail-open): {exc}")
            return {"items": [], "is_dilutive": False, "is_earnings": False, "fetched_at": now}

    @classmethod
    def check_dilution_sync(cls, symbol: str) -> tuple[bool, str]:
        """Synchronous check using cached SEC data. Returns (is_blocked, reason)."""
        cached = _FILING_CACHE.get(symbol.upper())
        if not cached:
            return False, ""
        if cached.get("is_dilutive"):
            items = cached.get("items", [])
            lethal_hits = [it for it in items if it in cls.LETHAL_ITEMS]
            return True, f"SEC EDGAR 8-K Regulatory Hazard: active Item {lethal_hits} (Dilution/Bankruptcy/Delisting trap)"
        return False, ""
