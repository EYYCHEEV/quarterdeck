import { readFileSync } from "node:fs";
import { join } from "node:path";

import { type Card, fleetsFromWire, type Quote, STEP_UP_HREF } from "@quarterdeck/contracts";
import { describe, expect, it } from "vite-plus/test";

import {
  createHttpClient,
  createSseParser,
  createWriteQueue,
  encodeColonPathId,
  fleetRealm,
  type HttpDeps,
  isHostedOrigin,
  quoteAsText,
  RETRY_FIRST_MS,
  seatRealm,
  SessionNeeded,
  type SseFrame,
} from "./api.ts";

interface Call {
  readonly path: string;
  readonly method: string;
  readonly body: Record<string, unknown> | null;
  readonly headers: Record<string, string>;
  readonly redirect: string | undefined;
}

const json = (status: number, value: unknown): Response =>
  new Response(JSON.stringify(value), { status, headers: { "Content-Type": "application/json" } });

const wireMessage = { id: "m9", from: "captain", text: "hello", at: "2026-12-10T14:00:00Z", clientId: "k1" };
const wireMeta = { mode: "local", auth: "loopback-cookie", oneWayPolicy: "deterministic-local", machines: [], features: [] };

const harness = (answer: (call: Call, calls: ReadonlyArray<Call>) => Response | Promise<Response>, bootstrap: string | null = null) => {
  const calls: Array<Call> = [];
  const timers: Array<{ readonly run: () => void; readonly ms: number }> = [];
  const deps: HttpDeps = {
    fetch: async (path, init) => {
      const call: Call = {
        path,
        method: init?.method ?? "GET",
        body: typeof init?.body === "string" ? (JSON.parse(init.body) as Record<string, unknown>) : null,
        headers: { ...(init?.headers as Record<string, string> | undefined) },
        redirect: init?.redirect,
      };
      calls.push(call);
      return answer(call, calls);
    },
    online: () => true,
    onOnline: () => () => undefined,
    later: (run, ms) => {
      timers.push({ run, ms });
      return () => undefined;
    },
    bootstrap,
  };
  return { client: createHttpClient(deps), calls, timers };
};

const quote: Quote = { messageId: "m1", seatId: "alba", author: "Alba", text: "the suite", start: 4, end: 13, prefix: "", suffix: "" };

const LEDGER = "6f1c2d4e-0a51-4c1b-9a70-2f4c1d7e8a01";
const UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}";
const HOSTED_ROUTES = [
  new RegExp(`^/captain/cards/fleet:(${UUID}):([0-9]{1,9}):([A-Za-z0-9._-]{1,80})/answer$`),
  new RegExp(`^/captain/asks/(${UUID}):([0-9]{1,9}):([a-z0-9][a-z0-9_-]{0,28})/(rank|fetch-proof)$`),
];
const HOSTED_CARD_ACTION = /^\/captain\/cards\/[A-Za-z0-9][A-Za-z0-9-]{0,63}\/(answer|comments)$/;
const card2 = JSON.parse(
  readFileSync(join(import.meta.dirname, "..", "..", "..", "..", "server", "api", "contracts-v1", "card-2.json"), "utf8"),
) as { readonly seatCard: unknown };
const BRIEFED_ROUTES = [
  /^\/captain\/cards\/([^/]+:[^/]+:[^/]+)\/answer$/,
  /^\/captain\/asks\/([^/]+:[^/]+:[^/]+)\/rank$/,
  /^\/captain\/asks\/([^/]+:[^/]+:[^/]+)\/fetch-proof$/,
];
const LOCAL_IDS: Readonly<Record<string, RegExp>> = {
  cards: /^(?:fleet:[0-9a-f-]{36}:[0-9]{1,9}|seat:[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}):[A-Za-z0-9._-]{1,80}$/,
  asks: /^[0-9a-f-]{36}:[0-9]{1,9}:[a-z0-9][a-z0-9_-]{0,28}$/,
};
const localAccepts = (path: string): boolean => {
  const [, , kind, id] = path.split("/").map((part) => decodeURIComponent(part));
  return LOCAL_IDS[kind ?? ""]?.test(id ?? "") === true;
};
const fleetCard = { id: `fleet:${LEDGER}:3:card-a42-3`, origin: { askRef: `${LEDGER}:3:a42` } } as Card;
const answerRequest = { optionKey: "A", note: "go", rev: 3, offerHash: "h3", requestKey: "r1" };
const opaqueRedirect = (): Response =>
  ({
    type: "opaqueredirect",
    status: 0,
    ok: false,
    headers: new Headers(),
    json: async () => {
      throw new Error("an opaque reply has no body");
    },
  }) as unknown as Response;

describe("the event stream parser", () => {
  const collect = (...chunks: ReadonlyArray<string>): ReadonlyArray<SseFrame> => {
    const frames: Array<SseFrame> = [];
    const push = createSseParser((frame) => frames.push(frame));
    for (const chunk of chunks) push(chunk);
    return frames;
  };

  it("reads a frame split across chunks at any byte", () => {
    const whole = "id: 7\nevent: refresh\ndata: {\"chats\":true}\n\n";
    for (let cut = 1; cut < whole.length; cut += 1) {
      expect(collect(whole.slice(0, cut), whole.slice(cut))).toEqual([{ event: "refresh", data: '{"chats":true}', id: "7" }]);
    }
  });

  it("accepts CRLF, skips comments and joins data lines", () => {
    expect(collect(": keepalive\r\n\r\n", "data: one\r\ndata: two\r\n\r\n")).toEqual([
      { event: "message", data: "one\ntwo", id: null },
    ]);
  });

  it("carries the last id forward and holds an unfinished frame back", () => {
    expect(collect("id: 3\ndata: a\n\n", "data: b\n\n", "data: c\n")).toEqual([
      { event: "message", data: "a", id: "3" },
      { event: "message", data: "b", id: "3" },
    ]);
  });
});

describe("the origin", () => {
  it("is hosted over https or on any host but loopback, and local on loopback over http", () => {
    const hosted = ["https://quarterdeck.example.test/", "http://quarterdeck.example.test/", "https://127.0.0.1:8787/", "http://192.0.2.7:8787/"];
    const local = ["http://127.0.0.1:8787/", "http://localhost:5810/settings/machines", "http://[::1]:8787/"];
    expect(hosted.map((href) => isHostedOrigin(new URL(href)))).toEqual([true, true, true, true]);
    expect(local.map((href) => isHostedOrigin(new URL(href)))).toEqual([false, false, false]);
  });
});

describe("the write queue", () => {
  it("runs writes one at a time and keeps nothing of a reply, fulfilled or refused, for the next write", async () => {
    const enqueue = createWriteQueue();
    const minted = { outcome: "minted", credentialId: "fedcba9876543210", token: "example-bearer" };
    const order: Array<string> = [];
    const kept: Array<ReadonlyArray<unknown>> = [];
    const first = enqueue(async () => {
      await Promise.resolve();
      order.push("first");
      return minted;
    });
    const second = enqueue((...held: ReadonlyArray<unknown>) => {
      kept.push(held);
      order.push("second");
      return Promise.reject(new Error("refused"));
    });
    const third = enqueue((...held: ReadonlyArray<unknown>) => {
      kept.push(held);
      order.push("third");
      return Promise.resolve("done");
    });
    expect(await first).toBe(minted);
    await expect(second).rejects.toThrow("refused");
    expect(await third).toBe("done");
    expect(order).toEqual(["first", "second", "third"]);
    expect(kept).toEqual([[undefined], [undefined]]);
  });
});

describe("the HTTP client", () => {
  it("trades the one-time link for a session once, then adds the csrf word to every write", async () => {
    const { client, calls } = harness((call) => {
      if (call.path === "/captain/api/session") return json(200, { csrf: "word-1" });
      if (call.path === "/captain/api/meta") return json(200, wireMeta);
      return json(200, wireMessage);
    }, "0123456789abcdef0123456789abcdef");
    expect((await client.meta())?.mode).toBe("local");
    await client.meta();
    await client.send("alba", { clientId: "k1", text: "hello", quote: null, cardRef: null, attachments: [] });
    expect(calls.map((call) => `${call.method} ${call.path}`)).toEqual([
      "POST /captain/api/session",
      "GET /captain/api/meta",
      "GET /captain/api/meta",
      "POST /captain/api/chat/alba/send",
    ]);
    expect(calls[0]?.body).toEqual({ bootstrap: "0123456789abcdef0123456789abcdef" });
    expect(calls[3]?.body).toEqual({ text: "hello", clientId: "k1", csrf: "word-1" });
  });

  it("tells a missing server apart from a missing session", async () => {
    const missing = harness(() => new Response("<!doctype html>", { status: 200, headers: { "Content-Type": "text/html" } }));
    expect(await missing.client.meta()).toBeNull();
    const absent = harness(() => new Response("", { status: 404 }));
    expect(await absent.client.meta()).toBeNull();
    const locked = harness(() => json(401, { error: "unauthorized" }));
    await expect(locked.client.meta()).rejects.toBeInstanceOf(SessionNeeded);
    await expect(locked.client.chats()).rejects.toBeInstanceOf(SessionNeeded);
  });

  it("sends a structured quote and falls back to quoted text when the server cannot place it", async () => {
    const { client, calls } = harness((call, all) => {
      if (call.method === "GET") return json(200, { ...wireMeta, csrf: "word-1" });
      return all.length === 2 ? json(422, { error: "quote", csrf: "word-2" }) : json(200, { ...wireMessage, text: String(call.body?.text) });
    });
    const message = await client.send("alba", { clientId: "k1", text: "agreed", quote, cardRef: null, attachments: [] });
    expect(calls[1]?.body).toEqual({ text: "agreed", clientId: "k1", quote: { id: "m1", text: "the suite" }, csrf: "word-1" });
    expect(calls[2]?.body).toEqual({ text: "> the suite\n\nagreed", clientId: "k1", csrf: "word-2" });
    expect(message.text).toBe(quoteAsText("the suite", "agreed"));
    expect(message.sender).toBe("captain");
  });

  it("cites a docket by card id and version", async () => {
    const { client, calls } = harness(() => json(200, wireMessage));
    const docket = { cardId: "seat:dale:card-7", version: 2 };
    await client.send("dale", { clientId: "k2", text: "why?", quote: null, cardRef: docket, attachments: [] });
    expect(calls[1]?.body).toEqual({ text: "why?", clientId: "k2", quote: { cardId: "seat:dale:card-7", version: 2 } });
  });

  it("keeps every colon of an id literal in paths, so the hosted and the local routes both match", async () => {
    const { client, calls } = harness(() => json(409, { error: "hold_superseded", currentRev: 4 }));
    const outcome = await client.answer(fleetCard, answerRequest);
    await client.rankAsk(`${LEDGER}:3:a42`, 2, "rk-000001");
    await client.fetchProof(fleetCard, "a".repeat(64), "rk-000002");
    expect(outcome).toEqual({ outcome: "hold_superseded", currentRev: 4 });
    const posts = calls.filter((call) => call.method === "POST");
    expect(posts.map((call) => call.path)).toEqual([
      `/captain/cards/fleet:${LEDGER}:3:card-a42-3/answer`,
      `/captain/asks/${LEDGER}:3:a42/rank`,
      `/captain/asks/${LEDGER}:3:a42/fetch-proof`,
    ]);
    for (const call of posts) {
      expect(call.path).not.toContain("%");
      expect(HOSTED_ROUTES.some((route) => route.test(call.path))).toBe(true);
      expect(BRIEFED_ROUTES.some((route) => route.test(call.path))).toBe(true);
      expect(localAccepts(call.path)).toBe(true);
    }
    expect(posts[0]?.body).toEqual({ rev: 3, offerHash: "h3", pick: "A", note: "go", requestKey: "r1" });
    expect(posts[1]?.body).toEqual({ captainRank: 2, requestKey: "rk-000001" });
    expect(posts[2]?.body).toEqual({ proofSha256: "a".repeat(64), requestKey: "rk-000002" });
  });

  it("encodes each part of an id on its own and refuses an id that could leave its path segment", async () => {
    expect(encodeColonPathId("seat:dale:card 7")).toBe("seat:dale:card%207");
    expect(encodeColonPathId("card-bot-b-7", true)).toBe("card-bot-b-7");
    for (const id of ["fleet:l1:3:card a/1", "a::b", "a:..:b", "a:.:b", "a:b", "a:b\\c:d", "", "card-bot-b-7", "a:b\n:c"]) {
      expect(() => encodeColonPathId(id)).toThrow(/cannot be put in a path/);
    }
    for (const id of ["../x", "a/b", "", "a::b", "a:b", "..", ".", "a\\b", "card\t7"]) {
      expect(() => encodeColonPathId(id, true)).toThrow(/cannot be put in a path/);
    }
    const { client, calls } = harness(() => json(200, {}));
    const card = { id: "fleet:l1:3:card a/1" } as Card;
    await expect(client.answer(card, answerRequest)).rejects.toThrow(/cannot be put in a path/);
    expect(calls).toEqual([]);
  });

  it("answers the card/2 plain seat card under its whole id, and sends nothing for an id that could leave the path", async () => {
    const seatCard = fleetsFromWire(null, { cards: [card2.seatCard] }).cards[0];
    if (seatCard === undefined) throw new Error("the contract's seat card could not be read");
    const { client, calls } = harness(() => json(200, { requestKey: "r1", answerState: "applied", detail: {} }));
    const request = { ...answerRequest, rev: seatCard.rev, offerHash: seatCard.offerHash };
    expect(await client.answer(seatCard, request)).toEqual({ outcome: "applied" });
    expect(calls.map((call) => `${call.method} ${call.path}`)).toEqual(["GET /captain/api/meta", "POST /captain/cards/card-bot-b-7/answer"]);
    expect(HOSTED_CARD_ACTION.test(calls[1]?.path ?? "")).toBe(true);
    expect(calls[1]?.body).toEqual({ rev: 0, offerHash: "", pick: "A", note: "go", requestKey: "r1" });
    for (const id of ["../x", "a/b", "", "a::b"]) {
      await expect(client.answer({ ...seatCard, id }, request)).rejects.toThrow(/cannot be put in a path/);
    }
    expect(calls.length).toBe(2);
  });

  it("fences a machine with the csrf word alone", async () => {
    const { client, calls } = harness((call) =>
      call.method === "GET" ? json(200, { ...wireMeta, csrf: "word-1" }) : json(200, { revokedCredentials: 1, csrf: "word-2" }),
    );
    await client.meta();
    expect(await client.fenceMachine("m-1")).toEqual({ outcome: "applied" });
    expect(`${calls[1]?.method} ${calls[1]?.path}`).toBe("POST /captain/api/machines/m-1/fence");
    expect(calls[1]?.body).toEqual({ csrf: "word-1" });
    const refused = harness(() => json(404, { error: "not_found" }));
    expect(await refused.client.fenceMachine("m-9")).toEqual({ outcome: "unknown" });
  });

  it("lists access tokens, and mints a machine token and a commander token with the csrf word", async () => {
    const row = { credentialId: "0123456789abcdef", kind: "machine", seatId: null, realm: null, machineUid: "m-1", pushTier: "B", label: "devbox", createdAt: 1796847000, revokedAt: null };
    const seated = { ...row, credentialId: "89abcdef01234567", kind: "plain", seatId: "bot-b", realm: "seat:bot-b", machineUid: null, label: "Bot B" };
    const { client, calls } = harness((call, seen) =>
      call.method === "GET"
        ? json(200, { credentials: [row, seated], csrf: "word-1" })
        : json(200, { credentialId: "fedcba9876543210", token: "example-bearer", csrf: `word-${seen.length}` }),
    );
    expect(await client.listCredentials()).toEqual([
      { credentialId: "0123456789abcdef", kind: "machine", label: "devbox", seatId: null, realm: null, machineUid: "m-1", pushTier: "B", createdAt: "2026-12-09T20:10:00.000Z", revokedAt: null },
      { credentialId: "89abcdef01234567", kind: "plain", label: "Bot B", seatId: "bot-b", realm: "seat:bot-b", machineUid: null, pushTier: "B", createdAt: "2026-12-09T20:10:00.000Z", revokedAt: null },
    ]);
    const minted = { outcome: "minted", credentialId: "fedcba9876543210", token: "example-bearer" };
    expect(await client.mintCredential({ kind: "machine", label: "devbox", machineUid: "m-1" })).toEqual(minted);
    expect(await client.mintCredential({ kind: "commander", label: "Bot A", seatId: "bot-a", pushTier: "A" })).toEqual(minted);
    expect(calls.map((call) => [call.method, call.path, call.body])).toEqual([
      ["GET", "/captain/api/credentials", null],
      ["POST", "/captain/api/credentials", { kind: "machine", label: "devbox", machineUid: "m-1", csrf: "word-1" }],
      ["POST", "/captain/api/credentials", { kind: "commander", label: "Bot A", seatId: "bot-a", pushTier: "A", csrf: "word-2" }],
    ]);
    const refused = harness((call) => (call.method === "GET" ? json(200, { ...wireMeta, csrf: "word-1" }) : json(400, { error: "bad_request" })));
    expect(await refused.client.mintCredential({ kind: "plain", label: "Bot B", seatId: "no/such", pushTier: "B" })).toEqual({ outcome: "invalid" });
    const signedOut = harness(() => json(401, { error: "session" }));
    await expect(signedOut.client.listCredentials()).rejects.toBeInstanceOf(SessionNeeded);
  });

  it("revokes an access token with the csrf word alone, and says when it was already revoked", async () => {
    const said: ReadonlyArray<unknown> = [true, false, "true"];
    const { client, calls } = harness((call, seen) =>
      call.method === "GET"
        ? json(200, { ...wireMeta, csrf: "word-1" })
        : json(200, { credentialId: "0123456789abcdef", revoked: said[seen.length - 2], csrf: `word-${seen.length}` }),
    );
    expect(await client.revokeCredential("0123456789abcdef")).toEqual({ outcome: "revoked" });
    expect(`${calls[1]?.method} ${calls[1]?.path}`).toBe("POST /captain/api/credentials/0123456789abcdef/revoke");
    expect(calls[1]?.body).toEqual({ csrf: "word-1" });
    expect(await client.revokeCredential("0123456789abcdef")).toEqual({ outcome: "already_revoked" });
    expect(calls[2]?.body).toEqual({ csrf: "word-2" });
    expect(await client.revokeCredential("0123456789abcdef")).toEqual({ outcome: "unknown" });
    const refused = harness(() => json(404, { error: "not_found" }));
    expect(await refused.client.revokeCredential("no-such-token")).toEqual({ outcome: "unknown" });
  });

  it("reports a fresh sign-in redirect on a mint or a revoke as step-up required, with no bearer", async () => {
    const location = "/captain/step-up?next=%2Fcaptain%2Fcards";
    const machine = { kind: "machine", label: "devbox", machineUid: "m-1" } as const;
    const named = harness(() => new Response(null, { status: 303, headers: { Location: location } }));
    expect(await named.client.mintCredential(machine)).toEqual({ outcome: "step_up_required", href: location });
    expect(named.calls[1]?.redirect).toBe("manual");
    const opaque = harness(opaqueRedirect);
    expect(await opaque.client.mintCredential(machine)).toEqual({ outcome: "step_up_required", href: STEP_UP_HREF });
    expect(await opaque.client.revokeCredential("0123456789abcdef")).toEqual({ outcome: "step_up_required", href: STEP_UP_HREF });
  });

  it("reports a fresh sign-in redirect as step-up required, never as an unknown outcome", async () => {
    const location = "/captain/step-up?next=%2Fcaptain%2Fcards";
    const named = harness(() => new Response(null, { status: 303, headers: { Location: location } }));
    expect(await named.client.answer(fleetCard, answerRequest)).toEqual({ outcome: "step_up_required", href: location });
    expect(named.calls[1]?.redirect).toBe("manual");
    const opaque = harness(opaqueRedirect);
    expect(await opaque.client.answer(fleetCard, answerRequest)).toEqual({ outcome: "step_up_required", href: STEP_UP_HREF });
    expect(await opaque.client.fenceMachine("m-1")).toEqual({ outcome: "step_up_required", href: STEP_UP_HREF });
    const foreign = harness(() => new Response(null, { status: 303, headers: { Location: "https://example.test/captain/step-up?next=x" } }));
    expect(await foreign.client.answer(fleetCard, answerRequest)).toEqual({ outcome: "step_up_required", href: STEP_UP_HREF });
  });

  it("holds each write until the one before it has answered, so no csrf word is used twice", async () => {
    const gates: Array<(response: Response) => void> = [];
    const { client, calls } = harness((call) => {
      if (call.method === "GET") return json(200, { ...wireMeta, csrf: "word-1" });
      const { promise, resolve } = Promise.withResolvers<Response>();
      gates.push(resolve);
      return promise;
    });
    await client.meta();
    const first = client.send("alba", { clientId: "k1", text: "one", quote: null, cardRef: null, attachments: [] });
    const second = client.send("alba", { clientId: "k2", text: "two", quote: null, cardRef: null, attachments: [] });
    await expect.poll(() => gates.length).toBe(1);
    expect(calls.length).toBe(2);
    gates[0]?.(json(200, { ...wireMessage, csrf: "word-2" }));
    await expect.poll(() => gates.length).toBe(2);
    gates[1]?.(json(200, { ...wireMessage, id: "m10", clientId: "k2", csrf: "word-3" }));
    await Promise.all([first, second]);
    expect(calls.slice(1).map((call) => [call.body?.text, call.body?.csrf])).toEqual([
      ["one", "word-1"],
      ["two", "word-2"],
    ]);
  });

  it("fetches a csrf word before a write that comes ahead of the first meta answer", async () => {
    const { client, calls } = harness((call) =>
      call.method === "GET" ? json(200, { ...wireMeta, csrf: "word-1" }) : json(200, { preferences: { theme: call.body?.theme }, csrf: "word-2" }),
    );
    await client.putTheme("dark");
    await client.putTheme("light");
    expect(calls.map((call) => [call.method, call.path, call.body])).toEqual([
      ["GET", "/captain/api/meta", null],
      ["PUT", "/captain/api/preferences", { theme: "dark", csrf: "word-1" }],
      ["PUT", "/captain/api/preferences", { theme: "light", csrf: "word-2" }],
    ]);
  });

  it("gives a write its own csrf word while the first meta answer is on its way, and keeps the late word for the next write", async () => {
    const boot = Promise.withResolvers<Response>();
    let asked = 0;
    const { client, calls } = harness((call) => {
      if (call.method !== "GET") return json(200, {});
      asked += 1;
      return asked === 1 ? boot.promise : json(200, { ...wireMeta, csrf: "word-2" });
    });
    const meta = client.meta();
    await client.putTheme("dark");
    boot.resolve(json(200, { ...wireMeta, csrf: "word-1" }));
    await meta;
    await client.putTheme("light");
    expect(calls.map((call) => [call.method, call.path, call.body?.csrf])).toEqual([
      ["GET", "/captain/api/meta", undefined],
      ["GET", "/captain/api/meta", undefined],
      ["PUT", "/captain/api/preferences", "word-2"],
      ["PUT", "/captain/api/preferences", "word-1"],
    ]);
  });

  it("trades the one-time link before any meta request, so a write racing the first meta rides the session's csrf word", async () => {
    const link = "0123456789abcdef0123456789abcdef";
    const { client, calls } = harness((call) => {
      if (call.path === "/captain/api/session") return json(200, { csrf: "word-1" });
      return json(200, call.method === "GET" ? wireMeta : {});
    }, link);
    const meta = client.meta();
    await client.putTheme("dark");
    await meta;
    expect([calls[0]?.method, calls[0]?.path, calls[0]?.body]).toEqual(["POST", "/captain/api/session", { bootstrap: link }]);
    expect(calls.filter((call) => call.path === "/captain/api/meta").length).toBe(1);
    expect(calls.find((call) => call.method === "PUT")?.body).toEqual({ theme: "dark", csrf: "word-1" });
  });

  it("fetches a new csrf word before the next write when a reply spent one and issued none", async () => {
    let issued = 0;
    const { client, calls } = harness((call) => {
      if (call.method === "GET") {
        issued += 1;
        return json(200, { ...wireMeta, csrf: `word-${issued}` });
      }
      return call.body?.csrf === "word-1" ? json(409, { error: "hold_superseded", currentRev: 4 }) : json(200, wireMessage);
    });
    await client.meta();
    await client.answer(fleetCard, answerRequest);
    await client.send("alba", { clientId: "k1", text: "hello", quote: null, cardRef: null, attachments: [] });
    expect(calls.map((call) => `${call.method} ${call.path}`)).toEqual([
      "GET /captain/api/meta",
      `POST /captain/cards/fleet:${LEDGER}:3:card-a42-3/answer`,
      "GET /captain/api/meta",
      "POST /captain/api/chat/alba/send",
    ]);
    expect(calls[3]?.body?.csrf).toBe("word-2");
  });

  it("renews a refused csrf word and sends the same write once more under the same request key", async () => {
    let issued = 0;
    const { client, calls } = harness((call) => {
      if (call.method === "GET") {
        issued += 1;
        return json(200, { ...wireMeta, csrf: `word-${issued}` });
      }
      if (call.body?.csrf === "word-1") return json(401, { error: "session" });
      return json(200, { requestKey: "r1", answerState: "applied", detail: {} });
    });
    await client.meta();
    expect(await client.answer(fleetCard, answerRequest)).toEqual({ outcome: "applied" });
    expect(calls.map((call) => `${call.method} ${call.path}`)).toEqual([
      "GET /captain/api/meta",
      `POST /captain/cards/fleet:${LEDGER}:3:card-a42-3/answer`,
      "GET /captain/api/meta",
      `POST /captain/cards/fleet:${LEDGER}:3:card-a42-3/answer`,
    ]);
    const sentBody = { rev: 3, offerHash: "h3", pick: "A", note: "go", requestKey: "r1" };
    expect(calls[1]?.body).toEqual({ ...sentBody, csrf: "word-1" });
    expect(calls[3]?.body).toEqual({ ...sentBody, csrf: "word-2" });
  });

  it("sends a refused write twice at most, and only once when the session itself is gone", async () => {
    let issued = 0;
    const stubborn = harness((call) => {
      if (call.method !== "GET") return json(401, { error: "session" });
      issued += 1;
      return json(200, { ...wireMeta, csrf: `word-${issued}` });
    });
    await stubborn.client.meta();
    const refused = stubborn.client.send("alba", { clientId: "k1", text: "hello", quote: null, cardRef: null, attachments: [] });
    await expect(refused).rejects.toThrow(/401/);
    expect(stubborn.calls.filter((call) => call.method === "POST").map((call) => [call.body?.clientId, call.body?.csrf])).toEqual([
      ["k1", "word-1"],
      ["k1", "word-2"],
    ]);
    const signedOut = harness((call, all) =>
      call.method === "GET" && all.length === 1 ? json(200, { ...wireMeta, csrf: "word-1" }) : json(401, { error: "session" }),
    );
    await signedOut.client.meta();
    expect(await signedOut.client.answer(fleetCard, answerRequest)).toEqual({ outcome: "unknown" });
    expect(signedOut.calls.map((call) => call.method)).toEqual(["GET", "POST", "GET"]);
  });

  it("reads a proof fetch that the machine has not confirmed yet as pending, not as a failure", async () => {
    const reply = (status: number, answerState: string) => harness(() => json(status, { requestKey: "rk-000002", answerState, detail: {} }));
    const fetched = (status: number, answerState: string) => reply(status, answerState).client.fetchProof(fleetCard, "a".repeat(64), "rk-000002");
    expect(await fetched(200, "pending")).toEqual({ outcome: "pending" });
    expect(await fetched(200, "unknown")).toEqual({ outcome: "pending" });
    expect(await fetched(200, "applied")).toEqual({ outcome: "applied" });
    expect(await fetched(200, "rejected")).toEqual({ outcome: "refused", state: "rejected", reason: "" });
    expect(await fetched(503, "unknown")).toEqual({ outcome: "unknown" });
  });

  it("raises when a send is refused so the row can show Retry", async () => {
    const { client } = harness(() => json(403, { error: "forbidden" }));
    const denied = client.send("alba", { clientId: "k1", text: "x", quote: null, cardRef: null, attachments: [] });
    await expect(denied).rejects.toThrow(/403/);
  });

  it("uploads a picture as raw bytes under the csrf header, then names it in the send beside a quote", async () => {
    const sha256 = "c".repeat(64);
    const { client, calls } = harness((call, all) => {
      if (call.path === "/captain/api/meta") return json(200, { ...wireMeta, csrf: "word-1" });
      if (call.path === "/captain/media") return json(200, { sha256, mime: "image/png", size: 3, csrf: "word-2" });
      return all.length === 3 ? json(422, { error: "quote", csrf: "word-3" }) : json(200, wireMessage);
    });
    await client.meta();
    const picture = await client.upload(new Blob(["png"], { type: "image/png" }), "shot.png");
    expect(picture).toEqual({ kind: "image", sha256, name: "shot.png", mime: "image/png", bytes: 3 });
    expect(calls[1]?.headers).toMatchObject({ "X-Csrf-Token": "word-1" });
    expect(calls[1]?.body).toBeNull();
    await client.send("alba", { clientId: "k1", text: "see", quote, cardRef: null, attachments: [picture] });
    const files = [{ sha256, mime: "image/png", size: 3, name: "shot.png" }];
    const quoted = { text: "see", clientId: "k1", attachments: files, quote: { id: "m1", text: "the suite" } };
    expect(calls[2]?.body).toEqual({ ...quoted, csrf: "word-2" });
    expect(calls[3]?.body).toEqual({ text: "> the suite\n\nsee", clientId: "k1", attachments: files, csrf: "word-3" });
  });

  it("asks for the captain's own upload with no realm in the address", () => {
    const { client } = harness(() => json(200, {}));
    const sha256 = "c".repeat(64);
    expect(client.mediaUrl(sha256)).toBe(`/captain/media/${sha256}`);
    expect(client.mediaUrl(sha256, undefined, true)).toBe(`/captain/media/${sha256}?download=1`);
  });

  it("names the seat or the fleet ledger whose realm holds a file, with the colon escaped", () => {
    const { client } = harness(() => json(200, {}));
    const sha256 = "c".repeat(64);
    expect(client.mediaUrl(sha256, seatRealm("alba"))).toBe(`/captain/media/${sha256}?realm=seat%3Aalba`);
    expect(client.mediaUrl(sha256, seatRealm("seat_bot-b"))).toBe(`/captain/media/${sha256}?realm=seat%3Aseat_bot-b`);
    expect(client.mediaUrl(sha256, fleetRealm(LEDGER))).toBe(`/captain/media/${sha256}?realm=fleet%3A${LEDGER}`);
    expect(client.mediaUrl(sha256, seatRealm("a b&c=d"))).toBe(`/captain/media/${sha256}?realm=seat%3Aa%20b%26c%3Dd`);
  });

  it("carries both the realm and the download key when a file from a realm is saved", () => {
    const { client } = harness(() => json(200, {}));
    const sha256 = "c".repeat(64);
    expect(client.mediaUrl(sha256, seatRealm("alba"), true)).toBe(`/captain/media/${sha256}?realm=seat%3Aalba&download=1`);
    expect(client.mediaUrl(sha256, fleetRealm(LEDGER), true)).toBe(`/captain/media/${sha256}?realm=fleet%3A${LEDGER}&download=1`);
  });

  it("renews a csrf word that a local home refuses with 403, and does not resend any other 403", async () => {
    let issued = 0;
    const { client, calls } = harness((call) => {
      if (call.method === "GET") {
        issued += 1;
        return json(200, { ...wireMeta, csrf: `word-${issued}` });
      }
      return call.body?.csrf === "word-1" ? json(403, { error: "forbidden" }) : json(200, wireMessage);
    });
    await client.meta();
    await client.send("alba", { clientId: "k1", text: "hello", quote: null, cardRef: null, attachments: [] });
    expect(calls.map((call) => [call.method, call.body?.csrf])).toEqual([
      ["GET", undefined],
      ["POST", "word-1"],
      ["GET", undefined],
      ["POST", "word-2"],
    ]);
    const readOnly = harness((call) =>
      call.method === "GET" ? json(200, { ...wireMeta, csrf: "word-1" }) : json(403, { error: "read_only_decisions" }),
    );
    await readOnly.client.meta();
    expect(await readOnly.client.answer(fleetCard, answerRequest)).toEqual({ outcome: "read_only" });
    expect(readOnly.calls.map((call) => call.method)).toEqual(["GET", "POST"]);
  });

  it("reads events, reports the link, and reconnects from the last id after a drop", async () => {
    const seen: Array<string> = [];
    const { client, calls, timers } = harness((_, all) =>
      all.length === 1
        ? new Response("id: 5\nevent: refresh\ndata: {\"chats\":true,\"cards\":false}\n\n", { status: 200 })
        : new Response(new ReadableStream<Uint8Array>({ start: () => undefined }), { status: 200 }),
    );
    const stop = client.subscribe(
      (event) => seen.push(JSON.stringify(event)),
      (up) => seen.push(up ? "up" : "down"),
    );
    await expect.poll(() => timers.length).toBe(1);
    expect(seen).toEqual(["up", JSON.stringify({ kind: "stale", chats: true, threads: true, fleets: false }), "down"]);
    expect(timers[0]?.ms).toBe(RETRY_FIRST_MS);
    timers[0]?.run();
    await expect.poll(() => seen.length).toBe(4);
    expect(seen[3]).toBe("up");
    expect(calls[1]?.headers["Last-Event-ID"]).toBe("5");
    stop();
  });
});
