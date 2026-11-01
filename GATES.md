# Gates: Backtest Controls, Resizable History Columns & Multi-Symbol Scanner

OWNS: frontend/src/components/BacktestModal.tsx, frontend/src/components/Watchlist.tsx, frontend/src/styles.css, scripts/verify-new-ui-features.mjs

Scope: Add Select All and Clear All symbol controls to backtest screen, implement resizable history table columns with auto-aligned metrics and indentation, and enable comma-separated multiple symbol additions in scanner watchlist.

- [x] G1: New UI features verification (Select all/Clear all buttons, resizable history columns, multi-symbol scanner)
  CHECK: node scripts/verify-new-ui-features.mjs
  EXPECT: All new UI feature assertions passed successfully.
  EVIDENCE: automatic-evidence=v1; definition-sha256=011e75d4ed2efede8b0b34c4fc8f97032bad8d454c5ad169f80a6fc58cd0c511; exit=0; EXPECT=matched; output-sha256=ad5d8b4152b444e0af8b673f6802cf8f089af64ec3a900b27b9af408431d9dd7; output-bytes=51; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=a5bbb5f35938/58 entries

- [x] G2: Full frontend TypeScript build and bundle compilation passes cleanly
  CHECK: npm --prefix frontend run build
  EXPECT: built in
  EVIDENCE: automatic-evidence=v1; definition-sha256=250c19f65fd15114884293eb677977607a982f7a312b07c3454c6606414aeabb; exit=0; EXPECT=matched; output-sha256=48c33ac2f2253a3e1b41c11ccd3661a0fe15ac5fc227fd5b44a41ece9658360e; output-bytes=577; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=a5bbb5f35938/58 entries
