import sys
sys.path.insert(0, "backend")
from app.strategies.base import REGISTRY

print(f"Total strategies registered: {len(REGISTRY)}\n")
for name, cls in REGISTRY.items():
    print(f"Strategy: {name}")
    print(f"  Description: {cls.description}")
    print(f"  Enabled by default: {getattr(cls, 'enabled_by_default', True)}")
    print(f"  Is breakout: {getattr(cls, 'is_breakout', False)}")
    print(f"  Default params: {getattr(cls, 'default_params', {})}")
    print(f"  Regime weights: {cls.regime_weights}")
    print()
