import { fleetsFromWire } from "@quarterdeck/contracts";
import { describe, expect, it } from "vite-plus/test";

import { exampleAsks, exampleCards } from "./fixture.ts";
import { compareQueue, queueOf, sortAsks, sortCards, waitingOnCaptain } from "./queue.ts";

const row = (sort: readonly [number, number, number, number], askId = "a1", ledgerId = "l1") => ({ sort, askId, ledgerId });

describe("the queue order", () => {
  it("orders by each sort field in turn", () => {
    expect(compareQueue(row([0, 9, 9, 9]), row([1, 0, 0, 0]))).toBeLessThan(0);
    expect(compareQueue(row([1, 1, 0, 5]), row([1, 1, -2, 9]))).toBeGreaterThan(0);
    expect(compareQueue(row([1, 1, 0, 5]), row([1, 1, 0, 9]))).toBeLessThan(0);
  });

  it("breaks ties by ask and then by ledger so two machines agree", () => {
    expect(compareQueue(row([1, 1, 0, 5], "a1"), row([1, 1, 0, 5], "a2"))).toBeLessThan(0);
    expect(compareQueue(row([1, 1, 0, 5], "a1", "l2"), row([1, 1, 0, 5], "a1", "l1"))).toBeGreaterThan(0);
    expect(compareQueue(row([1, 1, 0, 5]), row([1, 1, 0, 5]))).toBe(0);
  });

  it("gives the same order whatever order the server sent", () => {
    const cards = exampleCards();
    const asks = exampleAsks();
    expect(sortCards(cards.toReversed()).map((card) => card.id)).toEqual(sortCards(cards).map((card) => card.id));
    expect(sortAsks(asks.toReversed()).map((ask) => ask.id)).toEqual(sortAsks(asks).map((ask) => ask.id));
    expect(sortAsks(asks)[0]?.door).toBe("one_way");
  });

  it("counts what waits on the captain from the server queue, less what was answered since", () => {
    const cards = exampleCards();
    const queue = queueOf(cards, exampleAsks());
    expect(waitingOnCaptain(queue, cards)).toBe(3);
    const answered = cards.map((card, index) => (index === 0 ? { ...card, answerState: "applied" as const } : card));
    expect(waitingOnCaptain(queue, answered)).toBe(2);
    expect(waitingOnCaptain([], cards)).toBe(0);
  });

  it("keeps a docket waiting after an attempt that did not apply, and never one that is settled or unclear", () => {
    const states = ["rejected", "voided", "expired", "applied", "already_resolved", "unknown", "unverifiable"];
    const fleets = fleetsFromWire(
      {
        queue: states.map((state) => ({ cardId: `fleet:l1:3:${state}`, kind: "fleet", actionable: true })),
        cards: states.map((state) => ({ id: `fleet:l1:3:${state}`, origin: {}, ledgerState: "current", answerState: state })),
      },
      null,
    );
    const open = fleets.cards.filter((card) => card.answerState === "open");
    const closed = fleets.cards.filter((card) => card.answerState !== "open");
    expect(open.map((card) => card.lastAttempt?.state)).toEqual(["rejected", "voided", "expired"]);
    expect(closed.map((card) => card.answerState)).toEqual(["applied", "already_resolved", "unknown", "unverifiable"]);
    expect(waitingOnCaptain(fleets.queue, fleets.cards)).toBe(3);
    expect(waitingOnCaptain(fleets.queue, closed)).toBe(0);
  });
});
