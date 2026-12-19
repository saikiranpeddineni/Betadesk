"""Performance metrics.

Computed from an equity curve and a trade list; used for both backtest
results and live-session reporting. Ratios annualize from daily resampled
returns; with under two sessions of data the ratios are omitted rather than
reported on noise.
"""

from __future__ import annotations

import math
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from app.core.domain import TradeRecord

TRADING_DAYS = 252


def _equity_series(curve: list[tuple[datetime, float]]) -> pd.Series:
    if not curve:
        return pd.Series(dtype=float)
    ts, eq = zip(*curve, strict=True)
    return pd.Series(eq, index=pd.to_datetime(ts, utc=True), dtype=float).sort_index()


def max_drawdown_pct(equity: pd.Series) -> float:
    if equity.empty:
        return 0.0
    running_max = equity.cummax()
    # Guard equity <= 0: dividing by a non-positive running max flips the
    # sign / yields inf. Wiping out to <= 0 from a positive peak is a 100%
    # drawdown; a curve that never was positive has no meaningful DD.
    if bool((running_max > 0).any()) and bool((equity <= 0).any()):
        first_positive = running_max > 0
        if bool((equity[first_positive] <= 0).any()):
            return 100.0
    valid = running_max > 0
    if not bool(valid.any()):
        return 0.0
    dd = (equity[valid] - running_max[valid]) / running_max[valid]
    return float(min(100.0, -dd.min() * 100.0))


def compute_metrics(
    curve: list[tuple[datetime, float]],
    trades: list[TradeRecord],
    starting_equity: float,
) -> dict:
    equity = _equity_series(curve)
    final_equity = float(equity.iloc[-1]) if not equity.empty else starting_equity
    total_return_pct = (final_equity / starting_equity - 1.0) * 100.0 if starting_equity else 0.0

    sharpe = sortino = cagr_pct = None
    if not equity.empty:
        # Resample by ET session date, not UTC calendar day: a UTC resample
        # splits the US session across two buckets (evening ET trades land
        # in the next UTC day), fabricating extra "daily" returns.
        et_index = equity.index.tz_convert(ZoneInfo("America/New_York"))
        daily = equity.copy()
        daily.index = et_index.normalize()
        daily = daily.groupby(level=0).last().dropna()
        rets = daily.pct_change().dropna()
        rets = rets[np.isfinite(rets.to_numpy())]
        if len(rets) >= 2 and float(rets.std(ddof=1)) > 0:
            mean, std = float(rets.mean()), float(rets.std(ddof=1))
            sharpe = round(mean / std * math.sqrt(TRADING_DAYS), 2)
            # Standard downside deviation: sqrt(mean(min(r,0)^2)) over ALL observations
            downside_sq = np.minimum(rets.to_numpy(), 0.0) ** 2
            dstd = float(math.sqrt(downside_sq.mean()))
            sortino = round(mean / dstd * math.sqrt(TRADING_DAYS), 2) if dstd > 0 else None
        span_days = max((equity.index[-1] - equity.index[0]).total_seconds() / 86400.0, 0.0)
        # Short-span guard: annualizing a few days of P&L produces absurd
        # CAGRs (a +1% day -> +3,678%). Require ~a month of span.
        if span_days >= 30.0 and starting_equity > 0 and final_equity > 0:
            cagr_pct = round(((final_equity / starting_equity) ** (365.0 / span_days) - 1.0) * 100.0, 2)

    wins = [t for t in trades if t.pnl > 0]
    # Breakeven (pnl == 0) is not a loss: counting it as one dragged
    # avg_loss toward 0 and inflated the loss count.
    losses = [t for t in trades if t.pnl < 0]
    breakeven = [t for t in trades if t.pnl == 0]
    gross_win = sum(t.pnl for t in wins)
    gross_loss = abs(sum(t.pnl for t in losses))
    r_values = [t.r_multiple for t in trades if t.r_multiple is not None]

    # =============================================================================
    # [MODIFIED 2026-10-14]: Peak-vs-Realized Efficiency Metrics (P1-14 / Finding 4.4)
    # ORIGINAL INTENT: Only tracked avg_r without capturing peak excursion surrender.
    # REASON FOR CHANGE: Report harvest efficiency (realized_r / peak_r) and alert on
    # round-trips where trades peaked >= 1R but surrendered gains to <= 0.2R.
    # SAFE ROLLBACK: Original dictionary keys preserved below.
    # -----------------------------------------------------------------------------
    # [NEW CODE]:
    peak_r_values = [getattr(t, "peak_r", None) for t in trades if getattr(t, "peak_r", None) is not None]
    harvest_ratios = [
        t.r_multiple / t.peak_r
        for t in trades
        if t.r_multiple is not None and getattr(t, "peak_r", None) and t.peak_r > 0
    ]
    round_trips = sum(
        1 for t in trades
        if getattr(t, "peak_r", 0.0) is not None and t.peak_r >= 1.0 and (t.r_multiple is None or t.r_multiple <= 0.2)
    )
    # =============================================================================

    # Episode aggregation: partial closes (scale-outs, harvest
    # tranches) are separate TradeRecords, so record-level WR and
    # avg win/loss are not episode statistics (one winning episode
    # = two small win records; a stopped trade = one full -1R
    # record). Group legs by entry identity for honest episode stats.
    _episodes: dict[tuple, float] = {}
    for t in trades:
        _key = (t.symbol, t.strategy, t.entry_at, round(float(t.entry_price), 4))
        _episodes[_key] = _episodes.get(_key, 0.0) + float(t.pnl)
    # Per-strategy telemetry: scale-out reach rate (episodes banking a
    # scale-out / episodes), exit-reason R distribution, and entry
    # eff-quality vs outcome -- the attribution needed to tell whether
    # selection/sizing/geometry changes actually work per strategy.
    _ep_legs: dict[tuple, list] = {}
    for t in trades:
        _k = (t.symbol, t.strategy, t.entry_at, round(float(t.entry_price), 4))
        _ep_legs.setdefault(_k, []).append(t)
    _per_strategy: dict[str, dict] = {}
    for (_sym, _strat, _ea, _ep), _legs in _ep_legs.items():
        _row = _per_strategy.setdefault(_strat, {
            "episodes": 0, "scale_out_episodes": 0, "pnl": 0.0,
            "exit_reasons": {}, "eff_quality_buckets": {}})
        _row["episodes"] += 1
        _row["pnl"] += sum(float(x.pnl) for x in _legs)
        if any("scale_out" in (x.exit_reason or "") or "Scaled out" in (x.exit_reason or "")
               for x in _legs):
            _row["scale_out_episodes"] += 1
        for x in _legs:
            _reason = (x.exit_reason or "unknown").split(" (")[0][:60]
            _er = _row["exit_reasons"].setdefault(_reason, {"n": 0, "r_sum": 0.0, "pnl": 0.0})
            _er["n"] += 1
            _er["pnl"] += float(x.pnl)
            if x.r_multiple is not None:
                _er["r_sum"] += float(x.r_multiple)
        _eq = next((x.eff_quality for x in _legs
                    if getattr(x, "eff_quality", None) is not None), None)
        if _eq is None:
            _eq = next((x.quality_multiplier for x in _legs
                        if x.quality_multiplier is not None), None)
        if _eq is not None:
            _b = ("<0.5" if _eq < 0.5 else "0.5-0.8" if _eq < 0.8
                  else "0.8-1.1" if _eq < 1.1 else ">=1.1")
            _bk = _row["eff_quality_buckets"].setdefault(
                _b, {"episodes": 0, "pnl": 0.0, "r_sum": 0.0})
            _bk["episodes"] += 1
            _bk["pnl"] += sum(float(x.pnl) for x in _legs)
            _bk["r_sum"] += sum(float(x.r_multiple) for x in _legs
                                 if x.r_multiple is not None)
    for _row in _per_strategy.values():
        _row["pnl"] = round(_row["pnl"], 2)
        _row["scale_out_reach_rate"] = (
            round(_row["scale_out_episodes"] / _row["episodes"], 3)
            if _row["episodes"] else None)
        for _er in _row["exit_reasons"].values():
            _er["avg_r"] = round(_er.pop("r_sum") / _er["n"], 3) if _er["n"] else None
            _er["pnl"] = round(_er["pnl"], 2)
        for _bk in _row["eff_quality_buckets"].values():
            _bk["avg_r"] = (round(_bk.pop("r_sum") / _bk["episodes"], 3)
                            if _bk["episodes"] else None)
            _bk["pnl"] = round(_bk["pnl"], 2)
    _ep_pnls = list(_episodes.values())
    _ep_wins = [x for x in _ep_pnls if x > 0]
    _ep_losses = [x for x in _ep_pnls if x < 0]

    # =============================================================================
    # [MODIFIED 2026-12-19]: Add Cost-Stressed Expectancy & Deflated Sharpe Ratio (DSR)
    # ORIGINAL INTENT: compute_metrics() reported headline dollars, PF, and raw Sharpe
    # without friction stress (+1bp/+5bp+fees) or multiple-testing deflation.
    # REASON FOR CHANGE: 633 fixed-universe backtests overstated edge without cost stress
    # or DSR. Report avg_bps, stress_1bp_net, stress_5bp_fees_net, and dsr additively.
    # SAFE ROLLBACK: Additive dictionary keys; all existing keys unchanged.
    # [NEW CODE]:
    _entry_notional = sum(float(t.entry_price) * float(t.qty) for t in trades if t.entry_price and t.qty)
    _turnover = sum((float(t.entry_price) + float(t.exit_price)) * float(t.qty) for t in trades if t.entry_price and t.exit_price and t.qty)
    _shares = sum(abs(float(t.qty)) for t in trades if t.qty)
    _net_pnl = gross_win - gross_loss
    _avg_bps = round(_net_pnl * 10000.0 / _entry_notional, 2) if _entry_notional > 0 else None
    _stress_1bp_net = round(_net_pnl - _turnover * 0.0001, 2) if trades else 0.0
    _stress_5bp_fees_net = round(_net_pnl - _turnover * 0.0005 - _shares * 0.007, 2) if trades else 0.0
    _dsr = None
    try:
        from app.ai.retrain import deflated_sharpe_ratio
        if not equity.empty and len(rets) >= 5:
            _dsr = deflated_sharpe_ratio(rets.to_numpy().tolist(), n_trials=1)
        elif len(_ep_pnls) >= 5:
            _dsr = deflated_sharpe_ratio(_ep_pnls, n_trials=1)
    except Exception:  # noqa: BLE001 - optional diagnostic must never break metrics
        _dsr = None
    # =============================================================================

    return {
        "per_strategy_telemetry": _per_strategy,
        "episodes": len(_ep_pnls),
        "episode_win_rate": round(len(_ep_wins) / len(_ep_pnls) * 100.0, 1) if _ep_pnls else 0.0,
        "episode_avg_win": round(sum(_ep_wins) / len(_ep_wins), 2) if _ep_wins else 0.0,
        "episode_avg_loss": round(sum(_ep_losses) / len(_ep_losses), 2) if _ep_losses else 0.0,
        "starting_equity": round(starting_equity, 2),
        "final_equity": round(final_equity, 2),
        "total_return_pct": round(total_return_pct, 2),
        "cagr_pct": cagr_pct,
        "sharpe": sharpe,
        "sortino": sortino,
        "dsr": _dsr,
        "avg_bps": _avg_bps,
        "stress_1bp_net": _stress_1bp_net,
        "stress_5bp_fees_net": _stress_5bp_fees_net,
        "max_drawdown_pct": round(max_drawdown_pct(equity), 2),
        "total_trades": len(trades),
        "breakeven_trades": len(breakeven),
        "win_rate": round(len(wins) / len(trades) * 100.0, 1) if trades else 0.0,
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else None,
        "expectancy": round((gross_win - gross_loss) / len(trades), 2) if trades else 0.0,
        "avg_r": round(float(np.mean(r_values)), 2) if r_values else None,
        "avg_peak_r": round(float(np.mean(peak_r_values)), 2) if peak_r_values else None,
        "harvest_efficiency": round(float(np.mean(harvest_ratios)), 2) if harvest_ratios else None,
        "round_trip_trades": round_trips,
        "avg_win": round(gross_win / len(wins), 2) if wins else 0.0,
        "avg_loss": round(-gross_loss / len(losses), 2) if losses else 0.0,
        "best_trade": round(max((t.pnl for t in trades), default=0.0), 2),
        "worst_trade": round(min((t.pnl for t in trades), default=0.0), 2),
    }
