import { useEffect, useRef, useState } from "react";
import { api } from "../api";
import { useStore } from "../store";
import type { RiskConfig } from "../types";
import { Modal } from "./Modal";

const FIELDS: { key: keyof RiskConfig; label: string; hint: string; step?: number }[] = [
  { key: "risk_per_trade_pct", label: "Risk per trade %", hint: "Suggested: 0.5% – 2.0% | % of equity risked between entry and stop loss (No limit)", step: 0.1 },
  { key: "max_position_pct", label: "Max position %", hint: "Suggested: 20% – 50% | Maximum position capital ceiling vs account equity", step: 1 },
  { key: "max_open_positions", label: "Max open positions", hint: "Suggested: 4 – 12 | Maximum concurrent active trades across all symbols" },
  // =============================================================================
  // [MODIFIED 2026-11-06]: Update max_daily_loss_pct label to reflect disabled session halt
  // ORIGINAL INTENT: Label indicated max_daily_loss_pct triggered a session circuit breaker halt.
  // REASON FOR CHANGE: Session circuit breaker halts disabled per user directive.
  // SAFE ROLLBACK: Previous line preserved below.
  // -----------------------------------------------------------------------------
  // [PREVIOUS CODE - PRESERVED]:
  // { key: "max_daily_loss_pct", label: "Max daily loss % (Session halt)", hint: "Suggested: 2.0% – 5.0% | Session circuit breaker halts trading for the day", step: 0.5 },
  // -----------------------------------------------------------------------------
  // [NEW CODE]:
  { key: "max_daily_loss_pct", label: "Max daily loss % (Disabled)", hint: "Inactive | Session circuit breaker and daily halts are disabled", step: 0.5 },
  // =============================================================================
  { key: "max_drawdown_pct", label: "Max drawdown % (Kill switch)", hint: "Suggested: 10% – 25% | Global emergency halt until manually reset", step: 1 },
  { key: "consecutive_loss_limit", label: "Loss streak limit", hint: "Suggested: 3 – 5 | Consecutive account losses before triggering cooldown" },
  { key: "cooldown_minutes", label: "Cooldown minutes", hint: "Suggested: 15 – 60 min | Global pause duration after a streak limit (0 to disable)" },
  { key: "strategy_consecutive_loss_limit", label: "Strategy loss streak limit", hint: "Suggested: 2 – 4 | Losses in a row on a single strategy before it pauses" },
  { key: "strategy_cooldown_minutes", label: "Strategy cooldown minutes", hint: "Suggested: 15 – 45 min | How long a strategy stays paused (0 to disable)" },
  { key: "symbol_cooldown_minutes", label: "Symbol cooldown minutes", hint: "Suggested: 15 – 60 min | Per-ticker lockout after a loss on that symbol (0 to disable)" },
  { key: "no_entry_minutes_before_close", label: "No entries before close (min)", hint: "Suggested: 30 min (15:30 ET) | Stop opening new trade positions before close" },
  { key: "flatten_minutes_before_close", label: "Flatten before close (min)", hint: "Suggested: 5 min (15:55 ET) | Automatically close all open positions for EOD" },
  { key: "max_daily_trades", label: "Max daily trades", hint: "Suggested: 25 – 100 | Hard cap on total entries permitted per session" },
  { key: "ml_confidence_threshold", label: "AI confidence threshold", hint: "Suggested: 0.50 – 0.60 | Minimum ML model probability required to trade (0-1)", step: 0.01 },
];

export function SettingsModal(props: { onClose: () => void }) {
  const status = useStore((s) => s.status);
  const strategies = useStore((s) => s.strategies);
  const setStrategies = useStore((s) => s.setStrategies);
  const showToast = useStore((s) => s.showToast);
  const initial = status?.risk?.config;
  // =============================================================================
  // [MODIFIED 2026-11-02]: Synchronize SettingsModal form state when status.risk.config arrives
  // ORIGINAL INTENT: Loaded initial values once on mount; if status was null, draft stayed empty.
  // REASON FOR CHANGE: Opening Settings before WebSocket bootstrap populated all fields with blank/NaN.
  // SAFE ROLLBACK: Previous state declarations preserved below.
  // -----------------------------------------------------------------------------
  // [PREVIOUS CODE - PRESERVED]:
  // const [draft, setDraft] = useState<Record<string, string>>(() => {
  //   const d: Record<string, string> = {};
  //   if (initial) {
  //     for (const f of FIELDS) d[f.key] = String(initial[f.key]);
  //   }
  //   return d;
  // });
  // const [saving, setSaving] = useState(false);
  // const [geminiEnabled, setGeminiEnabled] = useState(() => status?.gemini?.enabled ?? true);
  // const [geminiModel, setGeminiModel] = useState(() => status?.gemini?.model ?? "gemini-3.8-flash");
  // const [allowShorts, setAllowShorts] = useState(() => status?.risk?.config?.allow_short_trades ?? false);
  // const [incubationMinutes, setIncubationMinutes] = useState(() => status?.risk?.config?.bot_incubation_minutes ?? 15);
  // -----------------------------------------------------------------------------
  // [NEW CODE]:
  const [draft, setDraft] = useState<Record<string, string>>(() => {
    const d: Record<string, string> = {};
    if (initial) {
      for (const f of FIELDS) d[f.key] = String(initial[f.key] ?? "");
    }
    return d;
  });
  const [saving, setSaving] = useState(false);
  const [toggling, setToggling] = useState<string | null>(null);
  // No invented model default: empty until the backend reports its model.
  const [geminiEnabled, setGeminiEnabled] = useState(() => status?.gemini?.enabled ?? true);
  const [geminiModel, setGeminiModel] = useState(() => status?.gemini?.model ?? "");
  const [allowShorts, setAllowShorts] = useState(() => status?.risk?.config?.allow_short_trades ?? false);
  const [incubationMinutes, setIncubationMinutes] = useState<string>(
    () => String(status?.risk?.config?.bot_incubation_minutes ?? 15));
  // Dirty guards: status ticks replace status.risk.config/gemini objects
  // constantly; sync effects must only seed fields the user has not
  // touched, never revert in-progress edits (including a field the user
  // deliberately blanked).
  const dirty = useRef({ draft: false, gemini: false, shorts: false, incubation: false });

  useEffect(() => {
    if (initial && !dirty.current.draft) {
      setDraft((prev) => {
        const updated: Record<string, string> = { ...prev };
        let hasChanges = false;
        for (const f of FIELDS) {
          if (updated[f.key] == null || updated[f.key] === "") {
            updated[f.key] = String(initial[f.key] ?? "");
            hasChanges = true;
          }
        }
        return hasChanges ? updated : prev;
      });
    }
    if (initial?.allow_short_trades != null && !dirty.current.shorts) {
      setAllowShorts(initial.allow_short_trades);
    }
    if (initial?.bot_incubation_minutes != null && !dirty.current.incubation) {
      setIncubationMinutes(String(initial.bot_incubation_minutes));
    }
  }, [initial]);

  useEffect(() => {
    if (status?.gemini && !dirty.current.gemini) {
      setGeminiEnabled(status.gemini.enabled);
      if (status.gemini.model) setGeminiModel(status.gemini.model);
    }
  }, [status?.gemini]);
  // =============================================================================
  const geminiHasKey = status?.gemini?.has_key ?? false;

  async function toggleStrategy(name: string, enabled: boolean) {
    if (toggling) return;
    setToggling(name);
    try {
      await api.updateStrategy(name, { enabled });
      setStrategies(await api.strategies());
    } catch (e) {
      showToast("error", (e as Error).message);
    } finally {
      setToggling(null);
    }
  }

  async function save() {
    const payload: Record<string, number | boolean> = {};
    for (const f of FIELDS) {
      const raw = (draft[f.key] ?? "").trim();
      const v = Number(raw);
      // Blank is invalid, not 0: Number("") === 0 silently zeroed limits.
      if (raw === "" || !Number.isFinite(v)) {
        showToast("error", `Invalid value for ${f.label}`);
        return;
      }
      payload[f.key] = v;
    }
    const incubation = Number(incubationMinutes.trim());
    if (incubationMinutes.trim() === "" || !Number.isFinite(incubation)
        || incubation < 0 || incubation > 120) {
      showToast("error", "Incubation window must be 0-120 minutes");
      return;
    }
    payload.allow_short_trades = allowShorts;
    payload.bot_incubation_minutes = incubation;
    setSaving(true);
    // Two requests, not atomic: say exactly which half landed.
    try {
      await api.updateRisk(payload as Partial<RiskConfig>);
    } catch (e) {
      showToast("error", `Risk settings not saved: ${(e as Error).message}`);
      setSaving(false);
      return;
    }
    try {
      await api.updateGeminiSettings({
        enabled: geminiEnabled,
        ...(geminiModel ? { model: geminiModel } : {}),
      });
    } catch (e) {
      showToast("error",
        `Risk settings saved, but Gemini settings failed: ${(e as Error).message}`);
      setSaving(false);
      return;
    }
    try {
      const s = await api.status();
      useStore.getState().setStatus(s);
      showToast("info", "Settings saved successfully");
      props.onClose();
    } catch (e) {
      showToast("error", `Settings saved, but status refresh failed: ${(e as Error).message}`);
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
              <label htmlFor={`setting-${f.key}`}>{f.label}</label>
              {/* =============================================================================
              // [MODIFIED 2026-11-11]: Add id and name attributes for accessibility & DOM compliance
              // ORIGINAL INTENT: Risk settings input lacked id/name attributes.
              // REASON FOR CHANGE: Form fields must have id or name attributes to satisfy browser accessibility audits.
              // SAFE ROLLBACK: Previous element preserved below.
              // -----------------------------------------------------------------------------
              // [PREVIOUS CODE - PRESERVED]:
              // <input
              //   type="number"
              //   className="num"
              //   step={f.step ?? 1}
              //   value={draft[f.key] ?? ""}
              //   onChange={(e) => setDraft({ ...draft, [f.key]: e.target.value })}
              // />
              // -----------------------------------------------------------------------------
              // [NEW CODE]: */}
              <input
                id={`setting-${f.key}`}
                name={f.key}
                type="number"
                className="num"
                step={f.step ?? 1}
                value={draft[f.key] ?? ""}
                onChange={(e) => { dirty.current.draft = true; setDraft({ ...draft, [f.key]: e.target.value }); }}
              />
              {/* ============================================================================= */}
              <span className="hint">{f.hint}</span>
            </div>
          ))}
        </div>

        <div style={{ marginTop: 18, borderTop: "1px solid var(--border)", paddingTop: 12 }}>
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 10 }}>
            <div>
              <div style={{ fontSize: 13, fontWeight: 700 }}>Gemini AI Agent Council & Execution Mandate</div>
              <div className="muted" style={{ fontSize: 11 }}>
                Primary LLM risk auditor & quantitative trap detector
              </div>
            </div>
            <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
              <span className="badge gemini" style={{ fontSize: 10 }}>
                {geminiEnabled ? (geminiHasKey ? `Live LLM (${geminiModel})` : "Local Quant Council") : "Disabled"}
              </span>
              <button
                type="button"
                aria-pressed={geminiEnabled}
                aria-label="Toggle Gemini Council"
                className={`switch ${geminiEnabled ? "on" : ""}`}
                onClick={() => { dirty.current.gemini = true; setGeminiEnabled(!geminiEnabled); }}
                title={geminiEnabled ? "Disable Gemini Council" : "Enable Gemini Council"}
              />
            </div>
          </div>
          <div className="form-grid" style={{ marginTop: 8 }}>
            <div className="field">
              <label htmlFor="settings-gemini-model-select">Gemini Model</label>
              {/* =============================================================================
              // [MODIFIED 2026-11-11]: Add id and name attributes for accessibility & DOM compliance
              // ORIGINAL INTENT: Gemini model select, mandate select, and incubation input lacked id/name attributes.
              // REASON FOR CHANGE: Form fields must have id or name attributes to satisfy browser accessibility audits.
              // SAFE ROLLBACK: Previous elements preserved below.
              // -----------------------------------------------------------------------------
              // [PREVIOUS CODE - PRESERVED]:
              // <select
              //   value={geminiModel}
              //   onChange={(e) => setGeminiModel(e.target.value)}
              //   disabled={!geminiEnabled}
              //   ...
              // >
              // -----------------------------------------------------------------------------
              // [NEW CODE]: */}
              <select
                id="settings-gemini-model-select"
                name="geminiModel"
                value={geminiModel}
                onChange={(e) => { dirty.current.gemini = true; setGeminiModel(e.target.value); }}
                disabled={!geminiEnabled}
                style={{
                  padding: "6px 8px",
                  background: "var(--panel-2)",
                  border: "1px solid var(--border-strong)",
                  borderRadius: 6,
                  color: "var(--text)",
                }}
              >
                {!geminiModel && <option value="">(backend default)</option>}
                {geminiModel && !["gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-pro-latest"].includes(geminiModel) && (
                  <option value={geminiModel}>{geminiModel} (current)</option>
                )}
                <option value="gemini-3.5-flash">gemini-3.5-flash (Recommended: Fast & High Conviction)</option>
                <option value="gemini-3.5-flash-lite">gemini-3.5-flash-lite (Ultra Low Latency)</option>
                <option value="gemini-pro-latest">gemini-pro-latest (Deep Macro Reasoning)</option>
              </select>
              {/* ============================================================================= */}
              <span className="hint">
                API Key: {geminiHasKey ? "Configured in .env" : "Not set (using deterministic institutional fallback)"}
              </span>
            </div>
            <div className="field">
              <label htmlFor="settings-direction-mandate-select">Direction Mandate</label>
              {/* =============================================================================
              // [PREVIOUS CODE - PRESERVED]:
              // <select
              //   value={allowShorts ? "both" : "long_only"}
              //   onChange={(e) => setAllowShorts(e.target.value === "both")}
              //   ...
              // >
              // -----------------------------------------------------------------------------
              // [NEW CODE]: */}
              <select
                id="settings-direction-mandate-select"
                name="directionMandate"
                value={allowShorts ? "both" : "long_only"}
                onChange={(e) => { dirty.current.shorts = true; setAllowShorts(e.target.value === "both"); }}
                style={{
                  padding: "6px 8px",
                  background: "var(--panel-2)",
                  border: "1px solid var(--border-strong)",
                  borderRadius: 6,
                  color: "var(--text)",
                }}
              >
                <option value="long_only">Long-Only (Prohibit shorting to eliminate squeeze losses)</option>
                <option value="both">Long and Short</option>
              </select>
              {/* ============================================================================= */}
              <span className="hint">
                Focuses 100% of capital on upside momentum breakout runners.
              </span>
            </div>
            <div className="field">
              <label htmlFor="settings-incubation-window-input">Incubation Holding Window (Minutes)</label>
              {/* =============================================================================
              // [PREVIOUS CODE - PRESERVED]:
              // <input
              //   type="number"
              //   min="0"
              //   max="120"
              //   step="1"
              //   value={incubationMinutes}
              //   onChange={(e) => setIncubationMinutes(Number(e.target.value))}
              //   ...
              // />
              // -----------------------------------------------------------------------------
              // [NEW CODE]: */}
              <input
                id="settings-incubation-window-input"
                name="incubationMinutes"
                type="number"
                min="0"
                max="120"
                step="1"
                value={incubationMinutes}
                onChange={(e) => { dirty.current.incubation = true; setIncubationMinutes(e.target.value); }}
                style={{
                  padding: "6px 8px",
                  background: "var(--panel-2)",
                  border: "1px solid var(--border-strong)",
                  borderRadius: 6,
                  color: "var(--text)",
                }}
              />
              {/* ============================================================================= */}
              <span className="hint">
                Minimum time before allowing indicator exits (default 15m). Eliminates premature panic exits.
              </span>
            </div>
          </div>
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
                  type="button"
                  aria-pressed={s.enabled}
                  aria-label={`Toggle strategy ${s.name}`}
                  disabled={toggling === s.name}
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
            live trading <b>{status?.live_trading_enabled ? "ENABLED" : "disabled"}</b> ·
            Gemini AI <b>{status?.gemini?.enabled ? (status.gemini.has_key ? `active (${status.gemini.model})` : "local quant mode") : "disabled"}</b>
            <br />
            {/* =============================================================================
            [MODIFIED 2026-11-02]: Guard status?.model with optional chaining
            ORIGINAL INTENT: Evaluated status?.model.trained directly, risking crash if model is undefined.
            REASON FOR CHANGE: Prevent React unhandled exception if status payload lacks model.
            -----------------------------------------------------------------------------
            [PREVIOUS CODE - PRESERVED]:
            AI model: <b>{status?.model.trained ? `trained (${status.model.samples} samples)` : "heuristic (untrained)"}</b>
            -----------------------------------------------------------------------------
            [NEW CODE]: */}
            AI model: <b>{status?.model?.trained ? `trained (${status?.model?.samples ?? 0} samples)` : "heuristic (untrained)"}</b>
            {/* ============================================================================= */}
          </div>
        </div>
      </div>
      <div className="modal-foot">
        <button type="button" className="btn ghost" onClick={props.onClose}>Cancel</button>
        <button type="button" className="btn primary" onClick={save} disabled={saving}>
          {saving ? "Saving…" : "Save settings"}
        </button>
      </div>
    </Modal>
  );
}
