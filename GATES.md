# Gates: Trades Screen Paging & Entry/Exit Timestamps

OWNS: frontend/src/components/BottomTabs.tsx, frontend/src/store.ts, frontend/src/App.tsx, scripts/verify-trades-paging.mjs

Scope: Add pagination controls to the Trades screen with page navigation and rows-per-page selection, and display both entry and exit timestamps and prices for each trade.

- [x] G1: Trades table paging controls and entry/exit verification
  CHECK: node scripts/verify-trades-paging.mjs
  EXPECT: All trades paging and entry/exit assertions passed successfully.
  EVIDENCE: automatic-evidence=v1; definition-sha256=df542693f504e6dc5b16f5d00e0371a10a529c7bc8709dd0a72560679eeb0ac3; exit=0; EXPECT=matched; output-sha256=19ad7e4753e169a4f21abbcf570feffc528ece3de53a57a66d6221d779ea5661; output-bytes=65; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=a5bbb5f35938/58 entries

- [x] G2: Full frontend TypeScript build and bundle compilation passes cleanly
  CHECK: npm --prefix frontend run build
  EXPECT: built in
  EVIDENCE: automatic-evidence=v1; definition-sha256=250c19f65fd15114884293eb677977607a982f7a312b07c3454c6606414aeabb; exit=0; EXPECT=matched; output-sha256=1f15b52b311422808b49ab5036dd379c1b4b0911518abca4bf282a43095938e2; output-bytes=577; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=a5bbb5f35938/58 entries
