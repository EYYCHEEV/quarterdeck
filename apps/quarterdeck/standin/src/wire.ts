import type { Ask, Card, Fleets, Machine, Message, Meta, Seat } from "@quarterdeck/contracts";

export const PAGE = 50;
export const CSRF = "standin-csrf-token";

type Json = Readonly<Record<string, unknown>>;

const HEALTH_KEYS = { not_delivered: "undelivered", delivered_unread: "deliveredUnread", quiet: "quiet" } as const;

export const metaToWire = (meta: Meta, machines: ReadonlyArray<Machine>): Json => ({
  mode: meta.mode === "example" ? "local" : meta.mode,
  auth: meta.auth,
  oneWayPolicy: meta.oneWayPolicy,
  machines,
  features: meta.features,
  preferences: { theme: meta.theme ?? "system" },
  csrf: CSRF,
});

export const seatToWire = (seat: Seat): Json => ({
  bot: { id: seat.seatId, name: seat.name },
  preview: seat.preview,
  at: seat.lastAt ?? "",
  last: seat.lastId ?? "",
  unread: seat.unread,
  rev: seat.rev,
  ...(seat.health === null ? {} : { [HEALTH_KEYS[seat.health.kind]]: { since: seat.health.since } }),
});

const from = (sender: Message["sender"]): string => (sender === "captain" ? "captain" : "bot");

export const messageToWire = (message: Message, find: (messageId: string) => Message | null): Json => {
  const quote = message.quotes[0];
  const source = quote === undefined ? null : find(quote.messageId);
  const forwarded = message.forwardedFrom;
  return {
    id: message.id,
    from: from(message.sender),
    text: message.text,
    at: message.sentAt ?? "",
    refs: [],
    quote:
      quote !== undefined
        ? { id: quote.messageId, from: from(source?.sender ?? "seat"), at: source?.sentAt ?? "", text: quote.text }
        : message.cardRef,
    files: [],
    clientId: message.clientId ?? "",
    ...(message.attachments.length === 0
      ? {}
      : {
          attachments: message.attachments.map((item) => ({
            sha256: item.sha256,
            mime: item.mime,
            size: item.bytes,
            name: item.name,
          })),
        }),
    ...(forwarded === null
      ? {}
      : {
          forwardedFrom: {
            seatId: forwarded.seatId,
            messageId: forwarded.messageId,
            from: from(forwarded.sender),
            at: forwarded.sentAt ?? "",
            textSha256: forwarded.textSha256,
          },
        }),
    ...(message.sender === "captain"
      ? {
          receipt: {
            state: message.readAt !== null ? "read" : message.deliveredAt !== null ? "delivered" : "sent",
            sentAt: message.sentAt ?? "",
            deliveredAt: message.deliveredAt,
            readAt: message.readAt,
          },
        }
      : { answers: [] }),
  };
};

export const threadToWire = (
  seat: Seat,
  messages: ReadonlyArray<Message>,
  before: string | null,
  after: string | null,
  find: (messageId: string) => Message | null,
): Json | null => {
  const cursor = before ?? after;
  const at = cursor === null ? -1 : messages.findIndex((item) => item.id === cursor);
  if (cursor !== null && at === -1) return null;
  const pool = before !== null ? messages.slice(0, at) : after !== null ? messages.slice(at + 1) : messages;
  const page = after !== null ? pool.slice(0, PAGE) : pool.slice(-PAGE);
  const lastCaptain = messages.findLastIndex((item) => item.sender === "captain");
  const read = messages.findLast((item) => item.sender === "captain" && item.readAt !== null);
  return {
    bot: { id: seat.seatId, name: seat.name },
    rev: seat.rev,
    features: ["quote", "delivered", "read", "answers", "media-range", "fleet-ledger", "forward", "preferences"],
    messages: page.map((item) => messageToWire(item, find)),
    seenUpTo: read?.id ?? null,
    seenAt: read?.readAt ?? null,
    working: null,
    firstUnread: messages.find((item, index) => index > lastCaptain && item.sender === "seat")?.id ?? null,
    older: after !== null ? true : pool.length > PAGE,
  };
};

const askToWire = (ask: Ask, machineUid: string): Json => ({
  id: ask.id,
  ledgerId: ask.ledgerId,
  epoch: ask.epoch,
  askId: ask.askId,
  machineUid,
  machineLabel: ask.machineLabel,
  fleet: ask.fleet,
  title: ask.title,
  project: ask.project,
  stage: ask.stage,
  stageName: ask.stageName,
  lifecycle: ask.lifecycle,
  door: ask.door,
  waitingOn: ask.waitingOn,
  stageEnteredAt: ask.stageEnteredAt,
  sort: ask.sort,
  ledgerState: ask.ledgerState,
  cardId: ask.cardId,
});

const answerState = (card: Card): string => (card.answerState === "open" ? "pending" : card.answerState);

const fleetCardToWire = (card: Card): Json => ({
  id: card.id,
  answerState: answerState(card),
  epoch: card.epoch,
  rev: card.rev,
  offerHash: card.offerHash,
  origin: {
    askId: card.origin.askId,
    commander: card.origin.asker?.seatId ?? "",
    commanderHome: card.origin.asker?.home ?? "local",
    fleet: card.origin.fleet,
    ledgerId: card.origin.ledgerId,
    machineLabel: card.origin.machineLabel,
    machineUid: card.origin.machineUid,
    rawCardId: card.origin.rawCardId,
  },
  title: card.title,
  door: card.door,
  effect: card.effect,
  whatChanged: card.whatChanged,
  options: card.options,
  proof: card.proof.map((proof) => ({
    kind: proof.kind,
    label: proof.label,
    sha256: proof.sha256,
    bytes: proof.bytes,
    verified: proof.verified,
    available: proof.here,
  })),
  risk: card.risk.filter((row) => row.level !== null),
  sort: card.sort,
  ledgerState: card.ledgerState,
  answer:
    card.resolution === null
      ? null
      : {
          requestKey: "standin-answer",
          commandKind: "card_resolve",
          answerState: answerState(card),
          detail: {},
          at: card.resolution.at,
        },
});

export const seatCardsToWire = (fleets: Fleets): Json => ({
  cards: fleets.cards
    .filter((card) => card.origin.kind === "seat")
    .map((card) => ({
      id: card.id,
      answerState: answerState(card),
      seatId: card.origin.asker?.seatId ?? "",
      sentAt: card.asOf,
      sort: card.sort,
      title: card.title,
      body: card.body,
      options: card.options.map((option) => ({ key: option.key, label: option.label })),
    })),
  csrf: CSRF,
});

export const fleetsToWire = (fleets: Fleets): Json => {
  const uidOf = new Map(fleets.machines.map((machine) => [machine.label, machine.machineUid]));
  const cards = fleets.cards.filter((card) => card.origin.kind === "fleet");
  const projects = [...new Set(fleets.asks.map((ask) => ask.project))].toSorted();
  return {
    machines: fleets.machines,
    asks: fleets.asks.map((ask) => askToWire(ask, uidOf.get(ask.machineLabel) ?? "")),
    projects: projects.map((project) => {
      const lanes = fleets.asks.filter((ask) => ask.project === project);
      return {
        project,
        counts: Object.fromEntries(
          (["active", "waiting", "stalled", "done"] as const).map((life) => [
            life,
            lanes.filter((ask) => ask.lifecycle === life).length,
          ]),
        ),
        lanes: lanes.map((ask) => ask.id),
      };
    }),
    queue: fleets.cards
      .filter((card) => card.answerState === "open")
      .map((card) => ({
        cardId: card.id,
        kind: card.origin.kind,
        sort: card.sort,
        askId: card.origin.kind === "fleet" ? card.origin.askRef : null,
        ledgerId: card.origin.kind === "fleet" ? card.origin.ledgerId : null,
        actionable: card.ledgerState === "current",
      })),
    cards: cards.map(fleetCardToWire),
    csrf: CSRF,
  };
};
