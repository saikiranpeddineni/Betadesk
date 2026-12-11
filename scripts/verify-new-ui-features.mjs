// Verification script for new UI features
import fs from "fs";
import path from "path";
import { fileURLToPath } from "url";

// Anchor to repo root (parent of scripts/), independent of caller cwd.
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const frontendSrc = path.join(root, "frontend", "src");

function checkBacktestButtons() {
  const content = fs.readFileSync(path.join(frontendSrc, "components", "BacktestModal.tsx"), "utf8");
  if (!content.includes("Select all") || !content.includes("Clear all")) {
    throw new Error("BacktestModal is missing 'Select all' or 'Clear all' buttons");
  }
  return true;
}

function checkBacktestResizableColumns() {
  const content = fs.readFileSync(path.join(frontendSrc, "components", "BacktestModal.tsx"), "utf8");
  if (!content.includes("historyColWidths") || !content.includes("onMouseDownResize")) {
    throw new Error("BacktestModal history table is missing resizable column logic");
  }
  return true;
}

function checkScannerCommaSeparated() {
  const content = fs.readFileSync(path.join(frontendSrc, "components", "Watchlist.tsx"), "utf8");
  if (content.includes("maxLength={8}")) {
    throw new Error("Watchlist input still has maxLength={8} preventing multiple symbol entry");
  }
  if (!content.includes(".split(") || !content.includes(",")) {
    throw new Error("Watchlist addSymbol does not split input by comma");
  }
  return true;
}

try {
  checkBacktestButtons();
  checkBacktestResizableColumns();
  checkScannerCommaSeparated();
  console.log("All new UI feature assertions passed successfully.");
  process.exit(0);
} catch (err) {
  console.error("Verification failed:", err.message);
  process.exit(1);
}
