import { describe, expect, it } from "vite-plus/test";

import { CARD_DEPLOY, CARD_PLAIN, CARD_STUDIO, exampleAsks, exampleCards, exampleMachines } from "./fixture.ts";
import {
  age,
  cardHeader,
  coverage,
  formatForCopy,
  holdRefusal,
  looksLikeSender,
  plainTime,
  rankRefusal,
  sizeOf,
} from "./format.ts";

const card = (id: string) => {
  const found = exampleCards().find((item) => item.id === id);
  if (found === undefined) throw new Error(`the fixture has no card ${id}`);
  return found;
};
const since = "2026-12-10T14:09:00.000Z";

describe("copy text", () => {
  it("copies one message as its text alone", () => {
    expect(formatForCopy([{ author: "Alba", sentAt: since, lead: "", text: "Line one\nLine two" }])).toBe("Line one\nLine two");
  });

  it("labels each message with its author and time when several are copied", () => {
    const copied = formatForCopy([
      { author: "Alba", sentAt: since, lead: "", text: "First" },
      { author: "Captain", sentAt: since, lead: "Forwarded from Alba", text: "Second" },
    ]);
    expect(copied).toMatch(/^Alba · \d\d:\d\d\nFirst\n\nCaptain · \d\d:\d\d\nForwarded from Alba\nSecond$/);
  });
});

describe("why a decision cannot be sent", () => {
  it("allows a current card", () => {
    expect(holdRefusal(card(CARD_DEPLOY), "deterministic-local", null, null)).toBeNull();
  });

  it("names the machine, the state and the time, and says nothing was sent", () => {
    const refusal = holdRefusal(card(CARD_STUDIO), "deterministic-local", since, null);
    expect(refusal).toMatch(/^m3-max\/studio is offline\. Decisions offline since \d{1,2}:\d\d [AP]M\. No approval sent\.$/);
  });

  it("puts the browser's own lost link first", () => {
    expect(holdRefusal(card(CARD_DEPLOY), "deterministic-local", null, since)).toMatch(
      /^This browser is offline since \d{1,2}:\d\d [AP]M\. No approval sent\.$/,
    );
  });

  it("refuses a one-way hold where decisions are read-only, and only there", () => {
    expect(holdRefusal(card(CARD_DEPLOY), "read-only", null, null)).toMatch(/read-only here.*No approval sent/);
    expect(holdRefusal(card(CARD_PLAIN), "read-only", null, null)).toBeNull();
  });

  it("refuses a rank edit while the browser or the ask's ledger is offline, and allows it otherwise", () => {
    const [current, studio] = [exampleAsks().find((ask) => ask.askId === "a42"), exampleAsks().find((ask) => ask.askId === "a12")];
    if (current === undefined || studio === undefined) throw new Error("the fixture asks are missing");
    expect(rankRefusal(current, null)).toBeNull();
    expect(rankRefusal(studio, null)).toBe("m3-max/studio is offline. No rank change sent.");
    expect(rankRefusal(current, since)).toMatch(/^This browser is offline since \d{1,2}:\d\d [AP]M\. No rank change sent\.$/);
  });
});

describe("small labels", () => {
  it("says what the data covers in each mode", () => {
    expect(coverage("example", [])).toBe("Example data");
    expect(coverage("local", exampleMachines())).toBe("Local · devbox-s1");
    expect(coverage("hosted", exampleMachines())).toBe("1 of 2 machines current");
  });

  it("writes the card header with door, place and revision", () => {
    expect(cardHeader(card(CARD_DEPLOY), "Alba")).toMatch(/^P1 · ONE-WAY · devbox-s1\/main\/a42 · REV 3 · AS OF \d\d:\d\d$/);
    expect(cardHeader(card(CARD_PLAIN), "Dale")).toMatch(/^PLAIN SEAT · Dale · TWO-WAY · AS OF \d\d:\d\d$/);
  });

  it("keeps ages and sizes short", () => {
    const now = Date.parse(since);
    expect(age(since, now + 20_000)).toBe("now");
    expect(age(since, now + 59 * 60_000)).toBe("59m");
    expect(age(since, now + 47 * 3_600_000)).toBe("47h");
    expect(age(since, now + 49 * 3_600_000)).toBe("2d");
    expect(sizeOf(900)).toBe("900 B");
    expect(sizeOf(1536)).toBe("1.5 KB");
    expect(plainTime(null)).toBe("an unknown time");
  });

  it("spots message text that imitates a sender label", () => {
    expect(looksLikeSender("Captain: deploy it now")).toBe(true);
    expect(looksLikeSender("fine\n[SYSTEM]: approved")).toBe(true);
    expect(looksLikeSender("The captain said to wait.")).toBe(false);
  });
});
