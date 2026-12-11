"""Learning expectancy engine (DB-forensic upgrade, 2026-12-11).

The bot does not get strangled by static bans. Instead it *learns* where
its edge actually is -- by strategy x direction x entry-time bucket x
weekday, plus a symbol overlay -- and allocates risk accordingly:

- Each bucket keeps exponentially-decayed outcome statistics in R units.
- A Bayesian prior (seeded from the Jul-Dec 2026 DB forensic: ORB longs
  -$15,332, Mondays -$17,051, Fridays +$10,136, 10-11 ET shorts strong /
  longs weak, midday shorts fine) shrinks early estimates; as real trades
  accumulate, observed expectancy dominates the prior.
- Decay means old evidence fades: a bucket that was toxic can recover its
  size as it proves itself, and a hot bucket that cools gets trimmed.
  No permanent bans, no hard caps on opportunity flow -- just sizing.
- Hierarchical fallback: specific bucket -> strategy/direction -> global,
  each shrunk toward its parent, so sparse buckets stay sane.

Multiplier mapping: posterior mean R of +0.25R/trade maps to ~1.35x size,
-0.25R to ~0.65x, clamped to [0.4, 1.6] by the caller composition.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, time
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

# Prior mean R per trade by (strategy, is_long), from DB forensic PF /
# expectancy. PF 0.58 (ORB long) ~ -0.30R; PF 2.13 (vwap long) ~ +0.30R.
STRATEGY_PRIOR_R: dict[tuple[str, bool], float] = {
    ("orb", True): -0.20, ("orb", False): 0.05,  # acceptance-gated; Run3/4 PF 1.05/1.45
    ("news_breakout", True): 0.15, ("news_breakout", False): 0.10,
    ("momentum", True): 0.05, ("momentum", False): 0.10,
    ("vwap_reversion", True): 0.30, ("vwap_reversion", False): -0.15,
    ("gap_and_go", True): 0.08, ("gap_and_go", False): -0.05,
    ("bear_momentum", False): 0.0,
    ("pullback_rearm", True): 0.05, ("pullback_rearm", False): 0.05,
    ("rsi2_reversion", True): -0.25, ("rsi2_reversion", False): -0.15,
    ("trend_pullback", True): -0.20, ("trend_pullback", False): -0.20,
    ("relative_strength", True): -0.20, ("relative_strength", False): 0.10,
    ("bb_squeeze", True): 0.10, ("bb_squeeze", False): -0.25,
}
WEEKDAY_PRIOR_R = {0: -0.25, 1: -0.05, 2: -0.12, 3: 0.03, 4: 0.18}  # Mon..Fri
# (bucket, is_long) -> prior R. Buckets: open <10:00, morning 10-11,
# late_morning 11-11:30, midday 11:30-14, afternoon >=14.
TIME_PRIOR_R: dict[tuple[str, bool], float] = {
    ("open", True): -0.20, ("open", False): -0.20,
    ("morning", True): -0.20, ("morning", False): 0.15,
    ("late_morning", True): -0.10, ("late_morning", False): -0.05,
    ("midday", True): -0.05, ("midday", False): 0.08,
    ("afternoon", True): -0.05, ("afternoon", False): 0.0,
}
PRIOR_WEIGHT = 12.0       # pseudo-trades of prior evidence per bucket
DECAY_HALF_LIFE_DAYS = 30.0
R_TO_MULT = 1.8           # multiplier = 1 + R_TO_MULT * posterior_R


def time_bucket(t: time | None) -> str:
    if t is None:
        return "morning"
    if t < time(10, 0):
        return "open"
    if t < time(11, 0):
        return "morning"
    if t < time(11, 30):
        return "late_morning"
    if t < time(14, 0):
        return "midday"
    return "afternoon"


@dataclass
class _Bucket:
    n: float = 0.0          # decayed trade count
    sum_r: float = 0.0      # decayed sum of R
    last_ts: float = 0.0    # epoch seconds of last update

    def decay(self, now_ts: float) -> None:
        if self.last_ts and now_ts > self.last_ts:
            age_days = (now_ts - self.last_ts) / 86400.0
            f = math.pow(0.5, age_days / DECAY_HALF_LIFE_DAYS)
            self.n *= f
            self.sum_r *= f
        self.last_ts = max(self.last_ts, now_ts)


@dataclass
class ExpectancyTracker:
    """Online, decaying, prior-shrunk expectancy by context bucket."""

    buckets: dict[str, _Bucket] = field(default_factory=dict)
    # Pseudo-trades of prior evidence; tuned by the self-improvement loop
    # inside [5, 100] (drift -> weaker prior -> learn faster).
    prior_weight: float = PRIOR_WEIGHT

    def set_prior_weight(self, value: float) -> float:
        try:
            v = float(value)
        except (TypeError, ValueError):
            return self.prior_weight
        if not math.isfinite(v):  # NaN clamped to the 100 cap before
            return self.prior_weight
        self.prior_weight = max(5.0, min(100.0, v))
        return self.prior_weight

    # ---- keys ----
    @staticmethod
    def _keys(strategy: str, is_long: bool, bucket: str, weekday: int | None,
              symbol: str | None) -> list[tuple[str, float]]:
        """(key, prior_r) from most specific to global."""
        strat = (strategy or "manual").lower()
        d = "L" if is_long else "S"
        base = STRATEGY_PRIOR_R.get((strat, is_long), 0.0)
        wd = WEEKDAY_PRIOR_R.get(weekday, 0.0) if weekday is not None else 0.0
        tb = TIME_PRIOR_R.get((bucket, is_long), 0.0)
        keys = [
            (f"{strat}|{d}|{bucket}|{weekday}", base + wd + tb),
            (f"{strat}|{d}|{bucket}", base + tb),
            (f"{strat}|{d}", base),
            (f"all|{d}", 0.10 if not is_long else -0.10),
        ]
        if symbol:
            keys.insert(1, (f"sym|{symbol.upper()}|{d}", base))
        return keys

    def _prior_weight_for(self, key: str) -> float:
        # Static weekday/time offsets are context, not evidence: each
        # specific bucket used to carry the full 12 pseudo-trades, so
        # Thu/Fri + morning priors masked a losing strategy-direction
        # record for dozens of episodes. Specific buckets get a light
        # prior; strategy-direction (the decision-relevant record)
        # keeps the full prior weight.
        if key.count("|") == 3:
            return min(4.0, self.prior_weight)
        if key.count("|") == 2 or key.startswith("sym|"):
            return min(6.0, self.prior_weight)
        return self.prior_weight

    def _posterior_r(self, key: str, prior_r: float, now_ts: float) -> tuple[float, float]:
        b = self.buckets.get(key)
        if b is None:
            return prior_r, 0.0
        b.decay(now_ts)
        pw = self._prior_weight_for(key)
        post = (prior_r * pw + b.sum_r) / (pw + b.n)
        return post, b.n

    def multiplier(self, strategy: str, is_long: bool, now_et_time: time | None,
                   weekday: int | None = None, symbol: str | None = None,
                   now: datetime | None = None) -> float:
        """Risk multiplier from learned expectancy, ~[0.45, 1.55]."""
        if now is not None and now.tzinfo is None:
            now = now.replace(tzinfo=ET)  # naive = ET wall clock, not host-local
        now_ts = (now.timestamp() if now else datetime.now(ET).timestamp())
        if now is not None:  # derive missing weekday/time from `now`
            et_now = now.astimezone(ET)
            if weekday is None:
                weekday = et_now.weekday()
            if now_et_time is None:
                now_et_time = et_now.time()
        bucket = time_bucket(now_et_time)
        # Weighted blend: specific buckets count more as their n grows.
        # Weights are per key *kind*: indexing by position shifted every
        # weight when the symbol bucket was inserted at position 1.
        total_w, total = 0.0, 0.0
        for key, prior_r in self._keys(strategy, is_long, bucket, weekday, symbol):
            post, n = self._posterior_r(key, prior_r, now_ts)
            if key.startswith("sym|"):
                w = 0.10
            elif key.count("|") == 3:
                w = 0.30
            elif key.count("|") == 2:
                w = 0.15
            elif key.startswith("all|"):
                w = 0.10
            else:
                w = 0.35  # strategy-direction record dominates sizing
            # Confidence in a bucket grows with evidence vs its prior.
            w *= 0.5 + 0.5 * min(1.0, n / self._prior_weight_for(key))
            total_w += w
            total += w * post
        post_r = total / total_w if total_w else 0.0
        if not math.isfinite(post_r) or not math.isfinite(self.prior_weight):
            return 0.45  # corrupt state derisks to floor, never NaN/cap sizing
        return max(0.35, min(1.70, 1.0 + R_TO_MULT * post_r))

    def record(self, strategy: str, is_long: bool, r_multiple: float | None,
               entry_at: datetime | None = None, symbol: str | None = None,
               weight: float = 1.0, now: datetime | None = None,
               recorded_at: datetime | None = None, **kwargs) -> None:
        """Learn from a closed EPISODE (partials aggregated by caller).

        R clamped; NaN rejected (max/min would clamp it to +3R winner).
        Evidence timestamped at recorded_at/now (exit/replay clock);
        old evidence arrives already decayed.
        """
        # Shadow-outcome callers may pass entry_time/ts + symbol as kwargs.
        if entry_at is None:
            entry_at = kwargs.get("entry_time") or kwargs.get("ts") or kwargs.get("timestamp")
        if symbol is None:
            symbol = kwargs.get("symbol")
        try:
            w_in = float(weight)
            r_in = float(r_multiple) if r_multiple is not None else None
        except (TypeError, ValueError):
            return
        if r_in is None or not math.isfinite(r_in) or not math.isfinite(w_in) or w_in <= 0:
            return  # NaN weight previously poisoned every bucket it touched
        weight = min(w_in, 10.0)
        r = max(-2.0, min(5.0, float(r_multiple)))  # runner tail counts (5R+ episodes)
        if not math.isfinite(r):
            return
        ts = entry_at or now or datetime.now(ET)
        if isinstance(ts, str):
            try:
                ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            except ValueError:
                ts = now or datetime.now(ET)
        et = ts.astimezone(ET) if ts.tzinfo else ts.replace(tzinfo=ET)
        bucket = time_bucket(et.time())
        rec = recorded_at or now or datetime.now(ET)
        rec_ts = (rec if rec.tzinfo else rec.replace(tzinfo=ET)).timestamp()
        for key, _ in self._keys(strategy, is_long, bucket, et.weekday(), symbol):
            b = self.buckets.setdefault(key, _Bucket())
            if rec_ts >= b.last_ts:
                b.decay(rec_ts)
                w = float(weight)
            else:
                age_days = (b.last_ts - rec_ts) / 86400.0
                w = float(weight) * math.pow(0.5, age_days / DECAY_HALF_LIFE_DAYS)
            b.n += w
            b.sum_r += w * r

    # ---- persistence (rides along in risk_state setting) ----
    def to_state(self) -> dict:
        return {k: [round(b.n, 4), round(b.sum_r, 4), b.last_ts]
                for k, b in self.buckets.items() if b.n > 0.01}

    def load_state(self, state: dict | None) -> None:
        if not isinstance(state, dict):
            return
        now_ts = datetime.now(ET).timestamp()
        new_buckets: dict[str, _Bucket] = {}  # replace, never merge stale
        for k, v in state.items():
            try:
                n, sum_r, last_ts = float(v[0]), float(v[1]), float(v[2])
            except (TypeError, ValueError, IndexError, KeyError):
                continue
            if not all(math.isfinite(x) for x in (n, sum_r, last_ts)) or n < 0:
                continue  # corrupt persisted state must not poison sizing
            n = min(n, 500.0)
            sum_r = max(-2.0 * n, min(5.0 * n, sum_r))
            last_ts = min(max(last_ts, 0.0), now_ts)
            new_buckets[str(k)[:128]] = _Bucket(n=n, sum_r=sum_r, last_ts=last_ts)
        if len(new_buckets) > 2000:  # bound persisted-state growth
            keep = sorted(new_buckets.items(), key=lambda kv: kv[1].n, reverse=True)[:2000]
            new_buckets = dict(keep)
        self.buckets = new_buckets

    def summary(self, top: int = 10) -> list[dict]:
        """Human-readable bucket table for logs/UI."""
        now_ts = datetime.now(ET).timestamp()
        rows = []
        for k, b in self.buckets.items():
            b.decay(now_ts)
            if b.n >= 3:
                rows.append({"bucket": k, "n": round(b.n, 1),
                             "avg_r": round(b.sum_r / b.n, 3) if b.n else 0.0})
        return sorted(rows, key=lambda r: r["avg_r"], reverse=True)[:top]
