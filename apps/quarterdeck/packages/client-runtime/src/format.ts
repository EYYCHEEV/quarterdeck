import type { Ask, Card, LedgerState, Machine, Mode, OneWayPolicy, SeatHealth } from "@quarterdeck/contracts";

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

export const holdRefusal = (
  card: Card,
  policy: OneWayPolicy | null,
  since: string | null,
  linkDownSince: string | null,
): string | null => {
  if (linkDownSince !== null) {
    return `This browser is offline since ${plainTime(linkDownSince)}. No approval sent.`;
  }
  if (card.ledgerState !== "current") {
    const place = `${card.origin.machineLabel}/${card.origin.fleet}`;
    return `${place} ${LEDGER_WORDS[card.ledgerState]}. Decisions offline since ${plainTime(since)}. No approval sent.`;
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

export const cardHeader = (card: Card, askerName: string): string => {
  const door = card.door === "one_way" ? "ONE-WAY" : "TWO-WAY";
  if (card.origin.kind === "seat") return `PLAIN SEAT · ${askerName} · ${door} · AS OF ${stamp(card.asOf)}`;
  const where = `${card.origin.machineLabel}/${card.origin.fleet}/${card.origin.askId}`;
  return `P${card.sort[1]} · ${door} · ${where} · REV ${card.rev} · AS OF ${stamp(card.asOf)}`;
};

const HEALTH_WORDS: Readonly<Record<SeatHealth["kind"], string>> = {
  not_delivered: "Not delivered",
  delivered_unread: "Delivered, no runtime read",
  quiet: "Quiet",
};

export const healthLine = (health: SeatHealth): string =>
  `${HEALTH_WORDS[health.kind]} since ${plainTime(health.since)}`;

export const healthIsRed = (health: SeatHealth): boolean => health.kind === "not_delivered";

const SENDER_LIKE = /^\s*(?:\[?(?:captain|system|operator|quarterdeck)\]?\s*[:>]|from:\s*captain\b|###?\s*(?:captain|system)\b)/im;

export const looksLikeSender = (text: string): boolean => SENDER_LIKE.test(text);
