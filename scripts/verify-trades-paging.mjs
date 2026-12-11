// Verification script for Trades table paging and entry/exit display
import fs from "fs";
import path from "path";
import { fileURLToPath } from "url";

// Anchor to repo root (parent of scripts/), independent of caller cwd.
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const frontendSrc = path.join(root, "frontend", "src");

function checkTradesTable() {
  const content = fs.readFileSync(path.join(frontendSrc, "components", "BottomTabs.tsx"), "utf8");
  if (!content.includes("t.entry_at") || !content.includes("t.exit_at")) {
    throw new Error("TradesTable does not render both entry_at and exit_at timestamps");
  }
  if (!content.includes("pageSize") || !content.includes("currentPage") || !content.includes("totalPages")) {
    throw new Error("TradesTable is missing pagination state (pageSize, currentPage, totalPages)");
  }
  return true;
}

try {
  checkTradesTable();
  console.log("All trades paging and entry/exit assertions passed successfully.");
  process.exit(0);
} catch (err) {
  console.error("Verification failed:", err.message);
  process.exit(1);
}
