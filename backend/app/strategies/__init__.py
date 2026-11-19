"""Strategy package -- importing it registers all built-in strategies."""

# Core Event-Driven Strategies
# Restored strategies
# =============================================================================
# [MODIFIED 2026-11-19]: Register PullbackRearm for Cross-Bot Parity with Alpha-Bot Master
# ORIGINAL INTENT: Registered standard built-in strategies (orb, reversal, bb_squeeze, etc.).
# REASON FOR CHANGE: Register pullback_rearm so the strategy engine can evaluate pullback
# continuations on high-volume movers and inverse ETFs (e.g. NVD +$560.08).
# SAFE ROLLBACK: Previous code preserved below as comments.
# -----------------------------------------------------------------------------
# [PREVIOUS CODE - PRESERVED]:
# from app.strategies import (
#     bb_squeeze,  # noqa: F401
#     gap_and_go,  # noqa: F401
#     momentum,  # noqa: F401
#     news_breakout,  # noqa: F401  SHOCK
#     orb,  # noqa: F401  EXPANSION
#     relative_strength,  # noqa: F401  RELATIVE LAG
#     reversal,  # noqa: F401  REVERSAL
#     rsi_reversion,  # noqa: F401
#     trend_pullback,  # noqa: F401
# )
# -----------------------------------------------------------------------------
# [NEW CODE]:
from app.strategies import (
    bb_squeeze,  # noqa: F401
    gap_and_go,  # noqa: F401
    momentum,  # noqa: F401
    news_breakout,  # noqa: F401  SHOCK
    orb,  # noqa: F401  EXPANSION
    pullback_rearm,  # noqa: F401  PULLBACK REARM CONTINUATION
    relative_strength,  # noqa: F401  RELATIVE LAG
    reversal,  # noqa: F401  REVERSAL
    rsi_reversion,  # noqa: F401
    trend_pullback,  # noqa: F401
)
# =============================================================================
from app.strategies.base import REGISTRY, Strategy, StrategyContext, create_strategies  # noqa: F401
from app.strategies.pipeline import SignalPipeline  # noqa: F401

# Experimental (disabled by default; enable via strategy config)
from app.strategies import bear_momentum  # noqa: F401
