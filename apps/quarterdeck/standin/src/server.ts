import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { readFile } from "node:fs/promises";
import { createServer, type IncomingMessage, type Server, type ServerResponse } from "node:http";
import { extname, join, resolve, sep } from "node:path";

import { EXAMPLE_MEDIA, EXAMPLE_VIDEO_SHA, type World } from "@quarterdeck/client-runtime";
import {
  type Attachment,
  kindOfMime,
  type MachineState,
  type MintRequest,
  PUSH_TIERS,
  type QdEvent,
  type Theme,
} from "@quarterdeck/contracts";

import { CSRF, fleetsToWire, messageToWire, metaToWire, seatCardsToWire, seatToWire, threadToWire } from "./wire.ts";

export interface StandinOptions {
  readonly makeWorld: () => World;
  readonly dist: string | null;
  readonly mediaDir: string;
}

interface Blob {
  readonly bytes: Buffer;
  readonly mime: string;
}

const PROOF_POLICY =
  "sandbox; default-src 'none'; img-src data: blob:; style-src 'unsafe-inline'; script-src 'none'; connect-src 'none'; form-action 'none'; frame-ancestors 'self'";
const BODY_LIMIT = 1024 * 1024;
const MEDIA_LIMIT = 20 * 1024 * 1024;
const ATTACHMENTS_MAX = 8;
const MAGIC: ReadonlyArray<readonly [string, string]> = [
  ["89504e47", "image/png"],
  ["ffd8ff", "image/jpeg"],
  ["47494638", "image/gif"],
];
const KEEPALIVE_MS = 20_000;
const TYPES: Readonly<Record<string, string>> = {
  ".html": "text/html; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".svg": "image/svg+xml",
  ".txt": "text/plain; charset=utf-8",
  ".woff2": "font/woff2",
  ".json": "application/json",
};
const APP_PATH = /^\/(?:queue(?:\/[^/]+)?|lanes\/[^/]+|projects|chat\/[^/]+|settings(?:\/[^/]+)?)?$/;

export const loadMedia = (mediaDir: string): ReadonlyMap<string, Blob> => {
  const media = new Map<string, Blob>();
  for (const item of Object.values(EXAMPLE_MEDIA)) {
    const bytes = readFileSync(join(mediaDir, item.file));
    media.set(createHash("sha256").update(bytes).digest("hex"), { bytes, mime: item.mime });
  }
  media.set(EXAMPLE_VIDEO_SHA, {
    bytes: Buffer.from("quarterdeck example proof bundle video placeholder"),
    mime: "video/webm",
  });
  return media;
};

const readBody = async (request: IncomingMessage): Promise<Readonly<Record<string, unknown>> | null> => {
  const parts: Array<Buffer> = [];
  let size = 0;
  for await (const part of request) {
    const chunk = part as Buffer;
    size += chunk.byteLength;
    if (size > BODY_LIMIT) return null;
    parts.push(chunk);
  }
  try {
    const parsed: unknown = JSON.parse(Buffer.concat(parts).toString("utf8") || "{}");
    return typeof parsed === "object" && parsed !== null && !Array.isArray(parsed)
      ? (parsed as Readonly<Record<string, unknown>>)
      : null;
  } catch {
    return null;
  }
};

const json = (response: ServerResponse, status: number, value: unknown): void => {
  const body = Buffer.from(JSON.stringify(value));
  response.writeHead(status, {
    "Content-Type": "application/json",
    "Content-Length": body.byteLength,
    "Cache-Control": "no-store",
  });
  response.end(body);
};

const word = (value: unknown): string => (typeof value === "string" ? value : "");

const BODIES: Readonly<Record<string, readonly [ReadonlyArray<string>, ReadonlyArray<string>]>> = {
  session: [["bootstrap"], []],
  preferences: [["theme", "csrf"], []],
  answer: [["rev", "offerHash", "pick", "note", "requestKey", "csrf"], []],
  rank: [["captainRank", "requestKey", "csrf"], []],
  "fetch-proof": [["proofSha256", "requestKey", "csrf"], []],
  fence: [["csrf"], []],
  credentials: [["kind", "label", "csrf"], ["seatId", "machineUid", "pushTier"]],
  revoke: [["csrf"], []],
  send: [["text", "clientId", "csrf"], ["quote", "attachments", "forwardedFrom"]],
  forward: [["fromSeatId", "messageId", "clientId", "csrf"], []],
};

const CARD_ANSWER =
  /^\/captain\/cards\/((?:fleet:[0-9a-f-]{36}:[0-9]{1,9}|seat:[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}):[A-Za-z0-9._-]{1,80})\/answer$/;
const ASK_ACTION = /^\/captain\/asks\/([0-9a-f-]{36}:[0-9]{1,9}:[a-z0-9][a-z0-9_-]{0,28})\/(rank|fetch-proof)$/;
const MACHINE_FENCE = /^\/captain\/api\/machines\/([A-Za-z0-9][A-Za-z0-9._-]{0,63})\/fence$/;
const CREDENTIALS_PATH = "/captain/api/credentials";
const CREDENTIAL_REVOKE = /^\/captain\/api\/credentials\/([0-9a-f]{16})\/revoke$/;

const mintRequest = (body: Readonly<Record<string, unknown>>): MintRequest | null => {
  const label = word(body.label);
  if (body.kind === "machine") {
    return body.seatId === undefined && typeof body.machineUid === "string"
      ? { kind: "machine", label, machineUid: body.machineUid }
      : null;
  }
  const pushTier = PUSH_TIERS.find((tier) => tier === (body.pushTier ?? "B"));
  if (body.kind !== "commander" && body.kind !== "plain") return null;
  if (body.machineUid !== undefined || typeof body.seatId !== "string" || pushTier === undefined) return null;
  return { kind: body.kind, label, seatId: body.seatId, pushTier };
};

const shaped = (name: string, body: Readonly<Record<string, unknown>>): boolean => {
  const [required, optional] = BODIES[name] ?? [[], []];
  const keys = Object.keys(body);
  return required.every((key) => keys.includes(key)) && keys.every((key) => required.includes(key) || optional.includes(key));
};

const sendMedia = (request: IncomingMessage, response: ServerResponse, blob: Blob, download: boolean): void => {
  const total = blob.bytes.byteLength;
  const headers: Record<string, string | number> = {
    "Content-Type": blob.mime,
    "X-Content-Type-Options": "nosniff",
    "Accept-Ranges": "bytes",
    "Cache-Control": "private, max-age=31536000, immutable",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": PROOF_POLICY,
  };
  if (download) headers["Content-Disposition"] = "attachment";
  const range = /^bytes=(\d*)-(\d*)$/.exec(word(request.headers.range));
  if (range === null) {
    response.writeHead(200, { ...headers, "Content-Length": total });
    response.end(blob.bytes);
    return;
  }
  const from = range[1] === "" ? Math.max(0, total - Number(range[2])) : Number(range[1]);
  const to = range[1] === "" || range[2] === "" ? total - 1 : Math.min(total - 1, Number(range[2]));
  if (from > to || from >= total) {
    response.writeHead(416, { "Content-Range": `bytes */${total}` });
    response.end();
    return;
  }
  response.writeHead(206, {
    ...headers,
    "Content-Range": `bytes ${from}-${to}/${total}`,
    "Content-Length": to - from + 1,
  });
  response.end(blob.bytes.subarray(from, to + 1));
};

export const createStandin = (options: StandinOptions): Server => {
  const media = new Map(loadMedia(options.mediaDir));
  const dist = options.dist === null ? null : resolve(options.dist);
  const sinks = new Set<(name: string, data: unknown) => void>();
  let world = options.makeWorld();
  let eventId = 0;
  let pending: { chats: boolean; cards: boolean } | null = null;

  const tell = (name: string, data: unknown): void => {
    for (const sink of sinks) sink(name, data);
  };

  const refresh = (chats: boolean, cards: boolean): void => {
    if (pending !== null) {
      pending = { chats: pending.chats || chats, cards: pending.cards || cards };
      return;
    }
    pending = { chats, cards };
    queueMicrotask(() => {
      const held = pending;
      pending = null;
      if (held !== null) tell("refresh", held);
    });
  };

  const relay = (event: QdEvent): void => {
    if (event.kind === "message" || event.kind === "seat") refresh(true, false);
    if (event.kind === "card") refresh(false, true);
    if (event.kind === "machines" || event.kind === "stale") tell("fleets", {});
    if (event.kind === "preferences") tell("preferences", { theme: event.theme });
    if (event.kind === "reset") tell("reset_required", {});
  };
  let detach = world.subscribe(relay);

  const events = (request: IncomingMessage, response: ServerResponse): void => {
    response.writeHead(200, {
      "Content-Type": "text/event-stream",
      "Cache-Control": "no-store",
      "X-Accel-Buffering": "no",
    });
    response.write(": open\n\n");
    const sink = (name: string, data: unknown): void => {
      eventId += 1;
      response.write(`id: ${eventId}\nevent: ${name}\ndata: ${JSON.stringify(data)}\n\n`);
    };
    sinks.add(sink);
    const beat = setInterval(() => response.write(": keepalive\n\n"), KEEPALIVE_MS);
    request.on("close", () => {
      clearInterval(beat);
      sinks.delete(sink);
    });
  };

  const shellPolicy = (page: Buffer): string => {
    const hashes = [...page.toString("utf8").matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script\s*>/gi)]
      .filter((found) => !/(?:^|\s)src\s*=/i.test(found[1] ?? ""))
      .map((found) => `'sha256-${createHash("sha256").update(found[2] ?? "").digest("base64")}'`);
    const scripts = hashes.length === 0 ? "" : `script-src 'self' ${[...new Set(hashes)].join(" ")}; `;
    return `default-src 'self'; ${scripts}frame-ancestors 'none'; base-uri 'none'; form-action 'self'`;
  };

  const file = async (path: string, response: ServerResponse): Promise<boolean> => {
    if (dist === null) return false;
    const wanted = APP_PATH.test(path) ? "/index.html" : path;
    const full = resolve(join(dist, wanted));
    if (full !== dist && !full.startsWith(dist + sep)) return false;
    try {
      const bytes = await readFile(full);
      const page = await readFile(join(dist, "index.html"));
      response.writeHead(200, {
        "Content-Type": TYPES[extname(full)] ?? "application/octet-stream",
        "Content-Length": bytes.byteLength,
        "Cache-Control": wanted === "/index.html" ? "no-store" : "no-cache",
        "Content-Security-Policy": shellPolicy(page),
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
      });
      response.end(bytes);
      return true;
    } catch {
      return false;
    }
  };

  const seatOf = (named: string) =>
    world.chats().find((seat) => seat.seatId === named || seat.name.toLowerCase() === named.toLowerCase()) ?? null;

  const control = (name: string, body: Readonly<Record<string, unknown>>, response: ServerResponse): void => {
    const seatId = seatOf(word(body.seat))?.seatId ?? "";
    if (name === "say") {
      json(response, 200, { ok: world.say(seatId, word(body.text)) !== null });
    } else if (name === "stream") {
      const stepMs = typeof body.stepMs === "number" ? body.stepMs : 30;
      json(response, 200, { ok: world.stream(seatId, word(body.text), stepMs) !== null });
    } else if (name === "machine") {
      json(response, 200, { ok: world.setMachine(word(body.label), word(body.machineState) as MachineState) });
    } else if (name === "bump-rev") {
      json(response, 200, { ok: world.bumpRev(word(body.cardId)) !== null });
    } else if (name === "claim-twice") {
      json(response, 200, { ok: world.claimTwice(word(body.ledgerId)) });
    } else if (name === "reset") {
      detach();
      world = options.makeWorld();
      detach = world.subscribe(relay);
      tell("reset_required", {});
      json(response, 200, { ok: true });
    } else {
      json(response, 404, { error: "not_found" });
    }
  };

  const answer = (cardId: string, body: Readonly<Record<string, unknown>>, response: ServerResponse): void => {
    const requestKey = word(body.requestKey);
    const outcome = world.answer(cardId, {
      optionKey: word(body.pick),
      note: word(body.note),
      rev: typeof body.rev === "number" ? body.rev : -1,
      offerHash: word(body.offerHash),
      requestKey,
    });
    const reply = (answerState: string, detail: unknown): void =>
      json(response, 200, { requestKey, answerState, detail, csrf: CSRF });
    if (outcome === null) return json(response, 404, { error: "not_found" });
    tell("answer", { requestKey, answerState: outcome.outcome === "applied" ? "applied" : "rejected" });
    if (outcome.outcome === "applied") return reply("applied", {});
    if (outcome.outcome === "already_resolved") return reply("already_resolved", outcome.resolution ?? {});
    if (outcome.outcome === "hold_superseded") {
      return json(response, 409, { error: "hold_superseded", currentRev: outcome.currentRev });
    }
    if (outcome.outcome === "ledger_not_current") {
      return json(response, 409, { error: "ledger_not_current", ledgerState: outcome.ledgerState });
    }
    if (outcome.outcome === "read_only") return json(response, 403, { error: "read_only_decisions" });
    if (outcome.outcome === "refused") return json(response, 400, { error: "bad_request" });
    return reply("unknown", {});
  };

  const upload = async (request: IncomingMessage, response: ServerResponse): Promise<void> => {
    if (request.headers["x-csrf-token"] !== CSRF) return json(response, 403, { error: "forbidden" });
    const parts: Array<Buffer> = [];
    let size = 0;
    for await (const part of request) {
      const chunk = part as Buffer;
      size += chunk.byteLength;
      if (size > MEDIA_LIMIT) return json(response, 413, { error: "too_large" });
      parts.push(chunk);
    }
    if (size === 0) return json(response, 400, { error: "bad_request" });
    const bytes = Buffer.concat(parts);
    const head = bytes.subarray(0, 4).toString("hex");
    const mime = MAGIC.find(([magic]) => head.startsWith(magic))?.[1] ?? "application/octet-stream";
    const sha256 = createHash("sha256").update(bytes).digest("hex");
    media.set(sha256, { bytes, mime });
    return json(response, 200, { sha256, mime, size, csrf: CSRF });
  };

  const attached = (raw: unknown): ReadonlyArray<Attachment> | null => {
    const items = raw === undefined ? [] : raw;
    if (!Array.isArray(items) || items.length > ATTACHMENTS_MAX) return null;
    const kept: Array<Attachment> = [];
    for (const item of items as ReadonlyArray<Readonly<Record<string, unknown>> | null>) {
      const sha256 = word(item?.sha256);
      const name = word(item?.name);
      const blob = media.get(sha256);
      if (blob === undefined || blob.mime !== item?.mime || blob.bytes.byteLength !== item.size) return null;
      if (name === "" || name.length > 200 || /[/\\]/.test(name)) return null;
      kept.push({ kind: kindOfMime(blob.mime), sha256, name, mime: blob.mime, bytes: blob.bytes.byteLength });
    }
    return kept;
  };

  const send = (seatId: string, body: Readonly<Record<string, unknown>>, response: ServerResponse): void => {
    const raw = body.quote;
    let quote = null;
    const asked = typeof raw === "object" && raw !== null ? (raw as Readonly<Record<string, unknown>>) : {};
    const card =
      typeof asked.cardId === "string" && typeof asked.version === "number" && Object.keys(asked).length === 2
        ? { cardId: asked.cardId, version: asked.version }
        : null;
    if (raw !== undefined && card === null) {
      const source = world.find(word(asked.id));
      const quoted = word(asked.text);
      const exact = Object.keys(asked).toSorted().join() === "id,text";
      if (!exact || source === null || source.seatId !== seatId || quoted === "" || !source.text.includes(quoted)) {
        return json(response, 422, { error: "quote" });
      }
      quote = { messageId: source.id, seatId, author: "", text: quoted, start: -1, end: -1, prefix: "", suffix: "" };
    }
    const text = word(body.text);
    const attachments = attached(body.attachments);
    if (attachments === null) return json(response, 422, { error: "attachment" });
    if ((text === "" && attachments.length === 0) || !/^[A-Za-z0-9_-]{1,80}$/.test(word(body.clientId))) {
      return json(response, 400, { error: "bad_request" });
    }
    const draft = { clientId: word(body.clientId), text, quote: card === null ? quote : null, cardRef: card, attachments };
    const message = world.send(seatId, draft);
    if (message === null) return json(response, 404, { error: "not_found" });
    return json(response, 200, { ...messageToWire(message, world.find), csrf: CSRF });
  };

  const route = async (request: IncomingMessage, response: ServerResponse): Promise<void> => {
    const url = new URL(request.url ?? "/", "http://standin.invalid");
    const path = url.pathname;
    const method = request.method ?? "GET";
    const part = path.split("/").map((piece) => decodeURIComponent(piece));

    if (method === "GET") {
      if (path === "/captain/api/meta") return json(response, 200, metaToWire(world.meta(), world.fleets().machines));
      if (path === "/captain/api/preferences") {
        return json(response, 200, { preferences: { theme: world.theme() }, updatedAt: null, csrf: CSRF });
      }
      if (path === "/captain/api/chats") return json(response, 200, world.chats().map(seatToWire));
      if (path === "/captain/fleets") return json(response, 200, fleetsToWire(world.fleets()));
      if (path === "/captain/cards") return json(response, 200, seatCardsToWire(world.fleets()));
      if (path === CREDENTIALS_PATH) return json(response, 200, { credentials: world.credentials(), csrf: CSRF });
      if (path === "/captain/events") return events(request, response);
      if (path.startsWith("/captain/api/chat/") && part.length === 5) {
        const seat = world.chats().find((item) => item.seatId === part[4]);
        const messages = world.thread(part[4] ?? "");
        if (seat === undefined || messages === null) return json(response, 404, { error: "not_found" });
        const page = threadToWire(seat, messages, url.searchParams.get("before"), url.searchParams.get("after"), world.find);
        return page === null ? json(response, 400, { error: "bad_request" }) : json(response, 200, page);
      }
      if (path.startsWith("/captain/media/") && part.length === 4) {
        const blob = media.get(part[3] ?? "");
        if (blob === undefined) return json(response, 404, { error: "not_found" });
        return sendMedia(request, response, blob, url.searchParams.get("download") === "1");
      }
      if (!path.startsWith("/captain/") && !path.startsWith("/standin/") && url.search === "" && (await file(path, response))) {
        return;
      }
      return json(response, 404, { error: "not_found" });
    }

    if (method !== "POST" && method !== "PUT") return json(response, 405, { error: "method_not_allowed" });
    if (method === "POST" && path === "/captain/media") return upload(request, response);
    const kind = word(request.headers["content-type"]).split(";")[0]?.trim().toLowerCase();
    const body = kind === "application/json" ? await readBody(request) : null;
    if (body === null) return json(response, 400, { error: "bad_request" });

    if (method === "POST" && path.startsWith("/standin/") && part.length === 3) {
      return control(part[2] ?? "", body, response);
    }
    const name = path === "/captain/api/preferences" ? "preferences" : (part.at(-1) ?? "");
    if (!(name in BODIES) || !shaped(name, body)) return json(response, 400, { error: "bad_request" });
    if (method === "POST" && path === "/captain/api/session") {
      if (!/^[0-9a-f]{32}$/.test(word(body.bootstrap))) return json(response, 403, { error: "forbidden" });
      response.setHeader("Set-Cookie", "qd-standin-session=1; HttpOnly; SameSite=Strict; Path=/");
      return json(response, 200, { csrf: CSRF });
    }
    if (body.csrf !== CSRF) return json(response, 403, { error: "forbidden" });

    if (method === "PUT" && path === "/captain/api/preferences") {
      const theme = word(body.theme);
      if (theme !== "system" && theme !== "light" && theme !== "dark") return json(response, 400, { error: "bad_request" });
      world.setTheme(theme satisfies Theme);
      return json(response, 200, { preferences: { theme }, updatedAt: Math.floor(Date.now() / 1000), csrf: CSRF });
    }
    if (method !== "POST") return json(response, 405, { error: "method_not_allowed" });
    if (path.startsWith("/captain/api/chat/") && part.length === 6 && name === "send") {
      return send(part[4] ?? "", body, response);
    }
    if (path.startsWith("/captain/api/chat/") && part.length === 6 && name === "forward") {
      const message = world.forward(part[4] ?? "", {
        fromSeatId: word(body.fromSeatId),
        messageId: word(body.messageId),
        clientId: word(body.clientId),
      });
      if (message === null) return json(response, 404, { error: "not_found" });
      return json(response, 200, { ...messageToWire(message, world.find), csrf: CSRF });
    }
    const answered = CARD_ANSWER.exec(path);
    if (answered !== null) return answer(answered[1] ?? "", body, response);
    const asked = ASK_ACTION.exec(path);
    if (asked !== null && asked[2] === "rank") {
      const requestKey = word(body.requestKey);
      const captainRank = body.captainRank;
      if (typeof captainRank !== "number" || !Number.isInteger(captainRank)) {
        return json(response, 400, { error: "bad_request" });
      }
      const outcome = world.rank(asked[1] ?? "", captainRank);
      if (outcome === null) return json(response, 404, { error: "not_found" });
      if (outcome.outcome === "ledger_not_current") {
        return json(response, 409, { error: "ledger_not_current", ledgerState: outcome.ledgerState });
      }
      tell("answer", { requestKey, answerState: "applied" });
      return json(response, 200, { requestKey, answerState: "applied", detail: {}, csrf: CSRF });
    }
    if (asked !== null) {
      const requestKey = word(body.requestKey);
      const card = world.fleets().cards.find((item) => item.origin.askRef === asked[1]);
      if (card === undefined) return json(response, 404, { error: "not_found" });
      if (card.ledgerState !== "current") {
        return json(response, 409, { error: "ledger_not_current", ledgerState: card.ledgerState });
      }
      const sha256 = word(body.proofSha256);
      const fetched = world.fetchProof(card.id, sha256);
      tell("media", { sha256 });
      return json(response, 200, {
        requestKey,
        answerState: fetched ? "applied" : "rejected",
        detail: fetched ? { sha256, available: true } : { reason: "absent" },
        csrf: CSRF,
      });
    }
    const fenced = MACHINE_FENCE.exec(path);
    if (fenced !== null) {
      const machineUid = fenced[1] ?? "";
      if (!world.fence(machineUid)) return json(response, 404, { error: "not_found" });
      return json(response, 200, { machineUid, revokedCredentials: 1, csrf: CSRF });
    }
    if (path === CREDENTIALS_PATH) {
      const request = mintRequest(body);
      const made = request === null ? null : world.mint(request);
      return made === null ? json(response, 400, { error: "bad_request" }) : json(response, 200, { ...made, csrf: CSRF });
    }
    const revoked = CREDENTIAL_REVOKE.exec(path);
    if (revoked !== null) {
      const credentialId = revoked[1] ?? "";
      return json(response, 200, { credentialId, revoked: world.revoke(credentialId), csrf: CSRF });
    }
    return json(response, 404, { error: "not_found" });
  };

  return createServer((request, response) => {
    route(request, response).catch(() => {
      if (!response.headersSent) json(response, 500, { error: "standin_failed" });
      else response.end();
    });
  });
};
