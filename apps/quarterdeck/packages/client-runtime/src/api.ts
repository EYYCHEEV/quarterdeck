import {
  type AnswerOutcome,
  type AnswerRequest,
  answerFromWire,
  type Card,
  csrfFromWire,
  type Draft,
  errorFromWire,
  eventFromWire,
  type Fleets,
  fleetsFromWire,
  type ForwardRequest,
  type Message,
  type Meta,
  metaFromWire,
  type QdEvent,
  type Seat,
  seatsFromWire,
  type Theme,
  threadFromWire,
  type ThreadPage,
} from "@quarterdeck/contracts";

export interface QdClient {
  readonly meta: () => Promise<Meta | null>;
  readonly chats: () => Promise<ReadonlyArray<Seat>>;
  readonly thread: (seatId: string, before?: string) => Promise<ThreadPage>;
  readonly send: (seatId: string, draft: Draft) => Promise<Message>;
  readonly forward: (targetSeatId: string, request: ForwardRequest) => Promise<Message>;
  readonly fleets: () => Promise<Fleets>;
  readonly answer: (card: Card, request: AnswerRequest) => Promise<AnswerOutcome>;
  readonly fetchProof: (card: Card, sha256: string, requestKey: string) => Promise<boolean>;
  readonly putTheme: (theme: Theme) => Promise<void>;
  readonly mediaUrl: (sha256: string, download?: boolean) => string;
  readonly subscribe: (onEvent: (event: QdEvent) => void, onLink: (up: boolean) => void) => () => void;
}

export class SessionNeeded extends Error {
  constructor() {
    super("this browser has no Quarterdeck session");
    this.name = "SessionNeeded";
  }
}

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
  readonly now: () => number;
  readonly bootstrap: string | null;
}

export const RETRY_FIRST_MS = 500;
export const RETRY_MAX_MS = 15_000;

const seatPath = (seatId: string): string => `/captain/api/chat/${encodeURIComponent(seatId)}`;

export const quoteAsText = (quote: string, text: string): string =>
  `${quote
    .split("\n")
    .map((line) => `> ${line}`)
    .join("\n")}\n\n${text}`;

export const createHttpClient = (deps: HttpDeps): QdClient => {
  let csrf: string | null = null;
  let bootstrap = deps.bootstrap;

  const parsed = async (response: Response): Promise<unknown> => {
    try {
      const value: unknown = await response.json();
      csrf = csrfFromWire(value) ?? csrf;
      return value;
    } catch {
      return null;
    }
  };

  const get = (path: string): Promise<Response> =>
    deps.fetch(path, { headers: { Accept: "application/json" }, credentials: "same-origin" });

  const read = async (path: string): Promise<unknown> => {
    const response = await get(path);
    if (response.status === 401) throw new SessionNeeded();
    if (!response.ok) throw new Error(`GET ${path} answered ${response.status}`);
    return parsed(response);
  };

  const write = (method: "POST" | "PUT", path: string, body: Readonly<Record<string, unknown>>, keepalive = false) =>
    deps.fetch(path, {
      method,
      credentials: "same-origin",
      keepalive,
      headers: { Accept: "application/json", "Content-Type": "application/json" },
      body: JSON.stringify(csrf === null ? body : { ...body, csrf }),
    });

  const sent = async (response: Response, seatId: string): Promise<Message> => {
    const value = await parsed(response);
    const page = response.ok ? threadFromWire({ messages: [value] }, seatId) : null;
    const message = page?.messages[0];
    if (message === undefined) throw new Error(`the chat answered ${response.status}`);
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
        await write("POST", "/captain/api/session", { bootstrap: token }).then(parsed, () => null);
      }
      const response = await get("/captain/api/meta");
      const kind = response.headers.get("content-type") ?? "";
      if (response.status === 404 || (response.ok && !kind.includes("json"))) return null;
      if (response.status === 401 || response.status === 403) throw new SessionNeeded();
      if (!response.ok) throw new Error(`meta answered ${response.status}`);
      const meta = metaFromWire(await parsed(response));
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
      const plain = { text: draft.text, clientId: draft.clientId };
      if (draft.quote === null) {
        const body = draft.cardRef === null ? plain : { ...plain, quote: draft.cardRef };
        return sent(await write("POST", `${seatPath(seatId)}/send`, body), seatId);
      }
      const quote = { id: draft.quote.messageId, text: draft.quote.text };
      const first = await write("POST", `${seatPath(seatId)}/send`, { ...plain, quote });
      if (first.status !== 422) return sent(first, seatId);
      await parsed(first);
      const inline = { ...plain, text: quoteAsText(draft.quote.text, draft.text) };
      return sent(await write("POST", `${seatPath(seatId)}/send`, inline), seatId);
    },
    forward: async (targetSeatId, request) =>
      sent(await write("POST", `${seatPath(targetSeatId)}/forward`, { ...request }), targetSeatId),
    fleets: async () => {
      const [fleets, cards] = await Promise.all([read("/captain/fleets"), read("/captain/cards")]);
      return fleetsFromWire(fleets, cards, new Date(deps.now()).toISOString());
    },
    answer: async (card, request) => {
      const response = await write("POST", `/captain/cards/${encodeURIComponent(card.id)}/answer`, {
        rev: request.rev,
        offerHash: request.offerHash,
        pick: request.optionKey,
        note: request.note,
        requestKey: request.requestKey,
      });
      return answerFromWire(response.status, await parsed(response));
    },
    fetchProof: async (card, sha256, requestKey) => {
      const path = `/captain/asks/${encodeURIComponent(card.origin.askRef)}/fetch-proof`;
      const response = await write("POST", path, { proofSha256: sha256, requestKey });
      const value = await parsed(response);
      return response.ok && errorFromWire(value) === "" && answerFromWire(response.status, value).outcome === "applied";
    },
    putTheme: async (theme) => {
      const response = await write("PUT", "/captain/api/preferences", { theme }, true);
      await parsed(response);
      if (!response.ok) throw new Error(`preferences answered ${response.status}`);
    },
    mediaUrl: (sha256, download) => `/captain/media/${sha256}${download === true ? "?download=1" : ""}`,
    subscribe,
  };
};
