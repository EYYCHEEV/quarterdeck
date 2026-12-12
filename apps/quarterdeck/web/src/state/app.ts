import {
  type DeckEvent,
  type DeckState,
  EMPTY_SELECTION,
  extendBy,
  formatForCopy,
  holdRefusal,
  inOrder,
  ledgerWords,
  lookOf,
  fitQuote,
  mergeMessage,
  parseMarkdown,
  parseTheme,
  plainText,
  type QdClient,
  quoteAsText,
  rangeTo,
  rankRefusal,
  reduceDeck,
  restingDeck,
  rowKeyOf,
  selectAll,
  type Selection,
  SessionNeeded,
  sortAsks,
  sortCards,
  stamp,
  THEME_COLORS,
  THEME_KEY,
  toggleKey,
} from "@quarterdeck/client-runtime";
import type {
  AnswerOutcome,
  Ask,
  Attachment,
  Card,
  Credential,
  Machine,
  Message,
  Meta,
  MintOutcome,
  MintRequest,
  ProjectSummary,
  ProofItem,
  QdEvent,
  QueueEntry,
  Quote,
  RevokeOutcome,
  Seat,
  Theme,
} from "@quarterdeck/contracts";
import * as Atom from "effect/reactivity/Atom";
import * as AtomRegistry from "effect/reactivity/AtomRegistry";
import { createStore, type StoreApi } from "zustand/vanilla";

import { createDraftStore, deviceStorage, type DraftStore } from "../stores/draftStore.ts";

export type Layout = "desk" | "tablet" | "phone";

export type Overlay =
  | { readonly t: "palette" }
  | { readonly t: "help" }
  | { readonly t: "drawer" }
  | { readonly t: "sheet"; readonly key: string }
  | { readonly t: "menu"; readonly key: string; readonly left: number; readonly top: number; readonly bottom: number }
  | { readonly t: "forward"; readonly seatId: string; readonly keys: ReadonlyArray<string> }
  | { readonly t: "lightbox"; readonly src: string; readonly alt: string }
  | { readonly t: "proof"; readonly src: string; readonly title: string };

export interface ThreadState {
  readonly keys: ReadonlyArray<string>;
  readonly loaded: boolean;
  readonly failed: boolean;
  readonly older: boolean;
}

export interface Pill {
  readonly count: number;
  readonly from: string | null;
  readonly away: boolean;
}

export interface Toast {
  readonly text: string;
  readonly href: string | null;
  readonly link: string;
  readonly nonce: number;
}

export interface Jump {
  readonly seatId: string;
  readonly messageId: string;
  readonly quote: Quote | null;
  readonly nonce: number;
}

export interface Offer {
  readonly quote: Quote;
  readonly left: number;
  readonly top: number;
}

export interface Deck {
  readonly cardId: string;
  readonly state: DeckState;
  readonly busy: boolean;
  readonly notice: string | null;
  readonly stepUp: string | null;
  readonly receipt: boolean;
}

export interface Notice {
  readonly text: string;
  readonly stepUp: string | null;
}

export interface Minted {
  readonly token: string;
}

export interface Revoked {
  readonly revoked: boolean;
}

export interface Find {
  readonly open: boolean;
  readonly query: string;
  readonly at: number;
}

export interface AppState {
  readonly status: "loading" | "ready" | "unreachable" | "locked";
  readonly meta: Meta | null;
  readonly machines: ReadonlyArray<Machine>;
  readonly ledgerSince: Readonly<Record<string, string>>;
  readonly checkedAt: string;
  readonly linkDownSince: string | null;
  readonly seats: ReadonlyArray<Seat>;
  readonly unread: Readonly<Record<string, number>>;
  readonly threads: Readonly<Record<string, ThreadState>>;
  readonly cards: ReadonlyArray<Card>;
  readonly asks: ReadonlyArray<Ask>;
  readonly projects: ReadonlyArray<ProjectSummary>;
  readonly queue: ReadonlyArray<QueueEntry>;
  readonly theme: Theme;
  readonly layout: Layout;
  readonly railed: boolean;
  readonly overlay: Overlay | null;
  readonly toast: Toast | null;
  readonly openSeat: string | null;
  readonly selection: Selection;
  readonly selecting: boolean;
  readonly focusKey: string | null;
  readonly selectText: string | null;
  readonly quotes: Readonly<Record<string, ReadonlyArray<Quote>>>;
  readonly attachments: Readonly<Record<string, ReadonlyArray<Attachment>>>;
  readonly pill: Pill;
  readonly offer: Offer | null;
  readonly find: Find;
  readonly jump: Jump | null;
  readonly landed: string | null;
  readonly deck: Deck | null;
  readonly viewedRev: Readonly<Record<string, number>>;
}

export const messageAtom = Atom.family((key: string) => {
  void key;
  return Atom.keepAlive(Atom.make<Message | null>(null));
});

const VIEWED_KEY = "quarterdeck.viewed.v1";
const SEEN_KEY = "quarterdeck.seen.v1";
const NO_PILL: Pill = { count: 0, from: null, away: false };
const NO_FIND: Find = { open: false, query: "", at: 0 };
const TOAST_MS = 4000;
const ATTACHMENTS_MAX = 8;
const ATTACHMENT_NAME_CHARS = 200;
const LAND_MS = 2600;
const UNKNOWN: AnswerOutcome = { outcome: "unknown" };
const NOT_MINTED: MintOutcome = { outcome: "unknown" };
const NOT_REVOKED: RevokeOutcome = { outcome: "unknown" };

const noticeOf = (outcome: AnswerOutcome, place: string): Notice | null => {
  switch (outcome.outcome) {
    case "applied":
    case "already_resolved":
      return null;
    case "pending":
      return { text: `Sent. ${place} has not confirmed it yet.`, stepUp: null };
    case "step_up_required":
      return { text: "A fresh sign-in is needed first. Nothing was sent.", stepUp: outcome.href };
    case "ledger_not_current":
      return { text: `${place} ${ledgerWords(outcome.ledgerState ?? "syncing")}. Nothing was sent.`, stepUp: null };
    case "read_only":
      return { text: "This server is read-only here. Nothing was sent.", stepUp: null };
    case "hold_superseded":
    case "key_conflict":
    case "refused":
      return { text: "The ledger refused it. Nothing was changed.", stepUp: null };
    case "unknown":
      return { text: "Outcome unknown. Check here again before retrying.", stepUp: null };
  }
};

const readRecord = <T>(key: string, keep: (value: unknown) => value is T): Record<string, T> => {
  try {
    const parsed: unknown = JSON.parse(window.localStorage.getItem(key) ?? "{}");
    if (typeof parsed !== "object" || parsed === null) return {};
    return Object.fromEntries(Object.entries(parsed).filter((entry): entry is [string, T] => keep(entry[1])));
  } catch {
    return {};
  }
};

const writeRecord = (key: string, value: Readonly<Record<string, unknown>>): void => {
  try {
    window.localStorage.setItem(key, JSON.stringify(value));
  } catch {
    return;
  }
};

const isNumber = (value: unknown): value is number => typeof value === "number";
const isString = (value: unknown): value is string => typeof value === "string";

export const newId = (): string =>
  typeof crypto.randomUUID === "function"
    ? crypto.randomUUID()
    : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`;

const layoutNow = (): Layout => {
  if (window.matchMedia("(min-width: 1300px)").matches) return "desk";
  return window.matchMedia("(min-width: 700px)").matches ? "tablet" : "phone";
};

export const applyTheme = (theme: Theme): void => {
  const look = lookOf(theme, window.matchMedia("(prefers-color-scheme: light)").matches);
  document.documentElement.dataset.look = look;
  document.querySelector('meta[name="theme-color"]')?.setAttribute("content", THEME_COLORS[look]);
};

export const copyText = async (text: string): Promise<boolean> => {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const box = document.createElement("textarea");
    box.value = text;
    box.setAttribute("readonly", "");
    box.style.position = "fixed";
    box.style.opacity = "0";
    document.body.append(box);
    box.select();
    const copied = document.execCommand("copy");
    box.remove();
    return copied;
  }
};

export interface AppOptions {
  readonly client: QdClient;
  readonly example: () => QdClient;
  readonly onMeta: () => void;
  readonly eager: boolean;
  readonly hosted: boolean;
}

export interface App {
  readonly store: StoreApi<AppState>;
  readonly registry: AtomRegistry.AtomRegistry;
  readonly drafts: DraftStore;
  readonly hosted: boolean;
  readonly boot: () => Promise<void>;
  readonly dispose: () => void;
  readonly mediaUrl: (sha256: string, realm?: string, download?: boolean) => string;
  readonly message: (key: string) => Message | null;
  readonly keyOfId: (messageId: string) => string | null;
  readonly seatName: (seatId: string) => string;
  readonly openThread: (seatId: string | null) => void;
  readonly send: (seatId: string, text: string) => boolean;
  readonly retry: (key: string) => void;
  readonly loadOlder: (seatId: string) => Promise<void>;
  readonly forward: (targetSeatId: string, note: string) => Promise<boolean>;
  readonly refusalFor: (card: Card) => string | null;
  readonly heardAtOf: (card: Card) => string | null;
  readonly setTheme: (theme: Theme) => void;
  readonly setOverlay: (overlay: Overlay | null) => void;
  readonly toggleRail: () => void;
  readonly say: (text: string, href?: string, link?: string) => void;
  readonly dismissToast: () => void;
  readonly addQuotes: (seatId: string, quotes: ReadonlyArray<Quote>) => void;
  readonly dropQuote: (seatId: string, index: number) => void;
  readonly attach: (seatId: string, file: File) => Promise<void>;
  readonly dropAttachment: (seatId: string, index: number) => void;
  readonly toggleSelect: (key: string, range: boolean) => void;
  readonly extendSelect: (step: 1 | -1) => void;
  readonly selectEvery: () => void;
  readonly clearSelection: () => void;
  readonly selectedKeys: () => ReadonlyArray<string>;
  readonly copyKeys: (keys: ReadonlyArray<string>) => Promise<void>;
  readonly setFocus: (key: string | null) => void;
  readonly stepFocus: (step: 1 | -1) => void;
  readonly setPill: (pill: Pill) => void;
  readonly setOffer: (offer: Offer | null) => void;
  readonly setFind: (find: Partial<Find>) => void;
  readonly jumpTo: (seatId: string, messageId: string, quote: Quote | null) => void;
  readonly land: (key: string | null) => void;
  readonly setSelectText: (key: string | null) => void;
  readonly deckFor: (card: Card) => Deck;
  readonly deckEvent: (card: Card, event: DeckEvent) => void;
  readonly toggleReceipt: (card: Card) => void;
  readonly markViewed: (card: Card) => void;
  readonly fetchProof: (card: Card, proof: ProofItem) => Promise<"fetched" | "pending" | "failed">;
  readonly rankRefusalFor: (ask: Ask) => string | null;
  readonly rankAsk: (ask: Ask, captainRank: number) => Promise<Notice | null>;
  readonly fenceMachine: (machine: Machine) => Promise<Notice | null>;
  readonly listCredentials: () => Promise<ReadonlyArray<Credential> | null>;
  readonly mintCredential: (request: MintRequest) => Promise<Minted | Notice>;
  readonly revokeCredential: (credential: Credential) => Promise<Revoked | Notice>;
}

export const createApp = (options: AppOptions): App => {
  let client = options.client;
  let unsubscribe: (() => void) | null = null;
  let toastTimer: ReturnType<typeof setTimeout> | undefined;
  let landTimer: ReturnType<typeof setTimeout> | undefined;
  let nonce = 0;
  let watching = false;
  let fleetsLoad: Promise<void> | null = null;
  let fleetsAgain = false;
  const registry = AtomRegistry.make();
  const drafts = createDraftStore(deviceStorage);
  const keysById = new Map<string, string>();
  const known = new Map<string, Set<string>>();
  const outbox: Array<{ readonly seatId: string; readonly key: string }> = [];
  const seen = readRecord(SEEN_KEY, isString);
  const revs = new Map<string, number>();
  const paging = new Set<string>();
  const stops: Array<() => void> = [];

  const store = createStore<AppState>(() => ({
    status: "loading",
    meta: null,
    machines: [],
    ledgerSince: {},
    checkedAt: new Date().toISOString(),
    linkDownSince: window.navigator.onLine ? null : new Date().toISOString(),
    seats: [],
    unread: {},
    threads: {},
    cards: [],
    asks: [],
    projects: [],
    queue: [],
    theme: parseTheme(window.localStorage.getItem(THEME_KEY)) ?? "system",
    layout: layoutNow(),
    railed: layoutNow() !== "phone",
    overlay: null,
    toast: null,
    openSeat: null,
    selection: EMPTY_SELECTION,
    selecting: false,
    focusKey: null,
    selectText: null,
    quotes: {},
    attachments: {},
    pill: NO_PILL,
    offer: null,
    find: NO_FIND,
    jump: null,
    landed: null,
    deck: null,
    viewedRev: readRecord(VIEWED_KEY, isNumber),
  }));
  const get = store.getState;
  const set = store.setState;

  const message = (key: string): Message | null => registry.get(messageAtom(key));

  const say: App["say"] = (text, href, link) => {
    nonce += 1;
    set({ toast: { text, href: href ?? null, link: link ?? "", nonce } });
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => set({ toast: null }), TOAST_MS);
  };

  const keep = (incoming: Message): string => {
    const key = rowKeyOf(incoming);
    const held = message(key);
    const merged = mergeMessage(held ?? undefined, incoming);
    if (merged !== held) registry.set(messageAtom(key), merged);
    keysById.set(merged.id, key);
    return key;
  };

  const append = (seatId: string, keys: ReadonlyArray<string>): void => {
    const have = known.get(seatId) ?? new Set<string>();
    known.set(seatId, have);
    const added = keys.filter((key) => !have.has(key));
    if (added.length === 0) return;
    for (const key of added) have.add(key);
    const thread = get().threads[seatId] ?? { keys: [], loaded: false, failed: false, older: false };
    set({ threads: { ...get().threads, [seatId]: { ...thread, keys: [...thread.keys, ...added] } } });
  };

  const markSeen = (seatId: string): void => {
    const last = get().seats.find((seat) => seat.seatId === seatId)?.lastId;
    if (typeof last === "string" && seen[seatId] !== last) {
      seen[seatId] = last;
      writeRecord(SEEN_KEY, seen);
    }
    if ((get().unread[seatId] ?? 0) !== 0) set({ unread: { ...get().unread, [seatId]: 0 } });
  };

  const putSeat = (seat: Seat): void => {
    const seats = get().seats;
    const at = seats.findIndex((item) => item.seatId === seat.seatId);
    set({ seats: at === -1 ? [...seats, seat] : seats.map((item, index) => (index === at ? seat : item)) });
    if (get().openSeat === seat.seatId) markSeen(seat.seatId);
  };

  const settleDeck = (cards: ReadonlyArray<Card>): void => {
    const deck = get().deck;
    const card = deck === null ? undefined : cards.find((item) => item.id === deck.cardId);
    if (deck === null || card === undefined) return;
    const state = reduceDeck(deck.state, { t: "rev", rev: card.rev }).state;
    const closed = card.answerState !== "open";
    if (state === deck.state && !(closed && deck.notice !== null)) return;
    set({ deck: { ...deck, state, notice: closed ? null : deck.notice, stepUp: closed ? null : deck.stepUp } });
  };

  const noteLedgers = (before: ReadonlyArray<Card>, cards: ReadonlyArray<Card>): void => {
    const held = get().ledgerSince;
    const wasCurrent = new Set(
      watching ? before.filter((card) => card.ledgerState === "current").map((card) => card.id) : [],
    );
    const next: Record<string, string> = {};
    for (const card of cards) {
      if (card.ledgerState === "current") continue;
      const since = held[card.id] ?? (wasCurrent.has(card.id) ? new Date().toISOString() : undefined);
      if (since !== undefined) next[card.id] = since;
    }
    const same = Object.keys(next).length === Object.keys(held).length && Object.keys(next).every((id) => id in held);
    if (!same) set({ ledgerSince: next });
  };

  const putCard = (card: Card): void => {
    const cards = get().cards;
    const present = cards.some((item) => item.id === card.id);
    const next = sortCards(present ? cards.map((item) => (item.id === card.id ? card : item)) : [...cards, card]);
    set({ cards: next });
    noteLedgers(cards, next);
    settleDeck(next);
  };

  const loadThread = async (seatId: string): Promise<void> => {
    try {
      const page = await client.thread(seatId);
      const keys = page.messages.map(keep);
      const have = known.get(seatId) ?? new Set<string>();
      known.set(seatId, have);
      for (const key of keys) have.add(key);
      const thread = get().threads[seatId];
      const held = thread?.keys ?? [];
      const fresh = new Set(keys);
      const first = keys[0];
      const joint = first === undefined ? -1 : held.indexOf(first);
      const before = joint === -1 ? [] : held.slice(0, joint);
      const after = held.filter((key) => !fresh.has(key) && message(key)?.sentAt === null);
      const older = joint === -1 || thread === undefined || !thread.loaded ? page.older : thread.older;
      set({
        threads: { ...get().threads, [seatId]: { keys: [...before, ...keys, ...after], loaded: true, failed: false, older } },
      });
    } catch {
      const thread = get().threads[seatId];
      set({
        threads: {
          ...get().threads,
          [seatId]: { keys: thread?.keys ?? [], loaded: false, failed: true, older: thread?.older ?? false },
        },
      });
    }
  };

  const loadOlder = async (seatId: string): Promise<void> => {
    const thread = get().threads[seatId];
    const first = thread?.keys.map(message).find((item) => item !== null && item.sentAt !== null);
    if (thread === undefined || !thread.older || first === undefined || first === null || paging.has(seatId)) return;
    paging.add(seatId);
    try {
      const page = await client.thread(seatId, first.id);
      const have = known.get(seatId) ?? new Set<string>();
      known.set(seatId, have);
      const keys = page.messages.map(keep).filter((key) => !have.has(key));
      for (const key of keys) have.add(key);
      const held = get().threads[seatId] ?? thread;
      set({ threads: { ...get().threads, [seatId]: { ...held, keys: [...keys, ...held.keys], older: page.older } } });
    } catch {
      say("Older messages could not be loaded.");
    } finally {
      paging.delete(seatId);
    }
  };

  const loadSeats = async (): Promise<void> => {
    const seats = await client.chats();
    const open = get().openSeat;
    const unread = Object.fromEntries(
      seats.map((seat) => [
        seat.seatId,
        seat.seatId === open || seat.lastId === null || seen[seat.seatId] === seat.lastId
          ? 0
          : Math.max(get().unread[seat.seatId] ?? 0, seat.unread ? 1 : 0),
      ]),
    );
    set({ seats, unread });
    if (open !== null) markSeen(open);
    for (const seat of seats) {
      const held = revs.get(seat.seatId);
      revs.set(seat.seatId, seat.rev);
      if (held !== undefined && held !== seat.rev && seat.seatId !== open && get().threads[seat.seatId]?.loaded === true) {
        void loadThread(seat.seatId);
      }
    }
  };

  const takeFleets = async (): Promise<void> => {
    do {
      fleetsAgain = false;
      const fleets = await client.fleets();
      const before = get().cards;
      const cards = sortCards(fleets.cards);
      set({
        cards,
        asks: sortAsks(fleets.asks),
        projects: fleets.projects,
        queue: fleets.queue,
        machines: fleets.machines,
        checkedAt: new Date().toISOString(),
      });
      noteLedgers(before, cards);
      settleDeck(cards);
      watching = get().linkDownSince === null;
    } while (fleetsAgain);
  };

  const loadFleets = (): Promise<void> => {
    if (fleetsLoad !== null) {
      fleetsAgain = true;
      return fleetsLoad;
    }
    fleetsLoad = takeFleets().finally(() => {
      fleetsLoad = null;
    });
    return fleetsLoad;
  };

  const adoptTheme = (theme: Theme): void => {
    if (get().theme !== theme) set({ theme });
    try {
      window.localStorage.setItem(THEME_KEY, theme);
    } catch {
      applyTheme(theme);
      return;
    }
    applyTheme(theme);
  };

  const deliver = async (seatId: string, key: string): Promise<void> => {
    const queued = message(key);
    if (queued === null || queued.clientId === null) return;
    if (get().linkDownSince !== null) {
      if (!outbox.some((item) => item.key === key)) outbox.push({ seatId, key });
      return;
    }
    try {
      keep(
        await client.send(seatId, {
          clientId: queued.clientId,
          text: queued.text,
          quote: queued.quotes[0] ?? null,
          cardRef: queued.cardRef,
          attachments: queued.attachments,
        }),
      );
    } catch {
      if (get().linkDownSince !== null || !window.navigator.onLine) {
        if (!outbox.some((item) => item.key === key)) outbox.push({ seatId, key });
        return;
      }
      const held = message(key);
      if (held !== null && held.sentAt === null) registry.set(messageAtom(key), { ...held, failed: true });
    }
  };

  const flush = (): void => {
    for (const item of outbox.splice(0)) void deliver(item.seatId, item.key);
  };

  const onEvent = (event: QdEvent): void => {
    switch (event.kind) {
      case "message": {
        const key = keep(event.message);
        const seatId = event.message.seatId;
        const fresh = !(known.get(seatId)?.has(key) ?? false);
        if (get().threads[seatId] !== undefined) append(seatId, [key]);
        if (fresh && event.message.sender === "seat" && get().openSeat !== seatId) {
          set({ unread: { ...get().unread, [seatId]: (get().unread[seatId] ?? 0) + 1 } });
        }
        return;
      }
      case "seat":
        putSeat(event.seat);
        return;
      case "card":
        putCard(event.card);
        return;
      case "machines":
        set({ machines: event.machines });
        return;
      case "preferences":
        adoptTheme(event.theme);
        return;
      case "reset":
        void refresh().catch(() => undefined);
        return;
      case "stale": {
        const open = get().openSeat;
        if (event.chats) void loadSeats().catch(() => undefined);
        if (event.threads && open !== null && get().threads[open] !== undefined) void loadThread(open);
        if (event.fleets) void loadFleets().catch(() => undefined);
      }
    }
  };

  const refresh = async (): Promise<void> => {
    await Promise.all([
      loadSeats(),
      loadFleets(),
      ...Object.keys(get().threads).map((seatId) => loadThread(seatId)),
    ]);
  };

  const onLink = (up: boolean): void => {
    const down = get().linkDownSince !== null;
    if (up && down) {
      set({ linkDownSince: null });
      flush();
      void refresh().catch(() => undefined);
    }
    if (!up) watching = false;
    if (!up && !down) set({ linkDownSince: new Date().toISOString() });
  };

  const boot = async (): Promise<void> => {
    const early = options.eager
      ? loadSeats().then(
          () => true,
          () => false,
        )
      : Promise.resolve(false);
    try {
      let meta = await client.meta();
      const hosted = meta !== null;
      if (meta === null) {
        client = options.example();
        meta = await client.meta();
      }
      if (meta === null) throw new Error("no meta");
      set({ meta, machines: meta.machines });
      const stored = parseTheme(window.localStorage.getItem(THEME_KEY));
      if (meta.theme !== null && meta.theme !== stored) adoptTheme(meta.theme);
      options.onMeta();
      await Promise.all([early.then((had) => (had && hosted ? undefined : loadSeats())), loadFleets()]);
      set({ status: "ready" });
      unsubscribe = client.subscribe(onEvent, onLink);
      for (const seat of get().seats.slice(0, 4)) {
        if (get().threads[seat.seatId] === undefined) void loadThread(seat.seatId);
      }
    } catch (error) {
      set({ status: error instanceof SessionNeeded ? "locked" : "unreachable" });
      options.onMeta();
    }
  };

  const onLayout = (): void => {
    const layout = layoutNow();
    if (layout !== get().layout) {
      set({ layout, railed: layout !== "phone", overlay: get().overlay?.t === "drawer" ? null : get().overlay });
    }
  };
  const onStorage = (event: StorageEvent): void => {
    const theme = event.key === THEME_KEY ? parseTheme(event.newValue) : null;
    if (theme !== null) adoptTheme(theme);
  };
  const onScheme = (): void => applyTheme(get().theme);
  const onOffline = (): void => onLink(false);
  for (const query of ["(min-width: 1300px)", "(min-width: 700px)"]) {
    const list = window.matchMedia(query);
    list.addEventListener("change", onLayout);
    stops.push(() => list.removeEventListener("change", onLayout));
  }
  const scheme = window.matchMedia("(prefers-color-scheme: light)");
  scheme.addEventListener("change", onScheme);
  window.addEventListener("storage", onStorage);
  window.addEventListener("offline", onOffline);
  stops.push(
    () => scheme.removeEventListener("change", onScheme),
    () => window.removeEventListener("storage", onStorage),
    () => window.removeEventListener("offline", onOffline),
  );
  applyTheme(get().theme);

  const order = (): ReadonlyArray<string> => {
    const seatId = get().openSeat;
    return seatId === null ? [] : (get().threads[seatId]?.keys ?? []);
  };

  const deckFor = (card: Card): Deck => {
    const deck = get().deck;
    return deck !== null && deck.cardId === card.id
      ? deck
      : { cardId: card.id, state: restingDeck(card.rev), busy: false, notice: null, stepUp: null, receipt: false };
  };

  const heardAtOf = (card: Card): string | null =>
    get().machines.find((machine) => machine.machineUid === card.origin.machineUid)?.heardAt ?? null;

  const refusalFor = (card: Card): string | null =>
    holdRefusal(
      card,
      get().meta?.oneWayPolicy ?? null,
      { since: get().ledgerSince[card.id] ?? null, heardAt: heardAtOf(card), checkedAt: get().checkedAt },
      get().linkDownSince,
    );

  const submit = async (card: Card, optionKey: string): Promise<void> => {
    const base = deckFor(card);
    set({ deck: { ...base, busy: true, notice: null, stepUp: null } });
    const draftId = `card:${card.id}`;
    const outcome = await client
      .answer(card, {
        optionKey,
        note: drafts.state.getState().drafts.get(draftId) ?? "",
        rev: card.rev,
        offerHash: card.offerHash,
        requestKey: newId(),
      })
      .catch(() => UNKNOWN);
    const rest = { cardId: card.id, state: restingDeck(card.rev), busy: false, receipt: false };
    const settle = (notice: string | null, stepUp: string | null = null): void => {
      set({ deck: { ...rest, notice, stepUp } });
      void loadFleets().catch(() => undefined);
    };
    switch (outcome.outcome) {
      case "applied":
        drafts.setDraft(draftId, "");
        putCard({
          ...card,
          answerState: "applied",
          resolution: { by: "web", option: optionKey, at: new Date().toISOString() },
          lastAttempt: null,
        });
        settle(null);
        return;
      case "already_resolved":
        putCard({ ...card, answerState: "already_resolved", resolution: outcome.resolution, lastAttempt: null });
        settle(null);
        return;
      case "hold_superseded": {
        const rev = outcome.currentRev === null ? "a newer revision" : `REV ${outcome.currentRev}`;
        settle(`This docket moved to ${rev} while you were deciding. Nothing was sent. Your note is kept.`);
        return;
      }
      case "ledger_not_current":
        settle(
          refusalFor(outcome.ledgerState === null ? card : { ...card, ledgerState: outcome.ledgerState }) ??
            `${card.origin.machineLabel} is not current. No approval sent.`,
        );
        return;
      case "read_only":
        settle("One-way holds are read-only here. Confirm at the machine. No approval sent.");
        return;
      case "refused":
        if (card.origin.kind === "seat" || outcome.state === "unverifiable") {
          settle(`The ledger answered ${outcome.state}. Nothing was applied. Your note is kept.`);
          return;
        }
        putCard({ ...card, lastAttempt: { state: outcome.state, reason: outcome.reason } });
        settle(null);
        return;
      case "pending":
        settle("Sent. The machine has not confirmed it yet. This docket updates when it does. Do not send it again.");
        return;
      case "key_conflict":
        settle("The ledger already holds a different answer under this request. Nothing was applied. Your note is kept.");
        return;
      case "step_up_required":
        settle("A fresh sign-in is needed for this decision. Nothing was sent. Your note is kept.", outcome.href);
        return;
      case "unknown":
        settle("Outcome unknown. The answer is not sent again on its own. Check the docket before retrying.");
    }
  };

  return {
    store,
    registry,
    drafts,
    hosted: options.hosted,
    boot,
    heardAtOf,
    dispose: () => {
      unsubscribe?.();
      clearTimeout(toastTimer);
      clearTimeout(landTimer);
      for (const stop of stops) stop();
      drafts.flush();
      registry.dispose();
    },
    mediaUrl: (sha256, realm, download) => client.mediaUrl(sha256, realm, download),
    message,
    keyOfId: (messageId) => keysById.get(messageId) ?? null,
    seatName: (seatId) => get().seats.find((seat) => seat.seatId === seatId)?.name ?? seatId,
    openThread: (seatId) => {
      if (get().openSeat === seatId) return;
      set({
        openSeat: seatId,
        selection: EMPTY_SELECTION,
        selecting: false,
        focusKey: null,
        selectText: null,
        pill: NO_PILL,
        offer: null,
        find: NO_FIND,
      });
      if (seatId === null) return;
      markSeen(seatId);
      if (get().threads[seatId]?.loaded !== true) void loadThread(seatId);
    },
    send: (seatId, text) => {
      const picked = get().quotes[seatId] ?? [];
      const files = get().attachments[seatId] ?? [];
      const typed = text.replace(/\s+$/, "");
      if (typed.trim() === "" && files.length === 0) return false;
      const docket = picked.find((quote) => quote.messageId.startsWith("card:"));
      const passages = picked.filter((quote) => quote !== docket);
      const first = docket === undefined ? passages[0] : undefined;
      const lead = first === undefined ? null : fitQuote(first, message(keysById.get(first.messageId) ?? "")?.text ?? null);
      const loose = lead === null ? passages : passages.slice(1);
      const quotes = lead === null ? [] : [lead];
      const body = loose.reduceRight((rest, quote) => quoteAsText(quote.text, rest), typed);
      const clientId = newId();
      const queued: Message = {
        id: `queued:${clientId}`,
        seatId,
        sender: "captain",
        text: body,
        quotes,
        cardRef: docket === undefined ? null : { cardId: docket.messageId.slice(5), version: Math.max(1, docket.start) },
        attachments: files,
        forwardedFrom: null,
        clientId,
        sentAt: null,
        deliveredAt: null,
        readAt: null,
        failed: false,
        streaming: false,
      };
      const key = keep(queued);
      append(seatId, [key]);
      if (picked.length > 0) set({ quotes: { ...get().quotes, [seatId]: [] } });
      if (files.length > 0) set({ attachments: { ...get().attachments, [seatId]: [] } });
      void deliver(seatId, key);
      return true;
    },
    retry: (key) => {
      const held = message(key);
      if (held === null || !held.failed) return;
      registry.set(messageAtom(key), { ...held, failed: false });
      void deliver(held.seatId, key);
    },
    loadOlder,
    refusalFor,
    forward: async (targetSeatId, note) => {
      const overlay = get().overlay;
      if (overlay === null || overlay.t !== "forward") return false;
      const picked = overlay.keys.flatMap((key) => {
        const item = message(key);
        return item === null || item.sentAt === null ? [] : [{ key, item }];
      });
      const name = get().seats.find((seat) => seat.seatId === targetSeatId)?.name ?? targetSeatId;
      const phone = get().layout === "phone";
      const made: Array<string> = [];
      try {
        for (const { item } of picked) {
          const sent = await client.forward(targetSeatId, { fromSeatId: item.seatId, messageId: item.id, clientId: newId() });
          made.push(keep(sent));
        }
      } catch {
        if (made.length > 0) {
          if (get().threads[targetSeatId] !== undefined) append(targetSeatId, made);
          set({ overlay: { ...overlay, keys: picked.slice(made.length).map(({ key }) => key) } });
          say(`Forwarded ${made.length} of ${picked.length} to ${name}. ${picked.length - made.length} not sent. Forward again to retry.`);
          return false;
        }
      }
      if (made.length === 0) {
        say("Not forwarded. The server did not accept it.");
        return false;
      }
      if (get().threads[targetSeatId] !== undefined) append(targetSeatId, made);
      nonce += 1;
      clearTimeout(toastTimer);
      toastTimer = setTimeout(() => set({ toast: null }), TOAST_MS);
      set({
        overlay: null,
        selection: EMPTY_SELECTION,
        selecting: false,
        toast: {
          text: phone ? "Forwarded to" : `Forwarded to ${name}`,
          href: `/chat/${encodeURIComponent(targetSeatId)}`,
          link: phone ? name : "Open",
          nonce,
        },
      });
      if (note.trim() !== "") {
        const draft = { clientId: newId(), text: note.trim(), quote: null, cardRef: null, attachments: [] };
        void client.send(targetSeatId, draft).then(
          (sent) => {
            const key = keep(sent);
            if (get().threads[targetSeatId] !== undefined) append(targetSeatId, [key]);
          },
          () => say("The note was not sent."),
        );
      }
      return true;
    },
    setTheme: (theme) => {
      adoptTheme(theme);
      void client.putTheme(theme).catch(() => undefined);
    },
    setOverlay: (overlay) => set({ overlay }),
    dismissToast: () => set({ toast: null }),
    toggleRail: () => {
      if (get().layout === "phone") {
        set({ overlay: get().overlay?.t === "drawer" ? null : { t: "drawer" } });
      } else {
        set({ railed: !get().railed });
      }
    },
    say,
    addQuotes: (seatId, quotes) => {
      const held = get().quotes[seatId] ?? [];
      const added = quotes.filter(
        (quote) => !held.some((item) => item.messageId === quote.messageId && item.start === quote.start && item.end === quote.end),
      );
      if (added.length > 0) set({ quotes: { ...get().quotes, [seatId]: [...held, ...added] }, offer: null });
    },
    dropQuote: (seatId, index) => {
      const held = get().quotes[seatId] ?? [];
      set({ quotes: { ...get().quotes, [seatId]: index < 0 ? [] : held.filter((_, at) => at !== index) } });
    },
    attach: async (seatId, file) => {
      if ((get().attachments[seatId] ?? []).length >= ATTACHMENTS_MAX) {
        say(`A message carries at most ${ATTACHMENTS_MAX} pictures.`);
        return;
      }
      const name = file.name.replace(/[/\\\p{Cc}]/gu, "_").slice(0, ATTACHMENT_NAME_CHARS) || "picture";
      const made = await client.upload(file, name).catch(() => null);
      if (made === null) {
        say(`${name} could not be attached.`);
        return;
      }
      const held = get().attachments[seatId] ?? [];
      if (held.length < ATTACHMENTS_MAX && !held.some((item) => item.sha256 === made.sha256)) {
        set({ attachments: { ...get().attachments, [seatId]: [...held, made] } });
      }
    },
    dropAttachment: (seatId, index) => {
      const held = get().attachments[seatId] ?? [];
      set({ attachments: { ...get().attachments, [seatId]: held.filter((_, at) => at !== index) } });
    },
    toggleSelect: (key, range) => {
      const held = get().selection;
      const seeded = range && held.anchor === null && get().focusKey !== null ? toggleKey(held, get().focusKey ?? key) : held;
      const selection = range ? rangeTo(seeded, key, order()) : toggleKey(held, key);
      set({ selection, selecting: selection.keys.size > 0, focusKey: key });
    },
    extendSelect: (step) => {
      const selection = extendBy(get().selection, order(), step, get().focusKey);
      set({ selection, selecting: selection.keys.size > 0, focusKey: selection.cursor });
    },
    selectEvery: () => {
      const selection = selectAll(order());
      set({ selection, selecting: selection.keys.size > 0 });
    },
    clearSelection: () => set({ selection: EMPTY_SELECTION, selecting: false }),
    selectedKeys: () => inOrder(get().selection, order()),
    copyKeys: async (keys) => {
      const nameOf = (seatId: string): string => get().seats.find((seat) => seat.seatId === seatId)?.name ?? seatId;
      const items = keys
        .map(message)
        .filter((item): item is Message => item !== null)
        .map((item) => ({
          author: item.sender === "captain" ? "Captain" : nameOf(item.seatId),
          sentAt: item.sentAt,
          lead: [
            ...(item.forwardedFrom === null
              ? []
              : [`Forwarded from ${nameOf(item.forwardedFrom.seatId)} · ${stamp(item.forwardedFrom.sentAt)}`]),
            ...item.quotes.map((quote) => `> ${quote.text.replaceAll("\n", "\n> ")}`),
          ].join("\n"),
          text: keys.length === 1 ? item.text : plainText(parseMarkdown(item.text)),
        }));
      if (items.length === 0) return;
      const copied = await copyText(formatForCopy(items));
      say(copied ? (items.length === 1 ? "Copied 1 message" : `Copied ${items.length} messages`) : "Copy was refused by the browser");
    },
    setFocus: (key) => {
      if (get().focusKey !== key) set({ focusKey: key });
    },
    stepFocus: (step) => {
      const keys = order();
      const held = get().focusKey;
      const next = held === null ? keys.at(-1) : keys[Math.min(keys.length - 1, Math.max(0, keys.indexOf(held) + step))];
      if (next !== undefined) set({ focusKey: next });
    },
    setPill: (pill) => {
      const held = get().pill;
      if (held.count !== pill.count || held.from !== pill.from || held.away !== pill.away) set({ pill });
    },
    setOffer: (offer) => {
      if (get().offer !== offer) set({ offer });
    },
    setFind: (find) => set({ find: { ...get().find, ...find } }),
    jumpTo: (seatId, messageId, quote) => {
      nonce += 1;
      set({ jump: { seatId, messageId, quote, nonce } });
    },
    land: (key) => {
      clearTimeout(landTimer);
      set({ landed: key });
      if (key !== null) landTimer = setTimeout(() => set({ landed: null }), LAND_MS);
    },
    setSelectText: (key) => set({ selectText: key }),
    deckFor,
    deckEvent: (card, event) => {
      const deck = deckFor(card);
      const step = reduceDeck(deck.state, event);
      if (step.state !== deck.state || get().deck !== deck) {
        const fresh = event.t === "pick";
        set({ deck: { ...deck, state: step.state, notice: fresh ? null : deck.notice, stepUp: fresh ? null : deck.stepUp } });
      }
      if (step.send !== null) void submit(card, step.send);
    },
    toggleReceipt: (card) => {
      const deck = deckFor(card);
      set({ deck: { ...deck, receipt: !deck.receipt } });
    },
    markViewed: (card) => {
      if (get().viewedRev[card.id] === card.rev) return;
      const viewedRev = { ...get().viewedRev, [card.id]: card.rev };
      set({ viewedRev });
      writeRecord(VIEWED_KEY, viewedRev);
    },
    fetchProof: async (card, proof) => {
      const outcome = await client.fetchProof(card, proof.sha256, newId()).catch(() => UNKNOWN);
      void loadFleets().catch(() => undefined);
      if (outcome.outcome === "applied") return "fetched";
      if (outcome.outcome === "pending") return "pending";
      say(refusalFor(card) ?? "The proof could not be fetched.");
      return "failed";
    },
    rankRefusalFor: (ask) => rankRefusal(ask, get().linkDownSince),
    rankAsk: async (ask, captainRank) => {
      const refusal = rankRefusal(ask, get().linkDownSince);
      if (refusal !== null) return { text: refusal, stepUp: null };
      const outcome = await client.rankAsk(ask.id, captainRank, newId()).catch(() => UNKNOWN);
      void loadFleets().catch(() => undefined);
      return noticeOf(outcome, `${ask.machineLabel}/${ask.fleet}`);
    },
    fenceMachine: async (machine) => {
      const outcome = await client.fenceMachine(machine.machineUid).catch(() => UNKNOWN);
      void loadFleets().catch(() => undefined);
      return noticeOf(outcome, machine.label);
    },
    listCredentials: () => client.listCredentials().catch(() => null),
    mintCredential: async (request) => {
      const outcome = await client.mintCredential(request).catch(() => NOT_MINTED);
      void loadFleets().catch(() => undefined);
      switch (outcome.outcome) {
        case "minted":
          return { token: outcome.token };
        case "step_up_required":
          return { text: "A fresh sign-in is needed first. No token was minted.", stepUp: outcome.href };
        case "invalid":
          return { text: "The server refused that label or target. No token was minted.", stepUp: null };
        case "unknown":
          return {
            text: "Outcome unknown. If a new token is listed here, its secret was lost: revoke it and mint another.",
            stepUp: null,
          };
      }
    },
    revokeCredential: async (credential) => {
      const outcome = await client.revokeCredential(credential.credentialId).catch(() => NOT_REVOKED);
      switch (outcome.outcome) {
        case "revoked":
          return { revoked: true };
        case "already_revoked":
          return { revoked: false };
        case "step_up_required":
          return { text: "A fresh sign-in is needed first. No token was revoked.", stepUp: outcome.href };
        case "unknown":
          return { text: "Outcome unknown. Check here again before retrying.", stepUp: null };
      }
    },
  };
};
