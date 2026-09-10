from app.strategies.base import create_strategies

all_strats = ["momentum", "orb", "news_breakout", "rsi_reversion", "reversal", "relative_strength", "bb_squeeze", "gap_and_go", "trend_pullback"]
strategies = {s: {"enabled": False} for s in all_strats}
strategies["momentum"] = {"enabled": True, "params": {"atr_stop_mult": 1.5, "reward_risk": 2.0}}

instances = create_strategies(strategies)
for inst in instances:
    print(f"{inst.name}: {inst.enabled}")
