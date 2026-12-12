import type {
  AnswerOutcome,
  AnswerRequest,
  Ask,
  Card,
  Credential,
  Draft,
  Fleets,
  ForwardRequest,
  LedgerState,
  Machine,
  MachineState,
  Message,
  Meta,
  MintRequest,
  Mode,
  QdEvent,
  Seat,
  Theme,
} from "@quarterdeck/contracts";

import { mediaPath, type QdClient, seatRealm } from "./api.ts";
import {
  BENCH_CARD_TITLE,
  BENCH_PROOF_LINE,
  CARD_DEPLOY,
  EXAMPLE_MEDIA,
  exampleAsks,
  exampleCards,
  exampleMachines,
  exampleSeats,
  exampleThreads,
} from "./fixture.ts";
import { projectsOf, queueOf, sortAsks, sortCards } from "./queue.ts";

export interface WorldOptions {
  readonly mode: Mode;
  readonly seed: "example" | "bench";
  readonly now: () => number;
  readonly later: (run: () => void, ms: number) => void;
  readonly theme: Theme;
}

export interface World {
  readonly meta: () => Meta;
  readonly chats: () => ReadonlyArray<Seat>;
  readonly thread: (seatId: string) => ReadonlyArray<Message> | null;
  readonly find: (messageId: string) => Message | null;
  readonly send: (seatId: string, draft: Draft) => Message | null;
  readonly forward: (targetSeatId: string, request: ForwardRequest) => Message | null;
  readonly fleets: () => Fleets;
  readonly answer: (cardId: string, request: AnswerRequest) => AnswerOutcome | null;
  readonly rank: (askId: string, captainRank: number) => AnswerOutcome | null;
  readonly fetchProof: (cardId: string, sha256: string) => boolean;
  readonly fence: (machineUid: string) => boolean;
  readonly claimTwice: (ledgerId: string) => boolean;
  readonly credentials: () => ReadonlyArray<Credential>;
  readonly mint: (request: MintRequest) => { readonly credentialId: string; readonly token: string } | null;
  readonly revoke: (credentialId: string) => boolean;
  readonly theme: () => Theme;
  readonly setTheme: (theme: Theme) => void;
  readonly subscribe: (listener: (event: QdEvent) => void) => () => void;
  readonly say: (seatId: string, text: string) => Message | null;
  readonly stream: (seatId: string, text: string, stepMs: number) => Message | null;
  readonly setMachine: (label: string, machineState: MachineState) => boolean;
  readonly bumpRev: (cardId: string) => Card | null;
}

export const DELIVER_AFTER_MS = 250;
export const READ_AFTER_MS = 700;

const CREDENTIAL_TARGET = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;

const benchCards = (cards: ReadonlyArray<Card>): ReadonlyArray<Card> =>
  cards.map((card) =>
    card.id === CARD_DEPLOY
      ? {
          ...card,
          title: BENCH_CARD_TITLE,
          proof: card.proof.map((proof, index) => (index === 0 ? { ...proof, label: "Benchmark proof" } : proof)),
        }
      : card,
  );

export const createWorld = (options: WorldOptions): World => {
  const bench = options.seed === "bench";
  let machines: ReadonlyArray<Machine> = exampleMachines();
  let cards: ReadonlyArray<Card> = bench ? benchCards(exampleCards()) : exampleCards();
  let asks: ReadonlyArray<Ask> = exampleAsks().map((ask) =>
    bench && ask.cardId === CARD_DEPLOY ? { ...ask, title: BENCH_CARD_TITLE } : ask,
  );
  let credentials: ReadonlyArray<Credential> = [];
  let theme: Theme = options.theme;
  let serial = 0;
  const threads = new Map<string, Array<Message>>(
    [...exampleThreads()].map(([seatId, messages]) => [seatId, [...messages]]),
  );
  const seats = new Map<string, Seat>(exampleSeats().map((seat) => [seat.seatId, seat]));
  const listeners = new Set<(event: QdEvent) => void>();
  const answered = new Map<string, AnswerOutcome>();

  const iso = (): string => new Date(Math.floor(options.now() / 1000) * 1000).toISOString();
  const emit = (event: QdEvent): void => {
    for (const listener of listeners) listener(event);
  };

  const meta = (): Meta => ({
    mode: options.mode,
    auth: options.mode === "hosted" ? "oidc-cookie" : "loopback-cookie",
    oneWayPolicy: options.mode === "hosted" ? "signed-hosted" : "deterministic-local",
    machines,
    features: ["quote", "delivered", "read", "answers", "media-range", "fleet-ledger", "forward", "preferences"],
    theme,
  });

  const summary = (seat: Seat): Seat => {
    const list = threads.get(seat.seatId) ?? [];
    const last = list.at(-1);
    if (last === undefined) return seat;
    return {
      ...seat,
      preview: last.text.slice(0, 160),
      lastAt: last.sentAt,
      lastId: last.id,
      unread: last.sender === "seat",
      rev: list.reduce((sum, item) => sum + 1 + (item.deliveredAt === null ? 0 : 1) + (item.readAt === null ? 0 : 1), 0),
    };
  };

  const put = (message: Message): void => {
    const list = threads.get(message.seatId);
    if (list === undefined) return;
    const at = list.findIndex((item) => item.id === message.id);
    if (at === -1) {
      list.push(message);
    } else {
      list[at] = message;
    }
    emit({ kind: "message", message });
    const seat = seats.get(message.seatId);
    if (seat !== undefined) emit({ kind: "seat", seat: summary(seat) });
  };

  const patch = (seatId: string, id: string, change: Partial<Message>): void => {
    const held = threads.get(seatId)?.find((item) => item.id === id);
    if (held !== undefined) put({ ...held, ...change });
  };

  const reachable = (seatId: string): boolean => seats.get(seatId)?.health?.kind !== "not_delivered";

  const accept = (message: Message): Message => {
    put(message);
    if (reachable(message.seatId)) {
      options.later(() => patch(message.seatId, message.id, { deliveredAt: iso() }), DELIVER_AFTER_MS);
      options.later(() => patch(message.seatId, message.id, { readAt: iso() }), READ_AFTER_MS);
    }
    return message;
  };

  const fresh = (seatId: string, sender: Message["sender"], text: string): Message => {
    serial += 1;
    return {
      id: `${seatId}-n${serial}`,
      seatId,
      sender,
      text,
      quotes: [],
      cardRef: null,
      attachments: [],
      forwardedFrom: null,
      clientId: null,
      sentAt: iso(),
      deliveredAt: null,
      readAt: null,
      failed: false,
      streaming: false,
    };
  };

  const say = (seatId: string, text: string): Message | null => {
    if (!threads.has(seatId)) return null;
    const message = fresh(seatId, "seat", text);
    put(message);
    return message;
  };

  const find = (messageId: string): Message | null => {
    for (const list of threads.values()) {
      const found = list.find((item) => item.id === messageId);
      if (found !== undefined) return found;
    }
    return null;
  };

  const stateOf = (ledgerId: string): LedgerState => {
    for (const machine of machines) {
      const ledger = machine.ledgers.find((item) => item.ledgerId === ledgerId);
      if (ledger !== undefined) return ledger.ledgerState;
    }
    return "current";
  };

  const live = (card: Card): Card =>
    card.origin.kind === "seat" ? card : { ...card, ledgerState: stateOf(card.origin.ledgerId) };

  const replaceCard = (card: Card): Card => {
    cards = cards.map((item) => (item.id === card.id ? card : item));
    emit({ kind: "card", card: live(card) });
    return card;
  };

  if (bench) say("alba", BENCH_PROOF_LINE);

  return {
    meta,
    chats: () => [...seats.values()].map(summary),
    thread: (seatId) => threads.get(seatId) ?? null,
    find,
    send: (seatId, draft) => {
      const list = threads.get(seatId);
      if (list === undefined) return null;
      const repeat = list.find((item) => item.sender === "captain" && item.clientId === draft.clientId);
      if (repeat !== undefined) return repeat;
      return accept({
        ...fresh(seatId, "captain", draft.text),
        clientId: draft.clientId,
        quotes: draft.quote === null ? [] : [draft.quote],
        cardRef: draft.cardRef,
        attachments: draft.attachments,
      });
    },
    forward: (targetSeatId, request) => {
      const original = threads.get(request.fromSeatId)?.find((item) => item.id === request.messageId);
      const target = threads.get(targetSeatId);
      if (original === undefined || target === undefined) return null;
      const repeat = target.find((item) => item.sender === "captain" && item.clientId === request.clientId);
      if (repeat !== undefined) return repeat;
      return accept({
        ...fresh(targetSeatId, "captain", original.text),
        clientId: request.clientId,
        attachments: original.attachments,
        forwardedFrom: {
          seatId: request.fromSeatId,
          messageId: original.id,
          sender: original.sender,
          sentAt: original.sentAt,
          textSha256: "",
        },
      });
    },
    fleets: () => {
      const lanes = sortAsks(asks.map((ask) => ({ ...ask, ledgerState: stateOf(ask.ledgerId) })));
      const held = sortCards(cards.map(live));
      return { machines, asks: lanes, projects: projectsOf(lanes), queue: queueOf(held, lanes), cards: held };
    },
    answer: (cardId, request) => {
      const card = cards.find((item) => item.id === cardId);
      if (card === undefined) return null;
      const recorded = answered.get(request.requestKey);
      if (recorded !== undefined) return recorded;
      const ledgerState = live(card).ledgerState;
      if (ledgerState !== "current") return { outcome: "ledger_not_current", ledgerState };
      if (card.answerState === "applied") return { outcome: "already_resolved", resolution: card.resolution };
      const option = card.options.find((item) => item.key === request.optionKey);
      if (option === undefined) return { outcome: "refused", state: "rejected", reason: "" };
      if (card.origin.kind === "fleet" && (request.rev !== card.rev || request.offerHash !== card.offerHash)) {
        return { outcome: "hold_superseded", currentRev: card.rev };
      }
      replaceCard({ ...card, answerState: "applied", resolution: { by: "web", option: option.key, at: iso() } });
      asks = asks.map((item) => (item.cardId === cardId ? { ...item, lifecycle: "active", waitingOn: "worker" } : item));
      const asker = card.origin.asker;
      if (card.origin.kind === "seat" && asker !== null) {
        const note = request.note === "" ? "" : `\n\n${request.note}`;
        accept({
          ...fresh(asker.seatId, "captain", `Answer to card "${card.title}": ${option.key} (${option.label})${note}`),
          clientId: `card-${card.origin.rawCardId}`,
        });
      }
      const outcome: AnswerOutcome = { outcome: "applied" };
      answered.set(request.requestKey, outcome);
      return outcome;
    },
    rank: (askId, captainRank) => {
      const ask = asks.find((item) => item.id === askId);
      if (ask === undefined) return null;
      const ledgerState = stateOf(ask.ledgerId);
      if (ledgerState !== "current") return { outcome: "ledger_not_current", ledgerState };
      asks = asks.map((item) =>
        item.id === askId ? { ...item, sort: [item.sort[0], captainRank, item.sort[2], item.sort[3]] } : item,
      );
      cards = cards.map((item) =>
        item.id === ask.cardId ? { ...item, sort: [item.sort[0], captainRank, item.sort[2], item.sort[3]] } : item,
      );
      emit({ kind: "stale", chats: false, threads: false, fleets: true });
      return { outcome: "applied" };
    },
    fetchProof: (cardId, sha256) => {
      const card = cards.find((item) => item.id === cardId && item.proof.some((proof) => proof.sha256 === sha256));
      if (card === undefined || live(card).ledgerState !== "current") return false;
      replaceCard({
        ...card,
        proof: card.proof.map((proof) => (proof.sha256 === sha256 ? { ...proof, here: true } : proof)),
      });
      return true;
    },
    theme: () => theme,
    setTheme: (next) => {
      theme = next;
      emit({ kind: "preferences", theme });
    },
    subscribe: (listener) => {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    say,
    stream: (seatId, text, stepMs) => {
      if (!threads.has(seatId)) return null;
      const words = text.split(/(?<=\s)/);
      const first = { ...fresh(seatId, "seat", words[0] ?? ""), streaming: words.length > 1 };
      put(first);
      words.slice(1).forEach((_, index) => {
        options.later(
          () =>
            patch(seatId, first.id, {
              text: words.slice(0, index + 2).join(""),
              streaming: index + 2 < words.length,
            }),
          stepMs * (index + 1),
        );
      });
      return first;
    },
    setMachine: (label, machineState) => {
      if (!machines.some((machine) => machine.label === label)) return false;
      machines = machines.map((machine) =>
        machine.label === label
          ? {
              ...machine,
              machineState,
              heardAt: machineState === "connected" ? iso() : machine.heardAt,
              ledgers: machine.ledgers.map((ledger) => ({
                ...ledger,
                ledgerState: machineState === "connected" ? "current" : machineState,
              })),
            }
          : machine,
      );
      emit({ kind: "stale", chats: false, threads: false, fleets: true });
      return true;
    },
    bumpRev: (cardId) => {
      const card = cards.find((item) => item.id === cardId);
      if (card === undefined) return null;
      return replaceCard({
        ...card,
        rev: card.rev + 1,
        offerHash: `${card.offerHash}-${card.rev + 1}`,
        whatChanged: [`Offer changed at REV ${card.rev + 1}: scope narrowed to one host`, ...card.whatChanged],
        asOf: iso(),
      });
    },
    fence: (machineUid) => {
      if (!machines.some((machine) => machine.machineUid === machineUid)) return false;
      machines = machines.map((machine) =>
        machine.machineUid === machineUid
          ? {
              ...machine,
              machineState: "offline",
              ledgers: machine.ledgers.map((ledger) => ({ ...ledger, ledgerState: "offline" })),
            }
          : {
              ...machine,
              ledgers: machine.ledgers.map((ledger) =>
                ledger.ledgerState === "claimed_twice" ? { ...ledger, ledgerState: "current" } : ledger,
              ),
            },
      );
      emit({ kind: "stale", chats: false, threads: false, fleets: true });
      return true;
    },
    claimTwice: (ledgerId) => {
      if (!machines.some((machine) => machine.ledgers.some((ledger) => ledger.ledgerId === ledgerId))) return false;
      machines = machines.map((machine) => ({
        ...machine,
        ledgers: machine.ledgers.map((ledger) =>
          ledger.ledgerId === ledgerId ? { ...ledger, ledgerState: "claimed_twice" } : ledger,
        ),
      }));
      emit({ kind: "stale", chats: false, threads: false, fleets: true });
      return true;
    },
    credentials: () => credentials,
    mint: (request) => {
      const machineUid = request.kind === "machine" ? request.machineUid : null;
      const seatId = request.kind === "machine" ? null : request.seatId;
      if (request.label === "" || !CREDENTIAL_TARGET.test(machineUid ?? seatId ?? "")) return null;
      serial += 1;
      const credentialId = serial.toString(16).padStart(16, "0");
      credentials = [
        ...credentials,
        {
          credentialId,
          kind: request.kind,
          label: request.label,
          seatId,
          realm: seatId === null ? null : seatRealm(seatId),
          machineUid,
          pushTier: request.kind === "machine" ? "B" : request.pushTier,
          createdAt: iso(),
          revokedAt: null,
        },
      ];
      return { credentialId, token: `qdb_example-${credentialId}` };
    },
    revoke: (credentialId) => {
      if (!credentials.some((item) => item.credentialId === credentialId && item.revokedAt === null)) return false;
      credentials = credentials.map((item) =>
        item.credentialId === credentialId ? { ...item, revokedAt: iso() } : item,
      );
      return true;
    },
  };
};

const EXAMPLE_FILES: Readonly<Record<string, string>> = Object.fromEntries(
  Object.values(EXAMPLE_MEDIA).map((item) => [item.sha256, `/example/${item.file}`]),
);

export const createExampleClient = (world: World): QdClient => {
  const missing = (what: string): Error => new Error(`${what} is not in the example data`);
  return {
    meta: async () => world.meta(),
    chats: async () => world.chats(),
    thread: async (seatId) => {
      const messages = world.thread(seatId);
      if (messages === null) throw missing(seatId);
      return { messages: [...messages], older: false };
    },
    send: async (seatId, draft) => {
      const message = world.send(seatId, draft);
      if (message === null) throw missing(seatId);
      return message;
    },
    upload: async () => {
      throw missing("a place to keep pictures");
    },
    forward: async (targetSeatId, request) => {
      const made = world.forward(targetSeatId, request);
      if (made === null) throw missing(targetSeatId);
      return made;
    },
    fleets: async () => world.fleets(),
    answer: async (card, request) => world.answer(card.id, request) ?? { outcome: "unknown" },
    rankAsk: async (askId, captainRank) => world.rank(askId, captainRank) ?? { outcome: "unknown" },
    fetchProof: async (card, sha256) =>
      world.fetchProof(card.id, sha256) ? { outcome: "applied" } : { outcome: "refused", state: "rejected", reason: "" },
    fenceMachine: async (machineUid) =>
      world.fence(machineUid) ? { outcome: "applied" } : { outcome: "refused", state: "rejected", reason: "" },
    listCredentials: async () => world.credentials(),
    mintCredential: async (request) => {
      const made = world.mint(request);
      return made === null ? { outcome: "invalid" } : { outcome: "minted", ...made };
    },
    revokeCredential: async (credentialId) =>
      world.revoke(credentialId) ? { outcome: "revoked" } : { outcome: "already_revoked" },
    putTheme: async (theme) => world.setTheme(theme),
    mediaUrl: (sha256, realm, download) => EXAMPLE_FILES[sha256] ?? mediaPath(sha256, realm, download),
    subscribe: (onEvent, onLink) => {
      onLink(true);
      return world.subscribe(onEvent);
    },
  };
};
