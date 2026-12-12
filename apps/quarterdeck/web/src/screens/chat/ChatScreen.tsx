import { age, brokenWords, healthIsRed, healthLine, makeQuote, stamp } from "@quarterdeck/client-runtime";
import type { Seat } from "@quarterdeck/contracts";
import { Link, useNavigate, useParams } from "@tanstack/react-router";
import { useEffect, useRef, useState } from "react";

import { Composer } from "../../components/chat/Composer.tsx";
import { copyText } from "../../state/app.ts";
import { useApp, useAppState } from "../../state/context.tsx";
import { CopyRecovery } from "../../ui/CopyRecovery.tsx";
import { focusComposer, Icon } from "../../ui/kit.tsx";
import { forwardKeys, quoteOfRow } from "./actions.ts";
import { bodyOf, modelOf, offsetsIn, paint, rangeIn, ROW, rowOf } from "./dom.ts";
import { Timeline } from "./Timeline.tsx";

export const CHAT_LIST = "~";
const NO_QUOTES: ReadonlyArray<never> = [];
const NO_ATTACHMENTS: ReadonlyArray<never> = [];

export function SeatRow(props: { readonly seat: Seat; readonly here: boolean; readonly rich: boolean; readonly tagged: boolean }) {
  const unread = useAppState((state) => state.unread[props.seat.seatId] ?? 0);
  const { seat } = props;
  const broken = seat.health !== null && healthIsRed(seat.health) ? brokenWords(seat.health) : "";
  return (
    <Link
      to="/chat/$seatId"
      params={{ seatId: seat.seatId }}
      className={props.here ? "qd-seat is-here" : "qd-seat"}
      data-testid={props.tagged ? "chat-row" : undefined}
      data-seat-id={seat.seatId}
      aria-label={seat.name}
      aria-description={[unread > 0 ? "Unread" : "", broken].filter((word) => word !== "").join(", ") || undefined}
      aria-current={props.here ? "page" : undefined}
    >
      <span className="qd-avatar" aria-hidden="true">
        {seat.name.charAt(0).toUpperCase()}
      </span>
      <span className="qd-seat-name">
        {seat.name}
        {unread > 0 ? <i className="qd-new" data-testid="seat-unread" aria-hidden="true" /> : null}
      </span>
      <span className="qd-seat-marks" aria-hidden="true">
        {broken !== "" ? (
          <span data-broken="" data-testid="seat-broken">
            <Icon name="broken" />
          </span>
        ) : null}
      </span>
      {props.rich ? (
        <span className="qd-seat-preview">
          <span>{seat.preview}</span>
          <time className="mono">{seat.lastAt === null ? "" : stamp(seat.lastAt)}</time>
        </span>
      ) : null}
    </Link>
  );
}

function ChatList() {
  const seats = useAppState((state) => state.seats);
  const railed = useAppState((state) => state.railed);
  if (railed) {
    return (
      <div className="qd-col" data-testid="chat-pick">
        <header className="qd-head">
          <h1>Chats</h1>
        </header>
        <p className="qd-empty">
          Pick a seat on the left to open its chat. <kbd>Ctrl</kbd> <kbd>K</kbd> searches every seat.
        </p>
      </div>
    );
  }
  return (
    <div className="qd-col" data-testid="chat-list">
      <header className="qd-head">
        <h1>Chats</h1>
      </header>
      <nav className="qd-scroll qd-seats" aria-label="Chats">
        {seats.map((seat) => (
          <SeatRow key={seat.seatId} seat={seat} here={false} rich tagged />
        ))}
        {seats.length === 0 ? <p className="qd-empty">No seats have joined yet.</p> : null}
      </nav>
    </div>
  );
}

function BulkBar() {
  const app = useApp();
  const count = useAppState((state) => state.selection.keys.size);
  const quoteAll = (): void => {
    const seatId = app.store.getState().openSeat;
    if (seatId === null) return;
    const quotes = app.selectedKeys().flatMap((key) => quoteOfRow(app, key) ?? []);
    app.addQuotes(seatId, quotes);
    app.clearSelection();
    focusComposer();
  };
  return (
    <div className="qd-bulk" role="toolbar" aria-label="Selected messages" data-testid="bulk-bar">
      <span data-testid="bulk-count" aria-live="polite">
        {count} selected
      </span>
      <button type="button" className="qd-key" data-testid="bulk-copy" onClick={() => void app.copyKeys(app.selectedKeys())}>
        Copy selected
      </button>
      <button type="button" className="qd-key" data-testid="bulk-quote" onClick={quoteAll}>
        Quote all
      </button>
      <button type="button" className="qd-key" data-testid="bulk-forward" onClick={() => forwardKeys(app, null)}>
        Forward selected
      </button>
      <button type="button" className="qd-key" data-testid="bulk-clear" onClick={app.clearSelection}>
        Clear
      </button>
    </div>
  );
}

function FindBar(props: { readonly seatId: string }) {
  const app = useApp();
  const find = useAppState((state) => state.find);
  const keys = useAppState((state) => state.threads[props.seatId]?.keys);
  const needle = find.query.trim().toLowerCase();
  const hits = needle === "" ? [] : (keys ?? []).filter((key) => app.message(key)?.text.toLowerCase().includes(needle));
  const at = hits.length === 0 ? 0 : ((find.at % hits.length) + hits.length) % hits.length;
  const hit = hits[at];
  useEffect(() => {
    if (hit === undefined) {
      paint("qd-find", []);
      return;
    }
    const message = app.message(hit);
    if (message !== null) app.jumpTo(props.seatId, message.id, null);
    const frame = requestAnimationFrame(() => {
      const row = document.querySelector<HTMLElement>(`${ROW}[data-key="${CSS.escape(hit)}"]`);
      const body = row === null ? null : bodyOf(row);
      if (body === null) return;
      const model = modelOf(body);
      const ranges: Array<Range> = [];
      const lowered = model.text.toLowerCase();
      for (let from = lowered.indexOf(needle); from !== -1 && ranges.length < 50; from = lowered.indexOf(needle, from + 1)) {
        const range = rangeIn(model, from, from + needle.length);
        if (range !== null) ranges.push(range);
      }
      paint("qd-find", ranges);
    });
    return () => {
      cancelAnimationFrame(frame);
      paint("qd-find", []);
    };
  }, [app, hit, needle, props.seatId]);
  return (
    <div className="qd-find" role="search" data-testid="thread-find">
      <input
        className="qd-field"
        type="search"
        data-testid="thread-find-input"
        data-autofocus=""
        aria-label="Find in this chat"
        placeholder="Find in this chat"
        autoFocus
        value={find.query}
        onChange={(event) => app.setFind({ query: event.target.value, at: 0 })}
        onKeyDown={(event) => {
          if (event.key === "Enter") {
            event.preventDefault();
            app.setFind({ at: at + (event.shiftKey ? -1 : 1) });
          }
        }}
      />
      <span className="qd-hint" data-testid="thread-find-count" aria-live="polite">
        {needle === "" ? "" : hits.length === 0 ? "No matches" : `${at + 1} of ${hits.length}`}
      </span>
      <button type="button" className="qd-icon" aria-label="Previous match" onClick={() => app.setFind({ at: at - 1 })}>
        <Icon name="up" />
      </button>
      <button type="button" className="qd-icon" aria-label="Next match" onClick={() => app.setFind({ at: at + 1 })}>
        <Icon name="down" />
      </button>
      <button type="button" className="qd-icon" aria-label="Close find" data-testid="thread-find-close" onClick={() => app.setFind({ open: false, query: "", at: 0 })}>
        <Icon name="close" />
      </button>
    </div>
  );
}

function QuoteOffer(props: { readonly seatId: string }) {
  const app = useApp();
  const offer = useAppState((state) => state.offer);
  const selectText = useAppState((state) => state.selectText);
  useEffect(() => {
    let pressing = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const read = (): void => {
      const selection = window.getSelection();
      if (pressing || selection === null || selection.isCollapsed || selection.rangeCount === 0) {
        if (!pressing) app.setOffer(null);
        return;
      }
      const range = selection.getRangeAt(0);
      const row = rowOf(range.startContainer);
      const body = row === null ? null : bodyOf(row);
      const key = row?.dataset.key;
      const message = key === undefined ? null : app.message(key);
      if (row === null || body === null || message === null || rowOf(range.endContainer) !== row || !body.contains(range.startContainer)) {
        app.setOffer(null);
        return;
      }
      const model = modelOf(body);
      const span = offsetsIn(model, range);
      const quote =
        span === null
          ? null
          : makeQuote(model.text, span.start, span.end, {
              messageId: message.id,
              seatId: message.seatId,
              author: message.sender === "captain" ? "Captain" : app.seatName(message.seatId),
            });
      if (quote === null) {
        app.setOffer(null);
        return;
      }
      const box = range.getBoundingClientRect();
      const top = box.top - 48 < 8 ? box.bottom + 8 : box.top - 48;
      const left = Math.min(window.innerWidth - 150, Math.max(8, box.left + box.width / 2 - 60));
      app.setOffer({ quote, left, top });
    };
    const later = (): void => {
      clearTimeout(timer);
      timer = setTimeout(read, 120);
    };
    const down = (event: PointerEvent): void => {
      if (event.target instanceof Element && event.target.closest("[data-offer]") !== null) return;
      pressing = true;
    };
    const up = (): void => {
      pressing = false;
      later();
    };
    const scrolled = (): void => {
      if (app.store.getState().offer !== null) app.setOffer(null);
      later();
    };
    document.addEventListener("selectionchange", later);
    document.addEventListener("pointerdown", down, true);
    document.addEventListener("pointerup", up, true);
    document.addEventListener("scroll", scrolled, true);
    return () => {
      clearTimeout(timer);
      document.removeEventListener("selectionchange", later);
      document.removeEventListener("pointerdown", down, true);
      document.removeEventListener("pointerup", up, true);
      document.removeEventListener("scroll", scrolled, true);
    };
  }, [app]);
  if (offer === null) return null;
  const quote = (): void => {
    app.addQuotes(props.seatId, [offer.quote]);
    window.getSelection()?.removeAllRanges();
    app.setSelectText(null);
    focusComposer();
  };
  const copy = (): void => {
    void copyText(offer.quote.text).then((copied) => app.say(copied ? "Copied the selected text" : "Copy was refused by the browser"));
    window.getSelection()?.removeAllRanges();
    app.setSelectText(null);
  };
  return (
    <div
      className="qd-offer"
      role="toolbar"
      aria-label="Selected text"
      data-offer=""
      style={{ left: offer.left, top: offer.top }}
      onMouseDown={(event) => event.preventDefault()}
    >
      <button type="button" className="qd-key" data-testid="quote-offer" onClick={quote}>
        Quote
      </button>
      {selectText === null ? null : (
        <button type="button" className="qd-key" data-testid="quote-offer-copy" onClick={copy}>
          Copy
        </button>
      )}
    </div>
  );
}

function Thread(props: { readonly seatId: string }) {
  const app = useApp();
  const navigate = useNavigate();
  const seat = useAppState((state) => state.seats.find((item) => item.seatId === props.seatId));
  const ready = useAppState((state) => state.status !== "loading");
  const railed = useAppState((state) => state.railed);
  const selecting = useAppState((state) => state.selecting);
  const findOpen = useAppState((state) => state.find.open);
  const quotes = useAppState((state) => state.quotes[props.seatId] ?? NO_QUOTES);
  const attachments = useAppState((state) => state.attachments[props.seatId] ?? NO_ATTACHMENTS);
  const jump = useAppState((state) => state.jump);
  const linkDownSince = useAppState((state) => state.linkDownSince);
  const [now] = useState(() => Date.now());
  const routed = useRef(0);

  useEffect(() => {
    if (window.matchMedia("(pointer: fine)").matches) focusComposer();
  }, [props.seatId]);

  useEffect(() => {
    if (jump === null || routed.current === jump.nonce) return;
    routed.current = jump.nonce;
    if (jump.seatId !== props.seatId) {
      void navigate({ to: "/chat/$seatId", params: { seatId: jump.seatId } });
    }
  }, [jump, navigate, props.seatId]);

  if (seat === undefined) {
    return (
      <div className="qd-col">
        <p className="qd-empty" data-testid="chat-missing">
          {ready ? "This seat is not on your list." : "Loading the chat."}
        </p>
      </div>
    );
  }
  const health = seat.health;
  return (
    <div className="qd-chat" data-testid="chat" data-seat-id={seat.seatId}>
      <header className="qd-head">
        {railed ? null : (
          <Link to="/chat/$seatId" params={{ seatId: CHAT_LIST }} className="qd-icon qd-back" aria-label="Back to chats" data-testid="chat-back">
            <Icon name="back" />
          </Link>
        )}
        <h1 data-testid="chat-title">{seat.name}</h1>
        <button type="button" className="qd-icon" aria-label="Find in this chat" data-testid="open-find" onClick={() => app.setFind({ open: true })}>
          <Icon name="search" />
        </button>
      </header>
      {health === null ? null : (
        <div className="qd-banner" role="status" data-testid="seat-health" data-tone={healthIsRed(health) ? "stop" : "wait"}>
          <span>
            {healthLine(health)} ({age(health.since, now)})
          </span>
          {health.kind === "waiter_down" ? <CopyRecovery seatId={seat.seatId} /> : null}
        </div>
      )}
      {linkDownSince === null ? null : (
        <div className="qd-banner" role="status" data-testid="link-down" data-tone="wait">
          Offline since {stamp(linkDownSince)}. Messages you write wait here and send when the link is back.
        </div>
      )}
      {findOpen ? <FindBar seatId={seat.seatId} /> : null}
      <Timeline key={seat.seatId} seatId={seat.seatId} name={seat.name} />
      {selecting ? <BulkBar /> : null}
      <Composer
        chatId={seat.seatId}
        chatName={seat.name}
        drafts={app.drafts}
        quotes={quotes}
        onDropQuote={(index) => app.dropQuote(seat.seatId, index)}
        onSend={(text) => app.send(seat.seatId, text)}
        attachments={attachments}
        mediaUrl={app.mediaUrl}
        onAttach={(file) => void app.attach(seat.seatId, file)}
        onDropAttachment={(index) => app.dropAttachment(seat.seatId, index)}
      />
      <QuoteOffer seatId={seat.seatId} />
    </div>
  );
}

export function ChatScreen() {
  const app = useApp();
  const params = useParams({ strict: false });
  const seatId = params.seatId === undefined || params.seatId === CHAT_LIST ? null : params.seatId;
  useEffect(() => {
    app.openThread(seatId);
    return () => app.openThread(null);
  }, [app, seatId]);
  return seatId === null ? <ChatList /> : <Thread seatId={seatId} />;
}
