import {
  looksLikeSender,
  quoteStillThere,
  type Receipt,
  receiptOf,
  seatRealm,
  sizeOf,
  stamp,
  stampSeconds,
} from "@quarterdeck/client-runtime";
import type { Attachment, Message, Quote } from "@quarterdeck/contracts";
import { Link } from "@tanstack/react-router";
import { memo, useState } from "react";

import { useApp, useAppState, useMessage } from "../../state/context.tsx";
import { Icon } from "../../ui/kit.tsx";
import { VerifiedDownload } from "../../ui/VerifiedDownload.tsx";
import { Markdown } from "./Markdown.tsx";

const RECEIPT_WORDS: Readonly<Record<Receipt, string>> = {
  failed: "Not sent",
  queued: "Waiting to send",
  sent: "Sent",
  delivered: "Delivered",
  read: "Read",
};

function ReceiptMark(props: { readonly message: Message; readonly open: boolean; readonly onToggle: () => void }) {
  const receipt = receiptOf(props.message);
  if (receipt === "failed") {
    return (
      <button type="button" className="qd-receipt" data-receipt="failed" data-testid="receipt" data-action="retry">
        Not sent · Retry
      </button>
    );
  }
  return (
    <button
      type="button"
      className="qd-receipt"
      data-receipt={receipt}
      data-testid="receipt"
      aria-label={`${RECEIPT_WORDS[receipt]}. Show times`}
      aria-expanded={props.open}
      onClick={props.onToggle}
    >
      <svg viewBox="0 0 18 12" aria-hidden="true">
        {receipt === "queued" ? (
          <path d="M9 1.5a4.5 4.5 0 1 0 0 9 4.5 4.5 0 0 0 0-9zM9 3.5V6l1.8 1.2" />
        ) : (
          <>
            <path d="M1 6.5 4 9.5 10 2.5" />
            {receipt === "sent" ? null : <path d="M7.5 8 9 9.5 15 2.5" />}
          </>
        )}
      </svg>
    </button>
  );
}

function QuoteRef(props: { readonly quote: Quote; readonly index: number; readonly seatId: string }) {
  const app = useApp();
  const sourceKey = app.keyOfId(props.quote.messageId);
  const source = useMessage(sourceKey ?? "");
  const loaded = useAppState((state) => state.threads[props.quote.seatId || props.seatId]?.loaded === true);
  const stale =
    loaded &&
    props.quote.end > props.quote.start &&
    (source === null || !quoteStillThere(source.text, props.quote.text));
  return (
    <button
      type="button"
      className="qd-quote-ref"
      data-testid="quote-ref"
      data-action="quote-ref"
      data-index={props.index}
      data-stale={stale ? "true" : undefined}
      data-chrome=""
      title="Jump to the quoted message"
    >
      <b>{source === null ? props.quote.author : source.sender === "captain" ? "Captain" : app.seatName(source.seatId)}</b>{" "}
      {stale ? <span className="qd-tag" data-tone="wait" data-testid="quote-stale">source changed</span> : null}
      <span>
        {props.quote.prefix === "" ? "" : `…${props.quote.prefix}`}
        <mark>{props.quote.text}</mark>
        {props.quote.suffix === "" ? "" : `${props.quote.suffix}…`}
      </span>
    </button>
  );
}

function Attached(props: { readonly item: Attachment; readonly realm: string | undefined }) {
  const app = useApp();
  const [open, setOpen] = useState(false);
  const src = app.mediaUrl(props.item.sha256, props.realm);
  if (props.item.kind === "image") {
    return (
      <button
        type="button"
        className="qd-att-img"
        data-testid="attachment-image"
        data-action="zoom"
        data-src={src}
        data-alt={props.item.name}
        data-chrome=""
        aria-label={`Zoom image: ${props.item.name}`}
      >
        <img src={src} alt={props.item.name} width={420} height={236} loading="lazy" decoding="async" />
      </button>
    );
  }
  if (props.item.kind === "video") {
    return (
      <div className="qd-att" data-testid="attachment-video" data-chrome="">
        <button type="button" className="qd-link" aria-expanded={open} onClick={() => setOpen(!open)}>
          Inspect proof bundle
        </button>
        <span>
          {props.item.name} · {sizeOf(props.item.bytes)}
        </span>
        {open ? <video controls preload="none" src={src} aria-label={props.item.name} /> : null}
      </div>
    );
  }
  return (
    <div className="qd-att" data-testid="attachment-file" data-chrome="">
      {props.item.kind === "html" ? (
        <button type="button" className="qd-link" onClick={() => app.setOverlay({ t: "proof", src, title: props.item.name })}>
          Open inert preview
        </button>
      ) : (
        <VerifiedDownload
          className="qd-link"
          testId="attachment-download"
          url={app.mediaUrl(props.item.sha256, props.realm, true)}
          sha256={props.item.sha256}
          name={props.item.name}
        />
      )}
      <span>
        {props.item.name} · {sizeOf(props.item.bytes)}
      </span>
    </div>
  );
}

const TOOLS = [
  ["reply", "Reply with quote (R)"],
  ["copy", "Copy (C)"],
  ["forward", "Forward (F)"],
  ["select", "Select (X)"],
  ["more", "More actions"],
] as const;

export const MessageRow = memo(function MessageRow(props: { readonly rowKey: string }) {
  const app = useApp();
  const message = useMessage(props.rowKey);
  const selected = useAppState((state) => state.selection.keys.has(props.rowKey));
  const focused = useAppState((state) => state.focusKey === props.rowKey);
  const firstUnread = useAppState((state) => state.pill.from === props.rowKey);
  const landed = useAppState((state) => state.landed === props.rowKey);
  const selectText = useAppState((state) => state.selectText === props.rowKey);
  const tools = useAppState((state) => state.layout !== "phone");
  const menuOpen = useAppState((state) => state.overlay?.t === "menu" && state.overlay.key === props.rowKey);
  const docketTitle = useAppState((state) =>
    message === null || message.cardRef === null ? null : (state.cards.find((card) => card.id === message.cardRef?.cardId)?.title ?? null),
  );
  const [detail, setDetail] = useState(false);
  if (message === null) return null;
  const mine = message.sender === "captain";
  const author = mine ? "Captain" : app.seatName(message.seatId);
  const forwarded = message.forwardedFrom;
  return (
    <article
      className="qd-msg"
      data-testid="msg-row"
      data-key={props.rowKey}
      data-id={message.id}
      data-sender={message.sender}
      data-selected={selected ? "true" : undefined}
      data-focused={focused ? "true" : undefined}
      data-landed={landed ? "true" : undefined}
      data-highlighted={landed ? "true" : undefined}
      data-first-unread={firstUnread ? "true" : undefined}
      data-select-text={selectText ? "true" : undefined}
      aria-label={`${author}, ${stamp(message.sentAt)}`}
      tabIndex={-1}
    >
      {tools ? (
        <button
          type="button"
          role="checkbox"
          className="qd-check"
          data-testid="msg-check"
          data-action="check"
          data-chrome=""
          aria-checked={selected}
          aria-label="Select message"
          tabIndex={focused ? 0 : -1}
        >
          <svg viewBox="0 0 12 12" aria-hidden="true">
            <path d="M2 6.5 5 9.5 10 3" />
          </svg>
        </button>
      ) : null}
      <div className="qd-msg-meta" data-chrome="">
        <b>{author}</b>
        <time dateTime={message.sentAt ?? undefined}>{stamp(message.sentAt)}</time>
        {message.streaming ? <span data-testid="streaming">writing</span> : null}
        {mine ? <ReceiptMark message={message} open={detail} onToggle={() => setDetail(!detail)} /> : null}
      </div>
      <div className="qd-bubble">
        {forwarded === null ? null : (
          <div className="qd-fwd" data-testid="forwarded-from" data-chrome="">
            <span>
              Forwarded from <b>{app.seatName(forwarded.seatId)}</b>
              {forwarded.sender === "captain" ? " · your message" : ""}
              {forwarded.sentAt === null ? "" : ` · ${stamp(forwarded.sentAt)}`}
            </span>
            <a
              href={`/chat/${encodeURIComponent(forwarded.seatId)}`}
              data-testid="forward-source-link"
              data-action="source"
            >
              Open source
            </a>
          </div>
        )}
        {message.cardRef === null ? null : (
          <Link
            to="/queue/$cardId"
            params={{ cardId: message.cardRef.cardId }}
            className="qd-quote-ref"
            data-testid="docket-ref"
            data-chrome=""
          >
            <b>Docket</b> <span>{docketTitle ?? message.cardRef.cardId}</span>
          </Link>
        )}
        {message.quotes.map((quote, index) => (
          <QuoteRef key={`${quote.messageId}:${quote.start}:${index}`} quote={quote} index={index} seatId={message.seatId} />
        ))}
        <div className="qd-msg-body" data-msg-body="">
          <Markdown text={message.text} />
        </div>
        {message.attachments.map((item) => (
          <Attached key={item.sha256} item={item} realm={message.sentAt === null ? undefined : seatRealm(message.seatId)} />
        ))}
        {!mine && looksLikeSender(message.text) ? (
          <span className="qd-warn" data-testid="sender-like" data-chrome="">
            Sender-like text, shown as data
          </span>
        ) : null}
      </div>
      {detail && mine ? (
        <div className="qd-hint" data-testid="receipt-detail" data-chrome="">
          {message.sentAt === null ? "Not sent yet" : `Sent ${stampSeconds(message.sentAt)}`}
          {message.deliveredAt === null ? "" : ` · Delivered ${stampSeconds(message.deliveredAt)}`}
          {message.readAt === null ? "" : ` · Read ${stampSeconds(message.readAt)}`}
        </div>
      ) : null}
      {tools ? (
        <div
          className="qd-tools"
          role="toolbar"
          aria-label="Message actions"
          data-chrome=""
          data-open={menuOpen ? "true" : undefined}
        >
          {TOOLS.map(([action, label]) => (
            <button
              key={action}
              type="button"
              className="qd-icon"
              data-action={action}
              data-testid={`msg-action-${action}`}
              aria-label={label}
              title={label}
              aria-haspopup={action === "more" ? "menu" : undefined}
              tabIndex={focused ? 0 : -1}
            >
              <Icon name={action} />
            </button>
          ))}
        </div>
      ) : null}
    </article>
  );
});
