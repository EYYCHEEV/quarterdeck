import "./styles/index.css";

import {
  BENCH_CARD_TITLE,
  CARD_DEPLOY,
  CARD_PLAIN,
  CARD_RETRY,
  CARD_STUDIO,
  createExampleClient,
  createHttpClient,
  createWorld,
  EXAMPLE_MEDIA,
  exampleAsks,
  exampleCards,
  exampleMachines,
  isHostedOrigin,
  LEDGER_MAIN,
  plainTime,
  type QdClient,
  SessionNeeded,
  sha256Hex,
  stamp,
  THEME_KEY,
  type World,
} from "@quarterdeck/client-runtime";
import { type Attachment, type Card, type Credential, type Mode, STEP_UP_HREF } from "@quarterdeck/contracts";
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

const stop = (item: Running): void => {
  item.root.unmount();
  item.app.dispose();
  item.host.remove();
};

afterEach(() => {
  for (const item of running.splice(0)) stop(item);
  vi.useRealTimers();
  vi.restoreAllMocks();
  window.localStorage.clear();
  window.sessionStorage.clear();
});

const overWire = (answers: Readonly<Record<string, unknown>>): QdClient =>
  createHttpClient({
    fetch: async (path) =>
      path === "/captain/events"
        ? new Response(new ReadableStream<Uint8Array>({ start: () => undefined }), { status: 200 })
        : new Response(JSON.stringify(answers[path] ?? []), { status: 200, headers: { "Content-Type": "application/json" } }),
    online: () => true,
    onOnline: () => () => undefined,
    later: () => () => undefined,
    bootstrap: null,
  });

const wireCard = (card: Card, times: Readonly<Record<string, number>>): Readonly<Record<string, unknown>> => ({
  id: card.id,
  answerState: "pending",
  epoch: card.epoch,
  rev: card.rev,
  offerHash: card.offerHash,
  origin: {
    askId: card.origin.askId,
    commander: card.origin.asker?.seatId ?? "",
    fleet: card.origin.fleet,
    ledgerId: card.origin.ledgerId,
    machineLabel: card.origin.machineLabel,
    machineUid: card.origin.machineUid,
    rawCardId: card.origin.rawCardId,
  },
  title: card.title,
  door: card.door,
  options: card.options,
  sort: card.sort,
  ledgerState: card.ledgerState,
  ...times,
});

interface WireReply {
  readonly answerState: string;
  readonly detail: Readonly<Record<string, unknown>>;
}

const LOCAL_META = { mode: "local", auth: "loopback-cookie", oneWayPolicy: "deterministic-local", machines: [], features: [], preferences: { theme: "dark" } };
const HOSTED_META = { mode: "hosted", auth: "oidc-cookie", oneWayPolicy: "signed-hosted", machines: [], features: [], preferences: { theme: "dark" } };

const wireLedger = (meta: Readonly<Record<string, unknown>>, card: Card, held: string, replies: ReadonlyArray<WireReply>) => {
  const sent: Array<Readonly<Record<string, unknown>>> = [];
  let events: ReadableStreamDefaultController<Uint8Array> | null = null;
  let answer: Readonly<Record<string, unknown>> | null =
    held === "pending" ? null : { requestKey: "rk-earlier", commandKind: "card_resolve", answerState: held, detail: {}, at: 1796847000 };
  const reply = (value: unknown): Response =>
    new Response(JSON.stringify(value), { status: 200, headers: { "Content-Type": "application/json" } });
  const fleets = (): Readonly<Record<string, unknown>> => {
    const answerState = answer === null ? "pending" : answer.answerState;
    const entry = { cardId: card.id, kind: "fleet", sort: card.sort, askId: card.origin.askRef, ledgerId: card.origin.ledgerId, actionable: true };
    return {
      machines: exampleMachines(),
      asks: exampleAsks().filter((ask) => ask.cardId === card.id),
      queue: answerState === "applied" || answerState === "already_resolved" ? [] : [entry],
      cards: [{ ...wireCard(card, {}), answerState, answer }],
    };
  };
  const client = createHttpClient({
    fetch: async (path, init) => {
      if (path === "/captain/events") {
        const stream = new ReadableStream<Uint8Array>({
          start: (controller) => {
            events = controller;
          },
        });
        return new Response(stream, { status: 200 });
      }
      if (init?.method === "POST" && path.endsWith("/answer")) {
        const body = JSON.parse(String(init.body)) as Readonly<Record<string, unknown>>;
        const next = replies[sent.length];
        if (next === undefined) throw new Error("the ledger was asked more often than the test allows");
        sent.push(body);
        answer = { requestKey: body.requestKey, commandKind: "card_resolve", ...next, at: 1796847000 };
        return reply({ requestKey: body.requestKey, ...next });
      }
      if (path === "/captain/api/meta") return reply(meta);
      if (path === "/captain/fleets") return reply(fleets());
      return reply(path === "/captain/cards" ? { cards: [] } : []);
    },
    online: () => true,
    onOnline: () => () => undefined,
    later: () => () => undefined,
    bootstrap: null,
  });
  return {
    client,
    sent,
    settle: (answerState: string): void => {
      answer = { ...answer, answerState };
      events?.enqueue(new TextEncoder().encode(`event: answer\ndata: ${JSON.stringify({ answerState })}\n\n`));
    },
  };
};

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
    readonly place?: string;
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
    hosted: isHostedOrigin(new URL(options.place ?? window.location.href)),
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

for (const width of [1440, 700]) {
  it(`retry at ${width} px: a mouse click on Not sent · Retry sends the message again without selecting the row, and a sent receipt opens its times`, async () => {
    let asked = 0;
    const { world } = await start("/chat/alba", {
      width,
      wrap: (client) => ({
        ...client,
        send: async (seatId, draft) => {
          asked += 1;
          if (asked === 1) throw new Error("the server refused the first send");
          return client.send(seatId, draft);
        },
      }),
    });
    await userEvent.click(await one("composer-input"));
    await userEvent.keyboard("Benchmark retry");
    await userEvent.click(await one("composer-send"));
    const row = await rowWith("Benchmark retry");
    await until("the failed receipt", () => row.querySelector('[data-action="retry"]') !== null);
    expect(all("msg-action-select", row).length).toBe(1);
    const retry = await one("receipt", row);
    expect(retry.textContent).toBe("Not sent · Retry");
    await userEvent.click(retry, { force: true });
    expect({ sends: asked, selected: all("msg-row").filter((item) => item.dataset.selected === "true").length }).toEqual({
      sends: 2,
      selected: 0,
    });
    await until("the read receipt", () => row.querySelector('[data-receipt="read"]') !== null);
    expect(world.thread("alba")?.filter((message) => message.text === "Benchmark retry").length).toBe(1);
    expect(all("receipt-detail", row)).toEqual([]);
    await userEvent.click(await one("receipt", row), { force: true });
    expect((await one("receipt-detail", row)).textContent).toMatch(/^Sent /);
    expect(all("msg-row").filter((item) => item.dataset.selected === "true")).toEqual([]);
    expect(all("bulk-bar")).toEqual([]);
  });
}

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
  const asked = vi.spyOn(window, "fetch").mockImplementation(async () => new Response(served));
  const made = vi.spyOn(URL, "createObjectURL");
  const revoked = vi.spyOn(URL, "revokeObjectURL");
  const clicked = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
  const timers = vi.spyOn(window, "setTimeout");
  const download = await one("attachment-download");
  await userEvent.click(download);
  await until("the mismatch", () => download.dataset.state === "mismatch");
  expect(download.textContent).toBe("Hash mismatch · not saved");
  expect(asked.mock.calls.map((call) => call[0])).toEqual([`/captain/media/${sha256}?realm=seat%3Aalba&download=1`]);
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

it("media realm in chat: a thread picture is asked from that seat's realm, and a picture not sent yet from the captain's own", async () => {
  const picture: Attachment = { kind: "image", sha256: "c".repeat(64), name: "shot.png", mime: "image/png", bytes: 3 };
  const gate = Promise.withResolvers<void>();
  const { app } = await start("/chat/dale", {
    wrap: (client) => ({
      ...client,
      mediaUrl: overWire({}).mediaUrl,
      upload: async () => picture,
      send: async (seatId, draft) => {
        await gate.promise;
        return client.send(seatId, draft);
      },
      thread: async (seatId, before) => {
        const held = await client.thread(seatId, before);
        return { ...held, messages: held.messages.map((message, index) => (index === 0 ? { ...message, attachments: [picture] } : message)) };
      },
    }),
  });
  const own = `/captain/media/${picture.sha256}`;
  const inRealm = `${own}?realm=seat%3Adale`;
  const sources = (): ReadonlyArray<string | null> =>
    all("attachment-image").map((node) => node.querySelector("img")?.getAttribute("src") ?? null);
  const shown = await one("attachment-image");
  expect(sources()).toEqual([inRealm]);
  await userEvent.click(shown);
  expect((await one("lightbox")).querySelector("img")?.getAttribute("src")).toBe(inRealm);
  app.setOverlay(null);
  await app.attach("dale", new File(["png"], "shot.png", { type: "image/png" }));
  expect((await one("attachment-chip")).querySelector("img")?.getAttribute("src")).toBe(own);
  await userEvent.click(await one("composer-send"));
  await until("the waiting picture", () => all("attachment-image").length === 2);
  expect(sources()).toEqual([inRealm, own]);
  gate.resolve();
  await until("the sent picture", () => sources()[1] === inRealm);
});

it("media realm on a docket: proof download, the inert preview and proof view are asked from the ledger's fleet realm", async () => {
  await start(`/queue/${encodeURIComponent(CARD_DEPLOY)}`, { wrap: (client) => ({ ...client, mediaUrl: overWire({}).mediaUrl }) });
  const realm = `?realm=fleet%3A${LEDGER_MAIN}`;
  const asked = vi.spyOn(window, "fetch").mockImplementation(async () => new Response(""));
  const download = await one("proof-download");
  await userEvent.click(download);
  await until("the download attempt", () => download.dataset.state === "mismatch");
  expect(asked.mock.calls.map((call) => call[0])).toEqual([`/captain/media/${EXAMPLE_MEDIA.log.sha256}${realm}&download=1`]);
  await userEvent.click(await one("proof-preview-toggle"));
  expect((await one("proof-frame")).getAttribute("src")).toBe(`/captain/media/${EXAMPLE_MEDIA.report.sha256}${realm}`);
  await userEvent.click(await one("proof-view"));
  expect((await one("lightbox")).querySelector("img")?.getAttribute("src")).toBe(`/captain/media/${EXAMPLE_MEDIA.diagram.sha256}${realm}`);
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

const RETRY_PATH = `/queue/${encodeURIComponent(CARD_RETRY)}`;
const DECISION_CONTROLS = ["docket-option-A", "docket-option-B", "docket-option-C", "docket-option-D", "docket-more-input", "docket-submit"];

const retryCard = (): Card => {
  const card = exampleCards().find((item) => item.id === CARD_RETRY);
  if (card === undefined) throw new Error("the fixture has no retry docket");
  return card;
};

const leave = (item: Running): void => {
  running.splice(running.indexOf(item), 1);
  stop(item);
};

const standing = async () => {
  const list = await one("docket-list");
  return {
    state: all("docket-row", list).find((row) => row.dataset.cardId === CARD_RETRY)?.dataset.state,
    answered: (list.textContent ?? "").includes("Answered"),
    waiting: all("dockets-count").map((count) => count.textContent),
    controls: DECISION_CONTROLS.filter((testId) => all(testId).length > 0),
  };
};

const expectOpenToRetry = async (): Promise<void> => {
  expect(await standing()).toEqual({ state: "open", answered: false, waiting: ["1"], controls: DECISION_CONTROLS });
  expect(document.querySelector('[data-testid="docket-row"] [data-tone="moving"], [data-testid="action-deck"] [data-tone="moving"]')).toBeNull();
  expect(all("docket-resolved")).toEqual([]);
};

const noteShown = async (): Promise<string> => ((await one("docket-more-input")) as HTMLTextAreaElement).value;

it("refused decision: a rejected answer leaves the docket open with the reason and the note, and a retry under a new request key applies", async () => {
  const words = "Last attempt was rejected (signature_required). Nothing was applied. Fix the issue and try again.";
  const ledger = wireLedger(LOCAL_META, retryCard(), "pending", [
    { answerState: "rejected", detail: { result: "rejected", reason: "signature_required" } },
    { answerState: "applied", detail: {} },
  ]);
  const first = await start(RETRY_PATH, { wrap: () => ledger.client });
  await userEvent.click(await one("docket-more-input"));
  await userEvent.keyboard("Use the fixed delay");
  await userEvent.click(await one("docket-option-B"));
  await userEvent.click(await one("docket-submit"));
  const refused = await one("docket-last-attempt");
  expect([refused.textContent, refused.dataset.tone, refused.dataset.state]).toEqual([words, "wait", "rejected"]);
  expect(await noteShown()).toBe("Use the fixed delay");
  leave(first);
  await start(RETRY_PATH, { wrap: () => ledger.client });
  expect((await one("docket-last-attempt")).textContent).toBe(words);
  await expectOpenToRetry();
  expect(await noteShown()).toBe("Use the fixed delay");
  await userEvent.click(await one("docket-option-B"));
  await userEvent.click(await one("docket-submit"));
  expect((await one("docket-resolved")).dataset.state).toBe("applied");
  expect(all("docket-last-attempt")).toEqual([]);
  expect(ledger.sent.map((body) => [body.pick, body.note, body.rev])).toEqual([
    ["B", "Use the fixed delay", 1],
    ["B", "Use the fixed delay", 1],
  ]);
  expect(new Set(ledger.sent.map((body) => body.requestKey)).size).toBe(2);
});

it("refused decision in hosted mode: an answer in flight locks the docket, and one the machine voided reopens it for a retry", async () => {
  const ledger = wireLedger(HOSTED_META, retryCard(), "pending", [
    { answerState: "unknown", detail: {} },
    { answerState: "applied", detail: {} },
  ]);
  await start(RETRY_PATH, { wrap: () => ledger.client });
  await userEvent.click(await one("docket-more-input"));
  await userEvent.keyboard("Keep the soak short");
  await userEvent.click(await one("docket-option-A"));
  await userEvent.click(await one("docket-submit"));
  expect((await one("docket-resolved")).dataset.state).toBe("unknown");
  expect(await standing()).toEqual({ state: "unknown", answered: true, waiting: [], controls: [] });
  ledger.settle("voided");
  expect((await one("docket-last-attempt")).textContent).toBe("Last attempt was voided. Nothing was applied. Try again when ready.");
  await expectOpenToRetry();
  expect(all("docket-notice")).toEqual([]);
  expect(await noteShown()).toBe("Keep the soak short");
  await userEvent.click(await one("docket-option-A"));
  await userEvent.click(await one("docket-submit"));
  expect((await one("docket-resolved")).dataset.state).toBe("applied");
  expect(ledger.sent.map((body) => [body.pick, body.note])).toEqual([
    ["A", "Keep the soak short"],
    ["A", "Keep the soak short"],
  ]);
  expect(new Set(ledger.sent.map((body) => body.requestKey)).size).toBe(2);
});

it("loaded dockets: an attempt that did not apply is open to a retry, and a settled or unclear answer offers no decision controls", async () => {
  const refused = {
    rejected: "Last attempt was rejected. Nothing was applied. Fix the issue and try again.",
    voided: "Last attempt was voided. Nothing was applied. Try again when ready.",
    expired: "Last attempt expired before delivery. Nothing was applied. Try again.",
  };
  for (const [held, words] of Object.entries(refused)) {
    const ledger = wireLedger(HOSTED_META, retryCard(), held, []);
    const item = await start(RETRY_PATH, { wrap: () => ledger.client });
    expect((await one("docket-last-attempt")).textContent).toBe(words);
    await expectOpenToRetry();
    leave(item);
  }
  for (const held of ["applied", "already_resolved", "unknown", "unverifiable"]) {
    const ledger = wireLedger(HOSTED_META, retryCard(), held, []);
    const item = await start(RETRY_PATH, { wrap: () => ledger.client });
    expect((await one("docket-resolved")).dataset.state).toBe(held);
    expect(await standing()).toEqual({ state: held, answered: true, waiting: [], controls: [] });
    expect(all("docket-last-attempt")).toEqual([]);
    leave(item);
  }
});

it("rank: a normal ask can be raised to first and lowered to later, and an offline ledger says why it cannot move", async () => {
  const { world } = await start(`/lanes/${encodeURIComponent(`${LEDGER_MAIN}:3:a57`)}`);
  const ranked = (): number | undefined => world.fleets().asks.find((ask) => ask.askId === "a57")?.sort[1];
  const raise = (await one("lane-rank-raise")) as HTMLButtonElement;
  const lower = (await one("lane-rank-lower")) as HTMLButtonElement;
  const shows = (label: string, raiseOff: boolean, lowerOff: boolean): boolean =>
    all("lane-rank")[0]?.textContent === label && raise.disabled === raiseOff && lower.disabled === lowerOff;
  expect(shows("P1", false, false)).toBe(true);
  await userEvent.click(raise);
  await until("first, with nothing above it", () => shows("P0", true, false));
  expect(ranked()).toBe(0);
  await userEvent.click(lower);
  await until("normal again", () => shows("P1", false, false));
  await userEvent.click(lower);
  await until("later, with nothing below it", () => shows("P2", false, true));
  expect(ranked()).toBe(2);
  await userEvent.click(raise);
  await until("normal once more", () => shows("P1", false, false));
  expect(ranked()).toBe(1);
  world.setMachine("devbox-s1", "offline");
  expect((await one("lane-rank-refusal")).textContent).toContain("devbox-s1/main is offline. No rank change sent.");
  expect([raise.disabled, lower.disabled]).toEqual([true, true]);
});

it("rank notice: what one lane was told is gone when another lane is opened", async () => {
  await start(`/lanes/${encodeURIComponent(`${LEDGER_MAIN}:3:a57`)}`, {
    wrap: (client) => ({ ...client, rankAsk: async () => ({ outcome: "pending" }) }),
  });
  await userEvent.click(await one("lane-rank-lower"));
  expect((await one("lane-rank-notice")).textContent).toContain("has not confirmed it yet");
  const other = all("lane").find((lane) => lane.dataset.askId === `${LEDGER_MAIN}:3:a58`);
  if (other === undefined) throw new Error("the second lane is not listed");
  await userEvent.click(other);
  await until("the second lane's sheet", () => all("lane-sheet")[0]?.getAttribute("aria-label") === "Lane status: Range requests for proof video");
  expect(all("lane-rank-notice")).toEqual([]);
});

it("offline reload: an offline fleet card keeps the time its machine was last heard, never the time of the page load", async () => {
  const heard = "2026-12-10T14:14:00.000Z";
  const source = "2026-12-10T13:40:00.000Z";
  const seconds = (iso: string): number => Date.parse(iso) / 1000;
  const times: Readonly<Record<string, Readonly<Record<string, number>>>> = {
    [CARD_STUDIO]: { asOf: seconds(source) },
    [CARD_DEPLOY]: { updatedAt: seconds(source) },
    [CARD_RETRY]: {},
  };
  const wire = {
    "/captain/api/meta": { mode: "hosted", auth: "oidc-cookie", oneWayPolicy: "signed-hosted", machines: [], features: [], preferences: { theme: "dark" } },
    "/captain/fleets": {
      machines: exampleMachines().map((machine) => (machine.label === "m3-max" ? { ...machine, heardAt: seconds(heard) } : machine)),
      cards: exampleCards().flatMap((card) => {
        const given = times[card.id];
        return given === undefined ? [] : [wireCard(card, given)];
      }),
    },
    "/captain/cards": { cards: [] },
  };
  const ageOf = (cardId: string): string | null =>
    all("docket-row")
      .find((row) => row.dataset.cardId === cardId)
      ?.querySelector('[data-testid="docket-age"]')?.textContent ?? null;
  const load = async (clock: string) => {
    vi.setSystemTime(new Date(clock));
    const item = await start(`/queue/${encodeURIComponent(CARD_STUDIO)}`, { wrap: () => overWire(wire) });
    const shown = {
      header: (await one("docket-header")).textContent,
      refusal: (await one("docket-refusal")).textContent,
      studio: ageOf(CARD_STUDIO),
      deploy: ageOf(CARD_DEPLOY),
      retry: ageOf(CARD_RETRY),
    };
    running.splice(running.indexOf(item), 1);
    stop(item);
    return shown;
  };
  vi.useFakeTimers({ toFake: ["Date"] });
  const first = await load("2026-12-10T15:00:00.000Z");
  const reloaded = await load("2026-12-10T15:37:00.000Z");
  expect(first).toEqual({
    header: `P2 · ONE-WAY · m3-max/studio/a12 · REV 2 · LAST HEARD ${stamp(heard)}`,
    refusal: `HOLDS DISABLED · m3-max/studio is offline. Last heard ${plainTime(heard)}. No approval sent.`,
    studio: `last heard ${stamp(heard)}`,
    deploy: "1h",
    retry: `checked at ${stamp("2026-12-10T15:00:00.000Z")}`,
  });
  expect(reloaded).toEqual({ ...first, retry: `checked at ${stamp("2026-12-10T15:37:00.000Z")}` });
});

it("phone proof: every proof control on a docket is a 44 px touch target", async () => {
  await start(`/queue/${encodeURIComponent(CARD_DEPLOY)}`, { width: 390, height: 844 });
  await one("proof-strip");
  const controls = ["proof-download", "proof-view", "proof-fetch", "proof-preview-toggle"].map((testId) => all(testId));
  expect(controls.map((found) => found.length)).toEqual([3, 1, 1, 1]);
  for (const control of controls.flat()) {
    const rect = control.getBoundingClientRect();
    expect(rect.height).toBeGreaterThanOrEqual(44);
    expect(rect.width).toBeGreaterThanOrEqual(44);
  }
  expect(document.documentElement.scrollWidth).toBeLessThanOrEqual(390);
});

it("ask in hosted mode: a plain seat can be asked, and a commander whose chat lives on its machine cannot", async () => {
  const local = (card: Card): Card =>
    card.id === CARD_RETRY && card.origin.asker !== null
      ? { ...card, origin: { ...card.origin, asker: { ...card.origin.asker, home: "local" } } }
      : card;
  const { path } = await start(`/queue/${encodeURIComponent(CARD_RETRY)}`, {
    mode: "hosted",
    wrap: (client) => ({
      ...client,
      fleets: async () => {
        const fleets = await client.fleets();
        return { ...fleets, cards: fleets.cards.map(local) };
      },
    }),
  });
  expect(((await one("docket-ask")) as HTMLButtonElement).disabled).toBe(true);
  expect((await one("docket-ask-refusal")).textContent).toBe("Commander chat lives locally on devbox-s1");
  const plain = all("docket-row").find((row) => row.dataset.cardId === CARD_PLAIN);
  if (plain === undefined) throw new Error("the plain seat docket is not listed");
  await userEvent.click(plain);
  await until("the plain seat docket", () => all("docket-detail")[0]?.dataset.cardId === CARD_PLAIN);
  const ask = (await one("docket-ask")) as HTMLButtonElement;
  expect([ask.textContent, ask.disabled, all("docket-ask-refusal").length]).toEqual(["Ask Dale", false, 0]);
  await userEvent.click(ask);
  await until("the Dale chat", () => path() === "/chat/dale");
  expect((await one("quote-chip")).textContent).toContain("Should the weekly report be a page or a file?");
});

it("fleet refresh: a burst of fleet events costs one request in flight and one after it, and the last change shows", async () => {
  let asked = 0;
  let held = false;
  const gates: Array<() => void> = [];
  const { world } = await start("/queue", {
    wrap: (client) => ({
      ...client,
      fleets: async () => {
        asked += 1;
        if (held) {
          const { promise, resolve } = Promise.withResolvers<void>();
          gates.push(resolve);
          await promise;
        }
        return client.fleets();
      },
    }),
  });
  const booted = asked;
  held = true;
  for (const state of ["stale", "offline", "stale", "offline", "stale"] as const) world.setMachine("m3-max", state);
  world.rank(`${LEDGER_MAIN}:3:a57`, 2);
  await until("the first request", () => gates.length === 1);
  expect(asked).toBe(booted + 1);
  gates[0]?.();
  await until("the one request after it", () => gates.length === 2);
  gates[1]?.();
  await until("the last change", () => (all("docket-row").find((row) => row.dataset.cardId === CARD_RETRY)?.textContent ?? "").startsWith("P2"));
  await pause(60);
  expect(asked).toBe(booted + 2);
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

it("waiter down: a fleets event puts Waiter down on the seat and on its ledger without reloading the open thread, and the words go when the alert goes", async () => {
  const since = "2026-12-10T14:09:00.000Z";
  const line = `Waiter down since ${plainTime(since)}`;
  const encoder = new TextEncoder();
  const asked: Array<string> = [];
  let down = false;
  let tell = (frame: string): void => {
    throw new Error(`no event stream is open for ${frame}`);
  };
  const alert = (): Readonly<Record<string, unknown>> => (down ? { waiterDown: { since } } : {});
  const quietRow = { preview: "", at: "", last: "", unread: false };
  const replies: Readonly<Record<string, () => unknown>> = {
    "/captain/api/meta": () => ({ mode: "local", auth: "loopback-cookie", oneWayPolicy: "deterministic-local", machines: [], features: [], preferences: { theme: "dark" } }),
    "/captain/api/chats": () => [
      { ...quietRow, bot: { id: "alba", name: "Alba" }, rev: down ? 2 : 1, ...alert() },
      { ...quietRow, bot: { id: "dale", name: "Dale" }, rev: 1 },
    ],
    "/captain/fleets": () => ({
      machines: [
        {
          machineUid: "u1",
          label: "devbox-s1",
          machineState: "connected",
          heardAt: since,
          ledgers: [{ ledgerId: "l1", fleet: "main", ledgerState: "current", epoch: 3, seq: 7, actionableCount: 0, ...alert() }],
        },
      ],
    }),
    "/captain/cards": () => ({ cards: [] }),
  };
  const wire = createHttpClient({
    fetch: async (path) => {
      asked.push(path);
      if (path === "/captain/events") {
        const frames = new ReadableStream<Uint8Array>({
          start: (control) => {
            tell = (frame) => control.enqueue(encoder.encode(frame));
          },
        });
        return new Response(frames, { status: 200 });
      }
      return new Response(JSON.stringify(replies[path]?.() ?? { messages: [] }), { status: 200, headers: { "Content-Type": "application/json" } });
    },
    online: () => true,
    onOnline: () => () => undefined,
    later: () => () => undefined,
    bootstrap: null,
  });
  const flip = (next: boolean): void => {
    down = next;
    tell("event: fleets\ndata: {}\n\n");
  };
  const threadsAsked = (): number => asked.filter((path) => path.startsWith("/captain/api/chat/")).length;
  const pillTones = (): ReadonlyArray<string | undefined> => all("coverage-pill").map((node) => node.dataset.tone);
  const { app, host } = await start("/chat/alba", { wrap: () => wire });
  await until("both threads and the event stream", () => {
    const state = app.store.getState();
    return state.openSeat === "alba" && ["alba", "dale"].every((seatId) => state.threads[seatId]?.loaded === true) && asked.includes("/captain/events");
  });
  await one("chat-title");
  const before = threadsAsked();
  expect(host.textContent).not.toContain("Waiter down");
  expect([all("seat-health").length, all("seat-broken").length, pillTones()]).toEqual([0, 0, [undefined]]);

  flip(true);
  const banner = await one("seat-health");
  expect([banner.textContent?.startsWith(line), banner.dataset.tone]).toEqual([true, "stop"]);
  const copied: Array<string> = [];
  vi.spyOn(navigator.clipboard, "writeText").mockImplementation(async (text) => {
    copied.push(text);
  });
  const copyHere = await one("copy-recovery-command", banner);
  expect(copyHere.textContent).toBe("Copy recovery command");
  await userEvent.click(copyHere);
  await until("the banner to say Copied", () => copyHere.textContent === "Copied");
  expect(copied).toEqual(["qd seat arm --seat alba"]);
  const seatRow = all("chat-row").find((node) => node.dataset.seatId === "alba");
  expect([seatRow?.getAttribute("aria-description"), seatRow?.querySelectorAll('[data-testid="seat-broken"]').length]).toEqual(["Waiter down", 1]);
  expect(threadsAsked()).toBe(before);
  await until("the rail's attention mark", () => pillTones()[0] === "wait");

  await userEvent.click(await one("coverage-pill"));
  const tag = await one("ledger-waiter-down", await one("ledger-row"));
  expect([tag.textContent, tag.dataset.tone]).toEqual([line, "stop"]);
  const stops = [...(await one("settings-machines")).querySelectorAll('.qd-tag[data-tone="stop"]')].map((node) => node.textContent);
  expect(stops).toEqual([line, line]);
  await userEvent.click(await one("settings-nav-incidents"));
  await one("settings-incidents");
  expect(all("incident").map((node) => [node.dataset.kind, node.textContent])).toEqual([
    ["waiter", `devbox-s1/main · ${line}`],
    ["seat", `Alba · ${line}Copy recovery command`],
  ]);
  const copyThere = await one("copy-recovery-command", await one("settings-incidents"));
  await userEvent.click(copyThere);
  await until("the incident row to say Copied", () => copyThere.textContent === "Copied");
  expect(copied).toEqual(["qd seat arm --seat alba", "qd seat arm --seat alba"]);

  flip(false);
  await one("no-incidents");
  expect(all("incident")).toEqual([]);
  expect(all("copy-recovery-command")).toEqual([]);
  await until("the rail's attention mark to clear", () => pillTones()[0] === undefined);
  await userEvent.click(await one("settings-nav-machines"));
  await one("ledger-row");
  expect(all("ledger-waiter-down")).toEqual([]);
  expect(host.textContent).not.toContain("Waiter down");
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

const signedOut = (client: QdClient): QdClient => ({
  ...client,
  meta: async () => {
    throw new SessionNeeded();
  },
});

it("locked on a hosted origin: the captain is asked to sign in with Google, not to open a local link", async () => {
  await start("/", { place: "https://quarterdeck.example.test/", wrap: signedOut });
  const locked = await one("locked");
  const link = await one("hosted-sign-in", locked);
  expect([link.tagName, link.getAttribute("href"), link.textContent, link.classList.contains("qd-key")]).toEqual([
    "A",
    "/captain/login",
    "Sign in with Google",
    true,
  ]);
  expect(locked.textContent).toContain("Sign in with your Captain Google account");
  expect(locked.textContent).not.toContain("machine it runs on");
});

it("locked on a loopback origin: the local instructions stay, with no Google sign-in", async () => {
  await start("/", { place: "http://127.0.0.1:8787/", wrap: signedOut });
  expect((await one("locked")).textContent).toBe(
    "This browser has no Quarterdeck session yet.Open Quarterdeck from the machine it runs on. The link it prints signs this browser in once.",
  );
  expect(all("hosted-sign-in")).toEqual([]);
});

const fillMint = async (label: string, testId: string, target: string): Promise<void> => {
  await userEvent.fill(await one("mint-label"), label);
  await userEvent.fill(await one(testId), target);
};

it("access tokens: a hosted captain mints a machine token and a commander token, sees each bearer once, and revokes one in two taps", async () => {
  const copied: Array<string> = [];
  vi.spyOn(navigator.clipboard, "writeText").mockImplementation(async (text) => {
    copied.push(text);
  });
  const { app, world, host } = await start("/settings/machines", { mode: "hosted" });
  await one("credentials-empty", await one("settings-credentials"));
  const submit = (await one("mint-submit")) as HTMLButtonElement;
  expect(submit.disabled).toBe(true);

  await fillMint("devbox-s1 sync", "mint-machine-uid", "m-1");
  await userEvent.click(submit);
  const shown = await one("minted-token-once");
  const machineToken = (await one("minted-token-value", shown)).textContent ?? "";
  expect([shown.getAttribute("role"), machineToken.startsWith("qdb_")]).toEqual(["status", true]);
  await userEvent.click(await one("minted-token-copy"));
  await until("the bearer to be copied", () => copied.length === 1);
  expect(copied).toEqual([machineToken]);
  await until("the machine token's row", () => all("credential-row").length === 1);
  expect(all("credential-row")[0]?.textContent).toContain("machine m-1");
  expect(((await one("mint-label")) as HTMLInputElement).value).toBe("");
  await userEvent.click(await one("minted-token-dismiss"));
  await until("the bearer to go", () => all("minted-token-once").length === 0);
  expect(host.textContent).not.toContain(machineToken);

  await userEvent.selectOptions(await one("mint-kind"), "commander");
  await fillMint("Alba push", "mint-seat-id", "alba");
  await userEvent.selectOptions(await one("mint-push-tier"), "A");
  await userEvent.click(submit);
  const commanderToken = (await one("minted-token-value")).textContent ?? "";
  expect(commanderToken.startsWith("qdb_") && commanderToken !== machineToken).toBe(true);
  await until("the commander token's row", () => all("credential-row").length === 2);
  expect(all("credential-row")[1]?.textContent).toContain("seat alba · push tier A");
  const kept = JSON.stringify([{ ...window.localStorage }, { ...window.sessionStorage }, window.location.href, app.store.getState()]);
  expect(kept.includes(commanderToken) || kept.includes(machineToken)).toBe(false);

  await userEvent.click(await one("settings-nav-incidents"));
  await one("settings-incidents");
  await userEvent.click(await one("settings-nav-machines"));
  await until("both rows after coming back", () => all("credential-row").length === 2);
  expect(all("minted-token-once")).toEqual([]);
  expect(host.textContent).not.toContain(commanderToken);

  const row = all("credential-row")[1];
  if (row === undefined) throw new Error("the commander token has no row");
  const revoke = await one("credential-revoke-button", row);
  await userEvent.click(revoke);
  expect((await one("credential-revoke-armed", row)).textContent).toContain("Alba push");
  expect(world.credentials().map((item) => item.revokedAt)).toEqual([null, null]);
  await userEvent.click(revoke);
  await until("the row to say revoked", () => all("credential-row")[1]?.dataset.state === "revoked");
  expect(world.credentials().map((item) => [item.label, item.revokedAt === null])).toEqual([
    ["devbox-s1 sync", true],
    ["Alba push", false],
  ]);
  expect(all("credential-state").map((node) => node.textContent)).toEqual(["active", "revoked"]);
  expect(all("credential-revoke-button").length).toBe(1);
  const result = await one("revoke-result");
  expect([result.getAttribute("role"), result.textContent]).toEqual(["status", "Token revoked."]);
  expect(world.credentials().map((item) => item.realm)).toEqual([null, "seat:alba"]);
});

it("access tokens: revoking a token that something else revoked first says it was already revoked", async () => {
  const { world } = await start("/settings/machines", {
    mode: "hosted",
    before: (seeded) => {
      seeded.mint({ kind: "plain", label: "Iris push", seatId: "iris", pushTier: "B" });
    },
  });
  const revoke = await one("credential-revoke-button");
  expect(all("credential-row").map((row) => row.dataset.state)).toEqual(["active"]);
  expect(world.revoke(world.credentials()[0]?.credentialId ?? "")).toBe(true);
  await userEvent.click(revoke);
  await userEvent.click(revoke);
  await until("the row to say revoked", () => all("credential-row")[0]?.dataset.state === "revoked");
  expect((await one("revoke-result")).textContent).toBe("Token was already revoked.");
  expect(all("credential-revoke-notice")).toEqual([]);
  expect(all("credential-revoke-button")).toEqual([]);
});

it("access tokens: a mint or a revoke that needs a fresh sign-in offers the sign-in page, mints nothing and keeps the form", async () => {
  const active: Credential = {
    credentialId: "0123456789abcdef",
    kind: "commander",
    label: "Dale push",
    seatId: "dale",
    realm: "seat:dale",
    machineUid: null,
    pushTier: "C",
    createdAt: "2026-12-09T20:10:00.000Z",
    revokedAt: null,
  };
  const gone: Credential = { ...active, credentialId: "fedcba9876543210", kind: "machine", label: "Old devbox", seatId: null, realm: null, machineUid: "m-0", revokedAt: "2026-12-09T20:11:00.000Z" };
  await start("/settings/machines", {
    mode: "hosted",
    wrap: (client) => ({
      ...client,
      listCredentials: async () => [active, gone],
      mintCredential: async () => ({ outcome: "step_up_required", href: STEP_UP_HREF }),
      revokeCredential: async () => ({ outcome: "step_up_required", href: STEP_UP_HREF }),
    }),
  });
  await until("both rows", () => all("credential-row").length === 2);
  expect(all("credential-row").map((row) => row.dataset.state)).toEqual(["active", "revoked"]);
  expect(all("credential-row")[0]?.textContent).toContain("seat dale · push tier C");
  expect(all("credential-row")[1]?.textContent).toContain("machine m-0");
  expect(all("credential-revoke-button").length).toBe(1);

  await fillMint("devbox-s1 sync", "mint-machine-uid", "m-1");
  await userEvent.click(await one("mint-submit"));
  const notice = await one("mint-notice");
  expect(notice.textContent).toMatch(/fresh sign-in is needed.*No token was minted/);
  const link = await one("step-up-link", notice);
  expect([link.getAttribute("href"), link.getAttribute("target"), link.getAttribute("rel")]).toEqual([STEP_UP_HREF, "_blank", "noopener"]);
  expect(all("minted-token-once")).toEqual([]);
  expect(((await one("mint-label")) as HTMLInputElement).value).toBe("devbox-s1 sync");

  const revoke = await one("credential-revoke-button");
  await userEvent.click(revoke);
  await userEvent.click(revoke);
  const refused = await one("credential-revoke-notice");
  expect(refused.textContent).toMatch(/fresh sign-in is needed.*No token was revoked/);
  await one("step-up-link", refused);
  expect(all("credential-row")[0]?.dataset.state).toBe("active");
  expect(all("revoke-result")).toEqual([]);
});

it("access tokens: a local Quarterdeck shows none and asks for none, and a hosted one that lost its link cannot mint or revoke", async () => {
  let asked = 0;
  const local = await start("/settings/machines", {
    mode: "local",
    wrap: (client) => ({
      ...client,
      listCredentials: async () => {
        asked += 1;
        return client.listCredentials();
      },
    }),
  });
  await one("settings-machines");
  expect([all("settings-credentials").length, all("mint-form").length, asked]).toEqual([0, 0, 0]);
  leave(local);

  await start("/settings/machines", {
    mode: "hosted",
    before: (seeded) => {
      seeded.mint({ kind: "machine", label: "devbox-s1 sync", machineUid: "m-1" });
    },
  });
  await fillMint("Alba push", "mint-machine-uid", "m-2");
  const submit = (await one("mint-submit")) as HTMLButtonElement;
  const revoke = (await one("credential-revoke-button")) as HTMLButtonElement;
  expect([submit.disabled, revoke.disabled]).toEqual([false, false]);
  window.dispatchEvent(new Event("offline"));
  await until("the controls to lock", () => submit.disabled && revoke.disabled);
});
