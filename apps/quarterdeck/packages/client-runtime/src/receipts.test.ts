import type { Message } from "@quarterdeck/contracts";
import { describe, expect, it } from "vite-plus/test";

import { mergeMessage, receiptOf, rowKeyOf } from "./receipts.ts";

const base: Message = {
  id: "m1",
  seatId: "alba",
  sender: "captain",
  text: "hello",
  quotes: [],
  cardRef: null,
  attachments: [],
  forwardedFrom: null,
  clientId: "k1",
  sentAt: null,
  deliveredAt: null,
  readAt: null,
  failed: false,
  streaming: false,
};
const sentAt = "2026-12-10T14:00:00.000Z";

describe("receipts", () => {
  it("names the furthest state a message has reached", () => {
    expect(receiptOf(base)).toBe("queued");
    expect(receiptOf({ ...base, failed: true })).toBe("failed");
    expect(receiptOf({ ...base, sentAt })).toBe("sent");
    expect(receiptOf({ ...base, sentAt, deliveredAt: sentAt })).toBe("delivered");
    expect(receiptOf({ ...base, sentAt, deliveredAt: sentAt, readAt: sentAt })).toBe("read");
  });

  it("keys the captain's own rows by client id so the server copy replaces the pending one", () => {
    expect(rowKeyOf(base)).toBe("c:k1");
    expect(rowKeyOf({ ...base, id: "server-9" })).toBe("c:k1");
    expect(rowKeyOf({ ...base, sender: "seat" })).toBe("m1");
    expect(rowKeyOf({ ...base, clientId: null })).toBe("m1");
  });

  it("never moves a receipt backwards when an older copy arrives late", () => {
    const read = { ...base, id: "server-9", sentAt, deliveredAt: sentAt, readAt: sentAt };
    const stale = { ...base, id: "server-9", sentAt };
    expect(receiptOf(mergeMessage(read, stale))).toBe("read");
  });

  it("keeps the server id and clears a failure once the message is sent", () => {
    const sent = { ...base, id: "server-9", sentAt };
    const pendingEcho = { ...base, id: "local-1", failed: true };
    const merged = mergeMessage(sent, pendingEcho);
    expect(merged.id).toBe("server-9");
    expect(merged.failed).toBe(false);
  });

  it("returns the held object when nothing a row shows has changed", () => {
    const held = { ...base, sentAt };
    expect(mergeMessage(held, { ...held })).toBe(held);
    expect(mergeMessage(held, { ...held, text: "hello again" })).not.toBe(held);
    expect(mergeMessage(undefined, held)).toBe(held);
  });
});
