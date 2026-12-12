import { openingQuote, parseMarkdown, plainText, stamp } from "@quarterdeck/client-runtime";
import type { Quote } from "@quarterdeck/contracts";

import { type App, copyText } from "../../state/app.ts";
import { focusComposer } from "../../ui/kit.tsx";
import { bodyOf, modelOf, ROW } from "./dom.ts";

export type RowAction =
  | "reply"
  | "copy"
  | "forward"
  | "select"
  | "check"
  | "more"
  | "zoom"
  | "quote-ref"
  | "source"
  | "retry"
  | "select-text"
  | "copy-quote"
  | "select-to";

const rowElement = (key: string): HTMLElement | null =>
  document.querySelector<HTMLElement>(`${ROW}[data-key="${CSS.escape(key)}"]`);

export const quoteOfRow = (app: App, key: string): Quote | null => {
  const message = app.message(key);
  if (message === null) return null;
  const row = rowElement(key);
  const body = row === null ? null : bodyOf(row);
  const source = body === null ? plainText(parseMarkdown(message.text)) : modelOf(body).text;
  const base = {
    messageId: message.id,
    seatId: message.seatId,
    author: message.sender === "captain" ? "Captain" : app.seatName(message.seatId),
  };
  const quote = openingQuote(source, base);
  if (quote !== null) return quote;
  const name = message.attachments[0]?.name ?? "message";
  return { ...base, text: name, start: 0, end: 0, prefix: "", suffix: "" };
};

export const replyTo = (app: App, key: string): void => {
  const quote = quoteOfRow(app, key);
  if (quote === null) return;
  app.addQuotes(quote.seatId, [quote]);
  focusComposer();
};

export const forwardKeys = (app: App, key: string | null): void => {
  const state = app.store.getState();
  const picked = app.selectedKeys();
  const keys = picked.length > 0 && (key === null || picked.includes(key)) ? picked : key === null ? [] : [key];
  if (keys.length === 0 || state.openSeat === null) return;
  app.setOverlay({ t: "forward", seatId: state.openSeat, keys });
};

export const selectTextOf = (app: App, key: string): void => {
  app.setSelectText(key);
  const row = rowElement(key);
  const body = row === null ? null : bodyOf(row);
  if (body === null) return;
  requestAnimationFrame(() => {
    const range = document.createRange();
    range.selectNodeContents(body);
    const selection = window.getSelection();
    selection?.removeAllRanges();
    selection?.addRange(range);
  });
};

export const act = (
  app: App,
  action: RowAction,
  key: string,
  actor: HTMLElement | null,
  shift: boolean,
): void => {
  const message = app.message(key);
  if (message === null) return;
  switch (action) {
    case "reply":
      replyTo(app, key);
      return;
    case "copy":
      void app.copyKeys([key]);
      return;
    case "forward":
      forwardKeys(app, key);
      return;
    case "select":
      app.toggleSelect(key, false);
      return;
    case "check":
      app.toggleSelect(key, shift);
      return;
    case "more": {
      const box = actor?.getBoundingClientRect();
      if (box !== undefined) app.setOverlay({ t: "menu", key, left: box.right, top: box.bottom, bottom: box.top });
      return;
    }
    case "zoom":
      app.setOverlay({ t: "lightbox", src: actor?.dataset.src ?? "", alt: actor?.dataset.alt ?? "" });
      return;
    case "quote-ref": {
      const quote = message.quotes[Number(actor?.dataset.index ?? 0)];
      if (quote !== undefined) app.jumpTo(quote.seatId === "" ? message.seatId : quote.seatId, quote.messageId, quote);
      return;
    }
    case "source":
      if (message.forwardedFrom !== null) {
        app.jumpTo(message.forwardedFrom.seatId, message.forwardedFrom.messageId, null);
      }
      return;
    case "retry":
      app.retry(key);
      return;
    case "select-text":
      selectTextOf(app, key);
      return;
    case "copy-quote": {
      const author = message.sender === "captain" ? "Captain" : app.seatName(message.seatId);
      const quoted = message.text
        .split("\n")
        .map((line) => `> ${line}`)
        .join("\n");
      void copyText(`${quoted}\n> ${author} ${stamp(message.sentAt)}`).then((copied) =>
        app.say(copied ? "Copied as a quote" : "Copy was refused by the browser"),
      );
      return;
    }
    case "select-to":
      app.toggleSelect(key, true);
  }
};
