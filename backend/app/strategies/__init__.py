"""Strategy package -- importing it registers all built-in strategies."""

# Core Event-Driven Strategies
from app.strategies import orb  # EXPANSION
from app.strategies import reversal  # REVERSAL
from app.strategies import relative_strength  # RELATIVE LAG
from app.strategies import news_breakout  # SHOCK

from app.strategies.base import REGISTRY, Strategy, StrategyContext, create_strategies  # noqa: F401
from app.strategies.pipeline import SignalPipeline  # noqa: F401

# Restored strategies
from app.strategies import momentum
from app.strategies import rsi_reversion
from app.strategies import bb_squeeze
from app.strategies import gap_and_go
from app.strategies import trend_pullback
