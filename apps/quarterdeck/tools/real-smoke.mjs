import { chromium } from "playwright";

const chrome = process.env.QD_CHROME;
const asked = JSON.parse(process.argv[2] ?? "null");
if (chrome === undefined || chrome === "" || asked === null) {
  console.error("usage: QD_CHROME=<pinned browser> real-smoke.mjs '<json: homes, picture, words, quoted, seat>'");
  process.exit(2);
}

const STEP_MS = 15_000;
const REPLY = "looks right";
const MEDIA = /^\/captain\/media\/[0-9a-f]{64}$/;
const SCRIPT_BLOCKED = /sandboxed and the 'allow-scripts' permission is not set|Refused to execute inline script/;

const selectIn = (row, quoted) => {
  const walker = document.createTreeWalker(row, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node !== null; node = walker.nextNode()) {
    const at = (node.nodeValue ?? "").indexOf(quoted);
    if (at === -1) continue;
    const range = document.createRange();
    range.setStart(node, at);
    range.setEnd(node, at + quoted.length);
    const selection = window.getSelection();
    selection?.removeAllRanges();
    selection?.addRange(range);
    return true;
  }
  return false;
};

const drawn = (image) => image instanceof HTMLImageElement && image.complete && image.naturalWidth > 0;

const visit = async (browser, url) => {
  const context = await browser.newContext({ viewport: { width: 1512, height: 900 } });
  const page = await context.newPage();
  page.setDefaultTimeout(STEP_MS);
  const problems = [];
  let proofScriptBlocked = false;
  page.on("console", (message) => {
    if (message.type() !== "error") return;
    const text = `${message.text()} ${message.location().url}`;
    if (SCRIPT_BLOCKED.test(text) && text.includes("/captain/media/")) proofScriptBlocked = true;
    else problems.push(`console: ${message.text()}`);
  });
  page.on("pageerror", (error) => problems.push(`page: ${error.message}`));
  page.on("response", (response) => {
    if (response.status() >= 400) problems.push(`${response.status()} ${new URL(response.url()).pathname}`);
  });
  const themeControls = () => page.locator('[data-testid^="theme-option-"], [aria-label*="theme" i]').count();

  await page.goto(url);
  await page.getByTestId("nav-chats").click();
  await page.locator(`a[href="/chat/${asked.seat}"]`).first().click();
  const source = page.getByTestId("msg-row").filter({ hasText: asked.words }).first();
  await source.waitFor();
  let themeControlsOutsideSettings = await themeControls();
  if (!(await source.evaluate(selectIn, asked.quoted))) throw new Error("the words to quote are not on the page");
  await page.getByTestId("quote-offer").click();
  await page.getByTestId("quote-chip").waitFor();
  await page.getByTestId("composer-file").setInputFiles(asked.picture);
  const chip = page.getByTestId("attachment-chip").locator("img");
  await chip.waitFor();
  await page.waitForFunction(drawn, await chip.elementHandle());
  await page.getByTestId("composer-input").fill(REPLY);
  const accepted = page.waitForResponse(
    (response) => response.request().method() === "POST" && response.url().endsWith("/send"),
  );
  await page.getByTestId("composer-send").click();
  if ((await accepted).status() !== 200) throw new Error("the send was refused");
  const sent = page.getByTestId("msg-row").filter({ hasText: REPLY }).first();
  await sent.getByTestId("quote-ref").waitFor();
  const shown = sent.getByTestId("attachment-image").locator("img");
  await shown.waitFor();
  await page.waitForFunction(drawn, await shown.elementHandle());

  await page.getByTestId("nav-dockets").click();
  await page.getByTestId("docket-row").first().click();
  await page.getByTestId("docket-detail").waitFor();
  themeControlsOutsideSettings += await themeControls();
  const proof = page.waitForResponse((response) => MEDIA.test(new URL(response.url()).pathname));
  await page.getByTestId("proof-preview-toggle").click();
  const policy = (await proof).headers()["content-security-policy"] ?? "";
  const sandbox = await page.getByTestId("proof-frame").getAttribute("sandbox");
  if (sandbox !== "" || !policy.startsWith("sandbox;")) throw new Error("the proof preview is not sandboxed");
  await page.waitForFunction(() => document.querySelector('[data-testid="proof-frame"]') !== null);
  const deadline = Date.now() + STEP_MS;
  while (!proofScriptBlocked && Date.now() < deadline) await page.waitForTimeout(50);
  if (await page.evaluate(() => "x" in window && window.x === 1)) throw new Error("the proof page ran its script");

  await page.getByTestId("open-settings").click();
  await page.getByTestId("settings-appearance").waitFor();
  const themeControlsInSettings = await page.locator('[data-testid^="theme-option-"]').count();
  await page.getByTestId("theme-option-light").click();
  await page.waitForFunction(() => document.documentElement.dataset.look === "light");
  await context.close();
  return { problems, proofScriptBlocked, themeControlsOutsideSettings, themeControlsInSettings };
};

const browser = await chromium.launch({ executablePath: chrome, headless: true });
try {
  const report = {};
  for (const [mode, url] of Object.entries(asked.homes)) report[mode] = await visit(browser, url);
  console.log(JSON.stringify(report));
} finally {
  await browser.close();
}
