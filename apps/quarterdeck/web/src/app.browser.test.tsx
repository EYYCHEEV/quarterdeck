import "./styles/index.css";

import {
  BENCH_CARD_TITLE,
  CARD_DEPLOY,
  CARD_RETRY,
  createExampleClient,
  createWorld,
  LEDGER_MAIN,
  type QdClient,
  sha256Hex,
  THEME_KEY,
  type World,
} from "@quarterdeck/client-runtime";
import { type Attachment, type Mode, STEP_UP_HREF } from "@quarterdeck/contracts";
import { createMemoryHistory, RouterProvider } from "@tanstack/react-router";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, expect, it, vi } from "vite-plus/test";
import { page, userEvent } from "vite-plus/test/browser";

import { makeRouter } from "./router.tsx";
import { type App, createApp } from "./state/app.ts";
import { AppProvider } from "./state/context.tsx";
import { REVOKE_AFTER_MS } from "./ui/VerifiedDownload.tsx";

interface Running {
  readonly app: App;
  readonly world: World;
  readonly root: Root;
  readonly host: HTMLElement;
  readonly path: () => string;
}

const running: Array<Running> = [];

afterEach(() => {
  for (const item of running.splice(0)) {
    item.root.unmount();
    item.app.dispose();
    item.host.remove();
  }
  vi.restoreAllMocks();
  window.localStorage.clear();
  window.sessionStorage.clear();
});

const pause = (ms: number): Promise<void> => {
  const { promise, resolve } = Promise.withResolvers<void>();
  setTimeout(resolve, ms);
  return promise;
};

const until = async (what: string, check: () => boolean): Promise<void> => {
  const deadline = Date.now() + 8000;
  while (!check()) {
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${what}`);
    await pause(15);
  }
};

const all = (testId: string, within: ParentNode = document): ReadonlyArray<HTMLElement> => [
  ...within.querySelectorAll<HTMLElement>(`[data-testid="${testId}"]`),
];

const one = async (testId: string, within: ParentNode = document): Promise<HTMLElement> => {
  let found: HTMLElement | undefined;
  await until(testId, () => {
    found = all(testId, within).find((node) => node.getClientRects().length > 0);
    return found !== undefined;
  });
  if (found === undefined) throw new Error(`no ${testId}`);
  return found;
};

const rowWith = async (text: string | RegExp): Promise<HTMLElement> => {
  let found: HTMLElement | undefined;
  await until(`a row with ${text}`, () => {
    found = all("msg-row").find((row) =>
      typeof text === "string" ? (row.textContent ?? "").includes(text) : text.test(row.textContent ?? ""),
    );
    return found !== undefined;
  });
  if (found === undefined) throw new Error(`no row with ${text}`);
  return found;
};

const start = async (
  path: string,
  options: {
    readonly width?: number;
    readonly height?: number;
    readonly mode?: Mode;
    readonly before?: (world: World) => void;
    readonly wrap?: (client: QdClient) => QdClient;
  } = {},
): Promise<Running> => {
  await page.viewport(options.width ?? 1440, options.height ?? 900);
  const world = createWorld({
    mode: options.mode ?? "example",
    seed: "bench",
    now: () => Date.now(),
    later: (run, ms) => {
      setTimeout(run, ms);
    },
    theme: "dark",
  });
  options.before?.(world);
  const client = (): QdClient => (options.wrap ?? ((made) => made))(createExampleClient(world));
  const app = createApp({
    client: client(),
    example: client,
    onMeta: () => undefined,
    eager: false,
  });
  const router = makeRouter(createMemoryHistory({ initialEntries: [path] }));
  const host = document.createElement("div");
  host.id = "root";
  document.body.append(host);
  const root = createRoot(host);
  root.render(
    <AppProvider app={app}>
      <RouterProvider router={router} />
    </AppProvider>,
  );
  await app.boot();
  const item: Running = { app, world, root, host, path: () => router.state.location.pathname };
  running.push(item);
  return item;
};

const act = async (row: HTMLElement, action: string): Promise<void> => {
  await userEvent.hover(row);
  await userEvent.click(await one(`msg-action-${action}`, row));
};

const bodyOf = (row: HTMLElement): HTMLElement => {
  const body = row.querySelector<HTMLElement>("[data-msg-body]");
  if (body === null) throw new Error("the row has no body");
  return body;
};

const touch = (target: HTMLElement, type: string, x: number, y: number): void => {
  const point = new Touch({ identifier: 1, target, clientX: x, clientY: y });
  const held = type === "touchend" ? [] : [point];
  target.dispatchEvent(
    new TouchEvent(type, { bubbles: true, cancelable: true, touches: held, targetTouches: held, changedTouches: [point] }),
  );
};

it("send: a two-line message is sent whole, the box clears, and the receipt reaches read", async () => {
  const { world } = await start("/chat/alba");
  const box = (await one("composer-input")) as HTMLTextAreaElement;
  await userEvent.click(box);
  await userEvent.keyboard("Benchmark message{Shift>}{Enter}{/Shift}Second benchmark line");
  await userEvent.click(await one("composer-send"));
  const row = await rowWith(/Benchmark message\s+Second benchmark line/);
  expect(box.value).toBe("");
  expect(row.dataset.sender).toBe("captain");
  expect(world.thread("alba")?.at(-1)?.text).toBe("Benchmark message\nSecond benchmark line");
  await until("the read receipt", () => row.querySelector('[data-receipt="read"]') !== null);
});

it("reply: quoting a message cites it, and the citation jumps back to the original", async () => {
  const { world } = await start("/chat/alba");
  const original = await rowWith("Benchmark proof");
  await act(original, "reply");
  await one("quote-chip");
  expect(document.activeElement).toBe(await one("composer-input"));
  await userEvent.keyboard("Agreed, ship it{Enter}");
  const reply = await rowWith("Agreed, ship it");
  expect(world.thread("alba")?.at(-1)?.quotes[0]?.messageId).toBe(original.dataset.id);
  const citation = await one("quote-ref", reply);
  expect(citation.textContent).toContain("Benchmark proof");
  await userEvent.click(citation);
  await until("the original to be marked", () => original.dataset.landed === "true");
  const view = (await one("thread")).getBoundingClientRect();
  const at = original.getBoundingClientRect();
  expect(at.bottom).toBeGreaterThan(view.top);
  expect(at.top).toBeLessThan(view.bottom);
});

it("select and copy: several messages copy in thread order with who said each", async () => {
  await start("/chat/alba");
  const copied: Array<string> = [];
  vi.spyOn(navigator.clipboard, "writeText").mockImplementation(async (text) => {
    copied.push(text);
  });
  const last = await rowWith("Benchmark proof");
  const earlier = all("msg-row").at(-2);
  if (earlier === undefined) throw new Error("the thread is too short");
  await act(last, "select");
  await one("bulk-bar");
  await userEvent.click(bodyOf(earlier));
  await until("two selected", () => all("msg-row").filter((row) => row.dataset.selected === "true").length === 2);
  expect((await one("bulk-count")).textContent).toContain("2");
  await userEvent.click(await one("bulk-copy"));
  await until("the copy", () => copied.length === 1);
  const text = copied[0] ?? "";
  expect(text.indexOf(bodyOf(earlier).innerText.split("\n")[0] ?? "?")).toBeGreaterThanOrEqual(0);
  expect(text.indexOf("Benchmark proof")).toBeGreaterThan(text.indexOf(bodyOf(earlier).innerText.split("\n")[0] ?? "?"));
  expect(text).toMatch(/^\S.* · \d\d:\d\d\n/);
  await userEvent.keyboard("{Escape}");
  await until("the selection to clear", () => all("bulk-bar").length === 0);
});

it("forward: a message goes to another seat marked with where it came from", async () => {
  const { world, path } = await start("/chat/alba");
  await act(await rowWith("Benchmark proof"), "forward");
  const targets = await one("forward-target");
  const dialog = targets.closest('[role="dialog"]');
  expect(dialog?.getAttribute("aria-label") ?? dialog?.getAttribute("aria-labelledby")).toBeTruthy();
  const dale = all("forward-target").find((node) => node.dataset.seatId === "dale");
  if (dale === undefined) throw new Error("Dale is not offered");
  await userEvent.click(dale);
  await userEvent.click(await one("forward-send"));
  const toast = await one("toast");
  expect(toast.textContent).toContain("Forwarded to");
  expect(world.thread("dale")?.at(-1)).toMatchObject({ sender: "captain", forwardedFrom: { seatId: "alba", sender: "seat" } });
  await userEvent.click(await one("toast-link"));
  await until("the Dale chat", () => path() === "/chat/dale");
  const copy = await rowWith("Benchmark proof");
  expect((await one("forwarded-from", copy)).textContent).toMatch(/Forwarded from\s*Alba/);
  expect(copy.dataset.sender).toBe("captain");
});

it("unread: new messages never move a reader who scrolled up, and the pill lands on the first of them", async () => {
  const { world } = await start("/chat/alba", {
    before: (seeded) => {
      for (let index = 0; index < 60; index += 1) seeded.say("alba", `Earlier line ${index}`);
    },
  });
  const thread = await one("thread");
  await rowWith("Earlier line 59");
  await until("the end", () => thread.scrollHeight - thread.clientHeight - thread.scrollTop < 4);
  thread.scrollTop -= 600;
  await pause(120);
  const held = thread.scrollTop;
  for (const line of ["Unread one", "Unread two", "Unread three"]) world.say("alba", line);
  const pill = await one("unread-pill");
  await until("the count", () => /\b3 new\b/.test(pill.textContent ?? ""));
  expect(Math.abs(thread.scrollTop - held)).toBeLessThanOrEqual(1);
  await userEvent.click(pill);
  const first = await rowWith("Unread one");
  await until("the first unread near the top", () => {
    const view = thread.getBoundingClientRect();
    const at = first.getBoundingClientRect();
    return at.top >= view.top - 1 && at.top < view.top + view.height / 2;
  });
  expect(all("unread-pill")).toEqual([]);
});

it("keyboard: the switcher opens a chat, find closes back to the thread, and J and K walk messages", async () => {
  const { path } = await start("/chat/alba");
  await one("composer-input");
  await userEvent.keyboard("{Control>}k{/Control}");
  const input = await one("command-input");
  expect(document.activeElement).toBe(input);
  await userEvent.keyboard("dale");
  await until("one match", () => all("command-item").length === 1);
  await userEvent.keyboard("{Enter}");
  await until("the Dale chat", () => path() === "/chat/dale");
  await until("the switcher to close", () => all("command-input").length === 0);
  await userEvent.keyboard("{Control>}f{/Control}");
  const find = await one("thread-find-input");
  expect(document.activeElement).toBe(find);
  await userEvent.keyboard("{Escape}");
  await until("find to close", () => all("thread-find-input").length === 0);
  const thread = await one("thread");
  expect(document.activeElement).toBe(thread);
  await userEvent.keyboard("k");
  await until("a focused row", () => all("msg-row").some((row) => row.dataset.focused === "true"));
  const rows = all("msg-row");
  expect(rows.at(-1)?.dataset.focused).toBe("true");
  await userEvent.keyboard("k");
  await until("the row above", () => all("msg-row").at(-2)?.dataset.focused === "true");
});

it("touch: a long press opens four large actions, and a moving finger opens nothing", async () => {
  await start("/chat/alba", { width: 390, height: 844 });
  const body = bodyOf(await rowWith("Benchmark proof"));
  const at = body.getBoundingClientRect();
  const x = at.left + 20;
  const y = at.top + at.height / 2;
  touch(body, "touchstart", x, y);
  await pause(60);
  touch(body, "touchmove", x, y - 20);
  await pause(600);
  touch(body, "touchend", x, y - 20);
  expect(all("action-sheet")).toEqual([]);
  touch(body, "touchstart", x, y);
  const sheet = await one("action-sheet");
  touch(body, "touchend", x, y);
  const actions = ["reply", "copy", "forward", "select"].map((action) => all(`msg-action-${action}`, sheet)[0]);
  for (const action of actions) {
    expect(action).toBeDefined();
    expect(action?.getBoundingClientRect().height).toBeGreaterThanOrEqual(44);
    expect(action?.getBoundingClientRect().width).toBeGreaterThanOrEqual(44);
  }
  expect(document.documentElement.scrollWidth).toBeLessThanOrEqual(390);
});

it("theme: Appearance is the only switch, and the choice is kept on the device and the server", async () => {
  const { world } = await start("/settings/appearance");
  const look = (): string | null => document.querySelector("[data-look]")?.getAttribute("data-look") ?? null;
  expect(look()).toBe("dark");
  const stray = [...document.querySelectorAll('header button, nav button, [data-testid="rail"] button')].filter((node) =>
    /theme|appearance|dark mode|light mode/i.test(node.getAttribute("aria-label") ?? node.textContent ?? ""),
  );
  expect(stray).toEqual([]);
  await userEvent.click(await one("theme-option-light"));
  await until("the light look", () => look() === "light");
  const tokens = getComputedStyle(document.querySelector("[data-look]") ?? document.documentElement);
  expect([tokens.getPropertyValue("--bg").trim(), tokens.getPropertyValue("--ink").trim(), tokens.getPropertyValue("--hand").trim()]).toEqual([
    "#f7f4ed",
    "#17232c",
    "#0a6399",
  ]);
  expect(window.localStorage.getItem(THEME_KEY)).toBe("light");
  await until("the server to hold it", () => world.theme() === "light");
  await userEvent.click(await one("theme-option-dark"));
  await until("the dark look", () => look() === "dark");
});

it("one-way decision: the first tap only warns with the exact effect, the second sends", async () => {
  const { world } = await start("/queue");
  const card = (): string | undefined => world.fleets().cards.find((item) => item.id === CARD_DEPLOY)?.answerState;
  let row: HTMLElement | undefined;
  await until("the benchmark docket", () => {
    row = all("docket-row").find((node) => (node.textContent ?? "").includes(BENCH_CARD_TITLE));
    return row !== undefined;
  });
  if (row === undefined) throw new Error("the benchmark docket is not listed");
  await userEvent.click(row);
  const detail = await one("docket-detail");
  expect(all("risk-row", detail).length).toBe(7);
  expect(detail.textContent).toMatch(/one-way/i);
  const option = await one("docket-option-A");
  await userEvent.click(option);
  await pause(80);
  expect(card()).toBe("open");
  expect(all("docket-armed")).toEqual([]);
  await userEvent.click(await one("docket-submit"));
  const warning = await one("docket-armed");
  expect(warning.getAttribute("role")).toBe("alert");
  expect(warning.textContent).toContain(option.innerText.replace(/^\s*A\s*/, "").trim());
  expect(card()).toBe("open");
  expect(all("docket-resolved")).toEqual([]);
  await userEvent.click(await one("docket-submit"));
  expect((await one("docket-resolved")).textContent).toMatch(/^Resolved · Option A · .* · by web · \d\d:\d\d$/);
  expect(card()).toBe("applied");
});

it("offline: every decision control is disabled with the reason and time, and the draft note survives", async () => {
  const { world } = await start(`/queue/${encodeURIComponent(CARD_DEPLOY)}`);
  const note = (await one("docket-more-input")) as HTMLTextAreaElement;
  await userEvent.click(note);
  await userEvent.keyboard("Hold until the soak ends");
  world.setMachine("devbox-s1", "offline");
  const submit = (await one("docket-submit")) as HTMLButtonElement;
  await until("the controls to lock", () => submit.disabled);
  for (const key of ["A", "B"]) {
    for (const option of all(`docket-option-${key}`)) expect((option as HTMLButtonElement).disabled).toBe(true);
  }
  expect((await one("docket-refusal")).textContent).toMatch(/offline since \d{1,2}:\d\d [AP]M\. No approval sent\./i);
  expect(note.value).toBe("Hold until the soak ends");
  expect(world.fleets().cards.find((item) => item.id === CARD_DEPLOY)?.answerState).toBe("open");
  world.setMachine("devbox-s1", "connected");
  await until("the controls to unlock", () => !((all("docket-option-A")[0] as HTMLButtonElement | undefined)?.disabled ?? true));
  expect(((await one("docket-more-input")) as HTMLTextAreaElement).value).toBe("Hold until the soak ends");
});

it("long thread: 450 messages open at the newest with only a window of rows in the page", async () => {
  await start("/chat/alba", {
    before: (seeded) => {
      for (let index = 0; index < 450; index += 1) seeded.say("alba", `Long thread line ${index}`);
    },
  });
  const thread = await one("thread");
  const newest = await rowWith("Long thread line 449");
  await until("the end", () => thread.scrollHeight - thread.clientHeight - thread.scrollTop < 4);
  expect(newest.getBoundingClientRect().bottom).toBeLessThanOrEqual(thread.getBoundingClientRect().bottom + 1);
  expect(all("msg-row").length).toBeLessThan(150);
  thread.scrollTop = thread.scrollHeight / 2;
  await until("rows from the middle", () => all("msg-row").every((row) => !(row.textContent ?? "").includes("line 449")));
  expect(all("msg-row").length).toBeGreaterThan(0);
  expect(all("msg-row").length).toBeLessThan(150);
});

it("attachment download: tampered bytes fail the SHA-256 check and are never saved, intact bytes are", async () => {
  const intact = "run log: 99 of 99 checks pass\n";
  const sha256 = await sha256Hex(await new Blob([intact]).arrayBuffer());
  const file: Attachment = { kind: "file", sha256, name: "run-log.txt", mime: "text/plain", bytes: intact.length };
  await start("/chat/alba", {
    wrap: (client) => ({
      ...client,
      thread: async (seatId, before) => {
        const held = await client.thread(seatId, before);
        return { ...held, messages: held.messages.map((message, index) => (index === held.messages.length - 1 ? { ...message, attachments: [file] } : message)) };
      },
    }),
  });
  let served = "run log: 98 of 99 checks pass\n";
  vi.spyOn(window, "fetch").mockImplementation(async () => new Response(served));
  const made = vi.spyOn(URL, "createObjectURL");
  const revoked = vi.spyOn(URL, "revokeObjectURL");
  const clicked = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
  const timers = vi.spyOn(window, "setTimeout");
  const download = await one("attachment-download");
  await userEvent.click(download);
  await until("the mismatch", () => download.dataset.state === "mismatch");
  expect(download.textContent).toBe("Hash mismatch · not saved");
  expect((await one("attachment-download-mismatch")).getAttribute("role")).toBe("alert");
  expect(made).not.toHaveBeenCalled();
  expect(clicked).not.toHaveBeenCalled();
  served = intact;
  await userEvent.click(download);
  await until("the save", () => download.dataset.state === "saved");
  expect(all("attachment-download-mismatch")).toEqual([]);
  expect(clicked).toHaveBeenCalledTimes(1);
  expect(revoked).not.toHaveBeenCalled();
  const later = timers.mock.calls.find((call) => call[1] === REVOKE_AFTER_MS)?.[0];
  if (typeof later !== "function") throw new Error("the blob link is never released");
  later();
  expect(revoked).toHaveBeenCalledWith(made.mock.results[0]?.value);
});

it("proof fetch: a fetch the machine has not confirmed yet shows as fetching, not as failed", async () => {
  await start(`/queue/${encodeURIComponent(CARD_DEPLOY)}`, {
    wrap: (client) => ({ ...client, fetchProof: async () => ({ outcome: "pending" }) }),
  });
  const fetching = await one("proof-fetch");
  await userEvent.click(fetching);
  await until("the fetching label", () => fetching.dataset.state === "pending");
  expect(fetching.textContent).toBe("Fetching proof from devbox-s1… · Ask again");
  expect(all("toast")).toEqual([]);
});

it("step-up: an answer that needs a fresh sign-in offers the sign-in page and keeps the note", async () => {
  const { world } = await start(`/queue/${encodeURIComponent(CARD_RETRY)}`, {
    wrap: (client) => ({ ...client, answer: async () => ({ outcome: "step_up_required", href: STEP_UP_HREF }) }),
  });
  const note = (await one("docket-more-input")) as HTMLTextAreaElement;
  await userEvent.click(note);
  await userEvent.keyboard("Keep this note");
  await userEvent.click(await one("docket-option-B"));
  await userEvent.click(await one("docket-submit"));
  const link = await one("step-up-link");
  expect([link.getAttribute("href"), link.getAttribute("target"), link.getAttribute("rel")]).toEqual([STEP_UP_HREF, "_blank", "noopener"]);
  expect((await one("docket-notice")).textContent).toMatch(/fresh sign-in is needed.*Nothing was sent/);
  expect(note.value).toBe("Keep this note");
  expect(world.fleets().cards.find((item) => item.id === CARD_RETRY)?.answerState).toBe("open");
});

it("rank: a lane's priority moves up and down on the ledger, and an offline ledger says why it cannot", async () => {
  const { world } = await start(`/lanes/${encodeURIComponent(`${LEDGER_MAIN}:3:a57`)}`);
  const ranked = (): number | undefined => world.fleets().asks.find((ask) => ask.askId === "a57")?.sort[1];
  const shown = (): string | null => all("lane-rank")[0]?.textContent ?? null;
  const raise = (await one("lane-rank-raise")) as HTMLButtonElement;
  const lower = (await one("lane-rank-lower")) as HTMLButtonElement;
  expect([shown(), raise.disabled, lower.disabled]).toEqual(["P1", true, false]);
  await userEvent.click(lower);
  await until("P2", () => shown() === "P2");
  expect(ranked()).toBe(2);
  await userEvent.click(raise);
  await until("P1", () => shown() === "P1");
  expect(ranked()).toBe(1);
  world.setMachine("devbox-s1", "offline");
  expect((await one("lane-rank-refusal")).textContent).toContain("devbox-s1/main is offline. No rank change sent.");
  expect(lower.disabled).toBe(true);
});

it("fence: a hosted captain clears a twice-claimed ledger by fencing one machine in two taps", async () => {
  const { world } = await start("/settings/machines", {
    mode: "hosted",
    before: (seeded) => {
      seeded.claimTwice(LEDGER_MAIN);
    },
  });
  const ledger = (): string | undefined => world.fleets().machines.find((machine) => machine.label === "devbox-s1")?.ledgers[0]?.ledgerState;
  await until("a fence for each machine", () => all("machine-fence-button").length === 2);
  const fence = all("machine-fence-button").find((button) => (button.textContent ?? "").includes("m3-max"));
  if (fence === undefined) throw new Error("m3-max cannot be fenced");
  await userEvent.click(fence);
  expect((await one("machine-fence-armed")).textContent).toContain("m3-max loses its credentials");
  expect(ledger()).toBe("claimed_twice");
  await userEvent.click(fence);
  await until("the fence controls to go", () => all("machine-fence-button").length === 0);
  expect(ledger()).toBe("current");
});

it("forward: when only some messages go through, the toast says how many and the rest stay in the dialog", async () => {
  let asked = 0;
  const { world } = await start("/chat/alba", {
    wrap: (client) => ({
      ...client,
      forward: async (targetSeatId, request) => {
        asked += 1;
        if (asked > 1) throw new Error("the server refused the second one");
        return client.forward(targetSeatId, request);
      },
    }),
  });
  const last = await rowWith("Benchmark proof");
  const earlier = all("msg-row").at(-2);
  if (earlier === undefined) throw new Error("the thread is too short");
  await act(last, "select");
  await one("bulk-bar");
  await userEvent.click(bodyOf(earlier));
  await until("two selected", () => all("msg-row").filter((row) => row.dataset.selected === "true").length === 2);
  await userEvent.click(await one("bulk-forward"));
  await one("forward-target");
  const dale = all("forward-target").find((node) => node.dataset.seatId === "dale");
  if (dale === undefined) throw new Error("Dale is not offered");
  await userEvent.click(dale);
  await userEvent.click(await one("forward-send"));
  await until("the partial toast", () => /Forwarded 1 of 2 to Dale\. 1 not sent\./.test(all("toast")[0]?.textContent ?? ""));
  expect((await one("forward-dialog")).textContent).toContain("Forward 1 message");
  expect(world.thread("dale")?.filter((message) => message.forwardedFrom !== null).length).toBe(1);
});
