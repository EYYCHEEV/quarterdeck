import type { Quote } from "@quarterdeck/contracts";
import { describe, expect, it } from "vite-plus/test";

import { findQuote, fitQuote, makeQuote, OPENING_MAX, openingQuote, QUOTE_MAX, quoteStillThere } from "./quote.ts";

const base = { messageId: "m1", seatId: "alba", author: "Alba" };
const source = "The suite passed.\n\nThe suite passed on the second host too, after the cache was cleared.";

describe("quotes", () => {
  it("trims the selection and keeps the text around it", () => {
    const quote = makeQuote(source, 3, 17, base);
    expect(quote).toMatchObject({ text: " suite passed.".trim(), start: 4, end: 17, prefix: "The ", messageId: "m1" });
    expect(makeQuote(source, 17, 19, base)).toBeNull();
  });

  it("accepts a backwards selection and caps a very long one", () => {
    expect(makeQuote(source, 16, 4, base)?.text).toBe("suite passed");
    expect(makeQuote("x".repeat(QUOTE_MAX + 50), 0, QUOTE_MAX + 50, base)?.text.length).toBe(QUOTE_MAX);
  });

  it("quotes the opening of a long message up to a word break", () => {
    const long = `${"word ".repeat(100)}end`;
    const quote = openingQuote(long, base);
    expect(quote?.text.length).toBeLessThanOrEqual(OPENING_MAX);
    expect(quote?.text.endsWith("word")).toBe(true);
    expect(openingQuote("short", base)?.text).toBe("short");
  });

  it("finds the quoted text where it was taken", () => {
    const quote = makeQuote(source, 4, 16, base) as Quote;
    expect(findQuote(source, quote)).toEqual({ start: 4, end: 16, exact: true });
  });

  it("uses the surrounding text to pick the right repeat after an edit", () => {
    const second = source.indexOf("suite passed", 20);
    const quote = makeQuote(source, second, second + 12, base) as Quote;
    const edited = `Update: ${source}`;
    expect(findQuote(edited, quote)).toEqual({ start: second + 8, end: second + 20, exact: false });
  });

  it("still finds text whose line breaks changed, and reports a miss as null", () => {
    const quote = makeQuote("alpha beta\ngamma", 0, 16, base) as Quote;
    const found = findQuote("say:  alpha   beta gamma!", quote);
    expect(found).not.toBeNull();
    expect("say:  alpha   beta gamma!".slice(found?.start, found?.end)).toBe("alpha   beta gamma");
    expect(findQuote("nothing alike", quote)).toBeNull();
  });

  it("ignores markup when checking that a quote is still in the message", () => {
    expect(quoteStillThere("Run **the suite** now", "Run the suite")).toBe(true);
    expect(quoteStillThere("Run the tests now", "Run the suite")).toBe(false);
  });

  it("fits a rendered quote to the exact source text the server will accept", () => {
    const quote = makeQuote("Run the suite now\nthen deploy the fix", 0, 37, base) as Quote;
    expect(fitQuote(quote, null)).toBe(quote);
    expect(fitQuote(quote, "Run the suite now\nthen deploy the fix")).toBe(quote);
    expect(fitQuote(quote, "Run **the suite** now\n\nthen deploy the fix")?.text).toBe("then deploy the fix");
    expect(fitQuote(quote, "nothing alike")).toBeNull();
  });
});
