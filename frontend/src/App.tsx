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

  useEffect(() => {
    connectWebSocket();
    // Bootstrap data the WS snapshot doesn't carry
    api.strategies().then((s) => useStore.getState().setStrategies(s)).catch(() => undefined);
    api.trades().then((t) => useStore.getState().setTrades(t)).catch(() => undefined);
    api.positions().then((p) => useStore.getState().setPositions(p)).catch(() => undefined);
  }, []);

  const halted = status?.state === "halted" || status?.risk?.hard_halted;

  return (
    <div className="app">
      <TopBar onBacktest={() => setShowBacktest(true)} onSettings={() => setShowSettings(true)} />
      <div style={{ display: "flex", flexDirection: "column", minHeight: 0 }}>
        {halted && (
          <div className="halt-banner">
            ⛔ KILL SWITCH — {status?.risk?.hard_halt_reason || "max drawdown breached"}
            <button
              className="btn sm danger"
              onClick={() =>
                api.resetHalt().then((s) => useStore.getState().setStatus(s)).catch(() => undefined)
              }
            >
              Reset halt
            </button>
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
