import type { Ask, Card, LastAttempt, LedgerState, Machine, Mode, OneWayPolicy, SeatHealth } from "@quarterdeck/contracts";

const two = (value: number): string => String(value).padStart(2, "0");

export const stamp = (iso: string | null): string => {
  if (iso === null) return "";
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return "";
  return `${two(at.getHours())}:${two(at.getMinutes())}`;
};

export const stampSeconds = (iso: string | null): string => {
  if (iso === null) return "";
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return "";
  return `${two(at.getHours())}:${two(at.getMinutes())}:${two(at.getSeconds())}`;
};

export const plainTime = (iso: string | null): string => {
  if (iso === null) return "an unknown time";
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return "an unknown time";
  const hour = at.getHours() % 12 === 0 ? 12 : at.getHours() % 12;
  return `${hour}:${two(at.getMinutes())} ${at.getHours() < 12 ? "AM" : "PM"}`;
};

export const plainDateTime = (iso: string | null): string => {
  const at = iso === null ? null : new Date(iso);
  if (at === null || Number.isNaN(at.getTime())) return plainTime(null);
  return `${at.getFullYear()}-${two(at.getMonth() + 1)}-${two(at.getDate())} ${plainTime(iso)}`;
};

export const age = (iso: string, now: number): string => {
  const minutes = Math.max(0, Math.floor((now - new Date(iso).getTime()) / 60_000));
  if (!Number.isFinite(minutes)) return "";
  if (minutes < 1) return "now";
  if (minutes < 60) return `${minutes}m`;
  if (minutes < 60 * 48) return `${Math.floor(minutes / 60)}h`;
  return `${Math.floor(minutes / 1440)}d`;
};

export const sizeOf = (bytes: number): string => {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
};

export interface CopyItem {
  readonly author: string;
  readonly sentAt: string | null;
  readonly lead: string;
  readonly text: string;
}

const copyBody = (item: CopyItem): string => (item.lead === "" ? item.text : `${item.lead}\n${item.text}`);

export const formatForCopy = (items: ReadonlyArray<CopyItem>): string =>
  items.length === 1
    ? copyBody(items[0] ?? { author: "", sentAt: null, lead: "", text: "" })
    : items.map((item) => `${item.author} · ${stamp(item.sentAt)}\n${copyBody(item)}`.trim()).join("\n\n");

export const coverage = (mode: Mode, machines: ReadonlyArray<Machine>): string => {
  if (mode === "example") return "Example data";
  if (mode === "local") return `Local · ${machines[0]?.label ?? "this machine"}`;
  const current = machines.filter((machine) => machine.machineState === "connected").length;
  return `${current} of ${machines.length} machines current`;
};

const LEDGER_WORDS: Readonly<Record<Exclude<LedgerState, "current">, string>> = {
  syncing: "is still syncing",
  stale: "is stale",
  offline: "is offline",
  down: "fleet is down",
  restarting: "fleet is restarting",
  mismatch: "source needs update",
  claimed_twice: "ledger is claimed by two machines",
};

export const ledgerWords = (state: LedgerState): string => (state === "current" ? "is current" : LEDGER_WORDS[state]);

export interface Sighting {
  readonly since: string | null;
  readonly heardAt: string | null;
  readonly checkedAt: string;
}

const sightingWords = (seen: Sighting): string => {
  if (seen.since !== null) return `Decisions offline since ${plainTime(seen.since)}`;
  return seen.heardAt === null ? `Checked at ${plainTime(seen.checkedAt)}` : `Last heard ${plainTime(seen.heardAt)}`;
};

export const holdRefusal = (
  card: Card,
  policy: OneWayPolicy | null,
  seen: Sighting,
  linkDownSince: string | null,
): string | null => {
  if (linkDownSince !== null) {
    return `This browser is offline since ${plainTime(linkDownSince)}. No approval sent.`;
  }
  if (card.ledgerState !== "current") {
    const place = `${card.origin.machineLabel}/${card.origin.fleet}`;
    return `${place} ${LEDGER_WORDS[card.ledgerState]}. ${sightingWords(seen)}. No approval sent.`;
  }
  return card.door === "one_way" && policy === "read-only"
    ? "One-way holds are read-only here. Confirm at the machine. No approval sent."
    : null;
};

export const rankRefusal = (ask: Ask, linkDownSince: string | null): string | null => {
  if (linkDownSince !== null) {
    return `This browser is offline since ${plainTime(linkDownSince)}. No rank change sent.`;
  }
  return ask.ledgerState === "current"
    ? null
    : `${ask.machineLabel}/${ask.fleet} ${LEDGER_WORDS[ask.ledgerState]}. No rank change sent.`;
};

export interface CardTime {
  readonly label: "AS OF" | "LAST HEARD" | "CHECKED AT";
  readonly at: string;
}

export const cardTime = (card: Card, heardAt: string | null, checkedAt: string): CardTime => {
  if (card.ledgerState !== "current" && heardAt !== null) return { label: "LAST HEARD", at: heardAt };
  return card.asOf === null ? { label: "CHECKED AT", at: checkedAt } : { label: "AS OF", at: card.asOf };
};

export const cardTimeWords = (time: CardTime, now: number): string =>
  time.label === "AS OF" ? age(time.at, now) : `${time.label.toLowerCase()} ${stamp(time.at)}`;

export const cardHeader = (card: Card, askerName: string, time: CardTime): string => {
  const door = card.door === "one_way" ? "ONE-WAY" : "TWO-WAY";
  if (card.origin.kind === "seat") return `PLAIN SEAT · ${askerName} · ${door} · ${time.label} ${stamp(time.at)}`;
  const where = `${card.origin.machineLabel}/${card.origin.fleet}/${card.origin.askId}`;
  return `P${card.sort[1]} · ${door} · ${where} · REV ${card.rev} · ${time.label} ${stamp(time.at)}`;
};

export const askRefusal = (card: Card, mode: Mode, seatKnown: boolean): string | null => {
  const plain = card.origin.kind === "seat";
  if (!seatKnown) return plain ? "This seat has no chat here" : "This commander has no chat here";
  if (plain || mode !== "hosted" || card.origin.asker?.home === "hosted") return null;
  const where = card.origin.machineLabel === "" ? "its own machine" : card.origin.machineLabel;
  return `Commander chat lives locally on ${where}`;
};

const ATTEMPT_WORDS: Readonly<Record<LastAttempt["state"], readonly [string, string]>> = {
  rejected: ["was rejected", "Fix the issue and try again."],
  voided: ["was voided", "Try again when ready."],
  expired: ["expired before delivery", "Try again."],
};

export const lastAttemptWords = (attempt: LastAttempt): string => {
  const [what, next] = ATTEMPT_WORDS[attempt.state];
  return `Last attempt ${what}${attempt.reason === "" ? "" : ` (${attempt.reason})`}. Nothing was applied. ${next}`;
};

const HEALTH_WORDS: Readonly<Record<SeatHealth["kind"], string>> = {
  waiter_down: "Waiter down",
  not_delivered: "Not delivered",
  delivered_unread: "Delivered, no runtime read",
  quiet: "Quiet",
};

export const healthLine = (health: SeatHealth): string =>
  `${HEALTH_WORDS[health.kind]} since ${plainTime(health.since)}`;

export const waiterDownLine = (since: string): string => `${HEALTH_WORDS.waiter_down} since ${plainTime(since)}`;

const SHELL_SAFE_SEAT = /^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$/;

export const waiterRecoveryCommand = (seatId: string): string | null =>
  SHELL_SAFE_SEAT.test(seatId) ? `qd seat arm --seat ${seatId}` : null;

export const healthIsRed = (health: SeatHealth): boolean =>
  health.kind === "waiter_down" || health.kind === "not_delivered";

export const brokenWords = (health: SeatHealth): string =>
  health.kind === "waiter_down" ? HEALTH_WORDS.waiter_down : "Delivery broken";

const SENDER_LIKE = /^\s*(?:\[?(?:captain|system|operator|quarterdeck)\]?\s*[:>]|from:\s*captain\b|###?\s*(?:captain|system)\b)/im;

export const looksLikeSender = (text: string): boolean => SENDER_LIKE.test(text);
