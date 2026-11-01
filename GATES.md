# Gates: Watchlist Pin Position & Icon Redesign

OWNS: frontend/src/components/Watchlist.tsx, frontend/src/styles.css, scripts/verify-pin-ui.mjs

Scope: Move pin button below ticker immediately preceding volume in Watchlist, and display top-view green thumbtack icon for pinned state and pushpin for unpinned state.

- [x] G1: Watchlist pin relocation to watch-bot before Vol and top-view pin icon verification
  CHECK: node scripts/verify-pin-ui.mjs
  EXPECT: All Watchlist pin assertions passed successfully.
  EVIDENCE: automatic-evidence=v1; definition-sha256=6318630059885ecf85ff0a4e024c6939bbbb50916fe66dac304d9271e0d670b4; exit=0; EXPECT=matched; output-sha256=0a833eac492174313037be2b4c4e7db5c02e5626d56843d69ed020ac01110529; output-bytes=50; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=a5bbb5f35938/58 entries

- [x] G2: Full frontend TypeScript build and bundle compilation passes cleanly
  CHECK: npm --prefix frontend run build
  EXPECT: built in
  EVIDENCE: automatic-evidence=v1; definition-sha256=250c19f65fd15114884293eb677977607a982f7a312b07c3454c6606414aeabb; exit=0; EXPECT=matched; output-sha256=9f4f11192b3f57eb97c8f39c37f299406d7e9b7fd4a27c7931f34ad5ec8db3e3; output-bytes=577; shell=C:\WINDOWS\system32\cmd.exe; cwd=C:\Users\peddi\Desktop\Bots\Betadesk; path=a5bbb5f35938/58 entries
