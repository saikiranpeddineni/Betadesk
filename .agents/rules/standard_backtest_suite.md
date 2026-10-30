---
name: Standard Backtest Suite Protocol
description: Mandatory rules and specifications for running the standard 3 backtest benchmark suite (Run 4, Run 3, Run 1) using exact symbols, dates, and parameters from the historical peak records.
---

# Standard Backtest Suite Protocol (Mandatory)

Whenever the user asks to run the "standard backtests", "standard 3 backtests", "backtest suite", or evaluate system performance against historical benchmarks, the agent **MUST** follow this exact protocol.

---

## 1. The Standard 3 Benchmarks (Excluding 90-Day Run 2)

The 90-day backtest (Run 2) is **EXCLUDED** by default unless the user explicitly asks for it, because it takes 15+ minutes and is too heavy for rapid development loops.

The 3 active standard backtests are:

### **Run 4 (11 Symbols, 5 Days)**
- **Historical Benchmark ID**: `f414fcce3009424cae00336c6b0453e7`
- **Window**: `2026-10-12T15:22:35.676212Z` to `2026-10-17T15:22:35.676212Z`
- **Symbols (11)**: `['NBIS', 'AAOI', 'IREN', 'SKHY', 'CRWV', 'SNDK', 'MU', 'INTC', 'USAR', 'ORCL', 'AVGO']`
- **Benchmark Target**: Return **+6.46%** ($6,001.09) | 112 trades | Win Rate **57.1%** | Max DD **2.08%**
- **Risk Settings**: `risk_per_trade_pct = 1.5`, `max_dollar_risk = 300.0`, `enable_ticker_derisking = False`, `use_ml_gate = True` (`ml_confidence_threshold = 0.62`), `disable_scanner = True`

### **Run 3 (19 Symbols, 14 Days)**
- **Historical Benchmark ID**: `e94779b5c99c4e32bc3184ef2d7f40ae`
- **Window**: `2026-09-30T09:30:00-04:00` to `2026-10-14T16:00:00-04:00`
- **Symbols (19)**: `['U', 'PFE', 'ASTS', 'COHR', 'MSFT', 'NBIS', 'AAOI', 'VRTX', 'NVDA', 'ORCL', 'TSLA', 'AAPL', 'IONQ', 'MRK', 'META', 'DELL', 'GILD', 'SPY', 'AMGN']`
- **Benchmark Target**: Return **+7.82%** ($5,689.73) | 361 trades | Win Rate **57.6%** | Max DD **2.69%**
- **Risk Settings**: `risk_per_trade_pct = 1.5`, `max_dollar_risk = 300.0`, `enable_ticker_derisking = True`, `use_ml_gate = True` (`ml_confidence_threshold = 0.62`), `disable_scanner = True`

### **Run 1 (22 Symbols, 14 Days)**
- **Historical Benchmark ID**: `d82107a29cd641bf8954498923165598`
- **Window**: `2026-09-30T09:30:00Z` to `2026-10-14T16:00:00Z`
- **Symbols (22)**: `['MU', 'INTC', 'AVGO', 'AMAT', 'MRVL', 'LRCX', 'AMZN', 'GOOGL', 'NFLX', 'ORCL', 'ADBE', 'PLTR', 'MSTR', 'NOW', 'SHOP', 'CRM', 'RKLB', 'IONQ', 'SOFI', 'UBER', 'HOOD', 'RIOT']`
- **Benchmark Target**: Return **-0.37%** (-$22.03) | 435 trades | Win Rate **54.5%** | Max DD **3.86%**
- **Risk Settings**: `risk_per_trade_pct = 0.75`, `max_dollar_risk = 300.0`, `enable_ticker_derisking = False`, `use_ml_gate = True` (`ml_confidence_threshold = 0.62`), `disable_scanner = True`

---

## 2. Standard Execution Command

To execute the standard 3 backtests with 100% exact historical parameters and save results to SQLite:
```powershell
.venv\Scripts\python scripts/run_standard_3_backtests.py
```

### Execution Rules:
1. **Never alter the symbols or date ranges**: Exact historical alignment is mandatory for valid comparison against peak records.
2. **Offline Data Mode**: Use `data/bars_cache.db` with `dm.offline = True` for instant replay without Alpaca API throttling.
3. **Database Logging**: All 3 runs are automatically saved to `data/alphadesk.db` under `backtest_runs` so they render in the AlphaDesk UI.
4. **Output Summary**: Results and delta comparisons are output in a standardized Markdown comparison table and dumped to `scratch/standard_3_backtests_results.json`.
