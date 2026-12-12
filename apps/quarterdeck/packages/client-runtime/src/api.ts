import {
  type AnswerOutcome,
  type AnswerRequest,
  type Attachment,
  answerFromWire,
  type Card,
  type Credential,
  credentialsFromWire,
  csrfFromWire,
  type Draft,
  eventFromWire,
  type Fleets,
  fleetsFromWire,
  type ForwardRequest,
  type Message,
  type Meta,
  metaFromWire,
  type MintOutcome,
  type MintRequest,
  mintFromWire,
  type QdEvent,
  refusalFromWire,
  type RevokeOutcome,
  revokeFromWire,
  type Seat,
  seatsFromWire,
  stepUpFromWire,
  type Theme,
  threadFromWire,
  type ThreadPage,
  uploadFromWire,
} from "@quarterdeck/contracts";

export type MediaUrl = (sha256: string, realm?: string, download?: boolean) => string;

export interface QdClient {
  readonly meta: () => Promise<Meta | null>;
  readonly chats: () => Promise<ReadonlyArray<Seat>>;
  readonly thread: (seatId: string, before?: string) => Promise<ThreadPage>;
  readonly send: (seatId: string, draft: Draft) => Promise<Message>;
  readonly upload: (file: Blob, name: string) => Promise<Attachment>;
  readonly forward: (targetSeatId: string, request: ForwardRequest) => Promise<Message>;
  readonly fleets: () => Promise<Fleets>;
  readonly answer: (card: Card, request: AnswerRequest) => Promise<AnswerOutcome>;
  readonly rankAsk: (askId: string, captainRank: number, requestKey: string) => Promise<AnswerOutcome>;
  readonly fetchProof: (card: Card, sha256: string, requestKey: string) => Promise<AnswerOutcome>;
  readonly fenceMachine: (machineUid: string) => Promise<AnswerOutcome>;
  readonly listCredentials: () => Promise<ReadonlyArray<Credential>>;
  readonly mintCredential: (request: MintRequest) => Promise<MintOutcome>;
  readonly revokeCredential: (credentialId: string) => Promise<RevokeOutcome>;
  readonly putTheme: (theme: Theme) => Promise<void>;
  readonly mediaUrl: MediaUrl;
  readonly subscribe: (onEvent: (event: QdEvent) => void, onLink: (up: boolean) => void) => () => void;
}

export class SessionNeeded extends Error {
  constructor() {
    super("this browser has no Quarterdeck session");
    this.name = "SessionNeeded";
  }
}

const LOOPBACK_HOSTS: ReadonlyArray<string> = ["127.0.0.1", "localhost", "[::1]"];

export const isHostedOrigin = (place: Pick<URL, "protocol" | "hostname">): boolean =>
  place.protocol === "https:" || !LOOPBACK_HOSTS.includes(place.hostname);

export interface SseFrame {
  readonly event: string;
  readonly data: string;
  readonly id: string | null;
}

export const createSseParser = (onFrame: (frame: SseFrame) => void): ((chunk: string) => void) => {
  let held = "";
  let event = "";
  let data: Array<string> = [];
  let id: string | null = null;
  const line = (raw: string): void => {
    if (raw === "") {
      if (data.length > 0) onFrame({ event: event === "" ? "message" : event, data: data.join("\n"), id });
      event = "";
      data = [];
      return;
    }
    if (raw.startsWith(":")) return;
    const colon = raw.indexOf(":");
    const field = colon === -1 ? raw : raw.slice(0, colon);
    const rest = colon === -1 ? "" : raw.slice(colon + 1);
    const value = rest.startsWith(" ") ? rest.slice(1) : rest;
    if (field === "event") event = value;
    if (field === "data") data.push(value);
    if (field === "id") id = value;
  };
  return (chunk) => {
    held += chunk;
    let cut = held.search(/\r\n|\n|\r/);
    while (cut !== -1) {
      const wide = held.startsWith("\r\n", cut) ? 2 : 1;
      if (held.charAt(cut) === "\r" && wide === 1 && cut === held.length - 1) break;
      line(held.slice(0, cut));
      held = held.slice(cut + wide);
      cut = held.search(/\r\n|\n|\r/);
    }
  };
};

export interface HttpDeps {
  readonly fetch: (input: string, init?: RequestInit) => Promise<Response>;
  readonly online: () => boolean;
  readonly onOnline: (run: () => void) => () => void;
  readonly later: (run: () => void, ms: number) => () => void;
  readonly bootstrap: string | null;
}

export const RETRY_FIRST_MS = 500;
export const RETRY_MAX_MS = 15_000;

const META_PATH = "/captain/api/meta";
const SESSION_PATH = "/captain/api/session";
const CREDENTIALS_PATH = "/captain/api/credentials";

const seatPath = (seatId: string): string => `/captain/api/chat/${encodeURIComponent(seatId)}`;

export const seatRealm = (seatId: string): string => `seat:${seatId}`;

export const fleetRealm = (ledgerId: string): string => `fleet:${ledgerId}`;

export const mediaPath: MediaUrl = (sha256, realm, download) => {
  const named = realm === undefined ? "" : `realm=${encodeURIComponent(realm)}`;
  const saved = download === true ? "download=1" : "";
  const query = named === "" || saved === "" ? named + saved : `${named}&${saved}`;
  return `/captain/media/${sha256}${query === "" ? "" : `?${query}`}`;
};

export const encodeColonPathId = (id: string, plain = false): string => {
  const parts = id.split(":");
  const shaped = parts.length >= 3 || (plain && parts.length === 1);
  if (!shaped || parts.some((part) => part === "" || part === "." || part === ".." || /[/\\\p{Cc}]/u.test(part))) {
    throw new Error("the id cannot be put in a path");
  }
  return parts.map((part) => encodeURIComponent(part)).join(":");
};

export const quoteAsText = (quote: string, text: string): string =>
  `${quote
    .split("\n")
    .map((line) => `> ${line}`)
    .join("\n")}\n\n${text}`;

type Body = Readonly<Record<string, unknown>> | Blob;

interface Reply {
  readonly status: number;
  readonly ok: boolean;
  readonly value: unknown;
  readonly stepUp: string | null;
}

const jsonOf = async (response: Response): Promise<unknown> => {
  try {
    const value: unknown = await response.json();
    return value;
  } catch {
    return null;
  }
};

const stepUpOf = (response: Response): string | null => {
  if (response.type === "opaqueredirect") return stepUpFromWire(null);
  return response.status === 303 ? stepUpFromWire(response.headers.get("location")) : null;
};

const outcomeOf = (reply: Reply): AnswerOutcome =>
  reply.stepUp === null ? answerFromWire(reply.status, reply.value) : { outcome: "step_up_required", href: reply.stepUp };

export const createWriteQueue = (): (<T>(task: () => Promise<T>) => Promise<T>) => {
  let tail: Promise<void> = Promise.resolve();
  return (task) => {
    const reply = tail.then(task);
    tail = reply.then(
      () => undefined,
      () => undefined,
    );
    return reply;
  };
};

export const createHttpClient = (deps: HttpDeps): QdClient => {
  let csrf: string | null = null;
  let csrfSpent = false;
  let bootstrap = deps.bootstrap;
  const enqueue = createWriteQueue();

  const adopt = (value: unknown): boolean => {
    const issued = csrfFromWire(value);
    if (issued === null) return false;
    csrf = issued;
    csrfSpent = false;
    return true;
  };

  const get = (path: string): Promise<Response> =>
    deps.fetch(path, { headers: { Accept: "application/json" }, credentials: "same-origin" });

  const read = async (path: string): Promise<unknown> => {
    const response = await get(path);
    if (response.status === 401 || response.status === 403) throw new SessionNeeded();
    if (!response.ok) throw new Error(`GET ${path} answered ${response.status}`);
    const value = await jsonOf(response);
    adopt(value);
    return value;
  };

  const attempt = async (method: "POST" | "PUT", path: string, body: Body, keepalive: boolean): Promise<Reply> => {
    const used = csrf;
    const spend = (): void => {
      if (used !== null && csrf === used) csrfSpent = true;
    };
    const framed =
      body instanceof Blob
        ? { headers: { Accept: "application/json", ...(used === null ? {} : { "X-Csrf-Token": used }) }, body }
        : {
            headers: { Accept: "application/json", "Content-Type": "application/json" },
            body: JSON.stringify(used === null ? body : { ...body, csrf: used }),
          };
    const response = await deps
      .fetch(path, { method, credentials: "same-origin", redirect: "manual", keepalive, ...framed })
      .catch((error: unknown) => {
        spend();
        throw error;
      });
    const value = await jsonOf(response);
    if (!adopt(value)) spend();
    return { status: response.status, ok: response.ok, value, stepUp: stepUpOf(response) };
  };

  const exchange = async (method: "POST" | "PUT", path: string, body: Body, keepalive: boolean): Promise<Reply> => {
    if (csrfSpent || (csrf === null && path !== SESSION_PATH)) await read(META_PATH).catch(() => undefined);
    const used = csrf;
    const first = await attempt(method, path, body, keepalive);
    const refused = first.status === 401 || (first.status === 403 && refusalFromWire(first.value) === "forbidden");
    if (!refused || used === null) return first;
    if (csrf === used) await read(META_PATH).catch(() => undefined);
    return csrf === used ? first : attempt(method, path, body, keepalive);
  };

  const write = (method: "POST" | "PUT", path: string, body: Body, keepalive = false): Promise<Reply> =>
    enqueue(() => exchange(method, path, body, keepalive));

  const sent = (reply: Reply, seatId: string): Message => {
    const page = reply.ok ? threadFromWire({ messages: [reply.value] }, seatId) : null;
    const message = page?.messages[0];
    if (message === undefined) throw new Error(`the chat answered ${reply.status}`);
    return message;
  };

  const subscribe: QdClient["subscribe"] = (onEvent, onLink) => {
    let stopped = false;
    let wait = RETRY_FIRST_MS;
    let lastId: string | null = null;
    let abort: AbortController | null = null;
    let cancelRetry: (() => void) | null = null;

    const retry = (): void => {
      abort = null;
      if (stopped || cancelRetry !== null) return;
      onLink(false);
      if (!deps.online()) return;
      cancelRetry = deps.later(() => {
        cancelRetry = null;
        void open();
      }, wait);
      wait = Math.min(RETRY_MAX_MS, wait * 2);
    };

    const pump = async (control: AbortController): Promise<void> => {
      const response = await deps.fetch("/captain/events", {
        credentials: "same-origin",
        signal: control.signal,
        headers: { Accept: "text/event-stream", ...(lastId === null ? {} : { "Last-Event-ID": lastId }) },
      });
      if (!response.ok || response.body === null) throw new Error(`events answered ${response.status}`);
      wait = RETRY_FIRST_MS;
      onLink(true);
      const push = createSseParser((frame) => {
        if (frame.id !== null) lastId = frame.id;
        let data: unknown = null;
        try {
          data = JSON.parse(frame.data);
        } catch {
          return;
        }
        const event = eventFromWire(frame.event, data);
        if (event !== null) onEvent(event);
      });
      const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
      for (;;) {
        const part = await reader.read();
        if (part.done) return;
        push(part.value);
      }
    };

    const open = async (): Promise<void> => {
      if (stopped || abort !== null || !deps.online()) return;
      const control = new AbortController();
      abort = control;
      await pump(control).catch(() => undefined);
      retry();
    };

    const stopOnline = deps.onOnline(() => {
      if (deps.online()) {
        cancelRetry?.();
        cancelRetry = null;
        wait = RETRY_FIRST_MS;
        void open();
        return;
      }
      abort?.abort();
      onLink(false);
    });
    void open();

    return () => {
      stopped = true;
      stopOnline();
      cancelRetry?.();
      abort?.abort();
    };
  };

  return {
    meta: async () => {
      if (bootstrap !== null) {
        const token = bootstrap;
        bootstrap = null;
        await write("POST", SESSION_PATH, { bootstrap: token }).catch(() => null);
      }
      const response = await get(META_PATH);
      const kind = response.headers.get("content-type") ?? "";
      if (response.status === 404 || (response.ok && !kind.includes("json"))) return null;
      if (response.status === 401 || response.status === 403) throw new SessionNeeded();
      if (!response.ok) throw new Error(`meta answered ${response.status}`);
      const value = await jsonOf(response);
      adopt(value);
      const meta = metaFromWire(value);
      if (meta === null) throw new Error("meta could not be read");
      return meta;
    },
    chats: async () => seatsFromWire(await read("/captain/api/chats")),
    thread: async (seatId, before) => {
      const query = before === undefined ? "" : `?before=${encodeURIComponent(before)}`;
      const page = threadFromWire(await read(`${seatPath(seatId)}${query}`), seatId);
      if (page === null) throw new Error("the thread could not be read");
      return page;
    },
    send: async (seatId, draft) => {
      const files = draft.attachments.map((item) => ({
        sha256: item.sha256,
        mime: item.mime,
        size: item.bytes,
        name: item.name,
      }));
      const plain = { text: draft.text, clientId: draft.clientId, ...(files.length === 0 ? {} : { attachments: files }) };
      if (draft.quote === null) {
        const body = draft.cardRef === null ? plain : { ...plain, quote: draft.cardRef };
        return sent(await write("POST", `${seatPath(seatId)}/send`, body), seatId);
      }
      const quote = { id: draft.quote.messageId, text: draft.quote.text };
      const first = await write("POST", `${seatPath(seatId)}/send`, { ...plain, quote });
      if (first.status !== 422) return sent(first, seatId);
      const inline = { ...plain, text: quoteAsText(draft.quote.text, draft.text) };
      return sent(await write("POST", `${seatPath(seatId)}/send`, inline), seatId);
    },
    upload: async (file, name) => {
      const reply = await write("POST", "/captain/media", file);
      const made = reply.ok ? uploadFromWire(reply.value, name) : null;
      if (made === null) throw new Error(`the upload answered ${reply.status}`);
      return made;
    },
    forward: async (targetSeatId, request) =>
      sent(await write("POST", `${seatPath(targetSeatId)}/forward`, { ...request }), targetSeatId),
    fleets: async () => {
      const [fleets, cards] = await Promise.all([read("/captain/fleets"), read("/captain/cards")]);
      return fleetsFromWire(fleets, cards);
    },
    answer: async (card, request) =>
      outcomeOf(
        await write("POST", `/captain/cards/${encodeColonPathId(card.id, true)}/answer`, {
          rev: request.rev,
          offerHash: request.offerHash,
          pick: request.optionKey,
          note: request.note,
          requestKey: request.requestKey,
        }),
      ),
    rankAsk: async (askId, captainRank, requestKey) =>
      outcomeOf(await write("POST", `/captain/asks/${encodeColonPathId(askId)}/rank`, { captainRank, requestKey })),
    fetchProof: async (card, sha256, requestKey) => {
      const path = `/captain/asks/${encodeColonPathId(card.origin.askRef)}/fetch-proof`;
      const reply = await write("POST", path, { proofSha256: sha256, requestKey });
      const outcome = outcomeOf(reply);
      return reply.ok && outcome.outcome === "unknown" ? { outcome: "pending" } : outcome;
    },
    fenceMachine: async (machineUid) => {
      const reply = await write("POST", `/captain/api/machines/${encodeURIComponent(machineUid)}/fence`, {});
      if (reply.stepUp !== null || !reply.ok) return outcomeOf(reply);
      return { outcome: "applied" };
    },
    listCredentials: async () => credentialsFromWire(await read(CREDENTIALS_PATH)),
    mintCredential: async (request) => {
      const reply = await write("POST", CREDENTIALS_PATH, { ...request });
      return reply.stepUp === null
        ? mintFromWire(reply.status, reply.value)
        : { outcome: "step_up_required", href: reply.stepUp };
    },
    revokeCredential: async (credentialId) => {
      const reply = await write("POST", `${CREDENTIALS_PATH}/${encodeURIComponent(credentialId)}/revoke`, {});
      return reply.stepUp === null
        ? revokeFromWire(reply.status, reply.value)
        : { outcome: "step_up_required", href: reply.stepUp };
    },
    putTheme: async (theme) => {
      const reply = await write("PUT", "/captain/api/preferences", { theme }, true);
      if (!reply.ok) throw new Error(`preferences answered ${reply.status}`);
    },
    mediaUrl: mediaPath,
    subscribe,
  };
};
