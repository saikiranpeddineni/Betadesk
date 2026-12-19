"""Regression & verification tests for all 2026-12-19 ChatGPT forensic audit fixes."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from app.ai.retrain import (
    deflated_sharpe_ratio,
    evaluate_meta_labeler,
    purged_walk_forward_splits,
)
from app.backtest.metrics import compute_metrics
from app.brokers.alpaca import AlpacaBroker
from app.config import RiskConfig, Settings
from app.core.clock import eod_exit_time, is_eod_bar
from app.core.domain import (
    Order,
    OrderSide,
    OrderStatus,
    OrderType,
    Regime,
    Signal,
    SignalAction,
    TradeRecord,
)
from app.core.engine import TradingEngine
from app.core.settings_sync import audit_config_drift, preset_hash, validate_preset
from app.core.sip_orb_shadow import SipOrbShadowTracker
from app.db.database import Database
from app.strategies.base import StrategyContext
from app.strategies.events import EventType
from app.strategies.orb import OpeningRangeBreakout
from app.strategies.reversal import VwapReversion

ET = ZoneInfo("America/New_York")
REPO_ROOT = Path(__file__).resolve().parent.parent.parent


# ---------------------------------------------------------------------------
# 1. Early-close-aware EOD exit checks (Black Friday 2026-11-27 & regular day)
# ---------------------------------------------------------------------------


def test_is_eod_bar_respects_nyse_early_closes():
    # Black Friday 2026-11-27 closes at 13:00 ET -> EOD exit at 12:55 ET
    from datetime import date, time

    assert eod_exit_time(date(2026, 11, 27), 5) == time(12, 55)
    assert is_eod_bar(datetime(2026, 11, 27, 12, 54, tzinfo=ET)) is False
    assert is_eod_bar(datetime(2026, 11, 27, 12, 55, tzinfo=ET)) is True
    # Regular session 2026-12-18 closes at 16:00 ET -> EOD exit at 15:55 ET
    assert eod_exit_time(date(2026, 12, 18), 5) == time(15, 55)
    assert is_eod_bar(datetime(2026, 12, 18, 12, 55, tzinfo=ET)) is False
    assert is_eod_bar(datetime(2026, 12, 18, 15, 54, tzinfo=ET)) is False
    assert is_eod_bar(datetime(2026, 12, 18, 15, 55, tzinfo=ET)) is True


def test_strategies_exit_at_early_close_1255():
    idx = pd.date_range("2026-11-27 12:54", periods=2, freq="1min", tz=ET)
    df = pd.DataFrame(
        {"open": [100.0, 100.5], "high": [101.0, 101.0], "low": [99.5, 100.0],
         "close": [100.5, 100.8], "volume": [1000, 1000], "vwap": [100.0, 100.0],
         "atr14": [1.0, 1.0]},
        index=idx,
    )
    for strat_cls in (OpeningRangeBreakout, VwapReversion):
        strat = strat_cls()
        pos = SimpleNamespace(
            symbol="META", qty=10.0, initial_qty=10.0, avg_entry_price=100.0,
            market_price=100.8, stop_loss=98.0, strategy=strat.name,
            initial_risk=2.0, partial_exit_hit=False,
        )
        ctx = StrategyContext(
            equity=100000.0, now=idx[-1].to_pydatetime(),
            regime=Regime.RANGE, position=pos, event_type=None, facts=None,
        )
        sig = strat.on_bar(ctx, "META", df)
        assert sig is not None and sig.action == SignalAction.EXIT


# ---------------------------------------------------------------------------
# 2. Database save_trade duplicate guard & stuck-order lookup
# ---------------------------------------------------------------------------


def test_save_trade_blocks_exact_duplicate_keeps_partial(tmp_path):
    db = Database(tmp_path / "test.db")
    t0 = datetime(2026, 11, 6, 15, 0, tzinfo=UTC)
    t1 = datetime(2026, 11, 6, 15, 5, tzinfo=UTC)
    base = TradeRecord(
        id="id-1", symbol="NVDA", side="long", qty=10.0,
        entry_price=100.0, exit_price=102.0, entry_at=t0, exit_at=t1,
        pnl=20.0, pnl_pct=2.0, strategy="orb", exit_reason="stop_loss",
    )
    twin_new_uuid = base.model_copy(update={"id": "id-2"})
    distinct_partial = base.model_copy(update={"id": "id-3", "exit_at": t1 + timedelta(seconds=10)})
    db.save_trade(base, "paper")
    db.save_trade(twin_new_uuid, "paper")
    db.save_trade(distinct_partial, "paper")
    saved = db.recent_trades(mode="paper", limit=10)
    assert len(saved) == 2
    assert {r["id"] for r in saved} == {"id-1", "id-3"}


def test_get_orders_by_status_finds_stuck_submitted(tmp_path):
    db = Database(tmp_path / "orders.db")
    o_sub = Order(
        id="ord-sub", symbol="SNOW", side=OrderSide.SELL, qty=66.0,
        order_type=OrderType.LIMIT, status=OrderStatus.SUBMITTED, strategy="orb",
    )
    o_fil = Order(
        id="ord-fil", symbol="MSFT", side=OrderSide.BUY, qty=10.0,
        order_type=OrderType.LIMIT, status=OrderStatus.FILLED, strategy="orb",
    )
    db.save_order(o_sub, "paper")
    db.save_order(o_fil, "paper")
    stuck = db.get_orders_by_status(("submitted",), "paper")
    assert [o.id for o in stuck] == ["ord-sub"]


# ---------------------------------------------------------------------------
# 3. AlpacaBroker.cancel_and_verify & Engine stuck-order / cancel-race sync
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_alpaca_cancel_and_verify_detects_fill_race():
    broker = object.__new__(AlpacaBroker)
    broker._ensure_state = lambda: None
    broker._meta = {}
    broker._order_leg = {}
    broker._order_parent_ids = {}
    broker._order_ttl = {}
    broker._tracked_order_ids = set()
    broker._register_children = lambda raw, strat: None

    filled_raw = SimpleNamespace(
        id="snow-1", client_order_id="s_orb_1", symbol="SNOW",
        side="sell", qty="66", type="limit", limit_price="278.31",
        status="filled", filled_qty="66", filled_avg_price="278.31",
        submitted_at=datetime(2026, 12, 16, 15, 42, tzinfo=UTC),
        filled_at=datetime(2026, 12, 16, 18, 47, tzinfo=UTC),
    )
    broker.cancel = AsyncMock(return_value=False)
    broker._client = SimpleNamespace(
        cancel_order_by_id=MagicMock(side_effect=RuntimeError("order already filled")),
        get_order_by_id=MagicMock(return_value=filled_raw),
    )
    canceled, verified = await broker.cancel_and_verify("snow-1", max_wait=0.2)
    assert canceled is False
    assert verified is not None and verified.status == OrderStatus.FILLED
    assert verified.filled_qty == 66.0


@pytest.mark.asyncio
async def test_engine_reconcile_stuck_orders_updates_db(tmp_path):
    db = Database(tmp_path / "rec.db")
    stale = Order(
        id="snow-1", symbol="SNOW", side=OrderSide.SELL, qty=66.0,
        order_type=OrderType.LIMIT, status=OrderStatus.SUBMITTED, strategy="orb",
        submitted_at=datetime(2026, 12, 16, 15, 42, tzinfo=UTC),
    )
    db.save_order(stale, "paper")
    filled = stale.model_copy(update={
        "status": OrderStatus.FILLED,
        "filled_qty": 66.0,
        "filled_avg_price": 278.31,
        "filled_at": datetime(2026, 12, 16, 18, 47, tzinfo=UTC),
    })
    eng = object.__new__(TradingEngine)
    eng.db = db
    eng.mode = "paper"
    eng.recent_orders = []
    eng.broker = SimpleNamespace(get_order_by_id=AsyncMock(return_value=filled))
    n = await eng._reconcile_stuck_orders("paper")
    assert n == 1
    reloaded = db.get_order_by_id("snow-1", "paper")
    assert reloaded is not None and reloaded.status == OrderStatus.FILLED
    assert reloaded.filled_at is not None and reloaded.filled_avg_price == 278.31


# ---------------------------------------------------------------------------
# 4. Config drift audit & preset calibration integrity
# ---------------------------------------------------------------------------


def test_audit_config_drift_flags_iex_and_orb_overrides():
    cfg = RiskConfig(data_feed="iex", iex_volume_fraction=0.5, use_ml_in_sizing=True)
    orb = OpeningRangeBreakout(
        params={"max_ext_vwap_atr": 10.0, "min_vol_z": 0.0, "long_confirmation": False},
    )
    warnings = audit_config_drift(
        risk_config=cfg, strategies=[orb],
        model_meta={"validation_directional_auc": 0.51},
    )
    assert any("IEX VOLUME CALIBRATION DRIFT" in w for w in warnings)
    assert any("ML SIZING WARNING" in w for w in warnings)
    assert any("orb.max_ext_vwap_atr" in w for w in warnings)
    assert any("orb.min_vol_z" in w for w in warnings)
    assert any("orb.long_confirmation" in w for w in warnings)


def test_active_settings_preset_integrity_and_dvol_floor():
    preset_path = REPO_ROOT / "backend" / "app" / "presets" / "active_settings.json"
    data = json.loads(preset_path.read_text(encoding="utf-8"))
    assert validate_preset(data) == []
    assert data["content_hash"] == preset_hash(data)
    rc = data["risk_config"]
    # Honest IEX fraction preserving exact effective dvol_floor (12,500 IEX/min)
    assert rc["iex_volume_fraction"] == 0.05
    assert rc["min_avg_dollar_volume"] == 250000.0
    assert math.isclose(rc["min_avg_dollar_volume"] * rc["iex_volume_fraction"], 12500.0)
    # Audit remediation controls active (zero hard bans)
    assert rc["gemini_entry_shadow_only"] is True
    assert rc["same_loss_reentry_size_mult"] == 0.55
    assert rc["flip_loss_reentry_size_mult"] == 0.45
    assert rc["opening_discovery_size_mult"] == 0.60
    assert rc["enable_sip_orb_shadow"] is True
    vp = data["strategies"]["vwap_reversion"]["params"]
    assert vp["high_vol_z_derisk_threshold"] == 2.0
    assert vp["trend_er20_derisk_threshold"] == 0.35
    assert vp["opening_fade_derisk_mult"] == 0.55
    # Settings passthrough honors new keys
    s = Settings(_env_file=None, GEMINI_ENTRY_SHADOW_ONLY=True,
                 SAME_LOSS_REENTRY_SIZE_MULT=0.55, FLIP_LOSS_REENTRY_SIZE_MULT=0.45,
                 OPENING_DISCOVERY_SIZE_MULT=0.60)
    scfg = s.risk_config()
    assert scfg.gemini_entry_shadow_only is True
    assert scfg.same_loss_reentry_size_mult == 0.55
    assert scfg.flip_loss_reentry_size_mult == 0.45
    assert scfg.opening_discovery_size_mult == 0.60


# ---------------------------------------------------------------------------
# 5. VwapReversion dynamic context derisking (never bans)
# ---------------------------------------------------------------------------


def test_vwap_reversion_derisks_high_volz_er20_and_early_without_banning():
    # Build 40 RTH bars ending at 09:55 ET (pre-10:00), stretched below VWAP with high vol_z and er20
    idx = pd.date_range("2026-12-15 09:16", periods=40, freq="1min", tz=ET)
    closes = np.linspace(102.0, 97.5, 40)
    closes[-1] = 97.8  # slight bullish stabilization close > open
    opens = closes + 0.1
    opens[-1] = 97.55
    lows = opens - 0.35
    lows[-1] = lows[-2] + 0.05  # higher-low stabilization
    df = pd.DataFrame(
        {
            "open": opens, "high": closes + 0.15, "low": lows, "close": closes,
            "volume": [1000.0] * 40, "vwap": [100.5] * 40, "vwap_dist_pct": np.linspace(0.5, -2.7, 40),
            "atr14": [1.0] * 40, "vol_z": [3.2] * 40, "er20": [0.55] * 40,
            "rsi2": [5.0] * 40, "ema9": [98.0] * 40, "ema20": [99.0] * 40, "ema50": [100.0] * 40,
        },
        index=idx,
    )
    strat = VwapReversion(
        params={
            "allow_trend_regime": True,
            "min_target_atr": 1.5,
            "high_vol_z_derisk_threshold": 2.0,
            "trend_er20_derisk_threshold": 0.35,
            "opening_fade_derisk_mult": 0.55,
        }
    )
    ctx = StrategyContext(
        equity=100000.0, now=idx[-1].to_pydatetime(),
        regime=Regime.RANGE, position=None, event_type=EventType.REVERSAL, facts=None,
    )
    sig = strat.on_bar(ctx, "AAOI", df)
    assert sig is not None  # never banned!
    assert sig.dynamic_size_multiplier <= 0.35  # heavily derisked (floored >= 0.30)
    assert sig.dynamic_size_multiplier >= 0.30


# ---------------------------------------------------------------------------
# 6. SipOrbShadowTracker (5m ORB, 10% ATR stop, early-close exit, cost stress)
# ---------------------------------------------------------------------------


def test_sip_orb_shadow_lifecycle_and_early_close():
    tr = SipOrbShadowTracker(min_rvol=2.0, stop_atr_frac=0.10)
    # Feed 5 opening bars on Black Friday 2026-11-27 (09:30..09:34 ET)
    for m in range(5):
        ts = datetime(2026, 11, 27, 9, 30 + m, tzinfo=ET)
        assert tr.observe_bar("NVDA", ts, 100.0, 101.0, 99.0, 100.5, 10000.0, daily_atr_proxy=10.0) is None
    # Breakout bar at 09:35 ET (close 101.5 > OR high 101.0)
    assert tr.observe_bar(
        "NVDA", datetime(2026, 11, 27, 9, 35, tzinfo=ET),
        100.8, 101.6, 100.7, 101.5, 15000.0, daily_atr_proxy=10.0,
    ) is None
    assert len(tr._active) == 1
    # Early-close EOD exit at 12:55 ET
    closed = tr.observe_bar(
        "NVDA", datetime(2026, 11, 27, 12, 55, tzinfo=ET),
        103.0, 103.5, 102.8, 103.2, 12000.0, daily_atr_proxy=10.0,
    )
    assert closed is not None
    assert closed["exit_reason"] == "eod_close"
    assert closed["gross_r"] > 1.0
    assert closed["net_r_5bp_fees"] < closed["net_r_1bp"] < closed["gross_r"]
    # State round-trip
    restored = SipOrbShadowTracker()
    restored.load_state(tr.to_state())
    assert restored.summary()["resolved"] == 1


# ---------------------------------------------------------------------------
# 7. DSR, purged walk-forward splits, binary meta-labeler & cost-stressed metrics
# ---------------------------------------------------------------------------


def test_dsr_purged_splits_and_meta_labeler():
    rng = np.random.default_rng(7)
    good = rng.normal(0.015, 0.01, size=60)
    noisy = rng.normal(0.0, 0.02, size=60)
    dsr_good = deflated_sharpe_ratio(good, n_trials=1)
    dsr_many = deflated_sharpe_ratio(good, n_trials=500)
    dsr_noisy = deflated_sharpe_ratio(noisy, n_trials=10)
    assert dsr_good is not None and dsr_good > 0.99
    assert dsr_many is not None and dsr_many <= dsr_good
    assert dsr_noisy is not None and dsr_noisy < 0.50

    ts = list(range(100))
    ends = [t + 3 for t in ts]
    splits = purged_walk_forward_splits(ts, label_ends=ends, n_splits=4, embargo=2)
    assert len(splits) >= 2
    for tr_idx, va_idx in splits:
        val_min = min(ts[i] for i in va_idx)
        # Zero label-overlap leakage
        assert all(ends[i] < val_min for i in tr_idx)

    # Synthetic telemetry dataset with real predictive edge
    recs = []
    for i in range(120):
        q = float(rng.uniform(0.3, 1.5))
        win = 1 if q + float(rng.normal(0, 0.15)) > 0.9 else 0
        recs.append({
            "r_multiple": 1.2 if win else -1.0,
            "quality_multiplier": q,
            "ml_probability": 0.5,
            "ai_confidence": q * 0.5,
            "exit_at": (datetime(2026, 12, 1, 15, 0, tzinfo=UTC) + timedelta(minutes=i * 15)).isoformat(),
        })
    res = evaluate_meta_labeler(recs, n_splits=4, embargo=2, min_samples=40, n_trials=1)
    assert res["status"] == "evaluated"
    assert res["oos_auc"] is not None and res["oos_auc"] > 0.80
    assert res["promotion_eligible"] is True


def test_compute_metrics_includes_cost_stress_and_dsr():
    t0 = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
    curve = [(t0 + timedelta(days=i), 100000.0 + i * 250.0 + (50.0 if i % 2 else -20.0)) for i in range(10)]
    trades = [
        TradeRecord(
            symbol="AAPL", side="long", qty=100.0,
            entry_price=100.0, exit_price=101.0, entry_at=t0, exit_at=t0 + timedelta(minutes=10),
            pnl=100.0, pnl_pct=1.0, strategy="orb", exit_reason="take_profit",
        )
    ]
    m = compute_metrics(curve, trades, 100000.0)
    assert m["avg_bps"] == 100.0
    assert m["stress_1bp_net"] < 100.0
    assert m["stress_5bp_fees_net"] < m["stress_1bp_net"]
    assert m["dsr"] is not None


# ---------------------------------------------------------------------------
# 8. Engine Gemini shadow-only & dynamic flip_loss/same_loss/opening sizing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_engine_gemini_shadow_only_and_dynamic_reentry_opening_sizing():
    from app.ai.gemini_agent import GeminiDecision

    eng = object.__new__(TradingEngine)
    eng.silent = False
    eng.mode = "paper"
    eng.risk_config = RiskConfig(
        gemini_entry_shadow_only=True,
        allow_gemini_hard_reject=True,
        enable_ai_size_multiplier=True,
        enable_ai_agent_gate=True,
        flip_loss_reentry_size_mult=0.45,
        same_loss_reentry_size_mult=0.55,
        opening_discovery_size_mult=0.60,
        symbol_cooldown_minutes=0,
        symbol_quarantine_minutes=0,
    )
    eng._session_ticker_losses = {
        "NVDA": {
            "loss_count": 1,
            "total_loss": -100.0,
            "last_loss_at": datetime(2026, 12, 18, 9, 46, tzinfo=ET),
            "failed_side": "short",
            "failed_entry_price": 100.0,
        }
    }
    eng._spy_vwap_bias = "above"
    eng._active_stops = {}
    eng._scale_out_targets = {}
    eng._scale_out_fired = set()
    eng._recent_entries = []
    eng._mover_meta = {}
    eng.recent_orders = __import__("collections").deque(maxlen=20)
    eng.publish = lambda *a, **k: None
    eng.insights = SimpleNamespace(
        on_gemini_decision=lambda **k: SimpleNamespace(model_dump=lambda **kw: {}),
        on_signal=lambda *a, **k: SimpleNamespace(model_dump=lambda **kw: {}),
    )
    captured = {}

    def _eval(sig, ctx, df, now=None):
        captured["sig"] = sig
        ord_out = Order(
            id="o1", symbol=sig.symbol, side=OrderSide.BUY, qty=10.0,
            order_type=OrderType.LIMIT, limit_price=sig.price, stop_loss=sig.stop_loss,
            status=OrderStatus.SUBMITTED, strategy=sig.strategy,
        )
        return SimpleNamespace(approved=True, order=ord_out, reason="ok")

    eng.risk = SimpleNamespace(
        config=eng.risk_config,
        evaluate_entry=_eval,
        participation=MagicMock(),
        record_broker_rejection=lambda *a, **k: None,
        rollback_submitted=lambda *a, **k: None,
    )
    veto = GeminiDecision(
        verdict="REJECTED", confidence=0.85, trap_risk="HIGH",
        reason="discretionary counter-trend concern", recommended_size_multiplier=0.30,
        council_rejected=True, key_observation="llm_discretionary",
    )
    eng.gemini_council = SimpleNamespace(enabled=True, evaluate_entry=AsyncMock(return_value=veto))
    eng._last_exits = {}
    eng._regimes = {}
    eng.clock = SimpleNamespace(session_date=lambda ts: ts.date())
    eng.signal_model = None
    eng.strategies = []
    eng.watchlist = ["NVDA"]
    eng._handle_conflict = None
    eng.broker = SimpleNamespace(
        submit=AsyncMock(side_effect=lambda o: o),
        account=AsyncMock(
            return_value=SimpleNamespace(equity=100000.0, cash=100000.0, buying_power=200000.0),
        ),
        positions=AsyncMock(return_value=[]),
        open_orders=AsyncMock(return_value=[]),
        is_paper=True,
    )
    eng.db = SimpleNamespace(save_order=lambda *a, **k: None)
    eng._persist_runtime_state = lambda: None
    eng._current_position = AsyncMock(return_value=None)
    eng._rolling_day_trades = lambda now: 0
    eng._spy_df = lambda now: None
    eng.portfolio = SimpleNamespace(
        note_telemetry=lambda *a, **k: None,
        has_lot=lambda s: False,
        day_pnl=lambda eq: 0.0,
        session_start_equity=100000.0,
        peak_equity=100000.0,
        session_peak_equity=100000.0,
        day_trades_today=0,
    )
    eng.pipeline = SimpleNamespace(
        shadow_book=SimpleNamespace(record=lambda *a, **k: None, update=lambda *a, **k: None),
        process=lambda sym, frame, cands, reg, strategies=None: (cands, []),
    )
    eng.scanner = None

    now = datetime(2026, 12, 18, 9, 50, tzinfo=ET)
    df = pd.DataFrame(
        {"open": [100.0], "high": [100.5], "low": [99.8], "close": [100.2],
         "volume": [1000.0], "vwap": [100.0], "atr14": [1.0], "vol_z": [0.8]},
        index=[now],
    )
    sig = Signal(
        symbol="NVDA", action=SignalAction.ENTER_LONG, confidence=0.7,
        strategy="orb", reason="test", price=100.2, stop_loss=99.0,
    )
    await eng._handle_entries("NVDA", [sig], df, Regime.TREND_UP, now)

    assert "sig" in captured, "Shadow-only mode must NOT hard-reject discretionary Gemini vetoes"
    s = captured["sig"]
    assert s.ai_size_multiplier == 1.0  # neutral in shadow-only mode
    assert math.isclose(s.dynamic_size_multiplier, 0.45)  # flip_loss (0.45) <= opening (0.60)
    saved_ord = eng.recent_orders[0]
    assert saved_ord.features["prior_outcome_code"] == -2.0
    assert saved_ord.features["entry_window_code"] == 1.0
    assert saved_ord.features["ai_shadow_rejected"] == 1.0

