import { useEffect, useState } from "react";
import { api } from "./api";
import { BacktestModal } from "./components/BacktestModal";
import { BottomTabs } from "./components/BottomTabs";
import { PriceChart } from "./components/PriceChart";
import { SettingsModal } from "./components/SettingsModal";
import { SidePanel } from "./components/SidePanel";
import { TopBar } from "./components/TopBar";
import { Watchlist } from "./components/Watchlist";
import { useStore } from "./store";
import { connectWebSocket } from "./ws";

export default function App() {
  const status = useStore((s) => s.status);
  const toast = useStore((s) => s.toast);
  const [showBacktest, setShowBacktest] = useState(false);
  const [showSettings, setShowSettings] = useState(false);
  const [bootstrapError, setBootstrapError] = useState<string | null>(null);
  const [nowMs, setNowMs] = useState(() => Date.now());

  useEffect(() => {
    const id = window.setInterval(() => setNowMs(Date.now()), 30_000);
    return () => window.clearInterval(id);
  }, []);

  // =============================================================================
  // [MODIFIED 2026-11-02]: Bootstrap api.status() on mount
  // ORIGINAL INTENT: Only fetched strategies, trades, and positions via REST.
  // REASON FOR CHANGE: Prevent empty dashboard state if WebSocket handshake is delayed.
  // SAFE ROLLBACK: Previous useEffect preserved below.
  // -----------------------------------------------------------------------------
  // [PREVIOUS CODE - PRESERVED]:
  // useEffect(() => {
  //   connectWebSocket();
  //   // Bootstrap data the WS snapshot doesn't carry
  //   api.strategies().then((s) => useStore.getState().setStrategies(s)).catch(() => undefined);
  //   api.trades(1000).then((t) => useStore.getState().setTrades(t)).catch(() => undefined);
  //   api.positions().then((p) => useStore.getState().setPositions(p)).catch(() => undefined);
  // }, []);
  // -----------------------------------------------------------------------------
  // [NEW CODE]:
  useEffect(() => {
    connectWebSocket();
    // REST bootstrap ensures dashboard state is active immediately without
    // waiting for WS snapshot. Apply each result only if the WS stream has
    // not already delivered fresher state (bootstrap overwrite race), and
    // surface failures instead of silently showing an empty dashboard.
    const fail = (what: string) => (e: unknown) =>
      setBootstrapError(`${what} failed to load: ${(e as Error).message}`);
    api.status()
      .then((s) => { if (!useStore.getState().status) useStore.getState().setStatus(s); })
      .catch(fail("Status"));
    api.strategies()
      .then((s) => { if (useStore.getState().strategies.length === 0) useStore.getState().setStrategies(s); })
      .catch(fail("Strategies"));
    api.trades(1000)
      .then((t) => { if (useStore.getState().trades.length === 0) useStore.getState().setTrades(t); })
      .catch(fail("Trades"));
    api.positions()
      .then((p) => { if (useStore.getState().positions.length === 0) useStore.getState().setPositions(p); })
      .catch(fail("Positions"));
  }, []);
  // =============================================================================

  // =============================================================================
  // [MODIFIED 2026-11-02]: Surface daily halt and loss streak cooldown banners in UI
  // ORIGINAL INTENT: Only checked hard_halted (kill switch), leaving session halts and cooldowns invisible.
  // REASON FOR CHANGE: Provide immediate visual feedback when bot is in session loss halt or cooldown.
  // SAFE ROLLBACK: Previous halt banner logic preserved below.
  // -----------------------------------------------------------------------------
  // [PREVIOUS CODE - PRESERVED]:
  // const halted = status?.state === "halted" || status?.risk?.hard_halted;
  // 
  // return (
  //   <div className="app">
  //     <TopBar onBacktest={() => setShowBacktest(true)} onSettings={() => setShowSettings(true)} />
  //     <div style={{ display: "flex", flexDirection: "column", minHeight: 0 }}>
  //       {halted && (
  //         <div className="halt-banner">
  //           ⛔ KILL SWITCH — {status?.risk?.hard_halt_reason || "max drawdown breached"}
  //           <button
  //             className="btn sm danger"
  //             onClick={() =>
  //               api.resetHalt().then((s) => useStore.getState().setStatus(s)).catch(() => undefined)
  //             }
  //           >
  //             Reset halt
  //           </button>
  //         </div>
  //       )}
  // -----------------------------------------------------------------------------
  // [NEW CODE]:
  // =============================================================================
  // [MODIFIED 2026-11-06]: Remove dailyHalted state extraction
  // ORIGINAL INTENT: Read daily_halted from risk status.
  // REASON FOR CHANGE: User directive ("remove this code fully, i dont need this halt").
  // SAFE ROLLBACK: Previous lines preserved below as comments.
  // -----------------------------------------------------------------------------
  // [PREVIOUS CODE - PRESERVED]:
  // const hardHalted = status?.state === "halted" || status?.risk?.hard_halted;
  // const dailyHalted = status?.risk?.daily_halted;
  // const cooldownUntil = status?.risk?.cooldown_until;
  // -----------------------------------------------------------------------------
  // [NEW CODE]:
  const hardHalted = status?.state === "halted" || status?.risk?.hard_halted;
  const manualKill = status?.risk?.manual_kill_switch;
  const cooldownUntil = status?.risk?.cooldown_until;
  const cooldownActive =
    cooldownUntil != null && new Date(cooldownUntil).getTime() > nowMs;
  // =============================================================================
  // =============================================================================

  return (
    <div className="app">
      <TopBar onBacktest={() => setShowBacktest(true)} onSettings={() => setShowSettings(true)} />
      <div style={{ display: "flex", flexDirection: "column", minHeight: 0 }}>
        {bootstrapError && (
          <div className="halt-banner" role="alert">
            ⚠ {bootstrapError}
            <button type="button" className="btn sm ghost" onClick={() => setBootstrapError(null)}>
              Dismiss
            </button>
          </div>
        )}
        {manualKill && (
          <div className="halt-banner" role="alert">
            ⛔ MANUAL KILL SWITCH — {status?.risk?.manual_kill_reason || "entries blocked"}
          </div>
        )}
        {hardHalted && (
          <div className="halt-banner">
            ⛔ KILL SWITCH — {status?.risk?.hard_halt_reason || "max drawdown breached"}
            <button
              type="button"
              className="btn sm danger"
              onClick={() =>
                api.resetHalt().then((s) => useStore.getState().setStatus(s)).catch(() => undefined)
              }
            >
              Reset halt
            </button>
          </div>
        )}
        {/* =============================================================================
        // [MODIFIED 2026-11-06]: Remove session halt banner
        // ORIGINAL INTENT: Rendered static 'SESSION HALT — Max daily loss reached for today' banner
        // whenever status?.risk?.daily_halted was true.
        // REASON FOR CHANGE: User directive ("remove this ⚠️ SESSION HALT — Max daily loss reached for today. Trading is halted until next session.")
        // SAFE ROLLBACK: Previous banner render block preserved below as comments.
        // -----------------------------------------------------------------------------
        // [PREVIOUS CODE - PRESERVED]:
        // {!hardHalted && dailyHalted && (
        //   <div className="halt-banner" style={{ background: "rgba(239, 68, 68, 0.15)", borderColor: "var(--red)" }}>
        //     ⚠️ SESSION HALT — Max daily loss reached for today. Trading is halted until next session.
        //   </div>
        // )}
        // -----------------------------------------------------------------------------
        // [NEW CODE]: (banner removed per user directive)
        // ============================================================================= */}
        {!hardHalted && cooldownActive && cooldownUntil && (
          <div className="halt-banner" style={{ background: "rgba(245, 158, 11, 0.15)", borderColor: "var(--amber)", color: "var(--amber)" }}>
            ⏳ COOLDOWN ACTIVE — Loss streak cooldown active until {new Date(cooldownUntil).toLocaleTimeString("en-US", { hour: "2-digit", minute: "2-digit", timeZone: "America/New_York" })} ET.
          </div>
        )}
        <div className="main" style={{ flex: 1, minHeight: 0 }}>
          <Watchlist />
          <div className="center">
            <PriceChart />
            <BottomTabs />
          </div>
          <SidePanel />
        </div>
      </div>
      {showBacktest && <BacktestModal onClose={() => setShowBacktest(false)} />}
      {showSettings && <SettingsModal onClose={() => setShowSettings(false)} />}
      {toast && <div className={`toast ${toast.kind}`}>{toast.text}</div>}
    </div>
  );
}
