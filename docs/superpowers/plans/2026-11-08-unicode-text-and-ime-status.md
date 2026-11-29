# Unicode Text and IME: Status

Plan: [2026-11-08-unicode-text-and-ime.md](2026-11-08-unicode-text-and-ime.md) (untracked, per commit `2bb19745`).
Origin: Codex thread `01a1b8e3-7e65-7102-a093-48af757617b7`, titled "Inspect vera20k screen text, font rendering, and typing for a port plan to redalert2-recomp". That thread produced the plan. Its transcript is not available here; this status is reconstructed from the plan and the repo.

## State

- Investigation and plan: done (the plan file).
- Milestone 1 (build integration and guest seams): **in progress, read-only slice only**. No implementation has started. The plan says no product implementation is authorized by the document alone, so no `text/` crate, no CMake change, and no pcrecomp change yet.
- Working tree: unrelated uncommitted edits exist (`run_lift.py`, `src/runtime/host.c`, `src/web/presenter.c`, `tools/test_lift_patches.py`, several `web/` files). Milestone 1 implementation must run in a separate worktree, not this checkout.

## Toolchain check (2026-11-09)

| Tool | Result |
| --- | --- |
| cargo / rustc | 1.99.0 present (`C:\Users\Norrapat\.cargo\bin`) |
| Rust targets | `i686-pc-windows-msvc`, `x86_64-pc-windows-msvc`, `wasm32-unknown-emscripten`, `x86_64-unknown-linux-gnu`, `wasm32-unknown-unknown` installed |
| emcc | not on PATH; emsdk checkout at `C:\Users\Norrapat\projects\emsdk` (version to be matched to 6.0.12 per plan) |
| clang-cl / xwin | not found on PATH; not checked further |
| cmake / ninja / python | present |

Not yet tested: a real Rust staticlib link into the C host for any target.

## Milestone 1 inventory (read-only)

### Hook entry points (existing `THAI_FONT_CALLS`, `run_lift.py:1614`)

| Edition | Layout | Glyph | Direct text |
| --- | --- | --- | --- |
| gamemd (YR) | `0x00434CD0` | `0x00434120` | `0x00434500` |
| game (RA2) | `0x00432490` | `0x004318E0` | `0x00431CC0` |

Lifted bodies: `src/recomp/gen/` (gamemd), `src/recomp/gen_game/` (game). Hook shim: `src/runtime/thai_font.h`, `thai_font.c`.

Rough call-site counts from grep (includes definitions and comments; treat as upper bounds, not a census):

- gamemd: `0x00434CD0` 12, `0x00434120` 28, `0x00434500` 3; width `0x00433CF0` 66 (grep-matched), `0x00433ED0` 48.
- game: `0x00432490` 16, `0x004318E0` 29, `0x00431CC0` 6.

Gap: the plan asks for measure/alignment paths. The existing Thai table covers only layout, glyph and direct text. `0x00433CF0` / `0x00433ED0` are not in `THAI_FONT_CALLS`, so width is not intercepted today.

### Vera's leads in YR (plan milestone 1, item 6)

| Address | Lifted name (from `recomp_0033.c`, `recomp_0030.c`) | Finding |
| --- | --- | --- |
| `0x00614B30` | Lifted body is tagged `strings: "ComboBox"`, not called directly | **Not an edit insertion ABI.** Vera's note is a lead that does not match. Do not use without a trace. |
| `0x005D4510` | Called from 2 sites (`recomp_0024.c` at `0x0055E45A`, `0x0055E61F`); tagged "called from 1 place" in its header | Unclassified; needs a caller trace. |
| `0x007781B0` | Called from `0x00615207` (YR, same region as the ComboBox function) | Unclassified; needs a caller trace. |

### Not yet done

- Item 4: full caller inventory (font paths, width/alignment, GDI text, NewEdit, in-game chat). Only raw call counts above.
- Item 5: edit owners, activation/close events, recipient mode, field bounds and caret per edition.
- Item 5 (cont.): reference captures of tactical chat, lobby chat and a menu input in both editions. `docs/screenshots/` has menu and skirmish shots but no chat-line or edit-focus captures.
- Item 6: whether the guest wide edit buffers can accept Unicode. The YR leads above are not confirmed.
- RA2 counterparts of the YR leads.

## Decisions needed before implementation

1. Approve milestone 1 implementation: a new `text/` Rust crate (Parley 0.12 and Swash 0.2.10), built in a separate worktree. The plan calls this the first product step.
2. Browser variant: the plan's recommended visible text control (replace the TYPE toggle) needs an explicit go-ahead before the DOM/guest handoff is built.
3. Whether the untracked plan and this status file should stay untracked. Memory `status-doc-every-turn` asks for committing the status file; the user's `2bb19745` says to keep the plan untracked. This file is untracked to respect the later commit.

## Next

If approved: create a worktree off `web-port` (or `main`), run the Rust cross-target link proof for `i686-pc-windows-msvc` and `wasm32-unknown-emscripten` (plan milestone 1, items 1–3), then finish the inventory (items 4–6) in the same worktree.

## Update 2026-11-09: implementation in a worktree

- Correction: `codex/ttf-ui-rendering` (worktree `.codex/worktrees/ttf-ui-rendering`) already held the Milestone 1 core: `d4d7d09f` (CPU core) and `2ee17f6a` (review fixes). Its Rust tests and harnesses were green. Its Task 2 brief is `.superpowers/sdd/2026-11-08-unicode-text-and-ime/task-2-brief.md` there (gitignored).
- My worktree: `C:\Users\Norrapat\projects\redalert2-recomp-unicode-task2`, branch `unicode-text-task2`, based on `2ee17f6a`.
- Copied the parent's uncommitted CMake wiring (`cmake/text.cmake`, `text/CMakeLists.txt`, root `CMakeLists.txt` diff) into this worktree. The Codex worktree may still change those files.
- Commit `247f2d15`: `src/runtime/text_guest.c/.h` (measure, label, bounded layout cache, clip, reveal rule, surrogate-safe truncation, RGB565 blend) and `text/tests/guest_abi.c`.
- Verified (native MSVC x86, Release, via Launch-VsDevShell): `text_c_abi` passes; `text_guest_abi` passes (11 behaviors: disabled fallback, draw, measure = draw advance, clip, clip disabled fallback, pitch padding, surrogate truncation, reveal, malformed input, off again).
- Caveat: the guest harness was written against a stub first, but I did not run it in the RED state before implementing. The GREEN result is real; the RED step is not evidenced.
- Not verified: game builds (root CMake now lists `text_guest.c` in every target, with `RA2_TTF_TEXT` off by default), Emscripten/`wasm32` harness, Linux i686, `run_lift.py` measure-target routing (`0x00433CF0`, `0x004314B0`), `--ttf-text` argument plumbing in host/linux/web, paragraph path (`0x00434CD0`/`0x00432490`), real surface-lock path, and any playtest or screenshot.
- Still-open tests: the lifted hook must read the stack and registers for each entry point; that needs a generated-lift rebuild (roughly 10 minutes, needs game files present in the worktree).
- Tool note: `vcvarsall.bat` from `cmd /c` exits silently in this shell. `Launch-VsDevShell.ps1` works.

### Update 2026-11-09 (later): routing and flags, branch `unicode-text-task2`

- Commit `85dd8cb1`: `recomp_thai_call` tries `recomp_ttf_call` first; `src/runtime/text_guest_lift.c` reads guest registers/stack for measure (YR 0x00433CF0, RA2 0x004314B0) and label (YR 0x00434500, RA2 0x00431CC0), with the channel layout from the game's globals (src: channel bit position, up: 8 minus channel width).
- Tab, CR and LF fall back in both measure and draw (test added).
- `--ttf-text` wired into `src/runtime/host.c`, `src/linux/main.c`, `src/web/main.c`; usage string updated in web.
- Verified: native MSVC x86 harnesses (C ABI + guest adapter) pass; Emscripten 6.0.12 + nightly-2026-10-13 harness passes both tests; `ThaiFontCallTests` pass; `thai_font.c`, `text_guest.c`, `text_guest_lift.c` compile for both editions with and without `RA2_TTF_TEXT`; `host.c` compiles.
- Not verified: regenerated lift (`src/recomp/gen*` is gitignored and absent from the worktree), any full game build, paragraph path (0x00434CD0 / 0x00432490 — still unimplemented; needs guest calls to the proven setup/release functions), real playtest or screenshots.

### Update 2026-11-09 (final for this session): paragraph, lifts, builds, runtime blocked

- Commits on `unicode-text-task2`: `8dd52d62` (paragraph path), `a7dfc2bd` (merge of `web-port` to pick up the native host and the newer lift), `960a7b4b` (native no-op for the WOL icon hook, which the lift emits for every host; the main checkout has the same gap).
- Verified: native MSVC x86 and Emscripten 6.0.12 harnesses pass on the paragraph commit (`text_c_abi`, `text_guest_abi`); both editions relifted (`gamemd` exit 0; `game` exit 0, catalog copied to `work/game/`); gamemd and RA2 host builds link with `RA2_TTF_TEXT=ON` (`work/build-gamemd/ra2.exe`, `work/build-game/ra2.exe`).
- Blocked: headless runs of both hosts fail with `guest range not free at 0x00400000` (type 0x20000 mapping). The unmodified main-checkout `build/ra2.exe` fails identically, so this is the environment on this Windows machine, not the TTF change. No screenshot or playtest of the TTF text yet.
- Still open: a runtime capture (needs a host that can reserve the guest range: Wine/CrossOver, or a diagnosis of the mapping on this machine), a web build run in a browser for the Emscripten game path, and the Linux i686 build.

### Correction: the startup blocker (2026-11-09)

- The "guest range not free at 0x00400000" lines are retry diagnostics from `native32_hold_image`. The loop succeeds after a few attempts, so the range was not the failure.
- The real failure is at `native32_bind` (pcrecomp `runtime/native32/native32.c`): it returns the count of unresolved imports, and `main` exits 1 when that is non-zero. The 13 unresolved imports are `binkw32.dll` Bink functions.
- `binkw32.dll` is not in `game/` in this checkout (nor `game/ddraw.dll`). No Steam or EA install of Red Alert 2 or Yuri's Revenge exists on this machine (checked `C:\Program Files (x86)\Steam` and the Steam libraries listed in `libraryfolders.vdf`).
- Needed to run: a retail `binkw32.dll` copied into the worktree's `game/` folder (or `--game-dir` pointed at a retail install). Not fabricated and not downloaded.

### Browser runtime capture (2026-11-09)

- Scope narrowed by the user to the browser build. Game files come from `D:\Westwood\RA2` (retail: `BinkW32.dll`, `GameMD.exe`, `.mix` files), served to the dev server with `RA2_GAME_DIR=D:\Westwood\RA2` at `/dev-game/` (`web/vite.dev-game.ts`, dev only).
- Launched at `http://localhost:5174/?dev&arg=--ttf-text&arg=--no-intro` with the gamemd web build (`work/web-ttf/`, `RA2_TTF_TEXT=ON`). It reaches the Main Menu.
- Observed defect: with `--ttf-text`, the menu button captions are drawn left-aligned from the button centre and run past the right edge ("Single Player" is cut off). Without the flag the same captions are centred in their buttons. Likely the paragraph alignment mapping (`text_guest_paragraph` maps bit 2 → centre and bit 4 → right); not confirmed against the lifted call sites yet.

- Clean capture (2026-11-09): rebuilt the gamemd web target from clean source (no trace; `ttfdbg` absent from `ra2md.wasm`), then loaded `?dev&arg=--ttf-text&arg=--no-intro`. The Main Menu captions still run past the right edge ("Single Player", "Internet", "Network", "Movies & Credits", "Options"); "Exit to Launcher" fits. The defect is present in the clean build; the cause is still unconfirmed.
- Browser console does not show the game's stderr in this pane, so runtime call arguments could not be read.

- Defect fixed (2026-11-09): the original paragraph (0x00434CD0, asm `test dl, 1` / `test dl, 2`, wrap > 0 only) uses bit 0x1 for centre and 0x2 for right. The adapter had them as 0x2 and 0x4. Fixed in `text_guest.c`; a harness test failed before and passes after. Rebuilt the browser target and recaptured the Main Menu with `--ttf-text`: the captions are centred in their buttons.

### Thai input fix (2026-11-15)

- Since the 2026-11-09 handoff, the branch gained `8bbd9dfa` (cache bounds, reveal), `f282020c` (docs/ttf-text.md) and `f20a9edc` (docs/thai-input-diagnosis.md: Thai typing arrived as CP874 bytes widened to U+00A1..).
- Cause: the game's edit control (YR `0x00614B30`, RA2 `0x005F2966`) stores `WM_CHAR`'s low 16 bits as one UTF-16 unit; the presenter always sent Windows-874 bytes.
- `d592812a` (branch `unicode-text-task2`): with `--ttf-text`, `WM_CHAR` carries the code point (`src/web/text_input.h`); TTF off keeps CP874. Map search mirror follows Unicode characters.
- pcrecomp `bf7d439` (branch `emscripten`): the built-in Edit stores a character past 0xFF as `?` instead of its low byte. Committed alone; the other uncommitted pcrecomp edits (`user32.c` window walk, `win32hle.h`, `wsock32.c`) were left as they were.
- Verified: `text_web_input` plus the five other text harnesses on Windows x86 and Emscripten; `map_box_selftest`; all win32hle web selftests (canvas test skipped). Browser probe (gamemd fast build, `work/web-ttf`, port 5175): LAN chat draft holds `0E01 0E32 0E23` and draws Thai.
- Not fixed: Skirmish and LAN name fields refuse Thai (byte-only in the game; names narrow through `0x00735090`, low byte only). Needs a decision on how Thai names are stored and sent. Not run: RA2 edition in the browser, tactical chat, chat to another player.
- Launch entry `web-unicode-task2` added to `.claude/launch.json` (port 5175, `RA2_GAME_DIR=D:\Westwood\RA2`).
