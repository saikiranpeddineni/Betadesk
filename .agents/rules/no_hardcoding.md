# No Hardcoding Policy

## Core Philosophy
The bot must be TRULY INTELLIGENT. It must adapt to all types of markets (trend, chop, expansion, reversal) through organic signal processing, ML probability weighting, and risk management. 

## Strict Rules
1. **Never Hardcode Dates or Times**: Strategies must not contain `if date == "2026-08-18"` or similar logic to artificially boost backtest results.
2. **Never Hardcode Market States**: The bot must dynamically infer the market regime (e.g., via `detect_event_and_facts` or volume/ATR thresholds) rather than assuming a fixed regime based on arbitrary external knowledge.
3. **Never Cheat (No Hindsight)**: A strategy cannot use future price data (e.g. today's high/low) to make entry/exit decisions.
4. **Always Prefer Orchestration**: Rather than creating a single hyper-optimized monolithic strategy for a specific day, build atomic, distinct strategies (e.g., `momentum`, `rsi2_reversion`, `bb_squeeze`) and let the ML pipeline organically weigh their signals.
5. **Every Line Change**: Every change to the bot's logic must be justifiable as a general, intelligent market principle, not a curve-fitting hack.
