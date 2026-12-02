// Shared by the local end-to-end checks: a Chrome on the dev server's page, the game's
// state, screenshots, and clicks in the game's own pixels.
import { chromium } from "playwright-core";
import { createReadStream, existsSync, mkdirSync, statSync } from "node:fs";
import { createServer } from "node:http";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { serveGame } from "./files-server.mjs";

/**
 * The one persistent Chrome profile the game-imported checks share, so the
 * install is imported into OPFS once instead of once per test. Chrome locks a
 * profile, so runs that use it must not overlap. Override with RA2_E2E_PROFILE.
 */
export const sharedProfile =
  process.env.RA2_E2E_PROFILE ??
  path.resolve(
    path.dirname(fileURLToPath(import.meta.url)),
    "..",
    "..",
    "work",
    "perf",
    "wdt-profile",
  );

let lastReason = null;
/** Why the last `fail` ended the process (for a caller's exit handler), or null. */
/**
 * Whether a page's WebSocket is the WOL chat socket: one to `server` (an http(s) or ws(s) URL, or a
 * bare host:port), or, on the dev server, the page's own `/ra2web/` proxy of it
 * (src/wol-endpoint.ts). Never the game relay (`/gserv`).
 */
export function isWolChatSocket(socketUrl, server, pageUrl) {
  if (socketUrl.includes("/gserv")) return false;
  const host = server.replace(/^\w+:\/\//, "").replace(/\/.*$/, "");
  if (new URL(socketUrl).host === host) return true;
  const page = new URL(pageUrl);
  const proxied = new URL(socketUrl);
  return proxied.host === page.host && proxied.pathname.startsWith("/ra2web/");
}

export const lastFailure = () => lastReason;

export function options(argv) {
  const option = (name, fallback) => {
    const at = argv.indexOf(name);
    return at >= 0 ? argv[at + 1] : fallback;
  };
  const url = option("--url", "http://127.0.0.1:5173/");
  const requestedEdition = option("--edition", null);
  const edition =
    requestedEdition ?? (new URL(url).searchParams.get("target") === "game" ? "ra2" : "ra2md");
  return {
    url,
    shots: path.resolve(option("--shots", "e2e/shots")),
    headed: argv.includes("--headed"),
    chrome: process.env.CHROME_PATH ?? "C:/Program Files/Google/Chrome/Application/chrome.exe",
    pageArgs: argv.filter((a, i) => argv[i - 1] === "--arg"),
    testGame: option("--game", null),
    gameBuild: option("--build", null),
    edition,
    // a persistent Chrome profile: an import (OPFS) survives between runs (perf.mjs)
    profile: option("--profile", null),
    video: option("--video", null),
  };
}

// E2E_SHARED_TABS=1 makes every client a tab of one browser, the way a person
// plays two windows on one PC: one profile's storage and one visible tab.
const sharedTabs = process.env.E2E_SHARED_TABS === "1";
let sharedBrowser = null;
let sharedContext = null;

export async function startPage(opts) {
  mkdirSync(opts.shots, { recursive: true });
  const launch = { executablePath: opts.chrome, headless: !opts.headed, args: ["--no-sandbox"] };
  const viewport = { width: 1280, height: 960 };
  // with --profile the context is persistent, so OPFS (the imported game) is kept between runs
  const persistent = opts.profile
    ? await chromium.launchPersistentContext(path.resolve(opts.profile), {
        ...launch,
        viewport,
        serviceWorkers: "block",
      })
    : null;
  let browser;
  let context;
  if (persistent) {
    browser = {
      close: () => persistent.close(),
      on: (event, fn) => {
        if (event === "disconnected") persistent.on("close", fn);
      },
    };
    context = persistent;
  } else if (sharedTabs) {
    sharedBrowser ??= await chromium.launch(launch);
    sharedContext ??= await sharedBrowser.newContext({ viewport, serviceWorkers: "block" });
    // A tab's failure must not close its sibling's browser.
    browser = { close: async () => {}, on: () => {} };
    context = sharedContext;
  } else {
    browser = await chromium.launch(launch);
    context = await browser.newContext({ viewport, serviceWorkers: "block" });
  }
  // opts.cookies: cookies the browser has before the page loads (a launcher session, for one)
  if (opts.cookies?.length) await context.addCookies(opts.cookies);
  // opts.setup(context): routes and the like a script needs before the page loads
  if (opts.setup) await opts.setup(context);
  if (opts.watchChannels) {
    await context.addInitScript(() => {
      const Original = window.RTCPeerConnection;
      window.RTCPeerConnection = class extends Original {
        constructor(...args) {
          super(...args);
          (window.__lanTestConnections ??= []).push(this);
        }
        createDataChannel(...args) {
          const channel = super.createDataChannel(...args);
          (window.__lanTestChannels ??= []).push(channel);
          return channel;
        }
      };
    });
  }
  // Pin a test's module without overwriting another developer's published build.
  if (opts.gameBuild) {
    // Stream the large debug WASM over HTTP; CDP fulfill bodies exceed Chrome's
    // 100 MB DevTools pipe buffer and disconnect the browser.
    const server = createServer((request, response) => {
      const name = new URL(request.url, "http://localhost").pathname.slice(1);
      if (!/^ra2(?:md)?\.(js|wasm|data)$/.test(name)) {
        response.writeHead(404).end();
        return;
      }
      // Both CMake build trees emit ra2.*; the page requests ra2md.* for YR.
      const file = path.resolve(opts.gameBuild, name.replace(/^ra2md\./, "ra2."));
      response.writeHead(200, {
        "Content-Length": statSync(file).size,
        "Content-Type": name.endsWith(".js")
          ? "text/javascript"
          : name.endsWith(".wasm")
            ? "application/wasm"
            : "application/octet-stream",
        "Access-Control-Allow-Origin": "*",
        "Cross-Origin-Resource-Policy": "cross-origin",
        "Cross-Origin-Embedder-Policy": "require-corp",
        "Cross-Origin-Opener-Policy": "same-origin",
      });
      if (request.method === "HEAD") response.end();
      else createReadStream(file).pipe(response);
    });
    await new Promise((resolve, reject) => {
      server.once("error", reject);
      server.listen(0, "127.0.0.1", resolve);
    });
    browser.on("disconnected", () => server.close());
    // A tree that builds both editions holds ra2md.* and ra2.* (the names the
    // page asks for, loader.ts); a single-edition tree holds ra2.* for either.
    await context.route(/\/game\/(?:ra2\/)?ra2(?:md)?\.(js|wasm|data)(?:\?.*)?$/, (route) => {
      const requested = new URL(route.request().url()).pathname.split("/").at(-1);
      const name = existsSync(path.join(opts.gameBuild, requested))
        ? requested
        : requested.replace(/^ra2md\./, "ra2.");
      return route.continue({ url: `http://127.0.0.1:${server.address().port}/${name}` });
    });
  }
  if (opts.testGame) {
    const server = await serveGame(
      path.resolve(opts.testGame),
      new URL(opts.url).origin,
      opts.gameFileOverrides,
    );
    await server.route(context);
    browser.on("disconnected", () => {
      void server.close();
    });
  }
  const page = await context.newPage();
  const lines = [];
  /** Every line the game printed (the page keeps only the last 3000). */
  const all = [];
  await page.exposeFunction("ra2Tap", (line) => all.push(line));
  page.on("console", (m) => lines.push(`[console.${m.type()}] ${m.text()}`));
  page.on("pageerror", (e) => lines.push(`[pageerror] ${e.message}`));

  const state = () => page.evaluate(() => window.ra2Store?.getSnapshot());
  const log = () => page.evaluate(() => window.ra2Store?.getLog().slice(-40) ?? []);
  const shot = (name) => page.screenshot({ path: path.join(opts.shots, `${name}.png`) });
  const fail = async (why) => {
    lastReason = String(why);
    console.error("FAIL:", why);
    console.error("state:", JSON.stringify(await state()));
    console.error((await log()).join("\n"));
    console.error(lines.slice(-10).join("\n"));
    await shot("failure").catch(() => {});
    await browser.close();
    process.exit(1);
  };

  /** Where a point in the game's own pixels is in the window (the canvas shows them letterboxed). */
  const windowPoint = (x, y) =>
    page.evaluate(
      ([gx, gy]) => {
        const c = document.querySelector("canvas");
        const size = window.ra2Store?.getSnapshot().size;
        const width = size?.w ?? c.width;
        const height = size?.h ?? c.height;
        const r = c.getBoundingClientRect();
        const scale = Math.min(r.width / width, r.height / height);
        return {
          x: r.left + (r.width - width * scale) / 2 + (gx + 0.5) * scale,
          y: r.top + (r.height - height * scale) / 2 + (gy + 0.5) * scale,
        };
      },
      [x, y],
    );
  const moveGame = async (x, y) => {
    const point = await windowPoint(x, y);
    await page.mouse.move(point.x, point.y);
  };
  /** The right button down at (x, y), the mouse moved to (x2, y2) in ten steps, held there, then released. */
  const rdrag = async (x, y, x2, y2, holdMs = 2000) => {
    const a = await windowPoint(x, y);
    const b = await windowPoint(x2, y2);
    await page.mouse.move(a.x, a.y);
    await page.mouse.down({ button: "right" });
    for (let i = 1; i <= 10; i++) {
      await page.mouse.move(a.x + ((b.x - a.x) * i) / 10, a.y + ((b.y - a.y) * i) / 10);
      await page.waitForTimeout(100);
    }
    await page.waitForTimeout(holdMs);
    await page.mouse.up({ button: "right" });
  };
  const clickGame = async (x, y, button = "left") => {
    const point = await windowPoint(x, y);
    await page.mouse.move(point.x, point.y);
    await page.mouse.click(point.x, point.y, { button, delay: Number(process.env.HOLD_MS ?? 80) }); // a person holds the button for a moment
  };
  const dblclickGame = async (x, y) => {
    const point = await windowPoint(x, y);
    await page.mouse.move(point.x, point.y);
    await page.mouse.dblclick(point.x, point.y);
  };

  // `dev`: straight to Play with the dev server's game folder, not the Import and Library screens
  const url = new URL(opts.url);
  if (opts.video) url.searchParams.set("video", opts.video);
  if (opts.edition === "ra2") url.searchParams.set("target", "game");
  else if (opts.edition === "ra2md") url.searchParams.delete("target");
  if (opts.testGame) url.searchParams.set("test", "1");
  else if (!opts.noDev) url.searchParams.set("dev", "1");
  for (const arg of opts.pageArgs) url.searchParams.append("arg", arg);
  try {
    await page.goto(url.toString());
  } catch (error) {
    await browser.close().catch(() => {}); // a page that never opened leaves no Chrome behind
    throw error;
  }
  const started = Date.now();

  const waitFor = async (what, done, seconds = 600) => {
    let last = "";
    for (;;) {
      const s = await state();
      const text = `${s?.phase} ${s?.loading ?? ""}`;
      if (what && text !== last) {
        last = text;
        console.log(`${((Date.now() - started) / 1000).toFixed(0)}s  ${text}`);
      }
      if (done(s)) return s;
      if (s?.phase === "crashed" || s?.phase === "exited")
        await fail(`the game ${s.phase}: ${s.error ?? ""}`);
      if (Date.now() - started > seconds * 1000) await fail(`timed out waiting for ${what}`);
      await page.waitForTimeout(500);
    }
  };

  return {
    browser,
    page,
    shots: opts.shots,
    lines,
    all,
    state,
    log,
    shot,
    fail,
    clickGame,
    dblclickGame,
    moveGame,
    rdrag,
    waitFor,
    started,
  };
}

/** How much of the canvas is lit, and how many distinct frames it showed: is it drawing? */
export function picture(page) {
  return page.evaluate(async () => {
    const { width: w, height: h, data: d } = await window.ra2Presenter.capture();
    let lit = 0;
    let sum = 0;
    const step = 4 * 97;
    for (let i = 0; i < d.length; i += step) {
      if (d[i] + d[i + 1] + d[i + 2] > 30) lit++;
      sum = (sum * 31 + d[i] + d[i + 1] * 3 + d[i + 2] * 7) >>> 0;
    }
    return { w, h, sampled: Math.floor(d.length / step), lit, checksum: sum };
  });
}

// ---- the launcher (docs/web/frontend.md): what the scripts click ---------------------------------

const EDITION_TITLE = { ra2: "Red Alert 2", ra2md: "Yuri’s Revenge" };

/** The launcher is up: its top bar, or the first-run Install screen. */
export async function waitForLauncher(page, timeout = 60_000) {
  await page
    .getByRole("navigation", { name: "Launcher" })
    .or(page.getByRole("heading", { name: "INSTALL THE GAME" }))
    .first()
    .waitFor({ timeout });
}

/** The big PLAY on the Play screen. */
export const playButton = (page) => page.getByRole("button", { name: "PLAY", exact: true });

/** Picks an edition in the game rail, when the install has more than one. */
export async function chooseEdition(page, edition = "ra2md") {
  const tile = page
    .getByRole("navigation", { name: "Games" })
    .getByRole("button", { name: EDITION_TITLE[edition] ?? edition, exact: true });
  if ((await tile.count()) > 0) await tile.click();
}

/** Opens a launcher tab (PLAY, MODS, GAME) from the top bar. */
export async function openTab(page, name) {
  await page
    .getByRole("navigation", { name: "Launcher" })
    .getByRole("link", { name, exact: true })
    .click();
}

/** The Install screen, from INSTALL THE GAME. One install only: a browser with a game must remove it first. */
export async function openInstall(page) {
  const first = page.getByRole("button", { name: "INSTALL THE GAME" });
  if (!(await first.isVisible().catch(() => false)))
    throw new Error("a game is already installed: remove it (GAME, REMOVE GAME) before installing");
  await first.click();
  await page.getByRole("heading", { name: "INSTALL THE GAME" }).waitFor({ timeout: 30_000 });
}

/** In game: opens the page controls (the red star) if they are collapsed. */
export async function openTray(page) {
  const star = page.getByRole("button", { name: "Page controls" });
  if ((await star.getAttribute("aria-expanded")) !== "true") await star.click();
}

/** In game: answers the game's own Exit with EXIT GAME, or STAY. */
export async function answerExit(page, leave = true) {
  await page.getByRole("heading", { name: "LEAVE THE GAME?" }).waitFor({ timeout: 30_000 });
  await page.getByRole("button", { name: leave ? "EXIT GAME" : "STAY", exact: true }).click();
}

/**
 * Waits for the install screen's review step. The movies are ticked at first; the harness plays without
 * them (a copy of several GB) unless `movies` is set.
 */
export async function awaitReview(page, { timeout = 180_000, movies = false } = {}) {
  await page.getByRole("heading", { name: "CHOOSE WHAT TO INSTALL" }).waitFor({ timeout });
  const box = page.getByRole("checkbox", { name: /^Movies/ });
  if (!movies && (await box.isChecked())) {
    await box.click();
    await page.getByRole("checkbox", { name: /^Movies/, checked: false }).waitFor({ timeout });
  }
}

/** Installs `gameDir` through the Install screen unless the launcher already has a game. */
export async function installIfMissing(page, gameDir, timeout = 900_000) {
  await waitForLauncher(page, 180_000);
  if (await page.getByRole("navigation", { name: "Games" }).getByRole("button").count())
    return false;
  await openInstall(page);
  await page.locator('input[type="file"]').setInputFiles(gameDir);
  await awaitReview(page);
  await page.getByRole("button", { name: /^INSTALL \d/ }).click();
  await page
    .getByRole("navigation", { name: "Games" })
    .getByRole("button")
    .first()
    .waitFor({ timeout });
  return true;
}
