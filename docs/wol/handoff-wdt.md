# Handoff: World Domination Tour (WDT), and what a Vera20k port would need

Date: 3 December 2026 (state of the work at the end of the session that merged the port).

This is the single place that says what WDT is, what exists, where it lives, what was verified,
what was not, and how to carry it to Vera20k. The long evidence log is the plan,
[../superpowers/plans/2026-10-31-wdt-server.md](../superpowers/plans/2026-10-31-wdt-server.md); read its
"What the client does (evidence)" and "Implementation status (2026-11-05)" sections after this page.

## 1. What WDT is

World Domination Tour is the retail client's meta-game: a world map of 30 territories, two sides
(Allied, Soviet; Yuri's Revenge reuses the same two rows), a weekly cycle, and a 1v1 match per
conflict. The player picks a side and a territory, a matchmaker pairs two players, the game plays
the match, the result flips (or keeps) the territory, and the next map state shows it.

The retail client needs three things from a server:

1. **State:** a tagged binary packet for the current and the previous cycle.
2. **Matching:** the WOL match request carries `WDS=<side>` and `WDT=<territory>`, and the server
   answers with a start for a room named `#WDTmatch`.
3. **Result:** the normal native game-result report, which carries the WDT fields.

## 2. Where everything is

| Piece | Repo / branch | Files |
|---|---|---|
| Server module (state model, codec, TCP listener, HTTP, admin, SQLite snapshot) | `ra2web`, `feat/shared-ranked-release` | `server/src/wdt/{codec,service,server,http,store,types}.ts`, `wdt.test.ts` |
| WOL hooks (`wdtarmed`, `wdtstart`, `WDS=`/`WDT=`, `#WDTmatch`, conflict retarget) | `ra2web` | `server/src/server/WolServer.ts`, `matchmaking/MatchmakingBot.ts` |
| Result settlement | `ra2web` | `server/src/http/nativeResults.ts` (`applyWdtNativeResult`), `ladder/nativeGameRes.ts` |
| Client bridge (state request, mangler probe, matchbot Start, passive-peer start, channel adoption) | recomp, `web-port` | `src/web/wolapi.c` |
| Lift patches (hover, 640 screen, territory pick, theme, movie, art, thumbnail, logout) | recomp, `web-port` | `run_lift.py` (`WDT_SITES`, `wdt_patches`), tests in `tools/test_lift_patches.py` |
| Page glue (`/wdt/state` prefetch into `Module.ra2WdtState`) | recomp, `web-port` | `web/src/game/loader.ts` |
| Native host stubs | recomp | `src/runtime/host.c`, `src/linux/main.c`, `src/linux/script.c` (`ra2_match_window_hwnd`) |
| Two-browser harness and probes | recomp | `web/e2e/wdt-two.mjs`, `wdt-capture.mjs`, `wdt-menu-probe.mjs`, `wdt-start-probe.mjs`, `wdt-window-probe.mjs`, `wdt-import.mjs` |
| Art tools | recomp | `tools/wdt_extract.py`, `tools/wdt_art800.py` |

**Branches in recomp:**

- `wol-wdt` (tip `0462b473`, 5 Nov 2026) is the original work, 95 commits that are not on
  `web-port`. It also carries startup-order, page-cursor and link-dialog work that `web-port`
  rewrote separately.
- `wol-wdt-pre-rebase` is a backup of that tip.
- `web-port` has the port as **one commit, `befd9855`** ("feat(wdt): port World Domination from
  wol-wdt onto web-port"). Replaying the 95 commits one by one conflicts almost everywhere because
  `src/web/wolapi.c` changed by about 1,350 lines on `web-port`. The port was made by replaying
  the WDT commits onto the old merge base, then 3-way merging the result.
- **Uncommitted** on `web-port` at the time of writing: the channel-adoption edit in
  `src/web/wolapi.c` (section 6). Commit it once it is shown to work.
- The worktree `redalert2-recomp-wdt-rebase` (branch `wol-wdt-port`, same commit as the port) can be
  removed. Check it for junctions first (`Get-ChildItem -Recurse -Attributes ReparsePoint`): on
  Windows, `git worktree remove` deletes through a junction, which once emptied the main `game/`
  and both lift folders. This worktree was made without junctions, but check before removing it.

**What the port left out on purpose**, because `web-port` had reverted or replaced it:

| Left out | Reverted by | Effect |
|---|---|---|
| Removal of the online resolution caps | `a5349ce5` | none for WDT; the 640 switch is separate |
| Adopting a matchbot game channel from its roster, for every mode | `4d3d1823` | **put back, WDT screen only**, see section 6 |
| Native mangler probe on by default (`PortNumberOverride=0`) | `c549f62d` | not restored; see section 6 |

## 3. The wire formats

### State packet (client reads it, server writes it)

A 4-byte big-endian header (total length, kind), then records. A record is a 4-character ASCII tag,
a 16-bit kind, a 16-bit big-endian length, and that many bytes padded to a multiple of four. The
client's `WDTState` constructor (RA2 `0x76AC90`) walks exactly this shape. The codec is
`server/src/wdt/codec.ts`; keep it the only place that knows the layout.

The parser reads exactly these 12 tags and no others (checked against the RA2 1.001 decompile,
`D:\projects\ra2-1001-decomp\src\m85\src\wdtnet.cpp`): `NACK`, `TOTK`, `CRTK`, `CYLN`, `WURL`,
`SDSC`, `LDSC`, `MPVC`, `HSVC`, `CMID`, `CYID`, `TICC`. `TOTK` present means the previous cycle
(`TOTK+1` ticks, no `MPVC`, no `TICC`); otherwise `CRTK+1` ticks and `CYLN+1` days.

- `MPVC`: 30 territory records of 44 bytes: seed (u16 BE), unit count, tech level, credits (u16 BE),
  map type and theater, time, width, height, players, resources, eight min/max/default triples,
  then `UserModBooleans` and `Booleans` (u32 BE each). The last two are game option flags, not map
  coordinates: the territory pick copies `Booleans` into the session options (0x4 allies, 0x10
  bases, 0x20 MCV redeploy, 0x100 crates, 0x200 superweapons, 0x400 short game). Map positions come
  from the click map's INI. An earlier codec wrote x/y there, which switched those options at random.
- `HSVC`: the owner map, two bits per (row, column) cell, low bits first, **each row padded to a
  whole byte** (8 bytes for 30 territories; the client restarts at a byte boundary per tick). An
  earlier codec packed rows back to back, which shifted every row after the first.
- `CYID`, `CYLN`, `TICC`, `CMID`: cycle id, length, tick count, map id.
- `WURL`, `SDSC`, `LDSC`: the page URL and the short and long cycle description.

### Transports

- **Browser:** the faction click calls `WolChannel::RequestWDTState` in the WOLAPI COM bridge
  (`m_wdt_request_state` in `wolapi.c`). Arguments seen: a sink, a flag word (`3` current, `5`
  previous). The page prefetches `GET /wdt/state?cycle=current|previous` into
  `Module.ra2WdtState`; the bridge copies the bytes into the heap and calls `OnWDTState`
  (slot 8 of the net-util sink). A cold cache falls back to a built-in fixture packet. The bridge
  then signals entry 11 (`0xB`) of the game's 18-event array, which is the "state ready" the game
  waits on. No browser TCP is needed.
- **Native client:** `sub_00797800` connects the `WDTHost:WDTPort` of the server-list entry (`WDT`
  and `MGL` entries, `conndata` is `proto;host;port`). `WdtTcpServer` (default `127.0.0.1:29090`)
  accepts the tagged `WREQ` selector, the text `WDT CURRENT|PREVIOUS`, a one-byte selector and a
  fixed 16-byte header. Every read is bounded, idle clients time out, malformed requests get a NACK.

### WOL lines

- The browser WDT worker sends a plain `Match` after joining `#Lob_35_0` or `#Lob_38_0` (channel
  types 35 and 38). The server treats a match from those lobbies as World Domination.
- The page sends `wdtarmed` when the state request runs, and `wdtstart <territory>` when the
  territory click commits. The click can arrive after `LIST 33`, so the server **retargets** the
  still-open conflict to the clicked territory (`WdtService.retargetConflict`).
- Match tags: `MatchWDT`, `, WDS=0|1` (side), `, WDT=<territory>`.
- The server pairs the two players, makes the instance, creates `#WDTmatch`, sends `gameopts`
  (`WDS=0,WDT=<territory>`) and then `STARTG`.
- A territory the player already owns, or a neutral one, is not attackable: the server logs
  `wdt territory N not attackable; using M` and picks another.

### Result

The native game-result report carries `WDTT` and the other WDT fields. `applyWdtNativeResult` maps
the winner to a side row and calls `WdtService.reportResult`. A genuine `completionStatus 256` is
stored and applied. Duplicate or late reports get HTTP 409. The report is stored as unscored
history (`nativeSku 8960` for WDT), so it never touches the ranked ladder.

## 4. The server model

`WdtService` (`server/src/wdt/service.ts`) owns a cycle, two faction rows, 30 territories, the
conflicts in flight and a bounded history. Methods that matter for a second client:

- `state(kind)` and `packet(kind)`: the semantic state and the retail packet.
- `snapshot()` and `summary()`: JSON, also served at `GET /wdt/status` (public).
- `assignConflict(faction, territory?, gameId?)` and `assignConflictOrAuto(...)`.
- `retargetConflict(conflictId, territory, attacker)`.
- `conflictForGame(gameId)`, `reportResult({conflictId, winner, gameId})`, `reportResultByGame`.
- `advanceCycle()` freezes the current map as the previous one; `reset()`; `setEnabled()`.
- `onResult(listener)`, for anything that wants to react to a flip.

HTTP: `GET /wdt/state?cycle=`, `GET /wdt/status`, and an authenticated `POST /wdt/admin/{rollover,
reset,enable}` plus `GET /wdt/admin/status`. Persistence is a SQLite `wdt_state` snapshot or the
memory store. Settings: `WDT_ENABLED` (default true), `WDT_HOST`/`WDT_PORT` (default
`127.0.0.1:29090`).

`GET /wdt/status` already contains everything a UI needs: cycle (id, map, start, end, length), the
two factions, the 30 territories (`id`, `art`, `owner`, `home`), the conflicts and the history.

## 5. The client patches (`run_lift.py`, `wdt_patches`)

Every site is checked by its bytes first; a different build gets none. Both editions have a table
(`WDT_SITES['game']` is Red Alert 2, `['gamemd']` is Yuri's Revenge).

| Patch | What it does | Why |
|---|---|---|
| `hover` | routes `WM_MOUSEMOVE` and `WM_LBUTTONDOWN` through the `WM_NCHITTEST` hit test | the faction logos did not highlight or accept a click |
| `prompt`, `ini_width`, `ini_height` | skips the "switch to 640x480?" prompt and the two INI writes | WDT is authored for 640x480; the switch happens without asking and your configured size survives |
| `game_start` | switches back to the configured size at `OnGameStart` (slot 23), only when `ra2_wdt_take_mode_switch()` is set for a `#WDTmatch` start | the match uses your normal resolution |
| `logout` | restores the 800x600 shell at `OnLogout` (slot 20) | the lobby and menus after WDT were left at 640 |
| `pick`, `pick_update` | reports the committed region (`[map+0x460]`) as `wdtstart <id>` through `ra2_wdt_pick` | the server needs the clicked territory |
| `wol_to_game` | the passive peer takes the WDT start exit through `ra2_wdt_passive_peer()` | the guest's match window never closed |
| `art` | forces the 640 art set | the 800+ art is not shipped and the map drew blank |
| `movie` | skips the WDT opening Bink movie | the page's Bink backend fails on it and the map screen closes |
| `theme` | skips a theme with no song stream | a null dereference aborted the screen transition |
| `thumbnail` | skips the `gt<0.bmp` surface | the second login after a WDT match crashed |

## Yuri's Revenge (added 3 Dec 2026)

YR has the whole WDT client in `gamemd.exe` (`WDT_Setup_Game` `0x7AFB90`, the map screen
`0x76ED10`, `Request_WDT_Cycle` `0x797800`) but ships no way in and no data. Four pieces make it work,
all in `run_lift.py` `WDT_SITES['gamemd']` unless noted. Verified headless on the YR fast build: the menu
button, the 640 mode prompt, the faction screen, the state fetch (`current` 1532 bytes, `previous` 196)
and the North America map with a pickable white territory row. Not verified: a territory click through
to a match, and a two-client match.

| Piece | Where | What |
|---|---|---|
| `movie` `0x768690`, `theme` `0x769355`, `wol_to_game` `0x7AFDDD` | lift patch | the same byte shapes as RA2's `0x7299C0`, `0x72A685`, `0x7AFDDD` |
| menu button | `src/web/wdt_menu.c` | user32's template swap (the hook `map_search.c` chains to) adds a `GUI:PlayWDT` button, control `0x6E3`, to dialog `0x10E` at the first free slot under Community; RA2's menu already has it |
| `menu_button` `0x609612` | lift patch | the skin test for types `0x10E`/`0x11C` lists the ids it draws as menu buttons; `0x6E3` is accepted first and the original compare stays for the jump after it |
| `menu_proc` `0x798D50` | lift patch | the menu's own proc (`FUN_007988C0`) has no `0x6E3` case; one is added that stores `WOLWelcomeChoice = 3` (`0xA8B244`) and hands the id to the control, as the `0x771` case beside it does |
| `ini_names` | lift patch | YR asks for `WDTMAPMD.INI` and `WDTChoiceMD.ini`, which no install ships (`wdt.mix` holds RA2's `WDTMAP.INI` and `WDTChoice.ini`). Without the files the map screen runs with an empty INI and draws **black**. Each push of such a name first rewrites the name in place in `.data` |

The order in YR is: menu button, then the connect wait (`0xC4`), then the "keep this display mode"
prompt (`0xD9`, an Ok/Cancel with a 15 s fallback that restores the old mode), then the side select
(`0x125`), then `RequestWDTState` current and previous, then the map. RA2's `0xFB` Yes/No is a
different dialog. `e2e` probe notes: the Ok button is at game pixels (467, 340) in the 640 mode; the
screenshot is twice the game pixels there.

The stock 640x480 display switch is **kept** (`resolution` is not patched): the WDT layout, click
map and selection screen are authored for 640 and misplace when drawn unscaled in a wide window.

Host callbacks the patches call, defined in `wolapi.c` for the web build and as no-op stubs in
`host.c` and `main.c` for native: `ra2_wdt_pick`, `ra2_wdt_take_mode_switch`,
`ra2_wdt_passive_peer`.

The bridge in `wolapi.c` also does the following, all from the evidence in the plan:

- answers the **mangler probe**: before `STARTG` the client sends a 76-byte game-net frame (magic
  `0xAA03`, length `0x2B`) over UDP to the `MGL` address (port 29094). The bridge raises the length
  to `0x2C`, recomputes the packet CRC and answers from a virtual IP, so the game thinks the
  matchmaker answered;
- gives the lobby list synthetic matching-server channels (`Lob_35_0`, `Lob_38_0`) while the WDT
  screen is up, otherwise the worker reports "Matching Server Not Found";
- hands the `matchbot` `Start <game>` private message straight to the start handler;
- at `STARTG` for a WDT room: clears the "value only" defeat rule byte (`0xA3D2C2`), which made both
  fresh houses count as defeated on frame 0, normalises the match-window gate, signals the match
  start event 16, and, for the passive peer, calls the match dialog proc directly with Cancel
  (`0x75C830`, `WM_COMMAND 0x5C0`) because the web HLE gives every dialog the same HWND;
- logs the virtual address table it hands the game. A peer missing from it makes the game send to
  the LAN broadcast address, and the match sits on "connecting".

## 6. Status, what was verified, what was not

**Verified before this session (5 Nov 2026, on `wol-wdt`):** both flows ran end to end in the
browser. A WDT conflict and a normal Custom Match each connected, loaded `MP32S8.MAP` and played in
lockstep for 16k+ frames. The server settled a result and flipped territory 19.

**Verified in this session (server log, 3 Dec 2026, after the port):** the WDT screen opens, the
state loads, both clients pick territories (`wdtstart N`), join `#Lob_35_0`, queue, get paired
(`match found`), the server creates a conflict and an instance, sends `gameopts` and `STARTG sent
for match #WDTmatch`. The lift tests pass (85) and `wolapi.c` passes `clang -fsyntax-only` for both
editions.

**Failed in this session:** after `STARTG` both clients left about 15 seconds later, so the game
did not establish. The server shows no error; the cause is on the client side.

**Working theory, not confirmed:** the server sends the roster of `#WDTmatch` without a `JOIN`.
`parse_roster` dropped any roster for a channel other than the current one, so the game had no
peers. The original branch adopted that channel silently; the port had left it out because
`web-port` reverted it for every mode. The edit that restores it **only while the WDT screen is up
(`g_wdt_screen`)** is in the working tree, built into the fast build `1e54f790f93c7a56` (RA2) and
`a00111afa5c0f540` (YR, rebuilt with the movie, theme and passive-peer patches), and **not yet
tested by the user**. The success signal is the console line
`[wol] adopted WDT game channel #WDTmatch` on each client, and both clients staying connected.

**If that is not it**, the next suspects, in order:

1. `PortNumberOverride` is not forced to 0 on the page (`withBrowserWolPort`), so the native mangler
   probe may not run. The original branch had it on by default. Reaching `match found` suggests the
   lookup works, but it was not proven.
2. The matchbot `Start`, passive-peer dialog or `0xA3D2C2` handling in the bridge differ from the
   original after the 3-way merge. Diff `src/web/wolapi.c` against `wol-wdt-pre-rebase` in the
   `STARTG` branch.
3. The server side changed since 5 Nov: the matchbot, native queues and the quick-match code were
   reworked on `feat/shared-ranked-release`. The WDT path through `MatchmakingBot.ts` and
   `WolServer.ts` was last proven before that.

**Open items that predate this session** (from the 5 Nov status):

- Country is still random: the player record sends `-2`, so the start screen and flag say Random.
  Send a concrete country index per slot (the field next to the colour).
- Right-click orders never reach the game in a WDT or custom match; the display takes them as the
  in-game OPTIONS action. The `skirmish-move` playtest case reproduces it.
- Result settlement: verify a flip by attacking a territory the other side owns. A territory owned
  and defended by a neutral house is correctly not flipped.
- Concrete player colours per slot are sent by the matchmaker (`f1ac6dc`); without them every unit
  draws as a black silhouette.

**Not done at all:** a build with the port has not been through the production build, a release
note or the web changelog; the `web-port` fast build replaced the published 0.3.0 production Wasm in
`web/public/game/`, so rebuild production before any release.

## 7. How to run and test it locally

1. WOL server: `cd ra2web/server && bun run dev`. Ports: `9090` (HTTP and WebSocket lobby),
   `6667` (native gateway), `29090` (WDT listener). It reads `server/.env`; for the local web
   launcher set both `LAUNCHER_ORIGINS` and `CORS_ALLOWED_ORIGINS` to include
   `http://localhost:5173,http://127.0.0.1:5173` (the first covers the launcher's account routes,
   the second the game's WebSocket). Use the default SQLite database; do not restart it while
   others may be connected.
2. Web launcher: `pnpm --dir web dev --port 5173` (the `web-dev` entry in `.claude/launch.json`).
3. After any `run_lift.py` change: lift both editions (`python run_lift.py --target gamemd --all`
   and `--target game --all`, about 2.5 minutes each; they need `game/game.exe`, `gamemd.exe` and
   `Blowfish.dll`, copied from the retail install by `robocopy <install> <repo>\game /E`), then
   `.\build-web.cmd --mode fast --edition both` from PowerShell.
4. Server checks: `GET http://127.0.0.1:9090/wdt/status`; `bun run scripts/wdt-smoke.ts`;
   `SERVER_URL=... bun run scripts/wdt-admin.ts before|after` for the operator routes and
   persistence; `bun test src/wdt/wdt.test.ts test/wolTcpGateway.test.ts`.
5. Two clients: log in as two accounts in two browsers, pick a territory in each, watch the server
   log for `wdtstart`, `match found`, `STARTG sent for match #WDTmatch`. The harness
   `web/e2e/wdt-two.mjs` drives two browsers; it needs a click inside the battlefield before the
   camera leaves the shroud.
6. Lift tests: `python -m unittest tools.test_lift_patches` (85 pass).

## 8. Porting WDT to Vera20k

Vera20k is the web-native client. It talks to the same Bun process on `/v1/*` (protocol 4):
sessions, channels, quick match, room start, relay admission and `finish`
([shared-ranked-server.md](shared-ranked-server.md)). It does not run the retail binary, so nothing
in sections 3 (state packet), 5 (lift patches) or the COM bridge applies to it. What carries over is
the **server model** and the **game rules**.

What can be reused as is:

- `WdtService`: cycle, territories, conflicts, history, rollover, admin, persistence. It is
  independent of WOL on purpose.
- `GET /wdt/status`, the JSON a Vera UI renders (30 territories with owner and home, factions,
  conflicts, history, cycle times).
- The conflict lifecycle: assign, retarget, report, close.

What Vera needs, as a proposal. None of this exists, and none of it was tried:

1. **A map screen.** Draw the 30 territories from `/wdt/status`, with owners, the cycle clock and the
   history. Choosing a side and a territory maps to `assignConflict(side, territory)`. The territory
   art indices and the 640x480 background and overlay art are extracted by `tools/wdt_extract.py`
   and `tools/wdt_art800.py`; Vera should check whether it can use its own art instead.
2. **A WDT queue in the Vera lobby.** Add a World Domination queue next to quick match in
   `server/src/vera/VeraLobby.ts`. The rules the WOL path applies, and Vera should too: a 1v1 of two
   players on opposite sides, a territory the attacker may attack (not their own, not already in a
   conflict), first-in-first-out pairing (no rating window), and the match must stay **unscored** for
   the ranked ladder. The WOL path marks it with `wdt` on the queue entry and `nativeSku 8960`.
3. **A result hook.** Today the only settlement call is `applyWdtNativeResult` in `nativeResults.ts`,
   fed by the retail client's report. Add the equivalent to Vera's `finish`, using the existing
   participant checks (a nonparticipant report must not settle a conflict, which was the T1 blocker
   in the ranked review). Prefer the server's recorded game id over anything the client sends.
4. **Map and rules.** WDT matches use a fixed multiplayer map in the retail flow (`MP32S8.MAP` was
   what loaded) and the standard 1v1 options. Choose what Vera uses and say so in the lobby record.
5. **Do not carry over:** the 640x480 screen mode patches, the Bink and theme guards, the mangler
   reply, the dialog-proc dismissal, the channel adoption. Those exist only because the retail
   client is being driven through its original UI.

Decisions that need an owner before starting:

- Does Vera's WDT share the same cycle and territories as the retail client, or run a separate map?
  Sharing is cheap (one `WdtService`) and makes the two clients play for the same world; it also
  means a Vera player can flip a territory a retail player is defending.
- Do WDT results ever feed the ranked ladder? The current rule is no (`nativeSku 8960`, unscored
  history). Keep it that way unless the ranked season rules change.
- Where is the rating-free standing shown, since "WDT points" are a separate record in the plan and
  nothing displays them yet.

## 9. Gotchas worth knowing

- Editing `run_lift.py` makes both lifts stale until both editions are lifted again; the lift has
  to be re-run even for a comment change in the WDT block.
- `build-web.cmd` fails with a bare CMake error naming `game.exe` and `Blowfish.dll` when `game/`
  is missing, and `run_lift.py` then fails with `FileNotFoundError` for `game\game.exe`. Restore
  `game/` from the retail install before either step. A lift run from a script that swallows the
  exit code can look successful; read the log or run `run_lift.py --target <t> --check`.
- The browser caches the Wasm hard. After a publish do a hard reload (Ctrl+Shift+R); the
  `web/public/game/build.json` build id changes when it worked.
- A cherry-pick of the original commits cannot work again as it stands: `wolapi.c` on `web-port`
  was rewritten. Port further `wol-wdt` changes by hand against the current file.
- Committing from a worktree without `node_modules` fails the `lint-staged` hook (eslint cannot
  load its config). That is an environment failure, not a lint finding.
- Pre-existing, not WDT: the cursor-preferences test and two SettingsScreen cursor tests fail, and
  the server test `POST /errorreport > two desync reports...` is flaky.
