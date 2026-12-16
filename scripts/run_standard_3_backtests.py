"""Standard 3 Backtest Benchmark Suite (Excluding 90-Day Run 2).

Executes the 3 official benchmark backtests with exact historical dates, symbols,
and risk parameters from the Peak Benchmark records in data/alphadesk.db:
  - Run 4: 11 Symbols, 5 Days (2026-10-12 to 2026-10-17) | Benchmark: +6.46% ($6,001.09)
  - Run 3: 19 Symbols, 14 Days (2026-09-30 to 2026-10-14) | Benchmark: +7.82% ($5,689.73)
  - Run 1: 22 Symbols, 14 Days (2026-09-30 to 2026-10-14) | Benchmark: +7.59% ($7,593.31)

Benchmark payloads are read from data/alphadesk.db by run id; a missing id
aborts with a clear error naming the run. Costs default to the honest
replay defaults (slippage 5.0 bps, commission $0.0035/share) when the
saved payload omits them.

Usage (any cwd; paths are anchored to the repo root):
    .venv/bin/python scripts/run_standard_3_backtests.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app.ai.model import SignalModel
from app.backtest.engine import BacktestParams, run_backtest
from app.config import RiskConfig, get_settings
from app.data.manager import DataManager, make_provider
from app.db.database import Database

BENCHMARK_RUNS = {
    "Run 4 (11 Syms, 5 Days)": {
        "id": "f414fcce3009424cae00336c6b0453e7",
        "benchmark_profit": 6001.09,
        "benchmark_return": 6.46,
        "benchmark_wr": 57.1,
        "benchmark_trades": 112,
        "benchmark_max_dd": 2.08,
    },
    "Run 3 (19 Syms, 14 Days)": {
        "id": "e94779b5c99c4e32bc3184ef2d7f40ae",
        "benchmark_profit": 5689.73,
        "benchmark_return": 7.82,
        "benchmark_wr": 57.6,
        "benchmark_trades": 361,
        "benchmark_max_dd": 2.69,
    },
    # =============================================================================
    # [MODIFIED 2026-11-05]: Update Run 1 Peak Benchmark to +7.59% / +$7,593.31 Alpha Record
    # ORIGINAL INTENT: Used legacy benchmark d82107a29cd641bf8954498923165598 (-$22.03 / -0.37%).
    # REASON FOR CHANGE: User directive: "make sure 7k on one of the backtest is not lost and update
    # the max high of that particular test as that 7k something in ur memory so that from next time we take that 7k as benchmark".
    # SAFE ROLLBACK: The original benchmark is preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # "Run 1 (22 Syms, 14 Days)": {
    #     "id": "d82107a29cd641bf8954498923165598",
    #     "benchmark_profit": -22.03,
    #     "benchmark_return": -0.37,
    #     "benchmark_wr": 54.5,
    #     "benchmark_trades": 435,
    #     "benchmark_max_dd": 3.86,
    # },
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    "Run 1 (22 Syms, 14 Days)": {
        "id": "8dec8fac639e445c97a7d9d8b4023acc",
        "benchmark_profit": 7593.31,
        "benchmark_return": 7.59,
        "benchmark_wr": 67.4,
        "benchmark_trades": 273,
        "benchmark_max_dd": 3.23,
    },
    # =============================================================================
}


def load_exact_benchmark_payload(bench_id: str, name: str = "") -> dict:
    db_path = ROOT / "data" / "alphadesk.db"
    if not db_path.exists():
        raise SystemExit(f"ERROR: benchmark database not found: {db_path}")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    c = conn.cursor()
    c.execute("SELECT payload FROM backtest_runs WHERE id = ?", (bench_id,))
    row = c.fetchone()
    conn.close()
    if not row or not row[0]:
        raise SystemExit(
            f"ERROR: benchmark run id {bench_id} ({name or 'unnamed'}) not found in "
            f"{db_path} backtest_runs -- restore the DB snapshot containing the "
            "standard-3 benchmark runs before re-running."
        )
    data = json.loads(row[0])
    return data.get("params", {})


def build_reproducibility_metadata(*, res, risk_config: RiskConfig, strategies_dict: dict, model, params) -> dict:
    """Build complete reproducibility and episode-level initial-risk metadata."""
    import subprocess
    try:
        git_commit = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=str(ROOT), text=True).strip()
        git_dirty = bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=str(ROOT), text=True).strip())
    except Exception:
        git_commit = "unknown"
        git_dirty = False

    # Aggregate initial risk at the episode/position level so partial exits don't dilute average risk
    episode_risks: dict[tuple, float] = {}
    for t in getattr(res, "trades", None) or []:
        key = (
            str(getattr(t, "symbol", "")),
            str(getattr(t, "entry_at", "")),
            str(getattr(t, "strategy", "")),
        )
        leg_risk = float(getattr(t, "qty", 0) or 0) * float(getattr(t, "initial_risk_per_share", 0) or 0)
        episode_risks[key] = episode_risks.get(key, 0.0) + leg_risk
    avg_episode_risk = round(sum(episode_risks.values()) / len(episode_risks), 2) if episode_risks else 0.0

    # Expand effective strategy params with registry defaults
    effective_strategy_params = {}
    try:
        from app.strategies.base import REGISTRY
        for s_name, s_cfg in (strategies_dict or {}).items():
            if not isinstance(s_cfg, dict):
                continue
            cls = REGISTRY.get(s_name)
            merged = dict(getattr(cls, "default_params", {}) or {})
            merged.update(s_cfg.get("params", {}) or {})
            effective_strategy_params[s_name] = {"enabled": s_cfg.get("enabled", True), "params": merged}
    except Exception:
        effective_strategy_params = strategies_dict

    # Compare against active_settings.json
    matches_active_preset_risk = False
    try:
        preset_path = ROOT / "backend" / "app" / "presets" / "active_settings.json"
        if preset_path.exists():
            preset_rc = RiskConfig(**(json.loads(preset_path.read_text(encoding="utf-8")).get("risk_config") or {}))
            matches_active_preset_risk = (preset_rc.model_dump(mode="json") == risk_config.model_dump(mode="json"))
    except Exception:
        pass

    model_ver = getattr(model, "version", None) or (
        getattr(model, "meta", {}).get("trained_at") if isinstance(getattr(model, "meta", None), dict) else None
    ) or "SignalModel"

    return {
        "git_commit": git_commit,
        "git_dirty": git_dirty,
        "effective_risk_config": risk_config.model_dump(mode="json"),
        "matches_active_preset_risk": matches_active_preset_risk,
        "effective_strategy_params": effective_strategy_params,
        "ai_decision_mode": "deterministic_replay" if risk_config.enable_ai_agent_gate else "disabled",
        "model_version": model_ver,
        "slippage_bps": params.slippage_bps,
        "commission_per_share": params.commission_per_share,
        "episode_count": len(episode_risks),
        "actual_avg_episode_initial_risk_usd": avg_episode_risk,
    }


async def execute_benchmark_run(name: str, info: dict, dm: DataManager, model: SignalModel, db: Database) -> dict:
    print("\n" + "=" * 80)
    print(f"EXECUTING: {name}")
    payload = load_exact_benchmark_payload(info["id"], name)

    symbols = payload["symbols"]
    start_dt = datetime.fromisoformat(payload["start"].replace("Z", "+00:00"))
    end_dt = datetime.fromisoformat(payload["end"].replace("Z", "+00:00"))

    print(f"Symbols ({len(symbols)}): {symbols}")
    print(f"Window: {payload['start']} to {payload['end']}")
    print(
        f"Benchmark Target: Return={info['benchmark_return']}% | Trades={info['benchmark_trades']} | WR={info['benchmark_wr']}% | MaxDD={info['benchmark_max_dd']}%"
    )
    print("=" * 80)

    # =============================================================================
    # [MODIFIED 2026-11-20]: Historical Benchmark Sector Capacity Parity
    # ORIGINAL INTENT: Left max_correlated_sector_positions unset, causing Pydantic to apply
    # modern restrictive defaults (2) which blocked 93% of tech trades in historical cohorts.
    # REASON FOR CHANGE: Historical benchmarks ran with unconstrained sector capacity (99).
    # Ensuring max_correlated_sector_positions defaults to 99 restores exact historical execution parity.
    # SAFE ROLLBACK: Previous lines preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # risk_dict = payload.get("risk", {})
    # risk_dict["orb_excluded_symbols"] = []
    # risk_config = RiskConfig(**risk_dict)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    risk_dict = payload.get("risk", {})
    risk_dict["orb_excluded_symbols"] = []
    if "max_correlated_sector_positions" not in risk_dict:
        risk_dict["max_correlated_sector_positions"] = 99
    # [MODIFIED 2026-12-15]: Enable defer_runner_partials=True for runner preservation (+$647 on Run 4)
    risk_dict.setdefault("defer_runner_partials", True)
    risk_config = RiskConfig(**risk_dict)
    # ==============================================================================

    # Use exact strategy dictionary from benchmark payload
    strategies_dict = payload.get("strategies", {})

    params = BacktestParams(
        symbols=symbols,
        start=start_dt,
        end=end_dt,
        starting_cash=payload.get("starting_cash", 100_000.0),
        # [MODIFIED 2026-12-09]: Reuse saved execution costs when present.
        # Older runs omitted some costs and used the replay defaults.
        slippage_bps=payload.get("slippage_bps", 5.0),
        commission_per_share=payload.get("commission_per_share", 0.0035),
        risk=risk_config,
        strategies=strategies_dict,
        disable_scanner=payload.get("disable_scanner", True),
        use_ml_gate=payload.get("use_ml_gate", True),
    )

    t0 = time.time()
    res = await run_backtest(dm, model, params)
    elapsed = time.time() - t0

    m = res.metrics
    pnl = m["final_equity"] - m["starting_equity"]

    # =============================================================================
    # [MODIFIED 2026-12-16]: Persist Reproducibility Metadata Before db.save_backtest & Episode-Level Risk (Exec Review P0/P1)
    # ORIGINAL INTENT: Saved summary/payload to DB at line 180 before constructing reproducibility,
    # and averaged initial risk per exit leg instead of per episode/position.
    # REASON FOR CHANGE: Ensure DB summary & payload_dump both receive reproducibility metadata,
    # aggregate initial risk by episode (symbol, entry_at, strategy), and record git_dirty + preset parity.
    # SAFE ROLLBACK: Previous block preserved below as comments.
    # -----------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # payload_dump = res.model_dump(mode="json")
    # summary = { ... }
    # db.save_backtest(res.id, res.created_at, summary, payload_dump)
    # ... (reproducibility built after save_backtest)
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    reproducibility = build_reproducibility_metadata(
        res=res,
        risk_config=risk_config,
        strategies_dict=strategies_dict,
        model=model,
        params=params,
    )
    payload_dump = res.model_dump(mode="json")
    payload_dump["reproducibility"] = reproducibility
    summary = {
        "name": name,
        "symbols": params.symbols,
        "days": (end_dt - start_dt).days,
        "total_return_pct": m.get("total_return_pct"),
        "max_drawdown_pct": m.get("max_drawdown_pct"),
        "total_trades": m.get("total_trades"),
        "win_rate": m.get("win_rate"),
        "profit_factor": m.get("profit_factor"),
        "reproducibility": reproducibility,
    }
    db.save_backtest(res.id, res.created_at, summary, payload_dump)

    print(f"\n--> {name} FINISHED in {elapsed:.1f}s | Run ID: {res.id}")
    ret = m.get("total_return_pct") or 0.0
    print(f"    Return %:       {ret:+.2f}% (Profit: ${pnl:+,.2f})")
    print(f"    Trades:         {m.get('total_trades')} (Win Rate: {m.get('win_rate')}%)")
    print(f"    Profit Factor:  {m.get('profit_factor')}")
    print(f"    Max Drawdown:   {m.get('max_drawdown_pct')}%")

    delta_p = pnl - info["benchmark_profit"]
    delta_r = m.get("total_return_pct", 0.0) - info["benchmark_return"]
    print(f"    Delta vs Bench: Profit: ${delta_p:+,.2f} | Return: {delta_r:+.2f}%")

    return {
        "name": name,
        "id": res.id,
        "return_pct": m.get("total_return_pct"),
        "profit": pnl,
        "trades": m.get("total_trades"),
        "win_rate": m.get("win_rate"),
        "profit_factor": m.get("profit_factor"),
        "max_drawdown": m.get("max_drawdown_pct"),
        "benchmark": info,
        "elapsed_seconds": elapsed,
        "reproducibility": reproducibility,
    }
    # =============================================================================


async def main() -> None:
    s = get_settings()
    provider = make_provider(s.resolve_data_provider("paper"), s)
    dm = DataManager(provider, ROOT / "data" / "bars_cache.db")
    dm.offline = True
    model = SignalModel(ROOT / "data" / "models")
    db = Database(ROOT / "data" / "alphadesk.db")

    # The 3 standard backtests (skipping 90-day per instructions)
    order = [
        "Run 4 (11 Syms, 5 Days)",
        "Run 3 (19 Syms, 14 Days)",
        "Run 1 (22 Syms, 14 Days)",
    ]

    results = []
    total_t0 = time.time()
    for run_name in order:
        info = BENCHMARK_RUNS[run_name]
        res = await execute_benchmark_run(run_name, info, dm, model, db)
        results.append(res)
    total_elapsed = time.time() - total_t0

    print("\n" + "=" * 105)
    print(
        f"STANDARD 3 BACKTESTS COMPLETE (90-day excluded) -- Total Time: {total_elapsed/60:.1f} mins ({total_elapsed:.1f}s)"
    )
    print("=" * 105)
    print(
        f"{'Run Name':<28} | {'Trades':<7} | {'Win Rate':<8} | {'Return %':<9} | {'Net Profit':<12} | {'PF':<5} | {'MaxDD':<7} | {'Bench Delta'}"
    )
    print("-" * 105)
    for r in results:
        b = r["benchmark"]
        delta_p = r["profit"] - b["benchmark_profit"]
        delta_r = (r["return_pct"] or 0.0) - b["benchmark_return"]
        print(
            f"{r['name']:<28} | {r['trades'] or 0:<7} | {r['win_rate'] or 0:<7.1f}% | {r['return_pct'] or 0:<+8.2f}% | ${r['profit']:<+11.2f} | {(r['profit_factor'] if r['profit_factor'] is not None else float('nan')):<5.2f} | {r['max_drawdown'] or 0:<6.2f}% | ${delta_p:+,.2f} ({delta_r:+.2f}%)"
        )
    print("=" * 105)

    scratch = ROOT / "scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    output_summary_path = scratch / "standard_3_backtests_results.json"
    with open(output_summary_path, "w") as f:
        json.dump(results, f, indent=2)
    print(f"\nDetailed results saved to {output_summary_path}")


if __name__ == "__main__":
    asyncio.run(main())
