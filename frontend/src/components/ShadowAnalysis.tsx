import { fmtDateTime, fmtSigned, fmtTime, pnlClass } from "../format";
import { useStore } from "../store";
import type {
  OptimizationScore,
  ParamSetRecord,
  Status,
} from "../types";

// Shadow Analysis tab: everything the old top-bar badges summarized, in
// full — strategy participation, suppressed-signal shadow scoring,
// overnight shadow candidates, and the self-improve champion/challenger
// loop. All data rides the existing status payload; nothing here trades.

const fmtR = (v: number | null | undefined, digits = 2): string =>
  v == null || !Number.isFinite(v) ? "—" : `${v >= 0 ? "+" : ""}${v.toFixed(digits)}R`;

const fmtNum = (v: number | null | undefined, digits = 2): string =>
  v == null || !Number.isFinite(v) ? "—" : v.toFixed(digits);

const fmtWinRate = (v: number | null | undefined): string =>
  v == null || !Number.isFinite(v) ? "—" : `${(v * 100).toFixed(0)}%`;

function Section(props: { title: string; badge?: string; children: React.ReactNode }) {
  return (
    <section className="shadow-section">
      <div className="shadow-head">
        <span>{props.title}</span>
        {props.badge && <span className="badge">{props.badge}</span>}
      </div>
      {props.children}
    </section>
  );
}

function Kv(props: { k: string; v: React.ReactNode; cls?: string; title?: string }) {
  return (
    <div className="kv" title={props.title}>
      <div className="k">{props.k}</div>
      <div className={`v num ${props.cls ?? ""}`}>{props.v}</div>
    </div>
  );
}

function gateSummary(rejections: Record<string, number> | undefined): string {
  const entries = Object.entries(rejections ?? {}).sort((a, b) => b[1] - a[1]);
  if (entries.length === 0) return "—";
  return entries.slice(0, 3).map(([k, n]) => `${k} ×${n}`).join(", ");
}

export function ShadowAnalysis() {
  const status = useStore((s) => s.status);
  if (!status) {
    return <div className="empty-state">Shadow analysis appears when the engine connects</div>;
  }
  return (
    <div className="shadow-wrap">
      <Alerts status={status} />
      <Overview status={status} />
      <Participation status={status} />
      <SuppressedShadow status={status} />
      <OvernightShadow status={status} />
      <SelfImprove status={status} />
    </div>
  );
}

function Alerts({ status }: { status: Status }) {
  const kill = status.risk?.manual_kill_switch;
  const error = status.last_error;
  if (!kill && !error) return null;
  return (
    <div className="shadow-alerts">
      {kill && (
        <div className="insight danger">
          <div className="t"><span>Kill switch ON</span></div>
          <div className="d">
            {status.risk.manual_kill_reason || "Manual kill switch is active — new entries are blocked."}
          </div>
        </div>
      )}
      {error && (
        <div className="insight error">
          <div className="t"><span>Last error</span></div>
          <div className="d">{error}</div>
        </div>
      )}
    </div>
  );
}

function Overview({ status }: { status: Status }) {
  const enabled = status.strategies_enabled ?? [];
  const si = status.self_improve;
  const appetite = status.risk?.risk_appetite;
  return (
    <Section title="Overview" badge={status.state}>
      <div className="kv-grid shadow-kv">
        <Kv k="Strategies enabled" v={enabled.length}
          title={enabled.join(", ") || "None reported"} />
        <Kv k="Shadow open" v={status.shadow?.open ?? "—"}
          title="Suppressed signals being shadow-scored" />
        <Kv k="Overnight candidates" v={status.overnight_shadow?.open_candidates ?? "—"}
          title="Shadow overnight candidates (positions still flatten at EOD)" />
        <Kv k="Self-improve" v={si ? (si.enabled ? si.mode : "off") : "—"}
          title={si ? `Buffered ${si.buffered_trades} trades` : undefined} />
        <Kv k="Risk appetite" v={appetite != null ? `${appetite.toFixed(2)}×` : "—"}
          title={(status.risk?.risk_appetite_reasons ?? []).join("; ") || "Dynamic risk appetite"} />
        <Kv k="Sessions seen" v={status.participation?.sessions_seen ?? "—"} />
      </div>
      {enabled.length > 0 && (
        <div className="shadow-note muted">{enabled.join(" · ")}</div>
      )}
      {(status.risk?.risk_appetite_reasons?.length ?? 0) > 0 && (
        <div className="shadow-note muted">
          Appetite: {status.risk.risk_appetite_reasons?.join("; ")}
        </div>
      )}
    </Section>
  );
}

function Participation({ status }: { status: Status }) {
  const part = status.participation;
  const warnings = part?.starvation_warnings ?? [];
  const rows = Object.entries(part?.strategies ?? {})
    .sort(([a], [b]) => a.localeCompare(b));
  return (
    <Section title="Strategy participation"
      badge={warnings.length ? `⚠ ${warnings.length} starved` : undefined}>
      {warnings.map((w) => (
        <div className="insight warning" key={w.strategy}>
          <div className="t">
            <span>⚠ {w.strategy} starved</span>
            <span className="time num">{w.sessions_without_trade} sessions</span>
          </div>
          <div className="d">
            {w.warning}
            {Object.keys(w.top_gate_rejections ?? {}).length > 0 &&
              ` Top gates: ${gateSummary(w.top_gate_rejections)}.`}
          </div>
        </div>
      ))}
      {rows.length === 0 ? (
        <div className="empty-state">No participation data yet</div>
      ) : (
        <div className="shadow-scroll">
          <table className="grid">
            <thead>
              <tr>
                <th>Strategy</th><th>Enabled</th>
                <th className="r">Signals</th><th className="r">Today</th>
                <th className="r">Submitted</th><th className="r">Today</th>
                <th className="r">Filled</th><th className="r">Closed</th>
                <th className="r">Suppressed</th><th className="r">P&L</th>
                <th className="r">Expectancy</th><th className="r">Shadow n</th>
                <th className="r">Shadow exp.</th><th className="r">Idle sessions</th>
                <th>Top gate rejections</th>
              </tr>
            </thead>
            <tbody>
              {rows.map(([name, r]) => (
                <tr key={name} className={r.enabled ? "" : "faint"}>
                  <td><b>{name}</b></td>
                  <td>{r.enabled
                    ? <span className="status-pill filled">on</span>
                    : <span className="status-pill canceled">off</span>}</td>
                  <td className="r num">{r.signals}</td>
                  <td className="r num faint">{r.signals_today}</td>
                  <td className="r num">{r.submitted}</td>
                  <td className="r num faint">{r.submitted_today}</td>
                  <td className="r num">{r.filled}</td>
                  <td className="r num">{r.closed}</td>
                  <td className="r num">{r.suppressed}</td>
                  <td className={`r num ${pnlClass(r.pnl)}`}>{fmtSigned(r.pnl)}</td>
                  <td className={`r num ${pnlClass(r.expectancy_r)}`}>{fmtR(r.expectancy_r)}</td>
                  <td className="r num">{r.shadow_n}</td>
                  <td className={`r num ${pnlClass(r.shadow_expectancy_r)}`}>
                    {fmtR(r.shadow_expectancy_r)}
                  </td>
                  <td className="r num">{r.sessions_without_trade}</td>
                  <td className="muted">{gateSummary(r.gate_rejections)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {part?.allocation && (
        <div className="shadow-note muted">
          Allocation floor {part.allocation.floor}× · cap {part.allocation.cap}× ·
          {" "}{part.allocation.probe_slots_per_strategy} probe slots/strategy ·
          soft-cap share {part.allocation.soft_cap_share}
        </div>
      )}
    </Section>
  );
}

function SuppressedShadow({ status }: { status: Status }) {
  const shadow = status.shadow;
  const resolved = Object.entries(shadow?.resolved_by_strategy ?? {})
    .sort(([a], [b]) => a.localeCompare(b));
  const recent = [...(shadow?.recent_suppressed ?? [])].reverse();
  const resolvedTotal = resolved.reduce((sum, [, v]) => sum + v.n, 0);
  return (
    <Section title="Shadow — suppressed signals"
      badge={shadow ? `${shadow.open} open` : undefined}>
      {!shadow ? (
        <div className="empty-state">No shadow book yet</div>
      ) : (
        <>
          <div className="kv-grid shadow-kv">
            <Kv k="Open shadows" v={shadow.open} />
            <Kv k="Suppressed total" v={shadow.suppressed_total} />
            <Kv k="Resolved" v={resolvedTotal} />
          </div>
          <div className="shadow-note muted">
            Signals that lost a conflict or were derisked away are tracked as if
            taken, so suppressed strategies keep learning instead of starving.
          </div>
          {resolved.length > 0 && (
            <div className="shadow-scroll">
              <table className="grid">
                <thead>
                  <tr><th>Strategy</th><th className="r">Resolved</th>
                    <th className="r">Avg shadow R</th></tr>
                </thead>
                <tbody>
                  {resolved.map(([name, v]) => (
                    <tr key={name}>
                      <td><b>{name}</b></td>
                      <td className="r num">{v.n}</td>
                      <td className={`r num ${pnlClass(v.avg_r)}`}>{fmtR(v.avg_r, 3)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          {recent.length === 0 ? (
            <div className="empty-state">No suppressed signals yet</div>
          ) : (
            <div className="shadow-scroll">
              <table className="grid">
                <thead>
                  <tr>
                    <th>Time</th><th>Symbol</th><th>Strategy</th><th>Action</th>
                    <th className="r">Price</th><th className="r">Stop</th>
                    <th className="r">Target</th><th className="r">Score</th>
                    <th>Winner</th><th>Reason</th>
                  </tr>
                </thead>
                <tbody>
                  {recent.map((s, i) => (
                    <tr key={`${s.ts ?? ""}-${s.symbol}-${i}`}>
                      <td className="num faint">{fmtTime(s.ts)}</td>
                      <td><b>{s.symbol}</b></td>
                      <td className="muted">{s.strategy}</td>
                      <td>
                        <span className={`side-tag ${s.action === "enter_long" ? "long" : s.action === "enter_short" ? "short" : ""}`}>
                          {s.action.replace("enter_", "")}
                        </span>
                      </td>
                      <td className="r num">{fmtNum(s.price)}</td>
                      <td className="r num faint">{fmtNum(s.stop_loss)}</td>
                      <td className="r num faint">{fmtNum(s.target)}</td>
                      <td className="r num">{fmtNum(s.score, 3)}</td>
                      <td className="muted">{s.winner}</td>
                      <td className="muted shadow-reason" title={s.reason}>{s.reason}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}
    </Section>
  );
}

function OvernightShadow({ status }: { status: Status }) {
  const on = status.overnight_shadow;
  const byStrategy = Object.entries(on?.by_strategy ?? {})
    .sort(([a], [b]) => a.localeCompare(b));
  const recent = [...(on?.recent ?? [])].reverse();
  return (
    <Section title="Overnight shadow"
      badge={on ? `${on.open_candidates} candidates` : undefined}>
      {!on ? (
        <div className="empty-state">No overnight shadow data yet</div>
      ) : (
        <>
          <div className="kv-grid shadow-kv">
            <Kv k="Open candidates" v={on.open_candidates} />
            <Kv k="Scored" v={on.scored} />
            <Kv k="Avg next-open" v={fmtR(on.avg_next_open_r, 3)}
              cls={pnlClass(on.avg_next_open_r)} />
            <Kv k="Avg next-day" v={fmtR(on.avg_next_day_r, 3)}
              cls={pnlClass(on.avg_next_day_r)} />
            <Kv k="Next-open win rate" v={fmtWinRate(on.next_open_win_rate)} />
            <Kv k="Evicted unscored" v={on.evicted_unscored ?? 0}
              title="Candidates dropped before scoring (sample censoring)" />
          </div>
          <div className="shadow-note muted">
            Strong winners are still flattened at market close. This tracks what
            holding overnight would have done, in incremental R versus flattening.
          </div>
          {byStrategy.length > 0 && (
            <div className="shadow-scroll">
              <table className="grid">
                <thead>
                  <tr><th>Strategy</th><th className="r">Scored</th>
                    <th className="r">Avg next-open</th><th className="r">Avg next-day</th></tr>
                </thead>
                <tbody>
                  {byStrategy.map(([name, v]) => (
                    <tr key={name}>
                      <td><b>{name}</b></td>
                      <td className="r num">{v.n}</td>
                      <td className={`r num ${pnlClass(v.avg_next_open_r)}`}>
                        {fmtR(v.avg_next_open_r, 3)}
                      </td>
                      <td className={`r num ${pnlClass(v.avg_next_day_r)}`}>
                        {fmtR(v.avg_next_day_r, 3)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          {recent.length === 0 ? (
            <div className="empty-state">No scored overnight candidates yet</div>
          ) : (
            <div className="shadow-scroll">
              <table className="grid">
                <thead>
                  <tr>
                    <th>Session</th><th>Symbol</th><th>Strategy</th><th>Side</th>
                    <th className="r">EOD R</th><th className="r">Peak R</th>
                    <th className="r">Next-open</th><th className="r">Next-day</th>
                    <th className="r">MFE</th><th className="r">MAE</th>
                  </tr>
                </thead>
                <tbody>
                  {recent.map((c, i) => (
                    <tr key={`${c.session}-${c.symbol}-${i}`}>
                      <td className="num faint">{c.session}</td>
                      <td><b>{c.symbol}</b></td>
                      <td className="muted">{c.strategy}</td>
                      <td><span className={`side-tag ${c.side}`}>{c.side}</span></td>
                      <td className={`r num ${pnlClass(c.cur_r)}`}>{fmtR(c.cur_r)}</td>
                      <td className={`r num ${pnlClass(c.peak_r)}`}>{fmtR(c.peak_r)}</td>
                      <td className={`r num ${pnlClass(c.next_open_r)}`}>{fmtR(c.next_open_r, 3)}</td>
                      <td className={`r num ${pnlClass(c.next_day_r)}`}>{fmtR(c.next_day_r, 3)}</td>
                      <td className={`r num ${pnlClass(c.overnight_mfe_r)}`}>{fmtR(c.overnight_mfe_r, 3)}</td>
                      <td className={`r num ${pnlClass(c.overnight_mae_r)}`}>{fmtR(c.overnight_mae_r, 3)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}
    </Section>
  );
}

function ParamTable({ champion, previous }: {
  champion: ParamSetRecord;
  previous: ParamSetRecord | null;
}) {
  const keys = Object.keys(champion).sort();
  if (keys.length === 0) return <div className="empty-state">No champion parameters</div>;
  return (
    <div className="shadow-scroll">
      <table className="grid">
        <thead>
          <tr><th>Parameter</th><th className="r">Champion</th>
            <th className="r">Previous</th><th className="r">Change</th></tr>
        </thead>
        <tbody>
          {keys.map((k) => {
            const cur = champion[k];
            const prev = previous?.[k];
            const delta = prev != null && Number.isFinite(prev) ? cur - prev : null;
            return (
              <tr key={k}>
                <td className="muted">{k}</td>
                <td className="r num">{fmtNum(cur, 4)}</td>
                <td className="r num faint">{fmtNum(prev, 4)}</td>
                <td className={`r num ${delta ? pnlClass(delta) : "faint"}`}>
                  {delta == null || delta === 0 ? "—" : `${delta > 0 ? "+" : ""}${delta.toFixed(4)}`}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function ScoreRow({ label, score }: { label: string; score: OptimizationScore | null }) {
  if (!score) return null;
  return (
    <tr>
      <td className="muted">{label}</td>
      <td className="r num">{score.n_taken}/{score.n_candidates}</td>
      <td className={`r num ${pnlClass(score.total_r)}`}>{fmtR(score.total_r)}</td>
      <td className={`r num ${pnlClass(score.expectancy_r)}`}>{fmtR(score.expectancy_r, 3)}</td>
      <td className="r num">{fmtWinRate(score.win_rate)}</td>
      <td className="r num">{fmtNum(score.profit_factor)}</td>
      <td className="r num neg">{fmtR(-Math.abs(score.max_drawdown_r))}</td>
      <td className={`r num ${pnlClass(score.score)}`}>{fmtR(score.score, 3)}</td>
    </tr>
  );
}

function SelfImprove({ status }: { status: Status }) {
  const si = status.self_improve;
  if (!si) {
    return (
      <Section title="Self-improve">
        <div className="empty-state">Self-improve status unavailable</div>
      </Section>
    );
  }
  const drift = si.drift;
  const opt = si.last_optimization;
  const events = [...(si.events ?? [])].reverse();
  const psi = Object.entries(drift?.feature_psi ?? {}).sort((a, b) => b[1] - a[1]);
  return (
    <Section title="Self-improve"
      badge={si.enabled ? si.mode : "off"}>
      <div className="kv-grid shadow-kv">
        <Kv k="Enabled" v={si.enabled ? "yes" : "no"} />
        <Kv k="Mode" v={si.mode} />
        <Kv k="Auto-promote" v={si.auto_promote_allowed ? "allowed" : "blocked"} />
        <Kv k="Buffered trades" v={si.buffered_trades} />
        <Kv k="Total trades seen" v={si.total_trades_seen} />
        <Kv k="Since retune" v={si.trades_since_retune} />
        <Kv k="Last retune" v={fmtDateTime(si.last_retune_at)} />
        <Kv k="Retrain requested" v={si.retrain_requested ? "yes" : "no"}
          cls={si.retrain_requested ? "neg" : ""} />
      </div>

      <div className="shadow-subhead">Champion parameters</div>
      <ParamTable champion={si.champion ?? {}} previous={si.previous_champion} />

      <div className="shadow-subhead">Challenger shadows</div>
      {(si.shadows?.length ?? 0) === 0 ? (
        <div className="empty-state">No challenger shadows yet</div>
      ) : (
        <div className="shadow-scroll">
          <table className="grid">
            <thead>
              <tr>
                <th>Name</th><th>Role</th><th className="r">Seen</th>
                <th className="r">Taken</th><th className="r">Total R</th>
                <th className="r">Expectancy</th><th className="r">Win rate</th>
                <th className="r">Max DD</th><th className="r">OOS edge</th><th>Created</th>
              </tr>
            </thead>
            <tbody>
              {si.shadows.map((s) => (
                <tr key={`${s.name}-${s.fingerprint}`}>
                  <td><b>{s.name}</b></td>
                  <td className="muted">{s.role}</td>
                  <td className="r num">{s.n_seen}</td>
                  <td className="r num">{s.n_taken}</td>
                  <td className={`r num ${pnlClass(s.total_r)}`}>{fmtR(s.total_r)}</td>
                  <td className={`r num ${pnlClass(s.expectancy_r)}`}>{fmtR(s.expectancy_r, 3)}</td>
                  <td className="r num">{fmtWinRate(s.win_rate)}</td>
                  <td className="r num neg">{fmtR(-Math.abs(s.max_drawdown_r))}</td>
                  <td className={`r num ${pnlClass(s.oos_edge_r)}`}>{fmtR(s.oos_edge_r, 3)}</td>
                  <td className="num faint">{fmtDateTime(s.created_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <div className="shadow-subhead">Proposals</div>
      {(si.proposals?.length ?? 0) === 0 ? (
        <div className="empty-state">No proposals queued</div>
      ) : (
        si.proposals.map((p) => (
          <div className={`insight ${p.requires_human_approval ? "warning" : "info"}`} key={p.id}>
            <div className="t">
              <span>{p.title}</span>
              <span className="time num">{p.kind} · {p.status}</span>
            </div>
            <div className="d">
              {p.rationale}
              {p.requires_human_approval && " Requires your approval."}
            </div>
          </div>
        ))
      )}

      <div className="shadow-subhead">Drift</div>
      {!drift ? (
        <div className="empty-state">No drift report yet</div>
      ) : (
        <>
          <div className="kv-grid shadow-kv">
            <Kv k="Drifted" v={drift.drifted ? "yes" : "no"}
              cls={drift.drifted ? "neg" : "pos"} />
            <Kv k="Expectancy ref → now"
              v={`${fmtR(drift.expectancy_reference_r, 3)} → ${fmtR(drift.expectancy_current_r, 3)}`} />
            <Kv k="Win rate ref → now"
              v={`${fmtWinRate(drift.win_rate_reference)} → ${fmtWinRate(drift.win_rate_current)}`} />
            <Kv k="Capture ref → now"
              v={`${fmtNum(drift.capture_reference)} → ${fmtNum(drift.capture_current)}`} />
            <Kv k="Window" v={`${drift.n_reference} → ${drift.n_current}`} />
            <Kv k="Suggested prior" v={fmtNum(drift.suggested_prior_strength, 1)} />
          </div>
          {(drift.reasons?.length ?? 0) > 0 && (
            <div className="shadow-note muted">{drift.reasons.join("; ")}</div>
          )}
          {psi.length > 0 && (
            <div className="shadow-scroll">
              <table className="grid">
                <thead>
                  <tr><th>Feature</th><th className="r">PSI</th>
                    <th className="r">Mean shift</th></tr>
                </thead>
                <tbody>
                  {psi.map(([name, v]) => (
                    <tr key={name}>
                      <td className="muted">{name}</td>
                      <td className={`r num ${v > 0.25 ? "neg" : v > 0.1 ? "" : "pos"}`}
                        style={v > 0.1 && v <= 0.25 ? { color: "var(--amber)" } : undefined}>
                        {fmtNum(v, 3)}
                      </td>
                      <td className="r num">{fmtNum(drift.feature_mean_shift?.[name], 3)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}

      <div className="shadow-subhead">Last optimization</div>
      {!opt ? (
        <div className="empty-state">No optimization run yet</div>
      ) : (
        <>
          <div className="kv-grid shadow-kv">
            <Kv k="OOS edge" v={fmtR(opt.oos_edge_r, 3)} cls={pnlClass(opt.oos_edge_r)} />
            <Kv k="Train / OOS trades" v={`${opt.n_train} / ${opt.n_oos}`} />
            <Kv k="Candidates evaluated" v={opt.candidates_evaluated} />
          </div>
          <div className="shadow-scroll">
            <table className="grid">
              <thead>
                <tr>
                  <th>Window</th><th className="r">Taken</th><th className="r">Total R</th>
                  <th className="r">Expectancy</th><th className="r">Win rate</th>
                  <th className="r">Profit factor</th><th className="r">Max DD</th>
                  <th className="r">Score</th>
                </tr>
              </thead>
              <tbody>
                <ScoreRow label="Train (best)" score={opt.train} />
                <ScoreRow label="Out-of-sample (best)" score={opt.oos} />
                <ScoreRow label="Out-of-sample (champion)" score={opt.champion_oos} />
                <ScoreRow label="Walk-forward (best)" score={opt.walk_forward} />
                <ScoreRow label="Walk-forward (champion)" score={opt.champion_walk_forward} />
                <ScoreRow label="Replay" score={opt.replay} />
              </tbody>
            </table>
          </div>
        </>
      )}

      <div className="shadow-subhead">Promotion / rollback events</div>
      {events.length === 0 ? (
        <div className="empty-state">No self-improve events yet</div>
      ) : (
        <div>
          {events.map((e, i) => (
            <div className="log-line shadow-event" key={`${e.ts}-${i}`}>
              <span className="faint num">{fmtDateTime(e.ts)}</span>
              <span className="src">{e.kind}</span>
              <span className="msg lvl-info">{e.detail}</span>
            </div>
          ))}
        </div>
      )}
    </Section>
  );
}
