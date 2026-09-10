import sys
sys.path.insert(0, 'backend')
import importlib
import pkgutil
import app.strategies
from app.strategies.base import REGISTRY

# Import all strategy modules so they register
for _, module_name, _ in pkgutil.iter_modules(app.strategies.__path__):
    importlib.import_module(f"app.strategies.{module_name}")

print(f"{'Strategy Name':<20} | {'Class':<18} | {'Breakout?':<10} | {'ML Thresh':<10} | {'Enabled'}")
print("-" * 75)
for name, cls in sorted(REGISTRY.items()):
    is_bo = getattr(cls, 'is_breakout', False)
    ml_th = getattr(cls, 'ml_threshold', 0.0)
    enabled = getattr(cls, 'enabled_by_default', True)
    print(f"{name:<20} | {cls.__name__:<18} | {str(is_bo):<10} | {ml_th:<10} | {enabled}")
    print("   Regime weights:", cls.regime_weights)
    print("   Default params:", getattr(cls, 'default_params', {}))
    print()
