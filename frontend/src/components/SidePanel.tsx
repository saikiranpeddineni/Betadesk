import { useState } from "react";
import { api } from "../api";
import { fmtSigned, fmtTime, pnlClass } from "../format";
import { useStore } from "../store";
import { EquityChart } from "./EquityChart";

export function SidePanel() {
  return (
    <div className="side">
      <InsightsPanel />
      <PerformancePanel />
      <StrategiesPanel />
    </div>
  );
}

function InsightsPanel() {
  const insights = useStore((s) => s.insights);
  const model = useStore((s) => s.status?.model);
  const showToast = useStore((s) => s.showToast);
  const [training, setTraining] = useState(false);

  async function train() {
    setTraining(true);
    showToast("info", "Training AI model — this can take a minute…");
    try {
      const info = await api.trainModel(null, 30);
      showToast("info", `Model trained (AUC ${info.validation_auc ?? "n/a"})`);
    } catch (e) {
      showToast("error", (e as Error).message);
    } finally {
      setTraining(false);
    }
  }

  return (
    <div className="panel grow">
      <div className="panel-head">
        <span>AI Insights</span>
        <span className="faint" style={{ textTransform: "none", letterSpacing: 0 }}>
          {model?.trained ? "ML model" : "heuristic"}
        </span>
      </div>
      <div className="panel-body">
        {!model?.trained && (
          <div className="ai-banner">
            <span>Signals gated by transparent heuristic. Train the ML model on recent data for a data-driven gate.</span>
            <button className="btn sm primary" onClick={train} disabled={training}>
              {training ? "Training…" : "Train"}
            </button>
          </div>
        )}
        {insights.length === 0 && <div className="empty-state">Insights appear when the engine runs</div>}
        {insights.map((i) => (
          <div className={`insight ${i.severity}`} key={i.id}>
            <div className="t">
              <span>{i.title}</span>
              <span className="time num">{fmtTime(i.ts)}</span>
            </div>
            <div className="d">{i.detail}</div>
          </div>
        ))}
      </div>
    </div>
  );
}

function PerformancePanel() {
  const metrics = useStore((s) => s.metrics);
  const stats = metrics?.stats as Record<string, number | null> | undefined;
  const m = metrics?.metrics ?? {};

  return (
    <div className="panel" style={{ flexShrink: 0 }}>
      <div className="panel-head"><span>Performance</span></div>
      <EquityChart curve={metrics?.equity_curve ?? []} />
      <div className="kv-grid">
        <div className="kv">
          <div className="k">Trades</div>
          <div className="v num">{stats?.total_trades ?? 0}</div>
        </div>
        <div className="kv">
          <div className="k">Win rate</div>
          <div className="v num">{stats?.win_rate != null ? `${stats.win_rate}%` : "—"}</div>
        </div>
        <div className="kv">
          <div className="k">Realized P&L</div>
          <div className={`v num ${pnlClass(stats?.realized_pnl as number | null)}`}>
            {fmtSigned(stats?.realized_pnl as number | null)}
          </div>
        </div>
        <div className="kv">
          <div className="k">Profit factor</div>
          <div className="v num">{stats?.profit_factor ?? "—"}</div>
        </div>
        <div className="kv">
          <div className="k">Max drawdown</div>
          <div className="v num">{m.max_drawdown_pct != null ? `${m.max_drawdown_pct}%` : "—"}</div>
        </div>
        <div className="kv">
          <div className="k">Sharpe</div>
          <div className="v num">{m.sharpe ?? "—"}</div>
        </div>
      </div>
    </div>
  );
}

function StrategiesPanel() {
  const strategies = useStore((s) => s.strategies);
  const setStrategies = useStore((s) => s.setStrategies);
  const showToast = useStore((s) => s.showToast);

  async function toggle(name: string, enabled: boolean) {
    try {
      await api.updateStrategy(name, { enabled });
      setStrategies(await api.strategies());
    } catch (e) {
      showToast("error", (e as Error).message);
    }
  }

  return (
    <div className="panel" style={{ flexShrink: 0 }}>
      <div className="panel-head"><span>Strategies</span></div>
      <div>
        {strategies.map((s) => (
          <div className="strat-row" key={s.name}>
            <div className="info">
              <div className="name">{s.name}</div>
              <div className="desc" title={s.description}>{s.description}</div>
            </div>
            <button
              className={`switch ${s.enabled ? "on" : ""}`}
              onClick={() => toggle(s.name, !s.enabled)}
              title={s.enabled ? "Disable" : "Enable"}
            />
          </div>
        ))}
        {strategies.length === 0 && <div className="empty-state">Loading strategies…</div>}
      </div>
    </div>
  );
}
