"""Regression tests for profitable trade preservation & progressive peak-R harvesting (2026-12-17)."""

from __future__ import annotations

import json
import re
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from app.ai.gemini_agent import GeminiAgentCouncil, GeminiDecision
from app.brokers.base import Fill
from app.brokers.paper import PaperBroker
from app.config import Settings
from app.core.domain import OrderSide, OrderStatus, Position, Regime, Signal, SignalAction
from app.core.engine import TradingEngine
from app.core.self_improve import ParamSet, SelfImprovementEngine
from app.core.settings_sync import import_active_preset, preset_hash, validate_preset
from app.db.database import Database
from app.strategies.base import StrategyContext
from app.strategies.events import EventType, MarketFacts
from app.strategies.orb import OpeningRangeBreakout

ROOT = Path(__file__).resolve().parents[2]
PRESET_PATH = ROOT / "backend" / "app" / "presets" / "active_settings.json"
ENV_PATH = ROOT / ".env"
DB_PATH = ROOT / "data" / "alphadesk.db"
NOW = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)


def _mk_engine(broker=None) -> TradingEngine:
    eng = object.__new__(TradingEngine)
    eng.mode = "paper"
    eng.silent = True
    eng.settings = Settings(
        _env_file=None,
        bot_runner_ladder=True,
        bot_bank_1r=True,
        bot_all_or_nothing_exit=False,
        bot_ladder_arm_r=2.0,
        bot_ladder_buffer_r=1.0,
        bot_be_arm_r=1.20,
        bot_green_floor_r=0.20,
        min_bank_profit_usd=0.0,
        enable_anti_panic_mode=True,
        enable_ai_agent_gate=False,
    )
    eng.risk_config = eng.settings.risk_config()
    eng.broker = broker or PaperBroker(starting_cash=100_000, slippage_bps=0, fill_market_on="immediate")
    eng.portfolio = SimpleNamespace(_lots={}, trades=[])
    eng._peak_r = {}
    eng._runner_extended_symbols = set()
    eng._bank_target_r = {}
    eng._banked_1r = set()
    eng._scaled_out_symbols = set()
    eng._harvest_rungs_hit = {}
    eng._last_harvest_eval_r = {}
    eng._active_stops = {}
    eng._floor_requested = {}
    eng._trail_water = {}
    eng._quarantined_fills = []
    eng.recent_orders = deque(maxlen=50)
    eng.gemini_council = None
    eng._persist_runtime_state = lambda: None
    return eng


def _make_orb_short_df(symbol: str = "TQQQ") -> pd.DataFrame:
    times = pd.date_range("2026-12-17 09:30", periods=40, freq="1min", tz="America/New_York")
    rows = []
    for i, ts in enumerate(times):
        if i < 15:
            o, h, l, c = 100.0, 100.8, 99.5, 100.0
        else:
            o, h, l, c = 99.6, 99.7, 99.0, 99.1
        rows.append(
            {
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": 100_000.0,
                "vwap": 99.9,
                "atr14": 0.5,
                "vol_z": 2.5,
                "rsi14": 40.0,
                "ema20": 99.8,
                "ema50": 100.0,
            }
        )
    return pd.DataFrame(rows, index=times)


# ---------------------------------------------------------------------------
# G1: Profitable trade preservation (3 tests matching "profitable_trades")
# ---------------------------------------------------------------------------

def test_profitable_trades_orb_and_risk_caps_calibrated():
    preset = json.loads(PRESET_PATH.read_text(encoding="utf-8"))
    rc = preset["risk_config"]
    orb = preset["strategies"]["orb"]["params"]
    vwap_rev = preset["strategies"]["vwap_reversion"]["params"]

    # Calibrated capacity / TTL without removing $250/$1800 or forensic safety protections
    # =========================================================================
    # [MODIFIED 2026-12-18]: Align Option 1 (G_C_PLUS_SYM_10AM) Calibrated Preset Caps & ORB Flow
    # ORIGINAL INTENT: Pinned 2026-12-17 limits (sector=4, heat=2.0, ml_hard_floor=0.4, fade=0.5).
    # REASON FOR CHANGE: 24-run full-engine ablation proved (sector=6, heat=3.0, ml_hard_floor=0.0,
    # vwap_fade_atr_mult=0.85, avoid_counter_trend_regime=false, long_confirmation=false,
    # short_volume_z_min=0.0) + symmetric pre-10:00 LONG guard increases 14d profit from +$3,680.80
    # to +$7,941.20 (+$2,510.64 ORB) while keeping $250/$1800, strict limits, and TTL=300 intact.
    # SAFE ROLLBACK: Restore the preserved 2026-12-17 assertions commented below.
    # -------------------------------------------------------------------------
    # [PREVIOUS CODE - PRESERVED]:
    # assert rc["max_correlated_sector_positions"] == 4
    # assert rc["max_same_direction_heat_pct"] == 2.0
    # assert rc["entry_ttl_seconds"] == 300
    # assert rc["max_initial_position_usd"] == 250.0
    # assert rc["max_initial_portfolio_usd"] == 1800.0
    # assert rc["strict_account_limits"] is True
    # assert rc["ml_hard_floor"] == 0.4
    # assert rc["allow_gemini_hard_reject"] is True
    # assert vwap_rev["allow_trend_regime"] is False
    #
    # # Non-choking ORB overrides while keeping 14:00 cutoff, lunch/chop open, VWAP ATR buffer, short dist cap
    # assert orb["entry_cutoff_time"] == "14:00"
    # assert orb["block_lunch"] is False
    # assert orb["skip_midday_chop"] is False
    # assert orb["vwap_fade_atr_mult"] == 0.5
    # -------------------------------------------------------------------------
    # [NEW CODE]:
    assert rc["max_correlated_sector_positions"] == 6
    assert rc["max_same_direction_heat_pct"] == 3.0
    assert rc["entry_ttl_seconds"] == 300
    assert rc["max_initial_position_usd"] == 250.0
    assert rc["max_initial_portfolio_usd"] == 1800.0
    assert rc["strict_account_limits"] is True
    assert rc["ml_hard_floor"] == 0.0
    assert rc["allow_gemini_hard_reject"] is True
    assert vwap_rev["allow_trend_regime"] is False

    # Option 1 (G_C_PLUS_SYM_10AM) unchoked ORB params with symmetric pre-10:00 & 0.85 ATR fade buffer
    assert orb["entry_cutoff_time"] == "14:00"
    assert orb["block_lunch"] is False
    assert orb["skip_midday_chop"] is False
    assert orb["avoid_counter_trend_regime"] is False
    assert orb["long_confirmation"] is False
    assert orb["short_volume_z_min"] == 0.0
    assert orb["early_confirmation_until"] == "10:00"
    assert orb["vwap_fade_atr_mult"] == 0.85
    # =========================================================================
    assert orb["max_ext_vwap_atr"] == 10.0
    assert orb["max_ext_vwap_atr_long"] == 10.0
    assert orb["min_vol_z"] == 0.0
    assert orb["max_dist_orb_atr"] == 0.0
    assert orb["max_stretch_atr"] == 10.0
    assert orb["max_rejection_wick_ratio"] == 0.0
    assert orb["max_dist_orb_atr_short"] == 3.0

    # Contradictory active leveraged_bull_etfs hard block in orb.py is removed
    strat = OpeningRangeBreakout(params=orb)
    df = _make_orb_short_df("TQQQ")
    facts = MarketFacts(
        distance_from_vwap_pct=-0.8,
        distance_from_open_pct=-0.9,
        distance_from_orb_pct=-0.4,
        volume_z=2.5,
        gap_pct=-0.5,
        is_extended=False,
        is_rejected=False,
        is_accepted=True,
    )
    ctx = StrategyContext(
        position=None,
        equity=100_000.0,
        regime=Regime.TREND_DOWN,
        now=df.index[-1].to_pydatetime(),
        event_type=EventType.EXPANSION,
        facts=facts,
        spy_regime=Regime.TREND_DOWN,
        spy_vwap_bias="below",
    )
    sig = strat.on_bar(ctx, "TQQQ", df)
    assert sig is not None and sig.action == SignalAction.ENTER_SHORT


def test_profitable_trades_orb_sym_early_long_confirmation():
    """Symmetric early_confirmation_until blocks unaccepted pre-10:00 LONG chases even when long_confirmation=False."""
    preset = json.loads(PRESET_PATH.read_text(encoding="utf-8"))
    orb_params = preset["strategies"]["orb"]["params"]
    assert orb_params["long_confirmation"] is False
    assert orb_params["early_confirmation_until"] == "10:00"
    strat = OpeningRangeBreakout(params=orb_params)

    def _long_df(end_hm: str, prev_close: float, vol_z_val: float) -> pd.DataFrame:
        idx = pd.date_range("2026-12-17 09:30", f"2026-12-17 {end_hm}", freq="1min", tz="America/New_York")
        rows = []
        for i in range(len(idx)):
            if i < 15:
                o, h, l, c = 100.0, 100.8, 99.5, 100.0
            elif i < len(idx) - 1:
                o, h, l, c = prev_close, max(prev_close + 0.2, 100.2), 99.8, prev_close
            else:
                o, h, l, c = 100.9, 101.6, 100.85, 101.5
            rows.append({
                "open": o, "high": h, "low": l, "close": c,
                "volume": 100_000.0, "vwap": 100.6, "atr14": 0.5,
                "vol_z": vol_z_val, "rsi14": 62.0, "ema20": 100.5, "ema50": 100.2,
            })
        return pd.DataFrame(rows, index=idx)

    facts = MarketFacts(
        distance_from_vwap_pct=0.9,
        distance_from_open_pct=1.5,
        distance_from_orb_pct=0.7,
        volume_z=0.8,
        gap_pct=0.4,
        is_extended=False,
        is_rejected=False,
        is_accepted=True,
    )

    # 1. Pre-10:00 unaccepted first break (prev close <= or_high=100.8, vol_z=0.8 < 2.0): blocked!
    df_pre = _long_df("09:50", prev_close=100.4, vol_z_val=0.8)
    ctx_pre = StrategyContext(
        position=None, equity=100_000.0, regime=Regime.TREND_UP,
        now=df_pre.index[-1].to_pydatetime(), event_type=EventType.EXPANSION, facts=facts,
    )
    assert strat.on_bar(ctx_pre, "NVDA", df_pre) is None

    # 2. Pre-10:00 accepted hold (prev close 101.1 > or_high=100.8): allowed!
    strat.reset()
    df_acc = _long_df("09:51", prev_close=101.1, vol_z_val=0.8)
    ctx_acc = StrategyContext(
        position=None, equity=100_000.0, regime=Regime.TREND_UP,
        now=df_acc.index[-1].to_pydatetime(), event_type=EventType.EXPANSION, facts=facts,
    )
    sig_acc = strat.on_bar(ctx_acc, "NVDA", df_acc)
    assert sig_acc is not None and sig_acc.action == SignalAction.ENTER_LONG

    # 3. Post-10:00 (10:05) unaccepted break with long_confirmation=False: allowed without all-day choke!
    strat.reset()
    df_post = _long_df("10:05", prev_close=100.4, vol_z_val=0.8)
    ctx_post = StrategyContext(
        position=None, equity=100_000.0, regime=Regime.TREND_UP,
        now=df_post.index[-1].to_pydatetime(), event_type=EventType.EXPANSION, facts=facts,
    )
    sig_post = strat.on_bar(ctx_post, "NVDA", df_post)
    assert sig_post is not None and sig_post.action == SignalAction.ENTER_LONG


def test_profitable_trades_deterministic_gemini_derisks_not_hard_rejects():
    council = GeminiAgentCouncil(api_key="", enabled=True)
    times = pd.date_range("2026-12-17 10:00", periods=30, freq="1min", tz="America/New_York")
    df = pd.DataFrame(
        {
            "open": 100.0,
            "high": 100.4,
            "low": 99.6,
            "close": 100.0,
            "volume": 50_000.0,
            "vwap": 101.0,
            "atr14": 1.0,
            "vol_z": -0.2,
            "rsi14": 40.0,
            "ema20": 100.5,
            "ema50": 101.0,
        },
        index=times,
    )
    sig = Signal(
        symbol="AMD",
        action=SignalAction.ENTER_SHORT,
        confidence=0.75,
        strategy="orb",
        reason="ORB breakdown",
        price=100.0,
        stop_loss=101.5,
        take_profit=96.0,
    )
    # Non-mechanical deterministic trap (replay or live _det_first): DERISK 0.30x, council_rejected=False
    det_dec = council._deterministic_evaluate_entry(sig, "AMD", df, degraded=False)
    assert det_dec.verdict == "DERISK"
    assert det_dec.council_rejected is False

    # Mechanically invalid input (wrong-side stop): stays REJECTED with council_rejected=True
    bad_sig = sig.model_copy(update={"stop_loss": 99.0})
    mech_dec = council._deterministic_evaluate_entry(bad_sig, "AMD", df, degraded=False)
    assert mech_dec.verdict == "REJECTED"
    assert mech_dec.council_rejected is True


@pytest.mark.asyncio
async def test_profitable_trades_self_improve_and_zero_qty_quarantine():
    # 1. Unrelated drift (expectancy_prior_strength=5.0) must NOT clobber preset ORB params
    eng = _mk_engine()
    orb = SimpleNamespace(
        name="orb",
        params={"min_vol_z": 0.0, "max_ext_vwap_atr": 10.0, "max_ext_vwap_atr_long": 10.0},
    )
    eng.strategies = [orb]
    si = SelfImprovementEngine()
    si.champion = ParamSet(expectancy_prior_strength=5.0)  # ORB fields match defaults (0.5, 4.5)
    eng.risk = SimpleNamespace(self_improve=si)
    eng._apply_self_improve_params()
    assert orb.params == {"min_vol_z": 0.0, "max_ext_vwap_atr": 10.0, "max_ext_vwap_atr_long": 10.0}

    # Explicit ORB promotion still applies only the changed field
    si.champion = ParamSet(orb_min_vol_z=1.4, expectancy_prior_strength=5.0)
    eng._apply_self_improve_params()
    assert orb.params["min_vol_z"] == pytest.approx(1.4)
    assert orb.params["max_ext_vwap_atr"] == 10.0

    # 2. Zero-qty unattributed CANCELED status Fill is NOT quarantined as a foreign fill
    eng._quarantine_foreign_fill = MagicMock()
    eng.broker.poll_fills = AsyncMock(
        return_value=[
            Fill(
                order_id="amd-canceled-1",
                symbol="AMD",
                side=OrderSide.BUY,
                qty=0.0,
                price=0.0,
                ts=NOW,
                order_status=OrderStatus.CANCELED,
            )
        ]
    )
    eng.portfolio = SimpleNamespace(_lots={}, trades=[])
    await eng._drain_fills(NOW)
    eng._quarantine_foreign_fill.assert_not_called()


# ---------------------------------------------------------------------------
# G2: Peak-R harvesting & bank floor (4 tests matching "peak_r_harvest")
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_peak_r_harvest_extended_runner_progressive_tiers(monkeypatch):
    monkeypatch.setenv("BOT_RUNNER_LADDER", "1")
    monkeypatch.setenv("BOT_LADDER_ARM_R", "2.0")
    monkeypatch.setenv("BOT_BE_ARM_R", "1.2")
    monkeypatch.setenv("BOT_GREEN_FLOOR_R", "0.2")
    monkeypatch.setenv("BOT_RUNNER_TRAIL_BUFFER_R", "1.50")

    cases = [(2.0, 0.65), (3.0, 0.72), (4.0, 0.75), (5.0, 0.80), (8.0, 0.85)]
    for peak_r, pct in cases:
        # Long
        b_l = PaperBroker(starting_cash=100_000, slippage_bps=0, fill_market_on="immediate")
        eng_l = _mk_engine(b_l)
        eng_l.portfolio._lots["L"] = SimpleNamespace(strategy="orb", initial_risk_per_share=1.0, entry_ts=NOW)
        eng_l._runner_extended_symbols.add("L")
        pos_l = Position(symbol="L", qty=10, avg_entry_price=100.0, market_price=100.0 + peak_r, stop_loss=99.0)
        df_l = pd.DataFrame([{"open": 100.0, "high": 100.0 + peak_r, "low": 100.0, "close": 100.0 + peak_r, "atr14": 1.0}])
        await eng_l._protect_open_winners([pos_l], {"L": df_l})
        assert eng_l._active_stops["L"] == pytest.approx(round(100.0 + peak_r * pct, 2), abs=0.01)

        # Short
        b_s = PaperBroker(starting_cash=100_000, slippage_bps=0, fill_market_on="immediate")
        eng_s = _mk_engine(b_s)
        eng_s.portfolio._lots["S"] = SimpleNamespace(strategy="orb", initial_risk_per_share=1.0, entry_ts=NOW)
        eng_s._runner_extended_symbols.add("S")
        pos_s = Position(symbol="S", qty=-10, avg_entry_price=100.0, market_price=100.0 - peak_r, stop_loss=101.0)
        df_s = pd.DataFrame([{"open": 100.0, "high": 100.0, "low": 100.0 - peak_r, "close": 100.0 - peak_r, "atr14": 1.0}])
        await eng_s._protect_open_winners([pos_s], {"S": df_s})
        assert eng_s._active_stops["S"] == pytest.approx(round(100.0 - peak_r * pct, 2), abs=0.01)


def test_peak_r_harvest_trail_candidate_aligns_tiers(monkeypatch):
    monkeypatch.setenv("BOT_TRAIL_AFTER_PROOF", "1")
    for peak_r, pct in [(2.0, 0.65), (3.0, 0.72), (4.0, 0.75), (5.0, 0.80), (8.0, 0.85)]:
        eng = _mk_engine()
        eng.risk_config = eng.risk_config.model_copy(update={"bot_proof_r": 0.5, "bot_incubation_minutes": 0.0})
        eng.portfolio._lots["T"] = SimpleNamespace(strategy="orb", initial_risk_per_share=1.0, entry_ts=NOW - timedelta(minutes=20))
        eng._peak_r["T"] = peak_r
        eng._trail_water["T"] = 100.0 + peak_r
        pos = Position(symbol="T", qty=10, avg_entry_price=100.0, market_price=100.0 + peak_r, stop_loss=99.0, trail_stop_dist=5.0)
        # Wide trail_dist (5.0) ensures be_stop drives the candidate floor
        cand = eng._trail_candidate(pos, 100.0 + peak_r, 100.0, now=NOW)
        assert cand == pytest.approx(round(100.0 + peak_r * pct, 2), abs=0.01)


@pytest.mark.asyncio
async def test_peak_r_harvest_bank_1r_not_blocked_under_250_risk_cap(monkeypatch):
    monkeypatch.delenv("BOT_MIN_BANK_PROFIT_USD", raising=False)
    monkeypatch.setenv("BOT_BANK_1R", "1")
    monkeypatch.setenv("BOT_ALL_OR_NOTHING_EXIT", "0")
    monkeypatch.setenv("BOT_SCALE_OUT_TARGET_R", "1.0")
    assert Settings(_env_file=None).min_bank_profit_usd == 0.0

    b = PaperBroker(starting_cash=100_000, slippage_bps=0, fill_market_on="immediate")
    b.resize_protective_orders = AsyncMock(return_value=True)
    eng = _mk_engine(b)
    eng.risk_config = eng.risk_config.model_copy(update={"defer_runner_partials": False})
    eng._submit_reduction = AsyncMock(return_value=SimpleNamespace(status="filled"))
    # Initial risk = 100 * $2 = $200 (<= $250 cap). At +1.25R (>= 1.20R BE arm),
    # 1/3 bank (33 sh * $2.50) = $82.50 (< old $100 floor!).
    eng.portfolio._lots["CAP"] = SimpleNamespace(strategy="momentum", initial_risk_per_share=2.0, entry_ts=NOW)
    pos = Position(symbol="CAP", qty=100, avg_entry_price=100.0, market_price=102.50, stop_loss=98.0)
    df = pd.DataFrame([{"open": 101.0, "high": 102.50, "low": 100.8, "close": 102.50, "atr14": 1.0}])
    await eng._protect_open_winners([pos], {"CAP": df})
    eng._submit_reduction.assert_awaited_once()
    assert eng._submit_reduction.call_args[0][0].qty == 33.0


@pytest.mark.asyncio
async def test_peak_r_harvest_preserves_breathing_room_below_2r(monkeypatch):
    monkeypatch.setenv("BOT_RUNNER_LADDER", "1")
    monkeypatch.setenv("BOT_LADDER_ARM_R", "1.5")
    monkeypatch.setenv("BOT_BE_ARM_R", "1.2")
    monkeypatch.setenv("BOT_GREEN_FLOOR_R", "0.20")
    monkeypatch.setenv("BOT_RUNNER_TRAIL_BUFFER_R", "1.50")

    b = PaperBroker(starting_cash=100_000, slippage_bps=0, fill_market_on="immediate")
    eng = _mk_engine(b)
    eng.portfolio._lots["BR"] = SimpleNamespace(strategy="orb", initial_risk_per_share=1.0, entry_ts=NOW)
    eng._runner_extended_symbols.add("BR")
    # At peak_r=1.6 (< 2.0), floor anchors at green_r=0.20R instead of choking at +1.0R
    pos = Position(symbol="BR", qty=10, avg_entry_price=100.0, market_price=101.6, stop_loss=99.0)
    df = pd.DataFrame([{"open": 100.8, "high": 101.6, "low": 100.7, "close": 101.6, "atr14": 1.0}])
    await eng._protect_open_winners([pos], {"BR": df})
    assert eng._active_stops["BR"] == pytest.approx(100.20, abs=0.01)


# ---------------------------------------------------------------------------
# G4: Preset, DB, self_improve reset, .env & launcher harmony (1 test matching "sync_and_env")
# ---------------------------------------------------------------------------

def test_sync_and_env_preset_db_and_launchers_aligned(tmp_path):
    preset = json.loads(PRESET_PATH.read_text(encoding="utf-8"))
    assert validate_preset(preset) == []
    computed = preset_hash(preset)
    assert preset["content_hash"] == computed

    db = Database(DB_PATH)
    assert db.get_setting("preset_hash", mode="paper") == computed
    defs = ParamSet.defaults()

    # Verify import_active_preset resets stale self_improve ORB champion fields in a temp DB
    tmp_db = Database(tmp_path / "sync_test.db")
    tmp_db.set_setting(
        "risk_state",
        {
            "self_improve": {
                "champion": {"orb_min_vol_z": 1.0, "orb_max_ext_vwap_atr": 2.5, "expectancy_prior_strength": 5.0},
                "shadows": [{"name": "champion", "params": {"orb_min_vol_z": 1.0, "orb_max_ext_vwap_atr": 2.5}}],
            }
        },
        mode="paper",
    )
    assert import_active_preset(tmp_db, "paper", PRESET_PATH) is not None
    tmp_champ = tmp_db.get_setting("risk_state", mode="paper")["self_improve"]["champion"]
    assert tmp_champ["orb_min_vol_z"] == defs.orb_min_vol_z
    assert tmp_champ["orb_max_ext_vwap_atr"] == defs.orb_max_ext_vwap_atr
    assert tmp_champ["expectancy_prior_strength"] == 5.0

    # Parse active (non-commented) .env assignments (last assignment wins)
    env_vals: dict[str, str] = {}
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        env_vals[k.strip()] = v.strip()
    assert float(env_vals["BOT_BE_ARM_R"]) == 1.20
    assert float(env_vals["BOT_GREEN_FLOOR_R"]) == 0.20
    assert float(env_vals["BOT_LADDER_ARM_R"]) == 2.00
    assert float(env_vals["BOT_LADDER_BUFFER_R"]) == 1.00
    assert float(env_vals["BOT_MIN_BANK_PROFIT_USD"]) == 0.0

    # Launchers match .env defaults
    ps1 = (ROOT / "start.ps1").read_text(encoding="utf-8")
    sh = (ROOT / "start.sh").read_text(encoding="utf-8")
    for k, expected in [
        ("BOT_BE_ARM_R", "1.20"),
        ("BOT_GREEN_FLOOR_R", "0.20"),
        ("BOT_LADDER_ARM_R", "2.00"),
        ("BOT_LADDER_BUFFER_R", "1.00"),
        ("BOT_MIN_BANK_PROFIT_USD", "0.0"),
    ]:
        assert re.search(rf'^    "{k}"\s*=\s*"{re.escape(expected)}"', ps1, re.M), f"start.ps1 mismatch for {k}"
        assert re.search(rf'^export {k}="\$\{{{k}:-{re.escape(expected)}\}}"', sh, re.M), f"start.sh mismatch for {k}"
