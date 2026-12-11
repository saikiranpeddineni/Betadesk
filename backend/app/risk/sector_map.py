"""Sector-to-ETF mapping for sector correlation guard and divergence pre-filter.

Maps stock ticker symbols to their representative sector ETFs.
Used by RiskManager to prevent clustered multi-position blowouts in the same sector.
"""
from __future__ import annotations

# =============================================================================
# [ADDED 2026-11-18]: Sector Correlation Guard Mapping (Trader-Risk / Trader-Budget)
# ORIGINAL INTENT: No centralized sector-to-ETF mapping existed in Betadesk RiskManager,
# allowing the bot to enter 4 simultaneous correlated tech/semiconductor shorts
# (XLK, AMAT, MRVL, TQQQ) that all stopped out within 75 seconds (-$938.38 on Nov 18).
# REASON FOR CHANGE: Enforce max 2 concurrent positions per sector ETF to eliminate
# correlated cluster blowouts while preserving diversified multi-sector runner capacity.
# SAFE ROLLBACK: Remove this file; RiskManager falls back to unbounded sector entries.
# -----------------------------------------------------------------------------
# [NEW CODE]:

SECTOR_ETF_MAP: dict[str, str] = {
    # Technology & Semis
    "XLK": "XLK",   # Technology SPDR
    "SMH": "SMH",   # VanEck Semiconductor
    "SOXX": "SOXX", # iShares PHLX Semiconductor
    "SOXL": "SOXX", # Direxion Semi 3x Bull
    "QQQ": "QQQ",   # Nasdaq 100
    "TQQQ": "QQQ",  # ProShares UltraPro QQQ
    "SQQQ": "QQQ",  # ProShares UltraPro Short QQQ

    # Financials
    "XLF": "XLF",   # Financials SPDR
    "KBE": "XLF",   # SPDR Bank ETF
    "KRE": "XLF",   # SPDR Regional Bank

    # Healthcare & Biotech
    "XLV": "XLV",   # Healthcare SPDR
    "IBB": "XLV",   # iShares Biotech
    "XBI": "XLV",   # SPDR Biotech

    # Energy
    "XLE": "XLE",   # Energy SPDR
    "OIH": "XLE",   # VanEck Oil Services

    # Consumer Discretionary
    "XLY": "XLY",   # Consumer Disc SPDR
    "RTH": "XLY",   # VanEck Retail

    # Consumer Staples
    "XLP": "XLP",   # Consumer Staples SPDR

    # Industrials
    "XLI": "XLI",   # Industrials SPDR

    # Materials
    "XLB": "XLB",   # Materials SPDR
    "GDX": "XLB",   # VanEck Gold Miners

    # Real Estate
    "XLRE": "XLRE", # Real Estate SPDR
    "IYR": "XLRE",  # iShares Real Estate

    # Utilities
    "XLU": "XLU",   # Utilities SPDR

    # Communication Services
    "XLC": "XLC",   # Communication Services SPDR

    # Broad Market / Index
    "SPY": "SPY",   # S&P 500
    "IWM": "IWM",   # Russell 2000
}

TICKER_SECTOR_ETF: dict[str, str] = {
    # Semiconductors → SOXX
    "NVDA": "SOXX", "AMD": "SOXX", "INTC": "SOXX", "QCOM": "SOXX",
    "MU": "SOXX", "AMAT": "SOXX", "LRCX": "SOXX", "KLAC": "SOXX",
    "MRVL": "SOXX", "ON": "SOXX", "TXN": "SOXX", "AVGO": "SOXX",
    "TSM": "SOXX", "ASML": "SOXX", "MPWR": "SOXX", "SWKS": "SOXX",
    "CRUS": "SOXX", "ENTG": "SOXX", "TER": "SOXX", "ARM": "SOXX",
    "SMCI": "SOXX",

    # Technology → XLK
    "AAPL": "XLK", "MSFT": "XLK", "CRM": "XLK", "ADBE": "XLK",
    "ORCL": "XLK", "ACN": "XLK", "IBM": "XLK", "INTU": "XLK",
    "NOW": "XLK", "SNOW": "XLK", "PLTR": "XLK", "PANW": "XLK",
    "CRWD": "XLK", "ZS": "XLK", "OKTA": "XLK", "DDOG": "XLK",
    "NET": "XLK", "MDB": "XLK", "SHOP": "XLK", "DOCU": "XLK",
    "PATH": "XLK", "IONQ": "XLK", "QBTS": "XLK", "RGTI": "XLK",
    "NBIS": "XLK",

    # Indices & Index Proxies
    "QQQ": "QQQ", "TQQQ": "QQQ", "SQQQ": "QQQ", "SPY": "SPY",
    "IWM": "IWM", "XLK": "XLK", "SOXX": "SOXX",

    # Financials → XLF
    "JPM": "XLF", "BAC": "XLF", "WFC": "XLF", "GS": "XLF",
    "MS": "XLF", "C": "XLF", "BLK": "XLF", "SCHW": "XLF",
    "AXP": "XLF", "V": "XLF", "MA": "XLF", "PYPL": "XLF",
    "SQ": "XLF", "COIN": "XLF", "SOFI": "XLF", "HOOD": "XLF",
    "UPST": "XLF",

    # Crypto Miners / Crypto Proxies → XLF / COIN
    "MARA": "XLF", "RIOT": "XLF", "CLSK": "XLF", "IREN": "XLF",
    "MSTR": "XLF", "CIFR": "XLF", "CORZ": "XLF", "HUT": "XLF",
    "WULF": "XLF", "BITF": "XLF", "BTBT": "XLF", "CLSK": "XLF",

    # Healthcare & Biotech → XLV
    "JNJ": "XLV", "UNH": "XLV", "PFE": "XLV", "LLY": "XLV",
    "ABBV": "XLV", "TMO": "XLV", "MDT": "XLV", "ABT": "XLV",
    "CVS": "XLV", "CI": "XLV", "HUM": "XLV", "MRNA": "XLV",
    "BNTX": "XLV", "REGN": "XLV", "VRTX": "XLV",

    # Energy → XLE
    "XOM": "XLE", "CVX": "XLE", "COP": "XLE", "EOG": "XLE",
    "SLB": "XLE", "DVN": "XLE", "OXY": "XLE",

    # Consumer Discretionary → XLY
    "AMZN": "XLY", "TSLA": "XLY", "HD": "XLY", "MCD": "XLY",
    "NKE": "XLY", "SBUX": "XLY", "LOW": "XLY", "TJX": "XLY",
    "BKNG": "XLY", "EXPE": "XLY", "GM": "XLY", "F": "XLY",
    "LULU": "XLY", "CMG": "XLY", "DASH": "XLY", "ABNB": "XLY",

    # Communication Services → XLC
    "GOOGL": "XLC", "GOOG": "XLC", "META": "XLC", "NFLX": "XLC",
    "DIS": "XLC", "SNAP": "XLC", "PINS": "XLC", "RBLX": "XLC",

    # Industrials & Mobility → XLI
    "GE": "XLI", "HON": "XLI", "CAT": "XLI", "DE": "XLI",
    "BA": "XLI", "RTX": "XLI", "LMT": "XLI", "FDX": "XLI",
    "UPS": "XLI", "UBER": "XLI", "LYFT": "XLI", "AAL": "XLI",
    "DAL": "XLI", "UAL": "XLI", "LUV": "XLI",

    # Materials → XLB
    "FCX": "XLB", "NEM": "XLB", "DOW": "XLB", "LIN": "XLB",
}


def get_sector_etf(symbol: str) -> str | None:
    """Return the representative sector ETF for a given stock ticker.

    Returns None if no mapping exists (sector filter will be skipped).
    """
    sym = symbol.upper()
    return TICKER_SECTOR_ETF.get(sym) or SECTOR_ETF_MAP.get(sym)
# =============================================================================
