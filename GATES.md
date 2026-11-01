# Gates: UI Wiring & Frontend Fixes

OWNS: frontend/src/**, scripts/verify-ui-fixes.mjs

Scope: Resolve all UI wiring disconnects, percentage formatting errors, missing state synchronizations, and unhandled status states across the frontend dashboard without touching any core logic.

- [x] G1: BacktestModal fixes for win rate multiplier, null percent formatting, history refresh, and symbol input commit
  CHECK: node scripts/verify-ui-fixes.mjs
  EXPECT: All UI fix assertions passed successfully.
  EVIDENCE: automatic-evidence=v1; definition-sha256=b20ca5ff6441e41a5e58333e3242e052d59fd2b6b2e4b89ea5860e7cceb60258; exit=0; EXPECT=matched; output-sha256=eefeb65ffde88161059c4efa92415fa3051e51ab8fb0d3677de8d3c0a2343916; output-bytes=43; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=a5bbb5f35938/58 entries

- [x] G2: Full frontend TypeScript build and bundle compilation passes cleanly
  CHECK: npm --prefix frontend run build
  EXPECT: built in
  EVIDENCE: automatic-evidence=v1; definition-sha256=250c19f65fd15114884293eb677977607a982f7a312b07c3454c6606414aeabb; exit=0; EXPECT=matched; output-sha256=fd1b16f3c4816b0a9d824c2c21d302338b5daf6ec9427d52b05bcaca8d554be4; output-bytes=577; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=a5bbb5f35938/58 entries
