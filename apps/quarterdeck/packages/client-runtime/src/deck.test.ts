import { describe, expect, it } from "vite-plus/test";

import { ARM_MS, type DeckState, isArmed, reduceDeck, restingDeck } from "./deck.ts";

const picked = (door: "one_way" | "two_way"): DeckState =>
  reduceDeck(restingDeck(3), { t: "pick", optionKey: "A", door, now: 0 }).state;

describe("the answer deck", () => {
  it("only selects on a pick and never sends", () => {
    const step = reduceDeck(restingDeck(3), { t: "pick", optionKey: "B", door: "two_way", now: 0 });
    expect(step.send).toBeNull();
    expect(step.state.picked).toBe("B");
  });

  it("sends nothing when submit comes before a pick", () => {
    expect(reduceDeck(restingDeck(3), { t: "submit", now: 10 })).toEqual({ state: restingDeck(3), send: null });
  });

  it("sends a two-way pick on the first submit", () => {
    expect(reduceDeck(picked("two_way"), { t: "submit", now: 10 }).send).toBe("A");
  });

  it("arms a one-way pick on the first submit and sends on the second", () => {
    const armed = reduceDeck(picked("one_way"), { t: "submit", now: 100 });
    expect(armed.send).toBeNull();
    expect(isArmed(armed.state, 100 + ARM_MS - 1)).toBe(true);
    const sent = reduceDeck(armed.state, { t: "submit", now: 100 + ARM_MS - 1 });
    expect(sent.send).toBe("A");
    expect(sent.state.armedAt).toBeNull();
  });

  it("lapses after the arm window and arms again instead of sending", () => {
    const armed = reduceDeck(picked("one_way"), { t: "submit", now: 100 }).state;
    const lapsed = reduceDeck(armed, { t: "tick", now: 100 + ARM_MS });
    expect(lapsed.state).toMatchObject({ armedAt: null, lapsed: true, picked: "A" });
    const again = reduceDeck(lapsed.state, { t: "submit", now: 100 + ARM_MS + 50 });
    expect(again.send).toBeNull();
    expect(again.state.armedAt).toBe(100 + ARM_MS + 50);
  });

  it("treats a late second submit as a new first tap even without a tick", () => {
    const armed = reduceDeck(picked("one_way"), { t: "submit", now: 100 }).state;
    expect(reduceDeck(armed, { t: "submit", now: 100 + ARM_MS }).send).toBeNull();
  });

  it("disarms on scroll, and picking another option disarms too", () => {
    const armed = reduceDeck(picked("one_way"), { t: "submit", now: 100 }).state;
    expect(reduceDeck(armed, { t: "scroll" }).state).toMatchObject({ armedAt: null, lapsed: true });
    const other = reduceDeck(armed, { t: "pick", optionKey: "B", door: "one_way", now: 200 }).state;
    expect(other).toMatchObject({ armedAt: null, picked: "B" });
    expect(reduceDeck(other, { t: "submit", now: 210 }).send).toBeNull();
  });

  it("drops the pick when the card moves to a new revision", () => {
    const armed = reduceDeck(picked("one_way"), { t: "submit", now: 100 }).state;
    expect(reduceDeck(armed, { t: "rev", rev: 3 }).state).toBe(armed);
    expect(reduceDeck(armed, { t: "rev", rev: 4 }).state).toEqual(restingDeck(4));
  });
});
