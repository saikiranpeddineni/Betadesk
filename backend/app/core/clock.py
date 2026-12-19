"""U.S. equity market clock (America/New_York sessions).

In demo mode the market is always open so the platform is explorable at any
hour. Holiday handling covers fixed-date NYSE holidays; for weekends and
after-hours the clock is exact.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

# =============================================================================
# [MODIFIED 2026-10-07]: Extended Market Hours & Premarket Support
# ORIGINAL INTENT: MARKET_OPEN was fixed at 09:30 ET; any time before 09:30 was considered closed.
# REASON FOR CHANGE: Support premarket analysis and optional premarket trade execution
# across 04:00 ET to 09:30 ET.
# SAFE ROLLBACK: Original constants and methods preserved below.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# MARKET_OPEN = time(9, 30)
# MARKET_CLOSE = time(16, 0)
# def is_open(self, dt: datetime | None = None) -> bool:
#     if self.always_open:
#         return True
#     et = self.to_et(dt or self.now_utc())
#     if not self.is_trading_day(et.date()):
#         return False
#     return MARKET_OPEN <= et.time() < MARKET_CLOSE
# def in_entry_window(self, no_entry_minutes_before_close: int, dt: datetime | None = None) -> bool:
#     if not self.is_open(dt):
#         return False
#     if self.always_open:
#         return True
#     return self.minutes_to_close(dt) > no_entry_minutes_before_close
# -----------------------------------------------------------------------------
# [NEW CODE]:
PREMARKET_OPEN = time(4, 0)
MARKET_OPEN = time(9, 30)
MARKET_CLOSE = time(16, 0)

# NYSE calendar, computed (no dependency): fixed-date holidays with
# weekend observance, floating Mondays/Thursday, and Good Friday via
# the Gregorian computus. Early closes (13:00 ET): Jul 3, the day after
# Thanksgiving, and Dec 24 -- each only when it is a trading day and not
# itself the observed full holiday (e.g. Jul 3 is a full holiday when
# Jul 4 falls on Saturday; Dec 24 is when Dec 25 falls on Saturday).
EARLY_CLOSE = time(13, 0)
_FIXED_HOLIDAYS: set[tuple[int, int]] = {
    (1, 1),    # New Year's Day
    (6, 19),   # Juneteenth
    (7, 4),    # Independence Day
    (12, 25),  # Christmas
}


def _observed(d: date) -> date:
    """Weekend observance: Sat -> preceding Fri, Sun -> following Mon."""
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _good_friday(year: int) -> date:
    """Anonymous Gregorian computus for Easter Sunday, minus 2 days."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    ell = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * ell) // 451
    month = (h + ell - 7 * m + 114) // 31
    day = (h + ell - 7 * m + 114) % 31 + 1
    return date(year, month, day) - timedelta(days=2)


def nyse_holidays(year: int) -> set[date]:
    """Full-day NYSE closures whose observed date falls in `year`.

    Adjacent years are included because observance can cross the year
    boundary (Jan 1 on Saturday is observed Fri Dec 31 of the prior year).
    """
    out: set[date] = set()
    for y in (year - 1, year, year + 1):
        for month, day in _FIXED_HOLIDAYS:
            obs = _observed(date(y, month, day))
            if obs.year == year:
                out.add(obs)
        floating = (
            _nth_weekday(y, 1, 0, 3),    # MLK Day: 3rd Mon Jan
            _nth_weekday(y, 2, 0, 3),    # Presidents Day: 3rd Mon Feb
            _good_friday(y),
            _last_weekday(y, 5, 0),      # Memorial Day: last Mon May
            _nth_weekday(y, 9, 0, 1),    # Labor Day: 1st Mon Sep
            _nth_weekday(y, 11, 3, 4),   # Thanksgiving: 4th Thu Nov
        )
        out.update(d for d in floating if d.year == year)
    return out


def nyse_early_close(d: date) -> bool:
    """13:00 ET early close: Jul 3 / day after Thanksgiving / Dec 24,
    when that date is a trading day (not weekend, not a full holiday)."""
    if d.weekday() >= 5 or d in nyse_holidays(d.year):
        return False
    if (d.month, d.day) in ((7, 3), (12, 24)):
        return True
    return d == _nth_weekday(d.year, 11, 3, 4) + timedelta(days=1)


# =============================================================================
# [MODIFIED 2026-12-19]: Shared Early-Close-Aware EOD Helper for Engine & Strategies
# ORIGINAL INTENT: Strategies and engine.py:3370 hardcoded time(15, 55), missing
# NYSE 13:00 ET early-close sessions (e.g. Black Friday 2026-11-27 when META carried
# $21,535 overnight). MarketClock already computed EARLY_CLOSE properly.
# REASON FOR CHANGE: Provide one canonical helper returning True at 15:55 on regular
# sessions and 12:55 on early-close sessions (given minutes_before_close=5).
# SAFE ROLLBACK: Callers can revert to time(15, 55); helper itself is additive.
# -----------------------------------------------------------------------------
# [NEW CODE]:
def eod_exit_time(d: date, minutes_before_close: int = 5) -> time:
    """Return ET wall-clock EOD exit time for trading date `d`."""
    close_t = EARLY_CLOSE if nyse_early_close(d) else MARKET_CLOSE
    close_dt = datetime(d.year, d.month, d.day, close_t.hour, close_t.minute, tzinfo=ET)
    return (close_dt - timedelta(minutes=max(0, int(minutes_before_close)))).time()


def is_eod_bar(ts: datetime, minutes_before_close: int = 5) -> bool:
    """True when bar/clock timestamp `ts` is at or past the session's EOD exit time."""
    if ts is None:
        return False
    dt = ts if getattr(ts, "tzinfo", None) is not None else ts.replace(tzinfo=UTC)
    et = dt.astimezone(ET)
    return et.time() >= eod_exit_time(et.date(), minutes_before_close=minutes_before_close)
# =============================================================================


class MarketClock:
    def __init__(self, always_open: bool = False) -> None:
        self.always_open = always_open

    @staticmethod
    def now_utc() -> datetime:
        return datetime.now(UTC)

    @staticmethod
    def to_et(dt: datetime) -> datetime:
        return dt.astimezone(ET)

    def is_trading_day(self, d: date) -> bool:
        if d.weekday() >= 5:
            return False
        return d not in nyse_holidays(d.year)

    def close_time(self, d: date) -> time:
        return EARLY_CLOSE if nyse_early_close(d) else MARKET_CLOSE

    def is_premarket(self, dt: datetime | None = None) -> bool:
        """True when current time is within US premarket (04:00 - 09:30 ET)."""
        if self.always_open:
            return False
        et = self.to_et(dt or self.now_utc())
        if not self.is_trading_day(et.date()):
            return False
        return PREMARKET_OPEN <= et.time() < MARKET_OPEN

    def is_open(self, dt: datetime | None = None, allow_premarket: bool = False) -> bool:
        if self.always_open:
            return True
        et = self.to_et(dt or self.now_utc())
        if not self.is_trading_day(et.date()):
            return False
        earliest = PREMARKET_OPEN if allow_premarket else MARKET_OPEN
        return earliest <= et.time() < self.close_time(et.date())

    def session_close(self, dt: datetime | None = None) -> datetime:
        et = self.to_et(dt or self.now_utc())
        close = self.close_time(et.date())
        return et.replace(hour=close.hour, minute=close.minute, second=0, microsecond=0)

    def minutes_to_close(self, dt: datetime | None = None) -> float:
        """Minutes until today's close; large sentinel when always_open."""
        if self.always_open:
            return 390.0
        et = self.to_et(dt or self.now_utc())
        delta = self.session_close(et) - et
        return delta.total_seconds() / 60.0

    def in_entry_window(
        self,
        no_entry_minutes_before_close: int,
        dt: datetime | None = None,
        allow_premarket: bool = False,
    ) -> bool:
        """True when new positions may still be opened."""
        if not self.is_open(dt, allow_premarket=allow_premarket):
            return False
        if self.always_open:
            return True
        return self.minutes_to_close(dt) > no_entry_minutes_before_close

    def in_flatten_window(self, flatten_minutes_before_close: int, dt: datetime | None = None) -> bool:
        """True when all positions must be closed for the day."""
        if self.always_open:
            return False
        if flatten_minutes_before_close <= 0:
            return False
        et = self.to_et(dt or self.now_utc())
        if not self.is_trading_day(et.date()):
            return False
        # Overdue flatten stays due after the close: a tick stalled past
        # 16:00 (sequential Gemini/scanner work) previously missed the
        # window forever and carried the position overnight. The engine
        # marks the session flattened only once verified flat, and entry
        # gates reject on market-closed regardless.
        return self.minutes_to_close(dt) <= flatten_minutes_before_close

    def next_open(self, dt: datetime | None = None) -> datetime:
        et = self.to_et(dt or self.now_utc())
        candidate = et.replace(hour=MARKET_OPEN.hour, minute=MARKET_OPEN.minute, second=0, microsecond=0)
        if et.time() >= MARKET_OPEN or not self.is_trading_day(et.date()):
            candidate += timedelta(days=1)
        while not self.is_trading_day(candidate.date()):
            candidate += timedelta(days=1)
        return candidate

    def session_date(self, dt: datetime | None = None) -> date:
        return self.to_et(dt or self.now_utc()).date()

    def status(self, dt: datetime | None = None) -> dict:
        dt = dt or self.now_utc()
        open_now = self.is_open(dt)
        is_pm = self.is_premarket(dt)
        return {
            "is_open": open_now,
            "is_premarket": is_pm,
            "session_date": self.session_date(dt).isoformat(),
            "minutes_to_close": round(self.minutes_to_close(dt), 1) if open_now else None,
            "next_open": None if open_now else self.next_open(dt).isoformat(),
            "always_open": self.always_open,
        }
# =============================================================================
