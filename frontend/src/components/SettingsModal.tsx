import { useState } from "react";
import { api } from "../api";
import { useStore } from "../store";
import type { RiskConfig } from "../types";
import { Modal } from "./Modal";

const FIELDS: { key: keyof RiskConfig; label: string; hint: string; step?: number }[] = [
  { key: "risk_per_trade_pct", label: "Risk per trade %", hint: "Suggested: 0.5% – 2.0% | % of equity risked between entry and stop loss (No limit)", step: 0.1 },
  { key: "max_position_pct", label: "Max position %", hint: "Suggested: 20% – 50% | Maximum position capital ceiling vs account equity", step: 1 },
  { key: "max_open_positions", label: "Max open positions", hint: "Suggested: 4 – 12 | Maximum concurrent active trades across all symbols" },
  { key: "max_daily_loss_pct", label: "Max daily loss % (Session halt)", hint: "Suggested: 2.0% – 5.0% | Session circuit breaker halts trading for the day", step: 0.5 },
  { key: "max_drawdown_pct", label: "Max drawdown % (Kill switch)", hint: "Suggested: 10% – 25% | Global emergency halt until manually reset", step: 1 },
  { key: "consecutive_loss_limit", label: "Loss streak limit", hint: "Suggested: 3 – 5 | Consecutive account losses before triggering cooldown" },
  { key: "cooldown_minutes", label: "Cooldown minutes", hint: "Suggested: 15 – 60 min | Global pause duration after a streak limit (0 to disable)" },
  { key: "strategy_consecutive_loss_limit", label: "Strategy loss streak limit", hint: "Suggested: 2 – 4 | Losses in a row on a single strategy before it pauses" },
  { key: "strategy_cooldown_minutes", label: "Strategy cooldown minutes", hint: "Suggested: 15 – 45 min | How long a strategy stays paused (0 to disable)" },
  { key: "symbol_cooldown_minutes", label: "Symbol cooldown minutes", hint: "Suggested: 15 – 60 min | Per-ticker lockout after a loss on that symbol (0 to disable)" },
  { key: "no_entry_minutes_before_close", label: "No entries before close (min)", hint: "Suggested: 30 min (15:30 ET) | Stop opening new trade positions before close" },
  { key: "flatten_minutes_before_close", label: "Flatten before close (min)", hint: "Suggested: 5 min (15:55 ET) | Automatically close all open positions for EOD" },
  { key: "eod_decay_guard_minutes", label: "EOD decay cutoff (min)", hint: "Suggested: 30 min (15:30 ET) | Closes stagnant/losing trades before 16:00 ET close" },
  { key: "daily_profit_lock_arm_pct", label: "Profit lock trigger %", hint: "Suggested: 2.0% ($2,000 on $100k) | Session profit milestone that arms the trailing lock", step: 0.1 },
  { key: "daily_profit_lock_giveback_pct", label: "Max profit giveback %", hint: "Suggested: 25% | Max giveback from peak before locking profit and halting session", step: 1 },
  { key: "max_daily_trades", label: "Max daily trades", hint: "Suggested: 25 – 100 | Hard cap on total entries permitted per session" },
  { key: "ml_confidence_threshold", label: "AI confidence threshold", hint: "Suggested: 0.50 – 0.60 | Minimum ML model probability required to trade (0-1)", step: 0.01 },
];

export function SettingsModal(props: { onClose: () => void }) {
  const status = useStore((s) => s.status);
  const strategies = useStore((s) => s.strategies);
  const setStrategies = useStore((s) => s.setStrategies);
  const showToast = useStore((s) => s.showToast);
  const initial = status?.risk?.config;
  const [draft, setDraft] = useState<Record<string, string>>(() => {
    const d: Record<string, string> = {};
    if (initial) {
      for (const f of FIELDS) d[f.key] = String(initial[f.key]);
    }
    return d;
  });
  const [saving, setSaving] = useState(false);

  async function toggleStrategy(name: string, enabled: boolean) {
    try {
      await api.updateStrategy(name, { enabled });
      setStrategies(await api.strategies());
    } catch (e) {
      showToast("error", (e as Error).message);
    }
  }

  async function save() {
    const payload: Record<string, number> = {};
    for (const f of FIELDS) {
      const v = Number(draft[f.key]);
      if (!Number.isFinite(v)) {
        showToast("error", `Invalid value for ${f.label}`);
        return;
      }
      payload[f.key] = v;
    }
    setSaving(true);
    try {
      await api.updateRisk(payload);
      const s = await api.status();
      useStore.getState().setStatus(s);
      showToast("info", "Settings saved successfully");
      props.onClose();
    } catch (e) {
      showToast("error", (e as Error).message);
    } finally {
      setSaving(false);
    }
  }

  return (
    <Modal title="Settings — Risk & Engine" onClose={props.onClose}>
      <div className="modal-body">
        <div className="form-grid">
          {FIELDS.map((f) => (
            <div className="field" key={f.key}>
              <label>{f.label}</label>
              <input
                type="number"
                className="num"
                step={f.step ?? 1}
                value={draft[f.key] ?? ""}
                onChange={(e) => setDraft({ ...draft, [f.key]: e.target.value })}
              />
              <span className="hint">{f.hint}</span>
            </div>
          ))}
        </div>

        <div style={{ marginTop: 18, borderTop: "1px solid var(--border)", paddingTop: 12 }}>
          <div className="muted" style={{ fontSize: 12, marginBottom: 8 }}>
            <b>Strategies</b> — changes apply immediately
          </div>
          <div>
            {strategies.map((s) => (
              <div className="strat-row" key={s.name}>
                <div className="info">
                  <div className="name">{s.name}</div>
                  <div className="desc" title={s.description}>{s.description}</div>
                </div>
                <button
                  className={`switch ${s.enabled ? "on" : ""}`}
                  onClick={() => toggleStrategy(s.name, !s.enabled)}
                  title={s.enabled ? "Disable" : "Enable"}
                />
              </div>
            ))}
            {strategies.length === 0 && <div className="empty-state">Strategies unavailable</div>}
          </div>
        </div>

        <div style={{ marginTop: 18, borderTop: "1px solid var(--border)", paddingTop: 12 }}>
          <div className="muted" style={{ fontSize: 12, lineHeight: 1.7 }}>
            <b>Environment</b> (from <span className="mono">.env</span>, restart to change):
            data provider <b>{status?.provider ?? "—"}</b> · broker <b>{status?.broker ?? "auto"}</b> ·
            Alpaca keys <b>{status?.has_alpaca_keys ? "configured" : "not set"}</b> ·
            live trading <b>{status?.live_trading_enabled ? "ENABLED" : "disabled"}</b>
            <br />
            AI model: <b>{status?.model.trained ? `trained (${status.model.samples} samples)` : "heuristic (untrained)"}</b>
          </div>
        </div>
      </div>
      <div className="modal-foot">
        <button className="btn ghost" onClick={props.onClose}>Cancel</button>
        <button className="btn primary" onClick={save} disabled={saving}>
          {saving ? "Saving…" : "Save settings"}
        </button>
      </div>
    </Modal>
  );
}
