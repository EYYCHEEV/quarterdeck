import type { Message } from "@quarterdeck/contracts";

export type Receipt = "failed" | "queued" | "sent" | "delivered" | "read";

export const receiptOf = (message: Message): Receipt => {
  if (message.failed) return "failed";
  if (message.readAt !== null) return "read";
  if (message.deliveredAt !== null) return "delivered";
  if (message.sentAt !== null) return "sent";
  return "queued";
};

export const rowKeyOf = (message: Pick<Message, "id" | "sender" | "clientId">): string =>
  message.sender === "captain" && message.clientId !== null ? `c:${message.clientId}` : message.id;

export const mergeMessage = (held: Message | undefined, next: Message): Message => {
  if (held === undefined) return next;
  const sentAt = held.sentAt ?? next.sentAt;
  const merged: Message = {
    ...next,
    id: held.sentAt !== null && next.sentAt === null ? held.id : next.id,
    sentAt,
    deliveredAt: held.deliveredAt ?? next.deliveredAt,
    readAt: held.readAt ?? next.readAt,
    failed: sentAt === null && next.failed,
  };
  const unchanged =
    held.id === merged.id &&
    held.text === merged.text &&
    held.sentAt === merged.sentAt &&
    held.deliveredAt === merged.deliveredAt &&
    held.readAt === merged.readAt &&
    held.failed === merged.failed &&
    held.streaming === merged.streaming &&
    held.quotes.length === merged.quotes.length &&
    held.attachments.length === merged.attachments.length;
  return unchanged ? held : merged;
};
