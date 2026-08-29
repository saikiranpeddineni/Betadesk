import { useState } from "react";
import { api } from "../api";
import { useStore } from "../store";
import type { RiskConfig } from "../types";
import { Modal } from "./Modal";

const FIELDS: { key: keyof RiskConfig; label: string; hint: string; step?: number }[] = [
  { key: "risk_per_trade_pct", label: "Risk per trade %", hint: "of equity risked between entry and stop", step: 0.1 },
  { key: "max_position_pct", label: "Max position %", hint: "cap on any single position vs equity", step: 1 },
  { key: "max_open_positions", label: "Max open positions", hint: "concurrent positions across all symbols" },
  { key: "max_daily_loss_pct", label: "Max daily loss %", hint: "halts trading for the session", step: 0.5 },
  { key: "max_drawdown_pct", label: "Max drawdown % (kill switch)", hint: "halts until manually reset", step: 1 },
  { key: "consecutive_loss_limit", label: "Loss streak limit", hint: "losses in a row before cooldown" },
  { key: "cooldown_minutes", label: "Cooldown minutes", hint: "pause after a loss streak" },
  { key: "strategy_consecutive_loss_limit", label: "Strategy loss streak limit", hint: "losses in a row before a strategy pauses" },
  { key: "strategy_cooldown_minutes", label: "Strategy cooldown minutes", hint: "how long a strategy stays paused after its loss streak" },
  { key: "symbol_cooldown_minutes", label: "Symbol cooldown minutes", hint: "per-ticker lockout after a loss on that symbol" },
  { key: "no_entry_minutes_before_close", label: "No entries before close (min)", hint: "stop opening new trades" },
  { key: "flatten_minutes_before_close", label: "Flatten before close (min)", hint: "close everything for the day" },
  { key: "max_daily_trades", label: "Max daily trades", hint: "hard cap on total entries per session" },
  { key: "ml_confidence_threshold", label: "AI confidence threshold", hint: "min ML probability to trade (0-1)", step: 0.05 },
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
      const saved = await api.updateRisk(payload);
      const savedNum = saved as unknown as Record<string, number>;
      const clamped = Object.entries(payload)
        .filter(([k, v]) => Math.abs(savedNum[k] - v) > 1e-9)
        .map(([k, v]) => `${k}: requested ${v}, applied ${savedNum[k]}`);
      const s = await api.status();
      useStore.getState().setStatus(s);
      if (clamped.length > 0) {
        showToast("error", `Saved with policy-ceiling clamps — raise RISK_CEILING_* in .env (restart needed) to go higher. ${clamped.join("; ")}`);
      } else {
        showToast("info", "Risk settings saved");
      }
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
