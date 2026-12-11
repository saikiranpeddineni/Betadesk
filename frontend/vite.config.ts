import react from "@vitejs/plugin-react";
import { defineConfig, loadEnv } from "vite";

export default defineConfig(({ mode }) => {
  // =============================================================================
  // [MODIFIED 2026-11-11]: Dynamic backend port resolution for Vite dev server proxy
  // ORIGINAL INTENT: Hardcoded target to 127.0.0.1:8788.
  // REASON FOR CHANGE: Read VITE_BACKEND_PORT / ALPHADESK_PORT from env with fallback to 8788.
  // SAFE ROLLBACK: Previous static proxy config preserved below.
  // -----------------------------------------------------------------------------
  // [PREVIOUS CODE - PRESERVED]:
  // export default defineConfig({
  //   plugins: [react()],
  //   server: {
  //     port: 5173,
  //     proxy: {
  //       "/api": { target: "http://127.0.0.1:8788", changeOrigin: true },
  //       "/ws": { target: "ws://127.0.0.1:8788", ws: true },
  //     },
  //   },
  // -----------------------------------------------------------------------------
  // [NEW CODE]:
  // Load the repo-root .env (where ALPHADESK_PORT lives) as well as
  // frontend/.env; process.cwd() is frontend/, so the root file was
  // never read and the proxy fell back to the wrong port.
  const rootEnv = loadEnv(mode, process.cwd() + "/..", "");
  const env = loadEnv(mode, process.cwd(), "");
  const backendPort =
    process.env.VITE_BACKEND_PORT || env.VITE_BACKEND_PORT ||
    env.ALPHADESK_PORT || rootEnv.ALPHADESK_PORT || "8742";

  return {
    plugins: [react()],
    server: {
      port: 5173,
      proxy: {
        "/api": { target: `http://127.0.0.1:${backendPort}`, changeOrigin: true },
        "/ws": { target: `ws://127.0.0.1:${backendPort}`, ws: true },
      },
    },
    build: {
      outDir: "dist",
      sourcemap: false,
      chunkSizeWarningLimit: 900,
    },
  };
  // =============================================================================
});
