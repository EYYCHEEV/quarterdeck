import type { Quote } from "@quarterdeck/contracts";
import { describe, expect, it } from "vite-plus/test";

import { createHttpClient, createSseParser, type HttpDeps, quoteAsText, RETRY_FIRST_MS, SessionNeeded, type SseFrame } from "./api.ts";

interface Call {
  readonly path: string;
  readonly method: string;
  readonly body: Record<string, unknown> | null;
  readonly headers: Record<string, string>;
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
    now: () => Date.parse("2026-12-10T14:00:00Z"),
    bootstrap,
  };
  return { client: createHttpClient(deps), calls, timers };
};

const quote: Quote = { messageId: "m1", seatId: "alba", author: "Alba", text: "the suite", start: 4, end: 13, prefix: "", suffix: "" };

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

describe("the HTTP client", () => {
  it("trades the one-time link for a session once, then adds the csrf word to every write", async () => {
    const { client, calls } = harness((call) => {
      if (call.path === "/captain/api/session") return json(200, { csrf: "word-1" });
      if (call.path === "/captain/api/meta") return json(200, wireMeta);
      return json(200, wireMessage);
    }, "0123456789abcdef0123456789abcdef");
    expect((await client.meta())?.mode).toBe("local");
    await client.meta();
    await client.send("alba", { clientId: "k1", text: "hello", quote: null, cardRef: null });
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
    const { client, calls } = harness((call, all) =>
      all.length === 1 ? json(422, { error: "quote", csrf: "word-2" }) : json(200, { ...wireMessage, text: String(call.body?.text) }),
    );
    const message = await client.send("alba", { clientId: "k1", text: "agreed", quote, cardRef: null });
    expect(calls[0]?.body).toEqual({ text: "agreed", clientId: "k1", quote: { id: "m1", text: "the suite" } });
    expect(calls[1]?.body).toEqual({ text: "> the suite\n\nagreed", clientId: "k1", csrf: "word-2" });
    expect(message.text).toBe(quoteAsText("the suite", "agreed"));
    expect(message.sender).toBe("captain");
  });

  it("cites a docket by card id and version", async () => {
    const { client, calls } = harness(() => json(200, wireMessage));
    await client.send("dale", { clientId: "k2", text: "why?", quote: null, cardRef: { cardId: "seat:dale:card-7", version: 2 } });
    expect(calls[0]?.body).toEqual({ text: "why?", clientId: "k2", quote: { cardId: "seat:dale:card-7", version: 2 } });
  });

  it("percent-encodes ids in paths and sends exactly the answer fields the server allows", async () => {
    const { client, calls } = harness(() => json(409, { error: "hold_superseded", currentRev: 4 }));
    const card = { id: "fleet:l1:3:card a/1" } as Parameters<typeof client.answer>[0];
    const outcome = await client.answer(card, { optionKey: "A", note: "go", rev: 3, offerHash: "h3", requestKey: "r1" });
    expect(outcome).toEqual({ outcome: "hold_superseded", currentRev: 4 });
    expect(calls[0]?.path).toBe("/captain/cards/fleet%3Al1%3A3%3Acard%20a%2F1/answer");
    expect(calls[0]?.body).toEqual({ rev: 3, offerHash: "h3", pick: "A", note: "go", requestKey: "r1" });
  });

  it("raises when a send is refused so the row can show Retry", async () => {
    const { client } = harness(() => json(403, { error: "forbidden" }));
    await expect(client.send("alba", { clientId: "k1", text: "x", quote: null, cardRef: null })).rejects.toThrow(/403/);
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
    expect(seen).toEqual(["up", JSON.stringify({ kind: "stale", chats: true, fleets: false }), "down"]);
    expect(timers[0]?.ms).toBe(RETRY_FIRST_MS);
    timers[0]?.run();
    await expect.poll(() => seen.length).toBe(4);
    expect(seen[3]).toBe("up");
    expect(calls[1]?.headers["Last-Event-ID"]).toBe("5");
    stop();
  });
});
