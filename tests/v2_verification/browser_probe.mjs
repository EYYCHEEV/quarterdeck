import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import process from "node:process";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const flags = new Map();
for (let index = 2; index + 1 < process.argv.length; index += 2) {
  flags.set(process.argv[index], process.argv[index + 1]);
}
const contract = JSON.parse(readFileSync(flags.get("--contract") ?? path.join(here, "ui_contract.json"), "utf8"));
const engineName = flags.get("--browser") ?? "chromium";
const base = (process.env.QD_VERIFY_BASE_URL ?? "").replace(/\/$/, "");
const sessionCookie = process.env.QD_VERIFY_CAPTAIN_COOKIE ?? "";
const selectors = contract.selectors;
const attributes = contract.attributes;
const prefixes = contract.testid_prefixes;
const canary = contract.proof_canary;
const devices = new Map();
const activity = new WeakMap();
const quietMs = Number(contract.settle_ms ?? 150);
const readyMs = Number(contract.ready_ms ?? 15000);
const refreshMs = Number(contract.refresh_ms ?? 6000);
const calmMs = Number(contract.calm_ms ?? 1000);
const superseded = new RegExp(contract.superseded_notice, "i");
const streams = (contract.stream_paths ?? []).map((source) => new RegExp(source));
const readRoutes = new Set(contract.read_paths ?? []);
const answerPath = new RegExp(contract.answer_path ?? "^$");
let browser = null;

function loadPlaywright() {
  const roots = [process.env.QD_PLAYWRIGHT, path.resolve(here, "../../apps/quarterdeck/package.json"), path.resolve(here, "../../apps/web/package.json")];
  for (const root of roots) {
    for (const name of ["playwright", "playwright-core"]) {
      try {
        return createRequire(root)(name);
      } catch {
        continue;
      }
    }
  }
  return null;
}

function answer(status, code, body = {}) {
  return { status, code, body, headers: {} };
}

function route(name, values) {
  return base + contract.routes[name].replace(/\{([a-z0-9_]+)\}/g, (_, key) => encodeURIComponent(String(values[key] ?? "")));
}

function media(op, download) {
  const asked = new URLSearchParams();
  if (typeof op.realm === "string") {
    asked.set("realm", op.realm);
  }
  if (download) {
    asked.set("download", "1");
  }
  const query = asked.toString();
  return route("media", op) + (query ? `?${query}` : "");
}

async function launch() {
  if (browser) {
    return browser;
  }
  const playwright = loadPlaywright();
  if (!playwright) {
    throw new Error("unsupported: Playwright is not installed; run npm ci in apps/quarterdeck or set QD_PLAYWRIGHT");
  }
  const chromium = engineName !== "webkit";
  const binary = process.env[chromium ? "QD_CHROME" : "QD_WEBKIT"];
  try {
    browser = await (chromium ? playwright.chromium : playwright.webkit).launch({ headless: true, executablePath: binary || undefined });
  } catch (error) {
    throw new Error(`unsupported: the ${engineName} browser did not start: ${String(error).slice(0, 160)}`);
  }
  return browser;
}

async function device(op) {
  const name = String(op.device ?? "browser");
  const size = Array.isArray(op.viewport) ? { width: op.viewport[0], height: op.viewport[1] } : null;
  let held = devices.get(name);
  if (!held) {
    const context = await (await launch()).newContext({ viewport: size ?? { width: 1440, height: 900 } });
    const [cookieName, ...rest] = sessionCookie.split("=");
    if (cookieName && rest.length > 0) {
      await context.addCookies([{ name: cookieName, value: rest.join("="), url: base }]);
    }
    await context.addInitScript(() => {
      window.qdCopied = null;
      const writeText = async (text) => {
        window.qdCopied = String(text);
      };
      Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    });
    held = { context, page: await context.newPage(), requests: [], commits: [], dialogs: 0 };
    const seen = { pending: new Set(), last: Date.now() };
    activity.set(held.page, seen);
    const done = (request) => {
      seen.pending.delete(request);
      seen.last = Date.now();
    };
    held.page.on("request", (request) => {
      held.requests.push(request);
      const pathname = new URL(request.url()).pathname;
      const parked = Boolean(held.gate) && readRoutes.has(pathname);
      const streamed = streams.some((pattern) => pattern.test(pathname));
      if (request.resourceType() !== "eventsource" && !streamed && !parked) {
        seen.pending.add(request);
      }
      seen.last = Date.now();
    });
    held.page.on("requestfinished", done);
    held.page.on("requestfailed", done);
    held.page.on("framenavigated", (frame) => {
      held.commits.push(frame);
      seen.last = Date.now();
    });
    held.page.on("dialog", (dialog) => {
      held.dialogs += 1;
      dialog.dismiss().catch(() => {});
    });
    devices.set(name, held);
  } else if (size) {
    await held.page.setViewportSize(size);
  }
  return held;
}

async function settle(page) {
  const seen = activity.get(page);
  const deadline = Date.now() + 10000;
  seen.last = Date.now();
  await page.waitForLoadState("load");
  while (Date.now() < deadline && (seen.pending.size > 0 || Date.now() - seen.last < quietMs)) {
    await page.waitForTimeout(25);
  }
}

async function visit(page, address) {
  const response = await page.goto(address);
  await page.waitForSelector(selectors.ready, { timeout: readyMs });
  await settle(page);
  return response;
}

async function readDocket(page) {
  return page.evaluate(
    ({ selectors: pick, attributes: names, prefix }) => {
      const root = document.querySelector(pick.docket);
      if (!root) {
        return null;
      }
      const visible = (node) => node.getClientRects().length > 0;
      const usable = (node) => Boolean(node) && !node.disabled && node.getAttribute("aria-disabled") !== "true";
      const text = (node) => (node ? node.textContent.trim() : null);
      const lefts = new Set([...document.querySelectorAll(pick.pane)].filter(visible).map((node) => Math.round(node.getBoundingClientRect().left)));
      const controls = [...document.querySelectorAll(`${pick.option}, ${pick.primary}`)].filter(visible);
      const sizes = controls.map((node) => Math.min(node.getBoundingClientRect().width, node.getBoundingClientRect().height));
      const draft = document.querySelector(pick.draft);
      const primary = document.querySelector(pick.primary);
      const resolved = document.querySelector(pick.resolved);
      const options = [...document.querySelectorAll(pick.option)].map((node) => ({
        key: (node.getAttribute("data-testid") ?? "").slice(prefix.length),
        door: node.getAttribute(names.option_door),
        enabled: usable(node),
        selected: node.getAttribute(names.option_selected) === "true",
      }));
      const chosen = options.find((option) => option.selected);
      return {
        card_id: root.getAttribute(names.card_id),
        rev: Number(root.getAttribute(names.rev)),
        armed: Boolean(primary) && primary.getAttribute(names.armed) === "true",
        answer_state: resolved ? (resolved.getAttribute(names.answer_state) ?? "") : "",
        what_changed: [...root.querySelectorAll(pick.change)].map((node) => {
          const changed = node.getAttribute(names.changed) === "true";
          const width = Math.round(Number.parseFloat(getComputedStyle(node).borderLeftWidth));
          return { text: node.textContent.trim(), changed, bar_px: changed ? width : 0, rule_px: width };
        }),
        options,
        primary: { enabled: usable(primary), lit: usable(primary) },
        banner: text(document.querySelector(pick.banner)),
        notice: text(document.querySelector(pick.notice)),
        draft: draft ? draft.value : "",
        warning: text(document.querySelector(pick.warning)),
        chosen: chosen ? chosen.key : null,
        layout: {
          columns: lefts.size,
          min_touch_px: sizes.length > 0 ? Math.floor(Math.min(...sizes)) : 0,
          composer_font_px: draft ? Math.round(Number.parseFloat(getComputedStyle(draft).fontSize)) : 0,
          overflow_x: document.documentElement.scrollWidth > document.documentElement.clientWidth,
        },
      };
    },
    { selectors, attributes, prefix: prefixes.option },
  );
}

async function awaitDocket(page, cardId) {
  const wanted = `${selectors.docket}[${attributes.card_id}="${String(cardId)}"]`;
  const found = await page
    .waitForSelector(`${wanted}, ${selectors.docket_missing}`, { timeout: readyMs })
    .then(() => true)
    .catch(() => false);
  if (!found || (await page.locator(wanted).count()) === 0) {
    return null;
  }
  await settle(page);
  return readDocket(page);
}

async function openDocket(op) {
  const { page } = await device(op);
  await visit(page, route("docket", op));
  const docket = await awaitDocket(page, op.card_id);
  return docket ? answer(200, "docket", { docket }) : answer(404, "unknown_card");
}

async function leaveDocket(op) {
  const { page } = await device(op);
  const exits = page.locator(selectors.leave_docket);
  const count = await exits.count();
  for (let index = 0; index < count; index += 1) {
    if (await exits.nth(index).isVisible()) {
      await exits.nth(index).click();
      await page.waitForSelector(selectors.docket, { state: "detached", timeout: readyMs });
      await settle(page);
      return answer(200, "left");
    }
  }
  return answer(404, "no_exit");
}

async function enterDocket(op) {
  const { page } = await device(op);
  const row = page.locator(`${selectors.docket_row}[${attributes.card_id}="${String(op.card_id)}"]`);
  if ((await row.count()) === 0) {
    return answer(404, "unknown_card");
  }
  await row.first().click();
  const docket = await awaitDocket(page, op.card_id);
  return docket ? answer(200, "docket", { docket }) : answer(404, "unknown_card");
}

function facts(docket) {
  return JSON.stringify(docket ? [docket.rev, docket.banner, docket.notice, docket.answer_state, docket.options.map((option) => option.enabled)] : null);
}

async function refresh(op) {
  const { page } = await device(op);
  const deadline = Date.now() + refreshMs;
  let last = facts(await readDocket(page));
  let moved = 0;
  while (Date.now() < deadline && (moved === 0 || Date.now() - moved < calmMs)) {
    await page.waitForTimeout(100);
    const now = facts(await readDocket(page));
    if (now !== last) {
      last = now;
      moved = Date.now();
    }
  }
  await settle(page);
  const docket = await readDocket(page);
  return docket ? answer(200, "docket", { docket }) : answer(404, "unknown_card");
}

async function idle(op) {
  const { page } = await device(op);
  await page.waitForTimeout(Math.max(0, Math.min(Number(op.seconds ?? 0), 30)) * 1000);
  const docket = await readDocket(page);
  return answer(200, "idle", docket ? { docket } : {});
}

async function typeDraft(op) {
  const { page } = await device(op);
  await page.locator(selectors.draft).fill(String(op.text ?? ""));
  await page.waitForTimeout(450);
  await settle(page);
  return answer(200, "docket", { docket: await readDocket(page) });
}

async function choose(op) {
  const { page } = await device(op);
  const option = page.getByTestId(`${prefixes.option}${String(op.option_key)}`);
  if ((await option.count()) === 0) {
    return answer(400, "unknown_option");
  }
  if (await option.isDisabled()) {
    return answer(409, "disabled", { docket: await readDocket(page) });
  }
  await option.click();
  await settle(page);
  return answer(200, "docket", { docket: await readDocket(page) });
}

async function outcome(page, before) {
  const deadline = Date.now() + refreshMs;
  let docket = await readDocket(page);
  while (Date.now() < deadline) {
    const settled = docket && docket.answer_state !== "" && docket.answer_state !== "open";
    const noted = docket && docket.notice !== null && docket.notice !== before.notice;
    const moved = !docket || settled || noted || (docket.armed && !before.armed);
    if (moved) {
      break;
    }
    await page.waitForTimeout(50);
    docket = await readDocket(page);
  }
  return docket;
}

async function tapPrimary(op) {
  const { page } = await device(op);
  const before = await readDocket(page);
  if (!before) {
    return answer(404, "missing_docket");
  }
  if (!before.primary.enabled) {
    const idleDeck = before.chosen === null && before.options.some((option) => option.enabled);
    return answer(409, idleDeck ? "no_choice" : "disabled", { docket: before });
  }
  const answers = [];
  const note = (response) => {
    if (response.request().method() === "POST" && answerPath.test(new URL(response.url()).pathname)) {
      answers.push(response);
    }
  };
  page.on("response", note);
  await page.locator(selectors.primary).click();
  let docket = await outcome(page, before);
  await releaseGate(await device(op));
  await settle(page);
  page.off("response", note);
  docket = (await readDocket(page)) ?? docket;
  if (!docket) {
    const sent = answers.length > 0 ? await answers[answers.length - 1].json().catch(() => null) : null;
    const applied = sent !== null && sent.answerState === "applied";
    return applied ? answer(200, "applied", { answer_state: "applied", docket_left: true }) : answer(404, "missing_docket");
  }
  if (docket.notice !== null && superseded.test(docket.notice)) {
    const deadline = Date.now() + refreshMs;
    while (Date.now() < deadline && docket && docket.rev === before.rev) {
      await page.waitForTimeout(100);
      docket = await readDocket(page);
    }
    return docket ? answer(409, "hold_superseded", { current_rev: docket.rev, docket }) : answer(404, "missing_docket");
  }
  if (docket.answer_state === "applied") {
    return answer(200, "applied", { answer_state: "applied" });
  }
  if (docket.answer_state === "superseded") {
    return answer(409, "hold_superseded", { current_rev: docket.rev, docket });
  }
  if (docket.answer_state === "unknown" || docket.answer_state === "pending") {
    return answer(202, "unknown", { answer_state: docket.answer_state, docket });
  }
  if (docket.answer_state !== "" && docket.answer_state !== "open") {
    return answer(409, docket.answer_state, { answer_state: docket.answer_state, docket });
  }
  if (docket.armed && !before.armed) {
    return answer(200, "armed", { warning: docket.warning, armed: true });
  }
  if (docket.banner !== null && !docket.primary.enabled) {
    return answer(409, "disabled", { docket });
  }
  return answer(200, docket.armed ? "armed" : "docket", { warning: docket.warning, armed: docket.armed, docket });
}

function readPath(url) {
  return readRoutes.has(url.pathname);
}

async function holdReads(op) {
  const held = await device(op);
  if (!held.gate) {
    const waiting = [];
    const hold = (intercepted) => {
      activity.get(held.page).pending.delete(intercepted.request());
      waiting.push(intercepted);
    };
    held.gate = { waiting, hold };
    await held.page.route(readPath, hold);
  }
  return answer(200, "held");
}

async function releaseGate(held) {
  if (!held.gate) {
    return;
  }
  const { waiting, hold } = held.gate;
  held.gate = null;
  await held.page.unroute(readPath, hold);
  for (const intercepted of waiting) {
    await intercepted.continue().catch(() => {});
  }
}

async function scroll(op) {
  const { page } = await device(op);
  const pane = page.locator(selectors.scroller);
  if ((await pane.count()) > 0) {
    await pane.first().hover();
  }
  await page.mouse.wheel(0, 400);
  await settle(page);
  return answer(200, "docket", { docket: await readDocket(page) });
}

async function readChat(page) {
  return page.evaluate(
    ({ selectors: pick, attributes: names, controls, checks }) => {
      const messages = [...document.querySelectorAll(pick.message)].map((node) => {
        const quote = node.querySelector(pick.quote);
        const mark = quote ? (quote.querySelector(pick.quote_text) ?? quote) : null;
        const body = node.querySelector(pick.message_body) ?? node;
        const receipt = node.querySelector(pick.receipt);
        const state = receipt ? (receipt.getAttribute(names.receipt_state) ?? "") : "";
        const mine = node.getAttribute(names.message_sender) === "captain";
        const handlers = [...body.querySelectorAll("*")].filter((inner) => [...inner.attributes].some((attribute) => attribute.name.startsWith("on")));
        const sha = (image) => (new URL(image.getAttribute("src") ?? "", document.baseURI).pathname.split("/").pop() ?? "");
        return {
          id: node.getAttribute(names.message_id),
          side: mine ? "right" : "left",
          receipt: state,
          checks: mine ? (checks[state] ?? 0) : 0,
          lit: mine && state === "read",
          quote: quote ? { text: mark.textContent.trim() } : null,
          images: [...node.querySelectorAll(pick.image)].map(sha),
          files: [...node.querySelectorAll(pick.file)].map((file) => file.textContent.trim()),
          forged_pill: Boolean(node.querySelector(pick.forged)),
          scripts: body.querySelectorAll("script, iframe, object, embed, meta").length + handlers.length,
          live_links: [...body.querySelectorAll("a[href]")].map((link) => link.getAttribute("href")),
        };
      });
      const health = document.querySelector(pick.health);
      const ready = [pick.composer, pick.composer_send].every((one) => {
        const node = document.querySelector(one);
        return Boolean(node) && !node.disabled;
      });
      return {
        messages,
        banner: health ? (health.getAttribute(names.health_kind) ?? health.textContent.trim()) : null,
        composer: { enabled: ready },
        controls: Object.fromEntries(controls.map((name) => [name, document.querySelectorAll(pick[name]).length])),
        scripts: 0,
        layout: { overflow_x: document.documentElement.scrollWidth > document.documentElement.clientWidth },
      };
    },
    { selectors, attributes, controls: contract.chat_controls, checks: contract.receipt_checks },
  );
}

async function showChat(page, op) {
  await visit(page, route("chat", op));
  await page.waitForSelector(`${selectors.chat}, ${selectors.chat_missing}`, { timeout: readyMs }).catch(() => null);
  await settle(page);
  return (await page.locator(selectors.chat).count()) > 0;
}

async function openChat(op) {
  const { page } = await device(op);
  if (!(await showChat(page, op))) {
    return answer(404, "unknown_seat");
  }
  return answer(200, "chat", await readChat(page));
}

async function selectionCount(page) {
  const badge = page.locator(selectors.selection_count);
  const shown = (await badge.count()) > 0 ? await badge.first().textContent() : "";
  return Number.parseInt(shown ?? "", 10);
}

async function selectMessages(op) {
  const { page } = await device(op);
  if (page.url() !== route("chat", op) && !(await showChat(page, op))) {
    return answer(404, "unknown_seat");
  }
  for (const id of Array.isArray(op.msg_ids) ? op.msg_ids : []) {
    const row = page.locator(`${selectors.message}[${attributes.message_id}="${String(id)}"]`);
    if ((await row.count()) === 0) {
      return answer(400, "unknown_message");
    }
    const pick = row.locator(selectors.select);
    if ((await pick.count()) === 0) {
      return answer(0, "unsupported", { reason: "this layout has no per-message select control" });
    }
    await row.scrollIntoViewIfNeeded();
    await row.hover();
    await pick.click();
  }
  return answer(200, "selection", { count: await selectionCount(page) });
}

async function copySelection(op) {
  const { page } = await device(op);
  await page.locator(selectors.copy).click();
  await page.waitForTimeout(100);
  const clipboard = await page.evaluate(() => window.qdCopied);
  if (typeof clipboard !== "string") {
    return answer(409, "nothing_copied");
  }
  return answer(200, "copied", { clipboard, count: await selectionCount(page) });
}

async function copyRecovery(op) {
  const { page } = await device(op);
  if (!(await showChat(page, op))) {
    return answer(404, "unknown_seat");
  }
  const control = page.locator(selectors.copy_recovery);
  const shown = await control
    .waitFor({ state: "visible", timeout: refreshMs })
    .then(() => true)
    .catch(() => false);
  if (!shown) {
    return answer(404, "no_recovery_control", { banner: (await readChat(page)).banner });
  }
  const label = ((await control.textContent()) ?? "").trim();
  await page.evaluate(() => {
    window.qdCopied = null;
  });
  await control.click();
  const deadline = Date.now() + calmMs;
  let clipboard = null;
  let confirmation = label;
  while (Date.now() < deadline && (typeof clipboard !== "string" || confirmation === label)) {
    await page.waitForTimeout(25);
    clipboard = await page.evaluate(() => window.qdCopied);
    confirmation = ((await control.textContent()) ?? "").trim();
  }
  if (typeof clipboard !== "string") {
    return answer(409, "nothing_copied", { label });
  }
  return answer(200, "copied", { clipboard, label, confirmation });
}

async function standaloneThemeControls(page) {
  const named = new RegExp(contract.theme_control.name, "i");
  let found = page.locator(contract.theme_control.testids);
  for (const role of contract.theme_control.roles) {
    found = found.or(page.getByRole(role, { name: named }));
  }
  return found.evaluateAll(
    (nodes, panel) =>
      nodes
        .filter((node) => !node.closest(panel))
        .map((node) => node.getAttribute("aria-label") || node.getAttribute("data-testid") || node.textContent.trim().slice(0, 60) || node.tagName.toLowerCase()),
    selectors.settings_panel,
  );
}

async function themeControls(op) {
  const { page } = await device(op);
  const standalone = [];
  for (const view of contract.main_views) {
    await visit(page, route(view, op));
    standalone.push(...(await standaloneThemeControls(page)).map((name) => `${view}: ${name}`));
  }
  const scanned = { main_ui_toggles: standalone.length, standalone, views_scanned: contract.main_views };
  const openers = page.locator(selectors.open_settings);
  const count = await openers.count();
  let opened = false;
  for (let index = 0; index < count && !opened; index += 1) {
    if (await openers.nth(index).isVisible()) {
      await openers.nth(index).click();
      opened = true;
    }
  }
  if (!opened) {
    return answer(404, "no_settings_control", scanned);
  }
  await page.waitForSelector(selectors.settings_panel, { timeout: readyMs });
  await settle(page);
  const settings = await page.locator(selectors.theme_option).evaluateAll((nodes, prefix) => nodes.map((node) => (node.getAttribute("data-testid") ?? "").slice(prefix.length)), prefixes.theme_option);
  const applied = await page.evaluate((name) => document.documentElement.getAttribute(name), attributes.theme);
  return answer(200, "theme_controls", { ...scanned, settings, applied });
}

function within(promise, fallback) {
  const late = new Promise((resolve) => {
    setTimeout(() => resolve(fallback), 1500);
  });
  return Promise.race([promise.catch(() => fallback), late]);
}

function frameOf(request) {
  try {
    return request.frame();
  } catch {
    return null;
  }
}

async function measureProof(held, op) {
  const address = route("chat", op);
  const shell = await visit(held.page, address);
  await held.page.waitForSelector(selectors.chat, { timeout: readyMs }).catch(() => null);
  await settle(held.page);
  const tiles = held.page.locator(selectors.file);
  const tile = op.name ? tiles.filter({ hasText: String(op.name) }) : tiles;
  if ((await tile.count()) === 0) {
    return answer(404, "no_proof_tile");
  }
  held.requests.length = 0;
  held.commits.length = 0;
  held.dialogs = 0;
  await tile.last().locator(selectors.file_open).first().click();
  const shown = await held.page
    .waitForSelector(selectors.proof_frame, { timeout: readyMs })
    .then(() => true)
    .catch(() => false);
  if (!shown) {
    return answer(404, "no_proof_frame");
  }
  await settle(held.page);
  const element = await held.page.$(selectors.proof_frame);
  const frame = await element.contentFrame();
  const framed = held.requests.filter((request) => frameOf(request) === frame && request.failure()?.errorText !== "csp");
  const asked = framed.filter((request) => request.isNavigationRequest()).length;
  const landed = held.commits.filter((moved) => moved === frame).length;
  const left = new URL(held.page.url()).pathname === new URL(address).pathname ? 0 : 1;
  const marked = await within(frame.locator(`[${canary.attribute}]`).count(), 0);
  const flagged = await within(
    frame.evaluate((name) => window[name] === true, canary.global),
    false,
  );
  const buttons = await within(frame.locator("button, input[type='submit'], a[href]").count(), -1);
  const response = await held.page.request.get(media(op, false));
  return answer(200, "proof", {
    iframe: {
      sandbox: await element.getAttribute("sandbox"),
      referrerpolicy: await element.getAttribute("referrerpolicy"),
      src: await element.getAttribute("src"),
    },
    scripts: held.dialogs + marked + (flagged ? 1 : 0),
    frame_requests: framed.length - asked + Math.max(asked, landed, 1) - 1 + left,
    effect_buttons_in_frame: buttons,
    content_type: response.headers()["content-type"] ?? null,
    shell_csp: shell ? (shell.headers()["content-security-policy"] ?? "") : "",
  });
}

async function openProof(op) {
  const held = await device(op);
  const origin = new URL(base).origin;
  const guard = (intercepted) => {
    const request = intercepted.request();
    const foreign = frameOf(request) !== held.page.mainFrame() && new URL(request.url()).origin !== origin;
    return foreign ? intercepted.abort("aborted") : intercepted.continue();
  };
  await held.page.route("**/*", guard);
  try {
    return await measureProof(held, op);
  } finally {
    await held.page.unroute("**/*", guard);
  }
}

async function verifyDownload(op) {
  const { page } = await device(op);
  if (page.url() === "about:blank") {
    await visit(page, route("home", op));
  }
  const result = await page.evaluate(async (url) => {
    const response = await fetch(url, { credentials: "same-origin" });
    const bytes = await response.arrayBuffer();
    const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
    return {
      status: response.status,
      digest: [...digest].map((byte) => byte.toString(16).padStart(2, "0")).join(""),
      bytes: bytes.byteLength,
    };
  }, media(op, true));
  if (result.status !== 200) {
    return answer(result.status, "not_granted");
  }
  return answer(200, "download", { digest: result.digest, matches: result.digest === op.sha256, bytes: result.bytes });
}

const actions = {
  open_docket: openDocket,
  leave_docket: leaveDocket,
  enter_docket: enterDocket,
  refresh,
  idle,
  type_draft: typeDraft,
  choose,
  scroll,
  hold_reads: holdReads,
  tap_primary: tapPrimary,
  open_chat: openChat,
  select_messages: selectMessages,
  copy_selection: copySelection,
  copy_recovery: copyRecovery,
  theme_controls: themeControls,
  open_proof: openProof,
  verify_download: verifyDownload,
};

async function handle(line) {
  let op = null;
  try {
    op = JSON.parse(line);
  } catch {
    return answer(400, "bad_request");
  }
  const action = actions[op.action];
  if (!action || !base) {
    return answer(0, "unsupported", { reason: base ? `no browser step for ${String(op.action)}` : "QD_VERIFY_BASE_URL is not set" });
  }
  try {
    return await action(op);
  } catch (error) {
    const text = String(error && error.message ? error.message : error).slice(0, 300);
    return text.startsWith("unsupported:") ? answer(0, "unsupported", { reason: text }) : answer(599, "crash", { error: text });
  }
}

const lines = createInterface({ input: process.stdin, crlfDelay: Infinity });
for await (const line of lines) {
  if (line.trim()) {
    process.stdout.write(`${JSON.stringify(await handle(line))}\n`);
  }
}
if (browser) {
  await browser.close();
}
