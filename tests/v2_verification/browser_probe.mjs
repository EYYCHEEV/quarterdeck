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
  const executablePath = chromium && process.env.QD_CHROME ? process.env.QD_CHROME : undefined;
  try {
    browser = await (chromium ? playwright.chromium : playwright.webkit).launch({ headless: true, executablePath });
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
    held = { context, page: await context.newPage(), requests: [], dialogs: 0 };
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
    ({ selectors: pick, attributes: names }) => {
      const root = document.querySelector(pick.docket);
      if (!root) {
        return null;
      }
      const visible = (node) => node.getClientRects().length > 0;
      const lefts = new Set([...document.querySelectorAll(pick.pane)].filter(visible).map((node) => Math.round(node.getBoundingClientRect().left)));
      const controls = [...root.querySelectorAll(`${pick.option}, ${pick.primary}`)].filter(visible);
      const sizes = controls.map((node) => Math.min(node.getBoundingClientRect().width, node.getBoundingClientRect().height));
      const draft = root.querySelector(pick.draft);
      const primary = root.querySelector(pick.primary);
      const banner = root.querySelector(pick.banner);
      const warning = root.querySelector(pick.warning);
      const options = [...root.querySelectorAll(pick.option)].map((node) => ({
        key: node.getAttribute(names.option_key),
        door: node.getAttribute(names.option_door),
        enabled: !node.disabled,
        selected: node.getAttribute("aria-pressed") === "true",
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
        primary: { enabled: Boolean(primary) && !primary.disabled, lit: Boolean(primary) && !primary.disabled },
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
    { selectors, attributes },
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
  const option = page.locator(`${selectors.option}[${attributes.option_key}="${String(op.option_key)}"]`);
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
  const primary = page.locator(selectors.primary);
  const before = await readDocket(page);
  if (!before || (await primary.count()) === 0 || (await primary.isDisabled())) {
    return answer(409, before && before.chosen === null && before.options.some((option) => option.enabled) ? "no_choice" : "disabled", { docket: before });
  }
  await primary.click();
  await settle(page);
  const docket = await readDocket(page);
  if (!docket || docket.answer_state === "applied") {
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
    ({ selectors: pick, attributes: names }) => {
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
      return {
        messages,
        banner: health ? health.getAttribute(names.health_kind) : null,
        scripts: 0,
        layout: { overflow_x: document.documentElement.scrollWidth > document.documentElement.clientWidth },
      };
    },
    { selectors, attributes },
  );
  return answer(200, "chat", chat);
}

async function selectMessages(op) {
  const { page } = await device(op);
  for (const id of Array.isArray(op.msg_ids) ? op.msg_ids : []) {
    const box = page.locator(`${selectors.message}[${attributes.message_id}="${String(id)}"] ${selectors.select}`);
    if ((await box.count()) === 0) {
      return answer(400, "unknown_message");
    }
    await box.check();
  }
  const count = Number((await page.locator(selectors.selection_count).textContent()) ?? "0");
  return answer(200, "selection", { count });
}

async function copySelection(op) {
  const { page } = await device(op);
  await page.locator(selectors.copy).click();
  const clipboard = await page.evaluate(() => window.qdCopied);
  if (typeof clipboard !== "string") {
    return answer(409, "nothing_copied");
  }
  const count = await page.locator(`${selectors.select}:checked`).count();
  return answer(200, "copied", { clipboard, count });
}

async function themeControls(op) {
  const { page } = await device(op);
  await page.goto(route("home", op));
  await settle(page);
  const toggles = await page.locator(`${selectors.theme_toggle}, ${selectors.theme_option}`).count();
  await page.goto(route("settings", op));
  await settle(page);
  const settings = await page.locator(selectors.theme_option).evaluateAll((nodes, name) => nodes.map((node) => node.getAttribute(name)), attributes.theme);
  const applied = await page.evaluate((name) => document.documentElement.getAttribute(name), attributes.theme);
  return answer(200, "theme_controls", { settings, main_ui_toggles: toggles, applied });
}

async function openProof(op) {
  const held = await device(op);
  held.requests.length = 0;
  held.dialogs = 0;
  await held.page.goto(route("proof", op));
  await settle(held.page);
  const element = await held.page.$(selectors.proof_frame);
  if (!element) {
    return answer(404, "no_proof_frame");
  }
  const frame = await element.contentFrame();
  const fromFrame = held.requests.filter((request) => request.frame() === frame && !request.isNavigationRequest());
  let buttons = -1;
  try {
    buttons = await frame.locator("button, input[type='submit'], a[href]").count();
  } catch {
    buttons = -1;
  }
  const response = await held.page.request.get(route("media", op));
  return answer(200, "proof", {
    iframe: {
      sandbox: await element.getAttribute("sandbox"),
      referrerpolicy: await element.getAttribute("referrerpolicy"),
    },
    scripts: held.dialogs,
    frame_requests: fromFrame.length,
    effect_buttons_in_frame: buttons,
    content_type: response.headers()["content-type"] ?? null,
  });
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
