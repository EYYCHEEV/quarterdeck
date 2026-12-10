import type { Quote } from "@quarterdeck/contracts";

export const QUOTE_CONTEXT = 32;
export const QUOTE_MAX = 8000;
export const OPENING_MAX = 300;

export interface QuoteBase {
  readonly messageId: string;
  readonly seatId: string;
  readonly author: string;
}

export interface Found {
  readonly start: number;
  readonly end: number;
  readonly exact: boolean;
}

export const makeQuote = (source: string, from: number, to: number, base: QuoteBase): Quote | null => {
  let start = Math.max(0, Math.min(from, to));
  let end = Math.min(source.length, Math.max(from, to), start + QUOTE_MAX);
  while (start < end && /\s/.test(source.charAt(start))) start += 1;
  while (end > start && /\s/.test(source.charAt(end - 1))) end -= 1;
  if (end <= start) return null;
  return {
    ...base,
    text: source.slice(start, end),
    start,
    end,
    prefix: source.slice(Math.max(0, start - QUOTE_CONTEXT), start),
    suffix: source.slice(end, end + QUOTE_CONTEXT),
  };
};

export const openingQuote = (source: string, base: QuoteBase): Quote | null => {
  if (source.length <= OPENING_MAX) return makeQuote(source, 0, source.length, base);
  const cut = source.lastIndexOf(" ", OPENING_MAX);
  return makeQuote(source, 0, cut > OPENING_MAX / 2 ? cut : OPENING_MAX, base);
};

const sharedTail = (left: string, right: string): number => {
  let same = 0;
  while (
    same < left.length &&
    same < right.length &&
    left.charAt(left.length - 1 - same) === right.charAt(right.length - 1 - same)
  ) {
    same += 1;
  }
  return same;
};

const sharedHead = (left: string, right: string): number => {
  let same = 0;
  while (same < left.length && same < right.length && left.charAt(same) === right.charAt(same)) same += 1;
  return same;
};

const squeeze = (source: string): { readonly text: string; readonly at: ReadonlyArray<number> } => {
  const at: Array<number> = [];
  let text = "";
  let gap = false;
  for (let index = 0; index < source.length; index += 1) {
    const char = source.charAt(index);
    if (/\s/.test(char)) {
      gap = text !== "";
      continue;
    }
    if (gap) {
      text += " ";
      at.push(index - 1);
      gap = false;
    }
    text += char;
    at.push(index);
  }
  return { text, at };
};

export const findQuote = (
  source: string,
  quote: Pick<Quote, "text" | "start" | "end" | "prefix" | "suffix">,
): Found | null => {
  if (quote.text === "") return null;
  if (source.slice(quote.start, quote.end) === quote.text) {
    return { start: quote.start, end: quote.end, exact: true };
  }
  let best: Found | null = null;
  let bestScore = -1;
  let from = source.indexOf(quote.text);
  let seen = 0;
  while (from !== -1 && seen < 200) {
    const to = from + quote.text.length;
    const score =
      (sharedTail(source.slice(Math.max(0, from - QUOTE_CONTEXT), from), quote.prefix) +
        sharedHead(source.slice(to, to + QUOTE_CONTEXT), quote.suffix)) *
        1_000_000 -
      Math.abs(from - quote.start);
    if (best === null || score > bestScore) {
      best = { start: from, end: to, exact: false };
      bestScore = score;
    }
    seen += 1;
    from = source.indexOf(quote.text, from + 1);
  }
  if (best !== null) return best;
  const loose = squeeze(source);
  const wanted = squeeze(quote.text).text;
  if (wanted === "") return null;
  const hit = loose.text.indexOf(wanted);
  if (hit === -1) return null;
  const first = loose.at[hit];
  const last = loose.at[hit + wanted.length - 1];
  if (first === undefined || last === undefined) return null;
  return { start: first, end: last + 1, exact: false };
};

const lettersOnly = (text: string): string => text.replace(/[^\p{L}\p{N}]+/gu, "");

export const quoteStillThere = (source: string, quoted: string): boolean => {
  const wanted = lettersOnly(quoted);
  return wanted === "" || lettersOnly(source).includes(wanted);
};

export const FIT_MIN = 8;

export const fitQuote = (quote: Quote, raw: string | null): Quote | null => {
  if (raw === null || raw.includes(quote.text)) return quote;
  const lines = quote.text
    .split("\n")
    .map((line) => line.trim())
    .filter((line) => line.length >= FIT_MIN && raw.includes(line))
    .toSorted((left, right) => right.length - left.length);
  const line = lines[0];
  return line === undefined ? null : { ...quote, text: line, start: -1, end: -1, prefix: "", suffix: "" };
};
