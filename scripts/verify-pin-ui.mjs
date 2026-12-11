// Verification script for Watchlist pin location and icons
import fs from "fs";
import path from "path";
import { fileURLToPath } from "url";

// Anchor to repo root (parent of scripts/), independent of caller cwd.
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const frontendSrc = path.join(root, "frontend", "src");

function checkWatchlistPin() {
  const content = fs.readFileSync(path.join(frontendSrc, "components", "Watchlist.tsx"), "utf8");
  if (!content.includes("TopPinIcon")) {
    throw new Error("Watchlist is missing TopPinIcon component for top-down pin view");
  }
  
  // Verify that active watch-bot has pin-btn followed by active Vol
  const botIdx = content.indexOf('className="watch-bot"');
  if (botIdx === -1) {
    throw new Error("watch-bot class not found in Watchlist.tsx");
  }
  
  // Strip block comments for active JSX parsing
  const cleanContent = content.replace(/\{\/\*[\s\S]*?\*\/\}/g, "");
  const cleanBotIdx = cleanContent.indexOf('className="watch-bot"');
  const botSection = cleanContent.slice(cleanBotIdx);
  const pinIdx = botSection.indexOf("pin-btn");
  const volIdx = botSection.indexOf("Vol {q ? fmtCompact(q.volume) : \"—\"}");
  
  if (pinIdx === -1) {
    throw new Error("pin-btn not found in active watch-bot");
  }
  if (volIdx === -1) {
    throw new Error("Vol expression not found in active watch-bot");
  }
  if (pinIdx > volIdx) {
    throw new Error("pin-btn is not located before 'Vol' in watch-bot");
  }
  
  // Verify TopPinIcon rendered for pinned state and 📌 for unpinned
  if (!botSection.includes('{isPinned ? <TopPinIcon /> : "📌"}')) {
    throw new Error("Watchlist is not toggling between TopPinIcon and 📌");
  }

  return true;
}

try {
  checkWatchlistPin();
  console.log("All Watchlist pin assertions passed successfully.");
  process.exit(0);
} catch (err) {
  console.error("Verification failed:", err.message);
  process.exit(1);
}
