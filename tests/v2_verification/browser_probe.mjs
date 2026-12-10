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
let browser = null;

function loadPlaywright() {
  const roots = [process.env.QD_PLAYWRIGHT, path.resolve(here, "../../apps/web/package.json")];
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

async function launch() {
  if (browser) {
    return browser;
  }
  const playwright = loadPlaywright();
  if (!playwright) {
    throw new Error("unsupported: Playwright is not installed; run npm ci in apps/web or set QD_PLAYWRIGHT");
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
    const cookies = [{ name: contract.device_cookie, value: name, url: base }];
    const [cookieName, ...rest] = sessionCookie.split("=");
    if (cookieName && rest.length > 0) {
      cookies.push({ name: cookieName, value: rest.join("="), url: base });
    }
    await context.addCookies(cookies);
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
      if (request.resourceType() !== "eventsource") {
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

async function readDocket(page) {
  return page.evaluate(
    ({ selectors: pick, attributes: names, prefix }) => {
      const root = document.querySelector(pick.docket);
      if (!root) {
        return null;
      }
      const visible = (node) => node.getClientRects().length > 0;
      const usable = (node) => Boolean(node) && !node.disabled && node.getAttribute("aria-disabled") !== "true";
      const lefts = new Set([...document.querySelectorAll(pick.pane)].filter(visible).map((node) => Math.round(node.getBoundingClientRect().left)));
      const controls = [...root.querySelectorAll(`${pick.option}, ${pick.primary}`)].filter(visible);
      const sizes = controls.map((node) => Math.min(node.getBoundingClientRect().width, node.getBoundingClientRect().height));
      const draft = root.querySelector(pick.draft);
      const primary = root.querySelector(pick.primary);
      const banner = root.querySelector(pick.banner);
      const warning = root.querySelector(pick.warning);
      const options = [...root.querySelectorAll(pick.option)].map((node) => ({
        key: (node.getAttribute("data-testid") ?? "").slice(prefix.length),
        door: node.getAttribute(names.option_door),
        enabled: usable(node),
        selected: node.getAttribute(names.option_selected) === "true",
      }));
      const chosen = options.find((option) => option.selected);
      return {
        rev: Number(root.getAttribute(names.rev)),
        armed: root.getAttribute(names.armed) === "true",
        answer_state: root.getAttribute(names.answer_state) ?? "",
        what_changed: [...root.querySelectorAll(pick.change)].map((node) => ({
          text: node.textContent.trim(),
          bar_px: Math.round(Number.parseFloat(getComputedStyle(node).borderLeftWidth)),
        })),
        options,
        primary: { enabled: usable(primary), lit: usable(primary) },
        banner: banner ? banner.textContent.trim() : null,
        draft: draft ? draft.value : "",
        warning: warning ? warning.textContent.trim() : null,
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

async function openDocket(op) {
  const { page } = await device(op);
  await page.goto(route("docket", op));
  await settle(page);
  const docket = await readDocket(page);
  return docket ? answer(200, "docket", { docket }) : answer(404, "unknown_card");
}

async function typeDraft(op) {
  const { page } = await device(op);
  await page.locator(selectors.draft).fill(String(op.text ?? ""));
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

async function tapPrimary(op) {
  const { page } = await device(op);
  const before = await readDocket(page);
  if (!before) {
    return answer(404, "missing_docket");
  }
  if (!before.primary.enabled) {
    const idle = before.chosen === null && before.options.some((option) => option.enabled);
    return answer(409, idle ? "no_choice" : "disabled", { docket: before });
  }
  await page.locator(selectors.primary).click();
  await settle(page);
  const docket = await readDocket(page);
  if (!docket) {
    return answer(404, "missing_docket");
  }
  if (docket.answer_state === "applied") {
    return answer(200, "applied", { answer_state: "applied" });
  }
  if (docket.answer_state === "superseded") {
    return answer(409, "hold_superseded", { current_rev: docket.rev, docket });
  }
  if (docket.armed && !before.armed) {
    return answer(200, "armed", { warning: docket.warning, armed: true });
  }
  return answer(200, docket.armed ? "armed" : "docket", { warning: docket.warning, armed: docket.armed, docket });
}

async function scroll(op) {
  const { page } = await device(op);
  await page.mouse.wheel(0, 400);
  await settle(page);
  return answer(200, "docket", { docket: await readDocket(page) });
}

async function openChat(op) {
  const { page } = await device(op);
  await page.goto(route("chat", op));
  await settle(page);
  const chat = await page.evaluate(
    ({ selectors: pick, attributes: names, controls }) => {
      const messages = [...document.querySelectorAll(pick.message)].map((node) => {
        const quote = node.querySelector(pick.quote);
        const body = node.querySelector(pick.message_body) ?? node;
        const handlers = [...body.querySelectorAll("*")].filter((inner) => [...inner.attributes].some((attribute) => attribute.name.startsWith("on")));
        return {
          id: node.getAttribute(names.message_id),
          side: node.getAttribute(names.message_side),
          checks: Number(node.getAttribute(names.message_checks) ?? 0),
          lit: node.getAttribute(names.message_lit) === "true",
          quote: quote ? { msg_id: quote.getAttribute(names.quote_id) } : null,
          images: [...node.querySelectorAll(pick.image)].map((image) => image.getAttribute(names.image_sha)),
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
        banner: health ? health.getAttribute(names.health_kind) : null,
        composer: { enabled: ready },
        controls: Object.fromEntries(controls.map((name) => [name, document.querySelectorAll(pick[name]).length])),
        scripts: 0,
        layout: { overflow_x: document.documentElement.scrollWidth > document.documentElement.clientWidth },
      };
    },
    { selectors, attributes, controls: contract.chat_controls },
  );
  return answer(200, "chat", chat);
}

async function selectionCount(page) {
  const badge = page.locator(selectors.selection_count);
  const shown = (await badge.count()) > 0 ? await badge.first().textContent() : "";
  return Number.parseInt(shown ?? "", 10);
}

async function selectMessages(op) {
  const { page } = await device(op);
  for (const id of Array.isArray(op.msg_ids) ? op.msg_ids : []) {
    const row = page.locator(`${selectors.message}[${attributes.message_id}="${String(id)}"]`);
    if ((await row.count()) === 0) {
      return answer(400, "unknown_message");
    }
    const pick = row.locator(selectors.select);
    if (!(await pick.isVisible())) {
      await row.hover();
    }
    await pick.click();
  }
  return answer(200, "selection", { count: await selectionCount(page) });
}

async function copySelection(op) {
  const { page } = await device(op);
  await page.locator(selectors.copy).click();
  const clipboard = await page.evaluate(() => window.qdCopied);
  if (typeof clipboard !== "string") {
    return answer(409, "nothing_copied");
  }
  return answer(200, "copied", { clipboard, count: await selectionCount(page) });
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
    await page.goto(route(view, op));
    await settle(page);
    standalone.push(...(await standaloneThemeControls(page)).map((name) => `${view}: ${name}`));
  }
  const scanned = { main_ui_toggles: standalone.length, standalone, views_scanned: contract.main_views };
  const opener = page.locator(selectors.open_settings);
  if ((await opener.count()) === 0) {
    return answer(404, "no_settings_control", scanned);
  }
  await opener.first().click();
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

async function measureProof(held, op, address) {
  const shell = await held.page.goto(address);
  await settle(held.page);
  const element = await held.page.$(selectors.proof_frame);
  if (!element) {
    return answer(404, "no_proof_frame");
  }
  const frame = await element.contentFrame();
  const framed = held.requests.filter((request) => frameOf(request) === frame && request.failure()?.errorText !== "csp");
  const asked = framed.filter((request) => request.isNavigationRequest()).length;
  const landed = held.commits.filter((moved) => moved === frame).length;
  const left = held.page.url() === address ? 0 : 1;
  const marked = await within(frame.locator(`[${canary.attribute}]`).count(), 0);
  const flagged = await within(
    frame.evaluate((name) => window[name] === true, canary.global),
    false,
  );
  const buttons = await within(frame.locator("button, input[type='submit'], a[href]").count(), -1);
  const response = await held.page.request.get(route("media", op));
  return answer(200, "proof", {
    iframe: {
      sandbox: await element.getAttribute("sandbox"),
      referrerpolicy: await element.getAttribute("referrerpolicy"),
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
  held.requests.length = 0;
  held.commits.length = 0;
  held.dialogs = 0;
  await held.page.route("**/*", guard);
  try {
    return await measureProof(held, op, route("proof", op));
  } finally {
    await held.page.unroute("**/*", guard);
  }
}

async function verifyDownload(op) {
  const { page } = await device(op);
  if (page.url() === "about:blank") {
    await page.goto(route("home", op));
  }
  const result = await page.evaluate(async (url) => {
    const response = await fetch(url, { credentials: "include" });
    const bytes = await response.arrayBuffer();
    const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
    return {
      status: response.status,
      digest: [...digest].map((byte) => byte.toString(16).padStart(2, "0")).join(""),
      bytes: bytes.byteLength,
    };
  }, route("media", op));
  if (result.status !== 200) {
    return answer(result.status, "not_granted");
  }
  return answer(200, "download", { digest: result.digest, matches: result.digest === op.sha256, bytes: result.bytes });
}

const actions = {
  open_docket: openDocket,
  refresh: openDocket,
  type_draft: typeDraft,
  choose,
  scroll,
  tap_primary: tapPrimary,
  open_chat: openChat,
  select_messages: selectMessages,
  copy_selection: copySelection,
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
