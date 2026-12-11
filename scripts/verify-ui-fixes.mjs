// Verification script for UI fixes
import fs from "fs";
import path from "path";
import { fileURLToPath } from "url";

// Anchor to repo root (parent of scripts/), independent of caller cwd.
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const frontendSrc = path.join(root, "frontend", "src");

function stripComments(src) {
  // Strip block comments /* ... */ and JSX comments {/* ... */}
  let s = src.replace(/\{\/\*[\s\S]*?\*\/\}/g, "");
  s = s.replace(/\/\*[\s\S]*?\*\//g, "");
  // Strip single-line comments // ...
  s = s.split("\n").filter(line => !line.trim().startsWith("//")).join("\n");
  return s;
}

function checkBacktestModal() {
  const raw = fs.readFileSync(path.join(frontendSrc, "components", "BacktestModal.tsx"), "utf8");
  const active = stripComments(raw);
  if (active.includes("h.win_rate * 100")) {
    throw new Error("BacktestModal still multiplies h.win_rate by 100 in active code");
  }
  if (active.includes('total_return_pct?.toFixed(2) ?? "—"}%')) {
    throw new Error('BacktestModal still appends % unconditionally outside null check producing "—%" in active code');
  }
  if (!active.includes("fetchHistory()")) {
    throw new Error("BacktestModal does not refresh history on activeTab switch");
  }
  return true;
}

function checkSettingsModal() {
  const raw = fs.readFileSync(path.join(frontendSrc, "components", "SettingsModal.tsx"), "utf8");
  const active = stripComments(raw);
  if (!active.includes("useEffect") || !active.includes("initial")) {
    throw new Error("SettingsModal does not synchronize draft when initial arrives");
  }
  if (active.includes("status?.model.trained")) {
    throw new Error("SettingsModal has unguarded status?.model.trained access without optional chaining");
  }
  return true;
}

function checkAppBootstrap() {
  const raw = fs.readFileSync(path.join(frontendSrc, "App.tsx"), "utf8");
  const active = stripComments(raw);
  if (!active.includes("api.status()")) {
    throw new Error("App.tsx does not bootstrap api.status() on mount");
  }
  // No-halt design: dailyHalted banner was removed; only the loss-streak
  // cooldown banner remains. Do not require dailyHalted.
  if (!active.includes("cooldownUntil")) {
    throw new Error("App.tsx does not surface the cooldown banner");
  }
  return true;
}

function checkStore() {
  const raw = fs.readFileSync(path.join(frontendSrc, "store.ts"), "utf8");
  const active = stripComments(raw);
  if (!active.includes("wl.includes(curSel)")) {
    throw new Error("store.ts does not validate selectedSymbol against watchlist on status update");
  }
  return true;
}

function checkPriceChart() {
  const raw = fs.readFileSync(path.join(frontendSrc, "components", "PriceChart.tsx"), "utf8");
  const active = stripComments(raw);
  if (!active.includes("candlesRef.current.setMarkers(bars.length ? toMarkers")) {
    throw new Error("PriceChart does not reset markers when bars are empty");
  }
  return true;
}

function checkBottomTabs() {
  const raw = fs.readFileSync(path.join(frontendSrc, "components", "BottomTabs.tsx"), "utf8");
  const active = stripComments(raw);
  if (!active.includes("submitting")) {
    throw new Error("BottomTabs OrdersTable does not have submitting in-flight protection");
  }
  if (!active.includes("placeholder={selectedSymbol}")) {
    throw new Error("BottomTabs OrdersTable does not subscribe to selectedSymbol");
  }
  return true;
}

try {
  checkBacktestModal();
  checkSettingsModal();
  checkAppBootstrap();
  checkStore();
  checkPriceChart();
  checkBottomTabs();
  console.log("All UI fix assertions passed successfully.");
  process.exit(0);
} catch (err) {
  console.error("Verification failed:", err.message);
  process.exit(1);
}
