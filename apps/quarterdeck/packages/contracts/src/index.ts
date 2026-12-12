export type Theme = "system" | "light" | "dark";
export type Mode = "local" | "hosted" | "example";
export type MachineState = "connected" | "syncing" | "stale" | "offline";
export type LedgerState =
  | "current"
  | "syncing"
  | "stale"
  | "offline"
  | "down"
  | "restarting"
  | "mismatch"
  | "claimed_twice";
export type OneWayPolicy = "deterministic-local" | "signed-hosted" | "read-only";
export type Sender = "captain" | "seat";
export type Door = "two_way" | "one_way";
export type Lifecycle = "waiting" | "active" | "stalled" | "done";
export type AnswerState =
  | "open"
  | "applied"
  | "superseded"
  | "already_resolved"
  | "expired"
  | "voided"
  | "rejected"
  | "unknown"
  | "unverifiable";
export type RetryableState = "expired" | "voided" | "rejected";
export type HealthKind = "waiter_down" | "not_delivered" | "delivered_unread" | "quiet";

export interface Ledger {
  readonly ledgerId: string;
  readonly fleet: string;
  readonly ledgerState: LedgerState;
  readonly epoch: number;
  readonly seq: number;
  readonly actionableCount: number;
  readonly waiterDownSince: string | null;
}

export interface Machine {
  readonly machineUid: string;
  readonly label: string;
  readonly machineState: MachineState;
  readonly heardAt: string | null;
  readonly ledgers: ReadonlyArray<Ledger>;
}

export interface Meta {
  readonly mode: Mode;
  readonly auth: string;
  readonly oneWayPolicy: OneWayPolicy;
  readonly machines: ReadonlyArray<Machine>;
  readonly features: ReadonlyArray<string>;
  readonly theme: Theme | null;
}

export interface SeatHealth {
  readonly kind: HealthKind;
  readonly since: string;
}

export interface Seat {
  readonly seatId: string;
  readonly name: string;
  readonly preview: string;
  readonly lastAt: string | null;
  readonly lastId: string | null;
  readonly unread: boolean;
  readonly rev: number;
  readonly health: SeatHealth | null;
}

export interface Quote {
  readonly messageId: string;
  readonly seatId: string;
  readonly author: string;
  readonly text: string;
  readonly start: number;
  readonly end: number;
  readonly prefix: string;
  readonly suffix: string;
}

export interface CardRef {
  readonly cardId: string;
  readonly version: number;
}

export interface Attachment {
  readonly kind: "image" | "video" | "html" | "file";
  readonly sha256: string;
  readonly name: string;
  readonly mime: string;
  readonly bytes: number;
}

export interface ForwardedFrom {
  readonly seatId: string;
  readonly messageId: string;
  readonly sender: Sender;
  readonly sentAt: string | null;
  readonly textSha256: string;
}

export interface Message {
  readonly id: string;
  readonly seatId: string;
  readonly sender: Sender;
  readonly text: string;
  readonly quotes: ReadonlyArray<Quote>;
  readonly cardRef: CardRef | null;
  readonly attachments: ReadonlyArray<Attachment>;
  readonly forwardedFrom: ForwardedFrom | null;
  readonly clientId: string | null;
  readonly sentAt: string | null;
  readonly deliveredAt: string | null;
  readonly readAt: string | null;
  readonly failed: boolean;
  readonly streaming: boolean;
}

export interface ThreadPage {
  readonly messages: ReadonlyArray<Message>;
  readonly older: boolean;
}

export interface Draft {
  readonly clientId: string;
  readonly text: string;
  readonly quote: Quote | null;
  readonly cardRef: CardRef | null;
  readonly attachments: ReadonlyArray<Attachment>;
}

export interface ForwardRequest {
  readonly fromSeatId: string;
  readonly messageId: string;
  readonly clientId: string;
}

export interface RiskRow {
  readonly axis: string;
  readonly level: 1 | 2 | 3 | null;
  readonly source: "LEDGER" | "CLAIMED";
  readonly detail: string;
}

export interface ProofItem {
  readonly kind: string;
  readonly label: string;
  readonly sha256: string;
  readonly bytes: number;
  readonly verified: boolean;
  readonly here: boolean;
}

export interface CardOption {
  readonly key: string;
  readonly label: string;
  readonly door: Door;
}

export interface Asker {
  readonly seatId: string;
  readonly home: "local" | "hosted";
}

export interface CardOrigin {
  readonly kind: "fleet" | "seat";
  readonly ledgerId: string;
  readonly machineUid: string;
  readonly machineLabel: string;
  readonly fleet: string;
  readonly askId: string;
  readonly askRef: string;
  readonly rawCardId: string;
  readonly asker: Asker | null;
}

export interface Resolution {
  readonly by: string;
  readonly option: string;
  readonly at: string;
}

export interface LastAttempt {
  readonly state: RetryableState;
  readonly reason: string;
}

export interface Card {
  readonly id: string;
  readonly origin: CardOrigin;
  readonly epoch: number;
  readonly rev: number;
  readonly offerHash: string;
  readonly sort: readonly [number, number, number, number];
  readonly door: Door;
  readonly project: string;
  readonly title: string;
  readonly effect: string;
  readonly whatChanged: ReadonlyArray<string>;
  readonly body: string;
  readonly options: ReadonlyArray<CardOption>;
  readonly proof: ReadonlyArray<ProofItem>;
  readonly risk: ReadonlyArray<RiskRow>;
  readonly answerState: AnswerState;
  readonly ledgerState: LedgerState;
  readonly resolution: Resolution | null;
  readonly lastAttempt: LastAttempt | null;
  readonly asOf: string | null;
}

export interface Ask {
  readonly id: string;
  readonly askId: string;
  readonly ledgerId: string;
  readonly epoch: number;
  readonly machineLabel: string;
  readonly fleet: string;
  readonly title: string;
  readonly project: string;
  readonly stage: number;
  readonly stageName: string;
  readonly lifecycle: Lifecycle;
  readonly door: Door;
  readonly waitingOn: "captain" | "commander" | "worker" | "none";
  readonly stageEnteredAt: string | null;
  readonly cardId: string | null;
  readonly sort: readonly [number, number, number, number];
  readonly ledgerState: LedgerState;
}

export interface ProjectSummary {
  readonly project: string;
  readonly counts: Readonly<Record<Lifecycle, number>>;
  readonly lanes: ReadonlyArray<string>;
}

export interface QueueEntry {
  readonly cardId: string;
  readonly kind: "fleet" | "seat";
  readonly sort: readonly [number, number, number, number];
  readonly askId: string | null;
  readonly ledgerId: string | null;
  readonly actionable: boolean;
}

export interface Fleets {
  readonly machines: ReadonlyArray<Machine>;
  readonly asks: ReadonlyArray<Ask>;
  readonly projects: ReadonlyArray<ProjectSummary>;
  readonly queue: ReadonlyArray<QueueEntry>;
  readonly cards: ReadonlyArray<Card>;
}

export interface AnswerRequest {
  readonly optionKey: string;
  readonly note: string;
  readonly rev: number;
  readonly offerHash: string;
  readonly requestKey: string;
}

export type AnswerOutcome =
  | { readonly outcome: "applied" }
  | { readonly outcome: "already_resolved"; readonly resolution: Resolution | null }
  | { readonly outcome: "hold_superseded"; readonly currentRev: number | null }
  | { readonly outcome: "ledger_not_current"; readonly ledgerState: LedgerState | null }
  | { readonly outcome: "read_only" }
  | { readonly outcome: "refused"; readonly state: RetryableState | "unverifiable"; readonly reason: string }
  | { readonly outcome: "pending" }
  | { readonly outcome: "key_conflict" }
  | { readonly outcome: "step_up_required"; readonly href: string }
  | { readonly outcome: "unknown" };

export type CredentialKind = "machine" | "commander" | "plain";
export type PushTier = "A" | "B" | "C";

export interface Credential {
  readonly credentialId: string;
  readonly kind: CredentialKind;
  readonly label: string;
  readonly seatId: string | null;
  readonly realm: string | null;
  readonly machineUid: string | null;
  readonly pushTier: PushTier;
  readonly createdAt: string | null;
  readonly revokedAt: string | null;
}

export type MintRequest =
  | { readonly kind: "machine"; readonly label: string; readonly machineUid: string }
  | {
      readonly kind: "commander" | "plain";
      readonly label: string;
      readonly seatId: string;
      readonly pushTier: PushTier;
    };

export type MintOutcome =
  | { readonly outcome: "minted"; readonly credentialId: string; readonly token: string }
  | { readonly outcome: "step_up_required"; readonly href: string }
  | { readonly outcome: "invalid" }
  | { readonly outcome: "unknown" };

export type RevokeOutcome =
  | { readonly outcome: "revoked" }
  | { readonly outcome: "already_revoked" }
  | { readonly outcome: "step_up_required"; readonly href: string }
  | { readonly outcome: "unknown" };

export type QdEvent =
  | { readonly kind: "message"; readonly message: Message }
  | { readonly kind: "seat"; readonly seat: Seat }
  | { readonly kind: "card"; readonly card: Card }
  | { readonly kind: "machines"; readonly machines: ReadonlyArray<Machine> }
  | { readonly kind: "preferences"; readonly theme: Theme }
  | { readonly kind: "stale"; readonly chats: boolean; readonly threads: boolean; readonly fleets: boolean }
  | { readonly kind: "reset" };

export const STAGES = ["align_plan", "execute", "verify", "review", "closure"] as const;
export const LIFECYCLES = ["waiting", "active", "stalled", "done"] as const;
export const STEP_UP_HREF = "/captain/step-up?next=%2Fcaptain%2Fchat";
export const SIGN_IN_HREF = "/captain/login";
export const RISK_AXES = [
  "Blast radius",
  "Behavior",
  "Undo",
  "Evidence",
  "Sensitivity",
  "Novelty",
  "Dependencies",
] as const;
export const THEMES = ["system", "light", "dark"] as const;
export const CREDENTIAL_KINDS = ["machine", "commander", "plain"] as const;
export const PUSH_TIERS = ["A", "B", "C"] as const;
export const LEDGER_STATES = [
  "current",
  "syncing",
  "stale",
  "offline",
  "down",
  "restarting",
  "mismatch",
  "claimed_twice",
] as const;

type Bag = Readonly<Record<string, unknown>>;

const bag = (value: unknown): Bag | null =>
  typeof value === "object" && value !== null && !Array.isArray(value) ? (value as Bag) : null;
const text = (value: unknown, fallback = ""): string => (typeof value === "string" ? value : fallback);
const textOrNull = (value: unknown): string | null => (typeof value === "string" && value !== "" ? value : null);
const instant = (value: unknown): string | null => {
  if (typeof value === "string") return value === "" ? null : value;
  if (typeof value !== "number" || !Number.isFinite(value) || value <= 0) return null;
  const at = new Date(value * 1000);
  return Number.isNaN(at.getTime()) ? null : at.toISOString();
};
const sourceTime = (from: Bag): string | null =>
  instant(from.asOf) ?? instant(from.updatedAt) ?? instant(from.sentAt);
const count = (value: unknown, fallback = 0): number =>
  typeof value === "number" && Number.isFinite(value) ? value : fallback;
const list = (value: unknown): ReadonlyArray<unknown> => (Array.isArray(value) ? value : []);
const oneOf = <T extends string>(value: unknown, allowed: ReadonlyArray<T>, fallback: T): T =>
  allowed.includes(value as T) ? (value as T) : fallback;
const kept = <T>(items: ReadonlyArray<T | null>): ReadonlyArray<T> => items.filter((item): item is T => item !== null);
const SHA256 = /^[0-9a-f]{64}$/;
const STEP_UP_LOCATION = /^\/captain\/step-up\?next=[A-Za-z0-9%._~/-]+$/;
const WIRE_ANSWER_STATES = [
  "pending",
  "applied",
  "superseded",
  "already_resolved",
  "expired",
  "voided",
  "rejected",
  "unknown",
  "unverifiable",
] as const;

export const themeFromWire = (value: unknown): Theme | null => {
  const from = bag(value);
  const named = from === null ? value : (bag(from.preferences)?.theme ?? from.theme);
  return THEMES.includes(named as Theme) ? (named as Theme) : null;
};

export const csrfFromWire = (value: unknown): string | null => textOrNull(bag(value)?.csrf);
export const refusalFromWire = (value: unknown): string => text(bag(value)?.error);

const sinceFromWire = (value: unknown): string | null => {
  const since = bag(value)?.since;
  return typeof since === "string" ? since : null;
};

const ledgerFromWire = (value: unknown): Ledger | null => {
  const from = bag(value);
  const ledgerId = text(from?.ledgerId);
  if (from === null || ledgerId === "") return null;
  return {
    ledgerId,
    fleet: text(from.fleet, "main"),
    ledgerState: oneOf(from.ledgerState, LEDGER_STATES, "syncing"),
    epoch: count(from.epoch),
    seq: count(from.seq),
    actionableCount: count(from.actionableCount),
    waiterDownSince: sinceFromWire(from.waiterDown),
  };
};

const machineFromWire = (value: unknown): Machine | null => {
  const from = bag(value);
  const machineUid = text(from?.machineUid);
  if (from === null || machineUid === "") return null;
  return {
    machineUid,
    label: text(from.label, machineUid),
    machineState: oneOf(from.machineState, ["connected", "syncing", "stale", "offline"] as const, "offline"),
    heardAt: instant(from.heardAt),
    ledgers: kept(list(from.ledgers).map(ledgerFromWire)),
  };
};

export const metaFromWire = (value: unknown): Meta | null => {
  const from = bag(value);
  if (from === null || typeof from.mode !== "string") return null;
  return {
    mode: oneOf(from.mode, ["local", "hosted"] as const, "hosted"),
    auth: text(from.auth),
    oneWayPolicy: oneOf(from.oneWayPolicy, ["deterministic-local", "signed-hosted", "read-only"] as const, "read-only"),
    machines: kept(list(from.machines).map(machineFromWire)),
    features: list(from.features).filter((item): item is string => typeof item === "string"),
    theme: themeFromWire(from),
  };
};

const healthFromWire = (from: Bag): SeatHealth | null => {
  const waiterDownSince = sinceFromWire(from.waiterDown);
  if (waiterDownSince !== null) return { kind: "waiter_down", since: waiterDownSince };
  const found = (
    [
      ["undelivered", "not_delivered"],
      ["deliveredUnread", "delivered_unread"],
      ["quiet", "quiet"],
    ] as const
  ).find(([name]) => bag(from[name]) !== null);
  if (found === undefined) return null;
  return { kind: found[1], since: text(bag(from[found[0]])?.since) };
};

const seatFromWire = (value: unknown): Seat | null => {
  const from = bag(value);
  const bot = bag(from?.bot);
  const seatId = text(bot?.id);
  if (from === null || bot === null || seatId === "") return null;
  return {
    seatId,
    name: text(bot.name, seatId),
    preview: text(from.preview),
    lastAt: textOrNull(from.at),
    lastId: textOrNull(from.last),
    unread: from.unread === true,
    rev: count(from.rev),
    health: healthFromWire(from),
  };
};

export const seatsFromWire = (value: unknown): ReadonlyArray<Seat> => kept(list(value).map(seatFromWire));

export const kindOfMime = (mime: string): Attachment["kind"] =>
  mime.startsWith("image/") ? "image" : mime.startsWith("video/") ? "video" : mime.startsWith("text/html") ? "html" : "file";

const attachmentFromWire = (value: unknown): Attachment | null => {
  const from = bag(value);
  const sha256 = text(from?.sha256);
  if (from === null || !SHA256.test(sha256)) return null;
  const mime = text(from.mime, "application/octet-stream");
  return { kind: kindOfMime(mime), sha256, name: text(from.name, sha256.slice(0, 12)), mime, bytes: count(from.size) };
};

export const uploadFromWire = (value: unknown, name: string): Attachment | null => {
  const from = bag(value);
  return from === null ? null : attachmentFromWire({ sha256: from.sha256, mime: from.mime, size: from.size, name });
};

const senderFromWire = (value: unknown): Sender => (value === "captain" ? "captain" : "seat");

export const messageFromWire = (value: unknown, seatId: string, seatName: string): Message | null => {
  const from = bag(value);
  const id = text(from?.id);
  if (from === null || id === "") return null;
  const sender = senderFromWire(from.from);
  const quote = bag(from.quote);
  const quoted = text(quote?.id);
  const forwarded = bag(from.forwardedFrom);
  const receipt = bag(from.receipt);
  const at = textOrNull(from.at);
  return {
    id,
    seatId,
    sender,
    text: text(from.text),
    quotes:
      quote === null || quoted === ""
        ? []
        : [
            {
              messageId: quoted,
              seatId,
              author: quote.from === "captain" ? "Captain" : seatName,
              text: text(quote.text),
              start: -1,
              end: -1,
              prefix: "",
              suffix: "",
            },
          ],
    cardRef:
      quote === null || typeof quote.cardId !== "string"
        ? null
        : { cardId: quote.cardId, version: count(quote.version, 1) },
    attachments: kept(list(from.attachments).map(attachmentFromWire)),
    forwardedFrom:
      forwarded === null || text(forwarded.messageId) === ""
        ? null
        : {
            seatId: text(forwarded.seatId),
            messageId: text(forwarded.messageId),
            sender: senderFromWire(forwarded.from),
            sentAt: textOrNull(forwarded.at),
            textSha256: text(forwarded.textSha256),
          },
    clientId: textOrNull(from.clientId),
    sentAt: textOrNull(receipt?.sentAt) ?? at,
    deliveredAt: textOrNull(receipt?.deliveredAt),
    readAt: textOrNull(receipt?.readAt),
    failed: false,
    streaming: false,
  };
};

export const threadFromWire = (value: unknown, seatId: string): ThreadPage | null => {
  const from = bag(value);
  if (from === null || !Array.isArray(from.messages)) return null;
  const name = text(bag(from.bot)?.name, seatId);
  return {
    messages: kept(from.messages.map((item) => messageFromWire(item, seatId, name))),
    older: from.older === true,
  };
};

const sortFromWire = (value: unknown): readonly [number, number, number, number] => {
  const items = list(value);
  return [count(items[0], 1), count(items[1], 1), count(items[2]), count(items[3])];
};

const riskFromWire = (value: unknown): RiskRow | null => {
  const from = bag(value);
  if (from === null || text(from.axis) === "") return null;
  const level = from.level;
  return {
    axis: text(from.axis),
    level: level === 1 || level === 2 || level === 3 ? level : null,
    source: from.source === "LEDGER" ? "LEDGER" : "CLAIMED",
    detail: text(from.detail),
  };
};

const proofFromWire = (value: unknown): ProofItem | null => {
  const from = bag(value);
  if (from === null) return null;
  return {
    kind: text(from.kind, "file"),
    label: text(from.label),
    sha256: text(from.sha256),
    bytes: count(from.bytes),
    verified: from.verified === true,
    here: from.available === true,
  };
};

const optionFromWire = (value: unknown, door: Door): CardOption | null => {
  const from = bag(value);
  const key = text(from?.key);
  if (from === null || key === "") return null;
  return {
    key,
    label: text(from.label, key),
    door: from.door === "one_way" || from.door === "two_way" ? from.door : door,
  };
};

const answerStateFromWire = (value: unknown): AnswerState => {
  const state = oneOf(value, WIRE_ANSWER_STATES, "pending");
  return state === "pending" ? "open" : state;
};

const isRetryable = (value: unknown): value is RetryableState =>
  value === "expired" || value === "voided" || value === "rejected";

const lastAttemptFromWire = (from: Bag): LastAttempt | null => {
  const state = from.answerState;
  return isRetryable(state) ? { state, reason: text(bag(bag(from.answer)?.detail)?.reason) } : null;
};

const resolutionFromWire = (value: unknown): Resolution | null => {
  const from = bag(value);
  if (from === null) return null;
  const detail = bag(from.detail) ?? {};
  return { by: text(detail.by), option: text(detail.option), at: instant(detail.at) ?? instant(from.at) ?? "" };
};

const fleetCardFromWire = (value: unknown, projects: ReadonlyMap<string, string>): Card | null => {
  const from = bag(value);
  const id = text(from?.id);
  const origin = bag(from?.origin);
  if (from === null || origin === null || id === "") return null;
  const door: Door = from.door === "one_way" ? "one_way" : "two_way";
  const asker = text(origin.commander);
  const ledgerId = text(origin.ledgerId);
  const epoch = count(from.epoch);
  const askId = text(origin.askId);
  const lastAttempt = lastAttemptFromWire(from);
  const answerState = lastAttempt === null ? answerStateFromWire(from.answerState) : "open";
  return {
    id,
    origin: {
      kind: "fleet",
      ledgerId,
      machineUid: text(origin.machineUid),
      machineLabel: text(origin.machineLabel),
      fleet: text(origin.fleet),
      askId,
      askRef: `${ledgerId}:${epoch}:${askId}`,
      rawCardId: text(origin.rawCardId),
      asker: asker === "" ? null : { seatId: asker, home: origin.commanderHome === "local" ? "local" : "hosted" },
    },
    epoch,
    rev: count(from.rev),
    offerHash: text(from.offerHash),
    sort: sortFromWire(from.sort),
    door,
    project: projects.get(id) ?? "",
    title: text(from.title),
    effect: text(from.effect),
    whatChanged: list(from.whatChanged).filter((item): item is string => typeof item === "string"),
    body: "",
    options: kept(list(from.options).map((item) => optionFromWire(item, door))),
    proof: kept(list(from.proof).map(proofFromWire)),
    risk: kept(list(from.risk).map(riskFromWire)),
    answerState,
    ledgerState: oneOf(from.ledgerState, LEDGER_STATES, "syncing"),
    resolution: answerState === "open" ? null : resolutionFromWire(from.answer),
    lastAttempt,
    asOf: sourceTime(from),
  };
};

const seatCardFromWire = (value: unknown): Card | null => {
  const from = bag(value);
  const id = text(from?.id);
  const seatId = text(from?.seatId);
  if (from === null || id === "" || seatId === "") return null;
  const answerState = answerStateFromWire(from.answerState);
  return {
    id,
    origin: {
      kind: "seat",
      ledgerId: "",
      machineUid: "",
      machineLabel: "",
      fleet: "",
      askId: "",
      askRef: "",
      rawCardId: id.includes(":") ? id.split(":").slice(2).join(":") : id,
      asker: { seatId, home: "local" },
    },
    epoch: 0,
    rev: count(from.rev),
    offerHash: "",
    sort: sortFromWire(from.sort),
    door: "two_way",
    project: "",
    title: text(from.title),
    effect: "",
    whatChanged: [],
    body: text(from.body),
    options: kept(list(from.options).map((item) => optionFromWire(item, "two_way"))),
    proof: [],
    risk: [],
    answerState,
    ledgerState: "current",
    resolution: answerState === "open" ? null : { by: "", option: "", at: "" },
    lastAttempt: null,
    asOf: sourceTime(from),
  };
};

const askFromWire = (value: unknown): Ask | null => {
  const from = bag(value);
  const id = text(from?.id);
  if (from === null || id === "") return null;
  const stage = Math.min(5, Math.max(1, count(from.stage, 1)));
  return {
    id,
    askId: text(from.askId),
    ledgerId: text(from.ledgerId),
    epoch: count(from.epoch),
    machineLabel: text(from.machineLabel),
    fleet: text(from.fleet),
    title: text(from.title),
    project: text(from.project),
    stage,
    stageName: text(from.stageName, STAGES[stage - 1]),
    lifecycle: oneOf(from.lifecycle, LIFECYCLES, "active"),
    door: from.door === "one_way" ? "one_way" : "two_way",
    waitingOn: oneOf(from.waitingOn, ["captain", "commander", "worker", "none"] as const, "none"),
    stageEnteredAt: instant(from.stageEnteredAt),
    cardId: textOrNull(from.cardId),
    sort: sortFromWire(from.sort),
    ledgerState: oneOf(from.ledgerState, LEDGER_STATES, "syncing"),
  };
};

const projectFromWire = (value: unknown): ProjectSummary | null => {
  const from = bag(value);
  if (from === null || typeof from.project !== "string") return null;
  const counts = bag(from.counts) ?? {};
  return {
    project: from.project,
    counts: {
      waiting: count(counts.waiting),
      active: count(counts.active),
      stalled: count(counts.stalled),
      done: count(counts.done),
    },
    lanes: list(from.lanes).filter((item): item is string => typeof item === "string"),
  };
};

const queueEntryFromWire = (value: unknown): QueueEntry | null => {
  const from = bag(value);
  const cardId = text(from?.cardId);
  if (from === null || cardId === "") return null;
  return {
    cardId,
    kind: from.kind === "seat" ? "seat" : "fleet",
    sort: sortFromWire(from.sort),
    askId: textOrNull(from.askId),
    ledgerId: textOrNull(from.ledgerId),
    actionable: from.actionable === true,
  };
};

export const fleetsFromWire = (fleets: unknown, seatCards: unknown): Fleets => {
  const from = bag(fleets) ?? {};
  const asks = kept(list(from.asks).map(askFromWire));
  const projectOf = new Map(asks.flatMap((ask) => (ask.cardId === null ? [] : [[ask.cardId, ask.project] as const])));
  return {
    machines: kept(list(from.machines).map(machineFromWire)),
    asks,
    projects: kept(list(from.projects).map(projectFromWire)),
    queue: kept(list(from.queue).map(queueEntryFromWire)),
    cards: [
      ...kept(list(from.cards).map((item) => fleetCardFromWire(item, projectOf))),
      ...kept(list(bag(seatCards)?.cards).map(seatCardFromWire)),
    ],
  };
};

export const stepUpFromWire = (location: string | null): string =>
  location !== null && STEP_UP_LOCATION.test(location) ? location : STEP_UP_HREF;

export const answerFromWire = (status: number, value: unknown): AnswerOutcome => {
  const from = bag(value) ?? {};
  const error = text(from.error);
  if (error === "hold_superseded") {
    return { outcome: "hold_superseded", currentRev: typeof from.currentRev === "number" ? from.currentRev : null };
  }
  if (error === "ledger_not_current") {
    return {
      outcome: "ledger_not_current",
      ledgerState: LEDGER_STATES.includes(from.ledgerState as LedgerState) ? (from.ledgerState as LedgerState) : null,
    };
  }
  if (error === "read_only_decisions") return { outcome: "read_only" };
  if (error === "key_conflict") return { outcome: "key_conflict" };
  if (status < 200 || status >= 300) return { outcome: "unknown" };
  const state = oneOf(from.answerState, WIRE_ANSWER_STATES, "unknown");
  if (state === "pending") return { outcome: "pending" };
  if (state === "applied") return { outcome: "applied" };
  if (state === "already_resolved") return { outcome: "already_resolved", resolution: resolutionFromWire(from) };
  if (state === "superseded") return { outcome: "hold_superseded", currentRev: null };
  if (state === "unknown") return { outcome: "unknown" };
  return { outcome: "refused", state, reason: text(bag(from.detail)?.reason) };
};

const credentialFromWire = (value: unknown): Credential | null => {
  const from = bag(value);
  const credentialId = text(from?.credentialId);
  if (from === null || credentialId === "") return null;
  return {
    credentialId,
    kind: oneOf(from.kind, CREDENTIAL_KINDS, "plain"),
    label: text(from.label, credentialId),
    seatId: textOrNull(from.seatId),
    realm: textOrNull(from.realm),
    machineUid: textOrNull(from.machineUid),
    pushTier: oneOf(from.pushTier, PUSH_TIERS, "B"),
    createdAt: instant(from.createdAt),
    revokedAt: instant(from.revokedAt),
  };
};

export const credentialsFromWire = (value: unknown): ReadonlyArray<Credential> =>
  kept(list(bag(value)?.credentials).map(credentialFromWire));

export const mintFromWire = (status: number, value: unknown): MintOutcome => {
  const from = bag(value) ?? {};
  const credentialId = text(from.credentialId);
  const token = text(from.token);
  if (status >= 200 && status < 300 && credentialId !== "" && token !== "") {
    return { outcome: "minted", credentialId, token };
  }
  return status === 400 ? { outcome: "invalid" } : { outcome: "unknown" };
};

export const revokeFromWire = (status: number, value: unknown): RevokeOutcome => {
  const revoked = bag(value)?.revoked;
  if (status < 200 || status >= 300 || typeof revoked !== "boolean") return { outcome: "unknown" };
  return revoked ? { outcome: "revoked" } : { outcome: "already_revoked" };
};

export const eventFromWire = (name: string, value: unknown): QdEvent | null => {
  const from = bag(value) ?? {};
  if (name === "reset_required") return { kind: "reset" };
  if (name === "refresh") {
    const chats = from.chats === true;
    return { kind: "stale", chats, threads: chats, fleets: from.cards === true };
  }
  if (name === "fleets") return { kind: "stale", chats: true, threads: false, fleets: true };
  if (name === "answer" || name === "media") return { kind: "stale", chats: false, threads: false, fleets: true };
  if (name === "preferences") {
    const theme = themeFromWire(from);
    return theme === null ? null : { kind: "preferences", theme };
  }
  return null;
};
