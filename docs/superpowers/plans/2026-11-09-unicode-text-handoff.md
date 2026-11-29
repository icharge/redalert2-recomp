# Unicode Text (TTF) Handoff: 2026-11-09

Read this first. The detailed log is [2026-11-08-unicode-text-and-ime-status.md](2026-11-08-unicode-text-and-ime-status.md); the plan is [2026-11-08-unicode-text-and-ime.md](2026-11-08-unicode-text-and-ime.md). Both are untracked in this checkout (`web-port`).

## Where the work lives

- Code: worktree `C:\Users\Norrapat\projects\redalert2-recomp-unicode-task2`, branch `unicode-text-task2`, HEAD `1980447d`.
- This checkout (`web-port`) has unrelated uncommitted edits. Do not mix the TTF work into it.
- The CPU text core (Rust `ra2_text`, Parley 0.12 + Swash 0.2.10) comes from the Codex worktree `.codex/worktrees/ttf-ui-rendering` (`d4d7d09f`, `2ee17f6a`). The unicode-task2 branch is based on `2ee17f6a`.
- Untracked, not committed: `build-web-ttf/` in the worktree. Check what it holds before deleting it.

## Commits on `unicode-text-task2`

| Commit | What |
| --- | --- |
| `247f2d15` | Guest adapter `src/runtime/text_guest.c/.h` (measure, label, layout cache, clip, reveal rule, surrogate-safe truncation, RGB565 blend) and harness `text/tests/guest_abi.c` |
| `85dd8cb1` | Lifted routing: `recomp_ttf_call` in `src/runtime/text_guest_lift.c`, tried first from `recomp_thai_call`; measure and label targets; `--ttf-text` flag in host, linux and web |
| `8dd52d62` | Paragraph path through the original surface setup and release |
| `a7dfc2bd` | Merge of `web-port` (native host and newer lift) |
| `960a7b4b` | Native no-op `web_wol_icon_surface` so the native lift links |
| `1980447d` | Paragraph alignment fix: 0x1 centre, 0x2 right, as the original asm (`test dl,1` / `test dl,2`, only when wrap > 0). The adapter had 0x2/0x4. A harness test (test 14) failed before and passes after. |

## What is verified

- Native MSVC x86 harnesses pass: `text_c_abi`, `text_guest_abi` (14 behaviours, including the alignment regression).
- Emscripten 6.0.12 harness passes.
- Both editions relifted; gamemd and RA2 hosts build with `RA2_TTF_TEXT=ON`.
- Browser (gamemd, clean build, `-O1` iteration build with `RA2_TTF_TEXT=ON`): Main Menu with `--ttf-text` shows the captions centred in their buttons after the fix. Before the fix they ran past the right edge. The capture is in the status doc and the transcript; it is not saved as a file.

## What is not verified or not done

- Browser-only scope is the user's narrowing. The overall Unicode/IME plan is far from done. Under the narrowed goal, the browser runtime check is met. The Stop-hook goal has not been formally marked complete; the user should confirm the bar.
- Not done: Item 4 (full caller inventory: font paths, width and alignment, GDI text, NewEdit, in-game chat); Item 5 (edit owners, focus, caret, recipient mode per edition; reference captures of chat and edit focus); Item 6 (whether guest wide edit buffers accept Unicode). The YR leads in the status doc (`0x00614B30` is a ComboBox, not an edit ABI; `0x005D4510`, `0x007781B0` unclassified) are unconfirmed.
- No IME or Unicode text input has been built. The TTF path only draws text the game already passes it.
- Linux i686 build: not built or tested. Out of browser-only scope.
- Native hosts: not runnable here. `native32_bind` fails on 13 unresolved `binkw32.dll` (Bink) imports because `binkw32.dll` is not in `game/`. Retail install is at `D:\Westwood\RA2`; copy `BinkW32.dll` there into the worktree's `game/` or pass `--game-dir`. Do not fabricate the DLL. Out of scope now.
- Paragraph path is only verified by the harness (fake setup and release callbacks) and the browser main menu. Other paragraph uses (chat, tooltips, wrapped text) are not checked.

## How to reproduce the browser check

- Build (iteration): separate `BUILD_DIR`, `-DWEB_LINK_OPT=-O1`, `-DWEB_OUT` outside `web/public/game`, `RA2_TARGET=gamemd`, `RA2_TTF_TEXT=ON`. Output went to `work/web-ttf/`, then copied to `web/public/game/` (gitignored). See `docs/web/toolchain.md` for the exact invocation. Release builds need no `-O1`.
- Serve the retail game: `RA2_GAME_DIR=D:\Westwood\RA2` on the dev server (`web/vite.dev-game.ts`, dev only, serves `/dev-game/`).
- Open `http://localhost:5174/?dev&arg=--ttf-text&arg=--no-intro`.
- Browser console does not show the game's stderr in this pane. Use screenshots, or a Node run (`docs/web/testing.md`, pass env with `--env NAME=VALUE`).

## Pitfalls

- `guest range not free at 0x00400000` lines are retry diagnostics from `native32_hold_image`. They are not the failure.
- Do not leave `[ttfdbg]` trace prints in `src/runtime/text_guest_lift.c`. A clean wasm has no `ttfdbg` string; check that after any trace.
- `src/recomp/gen*` is gitignored and absent from the worktree; relifting takes about 10 minutes and needs the game files. RA2 catalog seeds were copied into `work/game/`.
- `vcvarsall.bat` run via `cmd /c` exits silently in this shell. Use `Launch-VsDevShell.ps1`.
- The lift emits the WOL icon hook for every host. Native builds need the `960a7b4b` stub.

## Open decisions for the user

1. Confirm that the browser-only result closes the goal, or name a stricter bar.
2. Approve the next milestone: the browser visible text control (plan's recommendation, replacing the TYPE toggle) and the edit-control inventory (items 4–6). Neither is started.
3. Whether to commit the plan and status docs (memory says commit the status file; the user earlier asked to keep the plan untracked).
4. Whether to push or open a PR for `unicode-text-task2`. Nothing has been pushed.

## Suggested next steps

1. Get the user's answer to decision 1.
2. If approved, start the inventory (items 4–6) in the worktree, using the YR and RA2 addresses in the status doc, and capture reference screenshots of tactical chat, lobby chat and an edit focus in both editions.
3. Before any IME or edit work, confirm the guest edit buffers' encoding (item 6).
