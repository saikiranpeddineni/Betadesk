import { useState } from "react";
import { api } from "../api";
import { fmtSigned, fmtTime, pnlClass } from "../format";
import { useStore } from "../store";
import { EquityChart } from "./EquityChart";

export function SidePanel() {
  return (
    <div className="side">
      <PremarketPanel />
      <InsightsPanel />
      <PerformancePanel />
    </div>
  );
}

function PremarketPanel() {
  const briefing = useStore((s) => s.premarketBriefing);
  if (!briefing) return null;
  const plans = [...(briefing.focus_tier_1 ?? []), ...(briefing.secondary_tier_2 ?? [])];
  return (
    <div className="panel" style={{ flexShrink: 0 }}>
      <div className="panel-head">
        <span>Premarket Briefing</span>
        <span className="badge">{briefing.macro_regime}</span>
      </div>
      <div className="panel-body">
        <div className="muted" style={{ fontSize: 11, marginBottom: 6 }}>
          SPY gap {briefing.spy_gap_pct >= 0 ? "+" : ""}{briefing.spy_gap_pct.toFixed(2)}%
          {" · "}allocated ${briefing.total_allocated_capital.toLocaleString()}
          {" · "}max risk ${briefing.total_max_risk.toLocaleString()}
        </div>
        {plans.length === 0 && <div className="empty-state">No focus plans</div>}
        {plans.slice(0, 6).map((plan) => (
          <div className="insight info" key={plan.symbol}>
            <div className="t">
              <span>{plan.symbol} · {plan.catalyst}</span>
              <span className="time num">
                {plan.gap_pct >= 0 ? "+" : ""}{plan.gap_pct.toFixed(1)}%
              </span>
            </div>
            <div className="d">
              Entry {plan.planned_entry.toFixed(2)} · Stop {plan.planned_stop.toFixed(2)}
              {" · "}Target {plan.planned_target.toFixed(2)} · {plan.planned_shares} sh
              {plan.thesis ? ` — ${plan.thesis}` : ""}
            </div>
          </div>
        ))}
        {briefing.blacklisted?.length > 0 && (
          <div className="muted" style={{ fontSize: 11 }}>
            Blacklisted: {briefing.blacklisted.join(", ")}
          </div>
        )}
      </div>
    </div>
  );
}

function InsightsPanel() {
  const insights = useStore((s) => s.insights);
  const model = useStore((s) => s.status?.model);
  const gemini = useStore((s) => s.status?.gemini);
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
        <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
          {gemini?.enabled && (
            <span
              className="badge gemini"
              title={gemini.has_key ? `Live Gemini AI (${gemini.model})` : "Deterministic Local Quant Council"}
            >
              {gemini.has_key
                ? `Gemini ${gemini.model.replace("gemini-", "").replace("-flash-lite", " Lite").replace("-flash", " Flash")}`
                : "Quant"}
            </span>
          )}
          <span className="badge" style={{ background: "transparent", color: "var(--muted)" }}>
            {model?.trained ? "ML Active" : "Heuristic"}
          </span>
          <button
            type="button"
            className="btn xs"
            onClick={train}
            disabled={training}
            title={model?.trained ? "Retrain Gradient Boosting ML model on latest 30-day bars" : "Train ML model"}
          >
            {training ? "Training…" : model?.trained ? "Retrain" : "Train"}
          </button>
        </div>
      </div>
      <div className="panel-body">
        {!model?.trained && (
          <div className="ai-banner">
            <span>Signals gated by transparent heuristic. Train the ML model on recent data for a data-driven gate.</span>
            <button type="button" className="btn sm primary" onClick={train} disabled={training}>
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
          <div className="k" title={`Since engine start: ${fmtSigned(stats?.realized_pnl as number | null)}`}>
            Day realized P&L
          </div>
          <div className={`v num ${pnlClass(stats?.day_realized_pnl as number | null)}`}>
            {fmtSigned(stats?.day_realized_pnl as number | null)}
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
