import { describe, expect, it } from "vite-plus/test";

import { EMPTY_SELECTION, extendBy, inOrder, pruneSelection, rangeTo, selectAll, toggleKey } from "./selection.ts";

const order = ["a", "b", "c", "d", "e"];

describe("message selection", () => {
  it("toggles keys and returns to empty when the last key goes", () => {
    const one = toggleKey(EMPTY_SELECTION, "b");
    expect([...one.keys]).toEqual(["b"]);
    expect(toggleKey(one, "b")).toBe(EMPTY_SELECTION);
  });

  it("selects the range from the anchor in either direction", () => {
    const anchored = toggleKey(EMPTY_SELECTION, "d");
    expect([...rangeTo(anchored, "b", order).keys]).toEqual(["b", "c", "d"]);
    expect([...rangeTo(anchored, "e", order).keys]).toEqual(["d", "e"]);
  });

  it("uses the clicked key alone when the anchor has left the thread", () => {
    const anchored = toggleKey(EMPTY_SELECTION, "gone");
    expect([...rangeTo(anchored, "c", order).keys]).toEqual(["c"]);
  });

  it("extends from the cursor one step at a time and shrinks back", () => {
    const start = extendBy(EMPTY_SELECTION, order, 1, "b");
    expect([...start.keys]).toEqual(["b", "c"]);
    const more = extendBy(start, order, 1, null);
    expect([...more.keys]).toEqual(["b", "c", "d"]);
    expect([...extendBy(more, order, -1, null).keys]).toEqual(["b", "c"]);
  });

  it("stops at the ends of the thread", () => {
    const last = toggleKey(EMPTY_SELECTION, "e");
    expect([...extendBy(last, order, 1, null).keys]).toEqual(["e"]);
  });

  it("drops keys that left the thread and keeps thread order for copy", () => {
    const picked = toggleKey(toggleKey(toggleKey(EMPTY_SELECTION, "d"), "a"), "c");
    expect(inOrder(picked, order)).toEqual(["a", "c", "d"]);
    const pruned = pruneSelection(picked, ["a", "b", "d"]);
    expect([...pruned.keys].toSorted()).toEqual(["a", "d"]);
    expect(pruned.cursor).toBeNull();
    expect(pruneSelection(picked, [])).toBe(EMPTY_SELECTION);
    expect(pruneSelection(picked, order)).toBe(picked);
  });

  it("selects every message with the cursor on the newest", () => {
    expect(selectAll(order)).toMatchObject({ anchor: "a", cursor: "e" });
    expect(selectAll([])).toBe(EMPTY_SELECTION);
  });
});
