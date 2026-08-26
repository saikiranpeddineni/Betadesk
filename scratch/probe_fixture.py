import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np
import pandas as pd

from app.indicators.ta import enrich
from app.strategies.events import detect_event_and_facts


def frame(closes, volumes=None, start="2026-01-06 14:30"):
    closes = np.asarray(closes, dtype=float)
    opens = np.concatenate([[closes[0]], closes[:-1]])
    idx = pd.date_range(start=pd.Timestamp(start, tz="UTC"), periods=len(closes), freq="1min")
    return enrich(pd.DataFrame({
        "open": opens,
        "high": np.maximum(opens, closes) * 1.0004,
        "low": np.minimum(opens, closes) * 0.9996,
        "close": closes,
        "volume": volumes if volumes is not None else 60_000.0 * np.ones(len(closes)),
    }, index=idx))


for GROW in (1.06, 1.09, 1.12):
    for LIFT in (0.35, 0.5):
        rng = np.random.default_rng(11)
        n_pre = 45
        swing = np.sin(np.arange(n_pre) * 0.9) * 0.8
        pre = 100.0 + swing + rng.normal(0, 0.04, n_pre).cumsum() * 0.01
        or_high = float(np.maximum(pre[:-1], pre[1:])[:15].max() * 1.0004)
        lift = np.linspace(pre[-1], or_high + LIFT, 14)
        closes = np.concatenate([pre, lift[:-1], [lift[-1] + 0.15]])
        n = len(closes)
        volumes = np.concatenate([10_000.0 * GROW ** np.arange(n - 1) * rng.lognormal(0, 0.2, n - 1),
                                  [800_000.0]])
        df = frame(closes, volumes=volumes)
        event, facts = detect_event_and_facts("TEST", df)
        last = df.iloc[-1]
        atr = float(last["atr14"])
        ext = (float(last["close"]) - float(last["vwap"])) / atr if atr else 99
        ok = (event.value == "expansion" and facts.is_accepted
              and facts.distance_from_orb_pct > 0 and ext < 3.0)
        print(f"GROW={GROW} LIFT={LIFT} ev={event.value} acc={facts.is_accepted} "
              f"dORB={facts.distance_from_orb_pct:.3f} ext={ext:.2f} volz={facts.volume_z:.1f} {'OK' if ok else ''}")
