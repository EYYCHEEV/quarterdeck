import { createHash } from "node:crypto";
import type { AddressInfo } from "node:net";
import { join } from "node:path";

import {
  CARD_DEPLOY,
  createHttpClient,
  createWorld,
  EXAMPLE_BASE,
  EXAMPLE_MEDIA,
  EXAMPLE_VIDEO_SHA,
  fleetRealm,
  LEDGER_MAIN,
  LEDGER_STUDIO,
  mediaPath,
  seatRealm,
} from "@quarterdeck/client-runtime";
import { afterAll, beforeAll, beforeEach, describe, expect, it } from "vite-plus/test";

import { createStandin } from "./server.ts";
import { CSRF, PAGE } from "./wire.ts";

const app = join(import.meta.dirname, "..", "..");
const waiterSince = "2026-12-10T14:09:00.000Z";
let waiterDown = false;
const server = createStandin({
  makeWorld: () => {
    const world = createWorld({
      mode: "local",
      seed: "example",
      now: () => Date.now(),
      later: (run, ms) => {
        setTimeout(run, ms).unref();
      },
      theme: "system",
    });
    return {
      ...world,
      chats: () =>
        world.chats().map((seat) => (waiterDown && seat.seatId === "alba" ? { ...seat, health: { kind: "waiter_down", since: waiterSince } } : seat)),
      fleets: () => {
        const fleets = world.fleets();
        if (!waiterDown) return fleets;
        return {
          ...fleets,
          machines: fleets.machines.map((machine) => ({
            ...machine,
            ledgers: machine.ledgers.map((ledger) => (ledger.ledgerId === LEDGER_MAIN ? { ...ledger, waiterDownSince: waiterSince } : ledger)),
          })),
        };
      },
    };
  },
  dist: join(app, "standin", "testdata", "dist"),
  mediaDir: join(app, "web", "public", "example"),
});
let base = "";

const get = (path: string, headers: Record<string, string> = {}) => fetch(`${base}${path}`, { headers });
const send = (path: string, body: unknown, method: "POST" | "PUT" = "POST") =>
  fetch(`${base}${path}`, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
const bodyOf = async (response: Response) => (await response.json()) as Record<string, unknown>;
const realClient = () =>
  createHttpClient({
    fetch: (path, init) => fetch(`${base}${path}`, init),
    online: () => true,
    onOnline: () => () => undefined,
    later: () => () => undefined,
    bootstrap: null,
  });
const messagesOf = async (path: string) => {
  const page = await bodyOf(await get(path));
  return { ids: (page.messages as ReadonlyArray<{ readonly id: string }>).map((message) => message.id), older: page.older };
};

beforeAll(async () => {
  await new Promise<void>((ready) => server.listen(0, "127.0.0.1", ready));
  base = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
});
afterAll(async () => {
  server.closeAllConnections();
  await new Promise((closed) => server.close(closed));
});
beforeEach(async () => {
  waiterDown = false;
  await send("/standin/reset", {});
});

describe("the stand-in server", () => {
  it("answers meta in the home-api/2 shape with the csrf word and the saved theme", async () => {
    const meta = await bodyOf(await get("/captain/api/meta"));
    expect(meta).toMatchObject({ mode: "local", oneWayPolicy: "deterministic-local", preferences: { theme: "system" }, csrf: CSRF });
    expect((meta.machines as ReadonlyArray<unknown>).length).toBe(2);
  });

  it("opens a session only for a well-formed one-time word", async () => {
    expect((await send("/captain/api/session", { bootstrap: "nope" })).status).toBe(403);
    const opened = await send("/captain/api/session", { bootstrap: "0123456789abcdef0123456789abcdef" });
    expect(opened.status).toBe(200);
    expect(opened.headers.get("set-cookie")).toMatch(/HttpOnly; SameSite=Strict/);
  });

  it("refuses writes without the csrf word, with unknown fields, or without a JSON type", async () => {
    const path = "/captain/api/chat/alba/send";
    expect((await send(path, { text: "x", clientId: "k1", csrf: "wrong" })).status).toBe(403);
    expect((await send(path, { text: "x", clientId: "k1", csrf: CSRF, extra: 1 })).status).toBe(400);
    expect((await send(path, { text: "x", csrf: CSRF })).status).toBe(400);
    const plain = await fetch(`${base}${path}`, { method: "POST", body: JSON.stringify({ text: "x", clientId: "k1", csrf: CSRF }) });
    expect(plain.status).toBe(400);
  });

  it("stores a sent message once per client id and returns it with a receipt", async () => {
    const path = "/captain/api/chat/alba/send";
    const first = await bodyOf(await send(path, { text: "hello", clientId: "k1", csrf: CSRF }));
    const again = await bodyOf(await send(path, { text: "hello", clientId: "k1", csrf: CSRF }));
    expect(first).toMatchObject({ from: "captain", text: "hello", clientId: "k1", receipt: { state: "sent" } });
    expect(again.id).toBe(first.id);
  });

  it("accepts a quote only when its text is in the quoted message of the same seat", async () => {
    const path = "/captain/api/chat/alba/send";
    const page = await bodyOf(await get("/captain/api/chat/alba"));
    const source = (page.messages as ReadonlyArray<{ readonly id: string; readonly text: string }>)[0];
    if (source === undefined) throw new Error("the seed thread is empty");
    const exact = source.text.slice(0, 12);
    const good = await send(path, { text: "yes", clientId: "k1", csrf: CSRF, quote: { id: source.id, text: exact } });
    expect(await bodyOf(good)).toMatchObject({ quote: { id: source.id, text: exact } });
    expect((await send(path, { text: "no", clientId: "k2", csrf: CSRF, quote: { id: source.id, text: "never said this" } })).status).toBe(422);
    expect((await send("/captain/api/chat/dale/send", { text: "no", clientId: "k3", csrf: CSRF, quote: { id: source.id, text: exact } })).status).toBe(422);
  });

  it("pages a long thread backwards from the newest message", async () => {
    for (let index = 0; index < PAGE + 5; index += 1) {
      await send("/standin/say", { seat: "Dale", text: `line ${index}` });
    }
    const newest = await messagesOf("/captain/api/chat/dale");
    expect(newest.ids.length).toBe(PAGE);
    expect(newest.older).toBe(true);
    const older = await messagesOf(`/captain/api/chat/dale?before=${encodeURIComponent(newest.ids[0] ?? "")}`);
    expect(older.ids.length).toBeGreaterThan(0);
    expect(older.ids.some((id) => newest.ids.includes(id))).toBe(false);
    expect((await get("/captain/api/chat/dale?before=missing")).status).toBe(400);
    expect((await get("/captain/api/chat/nobody")).status).toBe(404);
  });

  it("answers a card once, refuses a stale revision with 409, and refuses an offline ledger with 409", async () => {
    const path = `/captain/cards/${CARD_DEPLOY}/answer`;
    const fleets = await bodyOf(await get("/captain/fleets"));
    const card = (fleets.cards as ReadonlyArray<Record<string, unknown>>).find((item) => item.id === CARD_DEPLOY);
    const answer = { rev: card?.rev, offerHash: card?.offerHash, pick: "A", note: "", requestKey: "r1", csrf: CSRF };
    await send("/standin/bump-rev", { cardId: CARD_DEPLOY });
    const stale = await send(path, answer);
    expect(stale.status).toBe(409);
    expect(await bodyOf(stale)).toEqual({ error: "hold_superseded", currentRev: Number(card?.rev) + 1 });
    await send("/standin/machine", { label: "devbox-s1", machineState: "offline" });
    const offline = await send(path, { ...answer, requestKey: "r2" });
    expect(offline.status).toBe(409);
    expect(await bodyOf(offline)).toEqual({ error: "ledger_not_current", ledgerState: "offline" });
    await send("/standin/machine", { label: "devbox-s1", machineState: "connected" });
    const fresh = await bodyOf(await get("/captain/fleets"));
    const now = (fresh.cards as ReadonlyArray<Record<string, unknown>>).find((item) => item.id === CARD_DEPLOY);
    const applied = await send(path, { ...answer, rev: now?.rev, offerHash: now?.offerHash, requestKey: "r3" });
    expect(await bodyOf(applied)).toMatchObject({ answerState: "applied", requestKey: "r3" });
    expect(String(now?.id)).toContain(LEDGER_MAIN);
  });

  it("matches ids only with literal colons, as the hosted server does, and never a percent-encoded one", async () => {
    const ask = `${LEDGER_MAIN}:3:a42`;
    const answer = { rev: 3, offerHash: "x", pick: "A", note: "", requestKey: "r1", csrf: CSRF };
    expect((await send(`/captain/cards/${encodeURIComponent(CARD_DEPLOY)}/answer`, answer)).status).toBe(404);
    expect((await send(`/captain/cards/${CARD_DEPLOY}/answer`, answer)).status).toBe(409);
    const rank = { captainRank: 4, requestKey: "r2", csrf: CSRF };
    expect((await send(`/captain/asks/${encodeURIComponent(ask)}/rank`, rank)).status).toBe(404);
    expect(await bodyOf(await send(`/captain/asks/${ask}/rank`, rank))).toMatchObject({ answerState: "applied", requestKey: "r2" });
    expect((await send(`/captain/asks/${ask}/rank`, { ...rank, captainRank: "4" })).status).toBe(400);
    expect((await send(`/captain/asks/${ask}/rank`, { requestKey: "r2", csrf: CSRF })).status).toBe(400);
    const proof = { proofSha256: EXAMPLE_VIDEO_SHA, requestKey: "r3", csrf: CSRF };
    expect((await send(`/captain/asks/${encodeURIComponent(ask)}/fetch-proof`, proof)).status).toBe(404);
    expect(await bodyOf(await send(`/captain/asks/${ask}/fetch-proof`, proof))).toMatchObject({ answerState: "applied" });
  });

  it("lists, mints and revokes access tokens for the real client, and never lists a bearer", async () => {
    const client = realClient();
    expect(await client.listCredentials()).toEqual([]);
    const minted = await client.mintCredential({ kind: "commander", label: "Alba push", seatId: "alba", pushTier: "A" });
    if (minted.outcome !== "minted") throw new Error("the stand-in minted nothing");
    expect(await client.mintCredential({ kind: "machine", label: "", machineUid: "m-1" })).toEqual({ outcome: "invalid" });
    const mixed = { kind: "machine", label: "devbox", machineUid: "m-1", seatId: "alba", csrf: CSRF };
    expect((await send("/captain/api/credentials", mixed)).status).toBe(400);
    const listed = await client.listCredentials();
    expect(listed).toMatchObject([{ credentialId: minted.credentialId, kind: "commander", seatId: "alba", realm: seatRealm("alba"), pushTier: "A", revokedAt: null }]);
    expect(JSON.stringify(listed)).not.toContain(minted.token);
    const machine = await client.mintCredential({ kind: "machine", label: "devbox", machineUid: "m-1" });
    if (machine.outcome !== "minted") throw new Error("the stand-in minted no machine token");
    const rows = (await bodyOf(await get("/captain/api/credentials"))).credentials as ReadonlyArray<Record<string, unknown>>;
    expect(rows.map((row) => [row.credentialId, row.realm])).toEqual([
      [minted.credentialId, "seat:alba"],
      [machine.credentialId, null],
    ]);
    expect(await client.revokeCredential(minted.credentialId)).toEqual({ outcome: "revoked" });
    expect(await client.revokeCredential(minted.credentialId)).toEqual({ outcome: "already_revoked" });
    const path = `/captain/api/credentials/${machine.credentialId}/revoke`;
    expect(await bodyOf(await send(path, { csrf: CSRF }))).toEqual({ credentialId: machine.credentialId, revoked: true, csrf: CSRF });
    expect(await bodyOf(await send(path, { csrf: CSRF }))).toEqual({ credentialId: machine.credentialId, revoked: false, csrf: CSRF });
    expect((await client.listCredentials()).map((item) => [item.realm, item.revokedAt === null])).toEqual([
      ["seat:alba", false],
      [null, false],
    ]);
  });

  it("takes every write of the real client: answer, rank, proof fetch and machine fence", async () => {
    const client = realClient();
    await client.meta();
    const before = await client.fleets();
    const card = before.cards.find((item) => item.id === CARD_DEPLOY);
    const lane = before.asks.find((item) => item.cardId === CARD_DEPLOY);
    if (card === undefined || lane === undefined) throw new Error("the seed has no deploy card");
    expect(card.asOf).toBe(EXAMPLE_BASE);
    expect(before.projects.map((project) => project.project)).toEqual(["quarterdeck", "studio", "workstation"]);
    expect(before.queue[0]).toMatchObject({ cardId: CARD_DEPLOY, askId: lane.id, actionable: true });
    expect(await client.rankAsk(lane.id, 5, "rank-0001")).toEqual({ outcome: "applied" });
    expect(await client.fetchProof(card, EXAMPLE_VIDEO_SHA, "fetch-0001")).toEqual({ outcome: "applied" });
    await send("/standin/claim-twice", { ledgerId: LEDGER_MAIN });
    const request = { optionKey: "B", note: "", rev: card.rev, offerHash: card.offerHash, requestKey: "answer-0001" };
    expect(await client.answer(card, request)).toEqual({ outcome: "ledger_not_current", ledgerState: "claimed_twice" });
    const other = before.machines.find((machine) => machine.label === "m3-max");
    expect(await client.fenceMachine(other?.machineUid ?? "")).toEqual({ outcome: "applied" });
    expect(await client.fenceMachine("no-such-machine")).toEqual({ outcome: "unknown" });
    expect(await client.answer(card, request)).toEqual({ outcome: "applied" });
    const after = await client.fleets();
    expect(after.asks.find((item) => item.id === lane.id)?.sort[1]).toBe(5);
    expect(after.cards.find((item) => item.id === CARD_DEPLOY)?.proof.find((item) => item.sha256 === EXAMPLE_VIDEO_SHA)?.here).toBe(true);
  });

  it("serves a waiter-down alert on the seat's chat row and on its ledger in fleets, and never names the waiter otherwise", async () => {
    const served = async (): Promise<ReadonlyArray<string>> =>
      Promise.all(["/captain/api/chats", "/captain/fleets", "/captain/api/meta"].map(async (path) => (await get(path)).text()));
    expect((await served()).filter((body) => /waiter/i.test(body))).toEqual([]);
    waiterDown = true;
    const [chats, fleets, meta] = await served();
    const rows = JSON.parse(chats ?? "") as ReadonlyArray<{ readonly bot: { readonly id: string }; readonly waiterDown?: unknown }>;
    expect(rows.map((row) => [row.bot.id, row.waiterDown])).toEqual([
      ["alba", { since: waiterSince }],
      ["dale", undefined],
      ["iris", undefined],
    ]);
    const reply = JSON.parse(fleets ?? "") as { readonly machines: ReadonlyArray<{ readonly ledgers: ReadonlyArray<Record<string, unknown>> }> };
    expect(reply.machines.flatMap((machine) => machine.ledgers.map((ledger) => [ledger.ledgerId, ledger.waiterDown]))).toEqual([
      [LEDGER_MAIN, { since: waiterSince }],
      [LEDGER_STUDIO, undefined],
    ]);
    expect(fleets).not.toContain("waiterDownSince");
    expect(meta).not.toMatch(/waiter/i);
    const client = createHttpClient({
      fetch: (path, init) => fetch(`${base}${path}`, init),
      online: () => true,
      onOnline: () => () => undefined,
      later: () => () => undefined,
      bootstrap: null,
    });
    expect((await client.chats()).map((seat) => seat.health?.kind)).toEqual(["waiter_down", undefined, "not_delivered"]);
    expect((await client.fleets()).machines.map((machine) => machine.ledgers[0]?.waiterDownSince)).toEqual([waiterSince, null]);
  });

  it("serves proof bytes by their sha256, inert, and in ranges", async () => {
    const whole = await get(`/captain/media/${EXAMPLE_MEDIA.report.sha256}`);
    const bytes = Buffer.from(await whole.arrayBuffer());
    expect(createHash("sha256").update(bytes).digest("hex")).toBe(EXAMPLE_MEDIA.report.sha256);
    expect(bytes.byteLength).toBe(EXAMPLE_MEDIA.report.bytes);
    expect(whole.headers.get("content-security-policy")).toMatch(/^sandbox; default-src 'none';.*script-src 'none'/);
    expect(whole.headers.get("x-content-type-options")).toBe("nosniff");
    const part = await get(`/captain/media/${EXAMPLE_MEDIA.report.sha256}`, { Range: "bytes=10-19" });
    expect(part.status).toBe(206);
    expect(part.headers.get("content-range")).toBe(`bytes 10-19/${bytes.byteLength}`);
    expect(Buffer.from(await part.arrayBuffer()).equals(bytes.subarray(10, 20))).toBe(true);
    expect((await get(`/captain/media/${EXAMPLE_MEDIA.report.sha256}`, { Range: "bytes=999999-" })).status).toBe(416);
    expect((await get(`/captain/media/${"0".repeat(64)}`)).status).toBe(404);
    const named = await get(mediaPath(EXAMPLE_MEDIA.report.sha256, fleetRealm(LEDGER_MAIN), true));
    expect(named.status).toBe(200);
    expect(named.headers.get("content-disposition")).toMatch(/^attachment/);
    expect(createHash("sha256").update(Buffer.from(await named.arrayBuffer())).digest("hex")).toBe(EXAMPLE_MEDIA.report.sha256);
    expect((await get(mediaPath(EXAMPLE_MEDIA.diagram.sha256, seatRealm("alba")), { Range: "bytes=0-3" })).status).toBe(206);
  });

  it("takes a picture from the real client, serves it back, and carries it on a quoted send", async () => {
    const client = createHttpClient({
      fetch: (path, init) => fetch(`${base}${path}`, init),
      online: () => true,
      onOnline: () => () => undefined,
      later: () => () => undefined,
      bootstrap: null,
    });
    await client.meta();
    const png = Buffer.from("89504e470d0a1a0a", "hex");
    const picture = await client.upload(new Blob([png]), "shot.png");
    expect(picture).toMatchObject({ kind: "image", mime: "image/png", bytes: 8, name: "shot.png" });
    const served = await get(`/captain/media/${picture.sha256}`);
    expect(Buffer.from(await served.arrayBuffer()).equals(png)).toBe(true);
    const source = (await client.thread("alba")).messages.find((message) => message.text.length > 5);
    if (source === undefined) throw new Error("the seed has no message to quote");
    const text = source.text.slice(0, 5);
    const quote = { messageId: source.id, seatId: "alba", author: "Alba", text, start: 0, end: 5, prefix: "", suffix: "" };
    const sent = await client.send("alba", { clientId: "k-pic", text: "", quote, cardRef: null, attachments: [picture] });
    expect(sent.attachments).toEqual([picture]);
    expect(sent.quotes[0]).toMatchObject({ messageId: source.id, text });
    const absent = { ...picture, sha256: "0".repeat(64) };
    const refused = client.send("alba", { clientId: "k-gone", text: "", quote: null, cardRef: null, attachments: [absent] });
    await expect(refused).rejects.toThrow(/422/);
    expect((await fetch(`${base}/captain/media`, { method: "POST", body: png })).status).toBe(403);
  });

  it("keeps every fixture file's recorded sha256 and size true", async () => {
    for (const item of Object.values(EXAMPLE_MEDIA)) {
      const response = await get(`/captain/media/${item.sha256}`);
      expect(response.status).toBe(200);
      expect((await response.arrayBuffer()).byteLength).toBe(item.bytes);
    }
  });

  it("pushes a refresh event when a seat speaks and a preferences event when the theme changes", async () => {
    const stream = await get("/captain/events");
    const reader = stream.body?.pipeThrough(new TextDecoderStream()).getReader();
    if (reader === undefined) throw new Error("the event stream has no body");
    let seen = "";
    const until = async (wanted: RegExp): Promise<void> => {
      while (!wanted.test(seen)) {
        const part = await reader.read();
        if (part.done) throw new Error(`the stream ended before ${wanted}`);
        seen += part.value;
      }
    };
    await until(/: open\n\n/);
    await send("/standin/say", { seat: "alba", text: "ping" });
    await until(/event: refresh\ndata: \{"chats":true,"cards":false\}\n\n/);
    expect((await send("/captain/api/preferences", { theme: "light", csrf: CSRF }, "PUT")).status).toBe(200);
    await until(/event: preferences\ndata: \{"theme":"light"\}\n\n/);
    expect(seen).toMatch(/id: \d+\nevent: refresh/);
    await reader.cancel();
    expect(await bodyOf(await get("/captain/api/meta"))).toMatchObject({ preferences: { theme: "light" } });
  });

  it("serves the app page on app paths only, with a policy that names its inline script", async () => {
    const inline = 'document.documentElement.dataset.look = "dark";';
    const hash = createHash("sha256").update(inline).digest("base64");
    for (const path of ["/", "/queue", "/chat/iris", "/settings/appearance", "/lanes/a%3A1"]) {
      const page = await get(path);
      expect(page.status).toBe(200);
      expect(page.headers.get("content-type")).toContain("text/html");
      expect(page.headers.get("content-security-policy")).toBe(
        `default-src 'self'; script-src 'self' 'sha256-${hash}'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'`,
      );
    }
    expect((await get("/assets/app.js")).headers.get("content-type")).toContain("text/javascript");
    expect((await get("/mail")).status).toBe(404);
    expect((await get("/chat/a/b")).status).toBe(404);
    expect((await get("/%2e%2e/src/server.ts")).status).toBe(404);
    expect((await get("/queue?x=1")).status).toBe(404);
  });
});
