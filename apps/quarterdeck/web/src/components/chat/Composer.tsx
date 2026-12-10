import { enterAction, hasOpenFence } from "@quarterdeck/client-runtime";
import type { Attachment, Quote } from "@quarterdeck/contracts";
import { type ChangeEvent, type ClipboardEvent, type FormEvent, type KeyboardEvent, useRef } from "react";

import { type DraftStore, useDraft } from "../../stores/draftStore.ts";

export const LONG_PASTE_CHARS = 20_000;

const NO_QUOTES: ReadonlyArray<Quote> = [];
const NO_ATTACHMENTS: ReadonlyArray<Attachment> = [];

interface ComposerProps {
  readonly chatId: string;
  readonly chatName: string;
  readonly drafts: DraftStore;
  readonly quotes?: ReadonlyArray<Quote>;
  readonly onDropQuote?: (index: number) => void;
  readonly onSend?: (text: string) => boolean;
  readonly attachments?: ReadonlyArray<Attachment>;
  readonly mediaUrl?: (sha256: string) => string;
  readonly onAttach?: (file: File) => void;
  readonly onDropAttachment?: (index: number) => void;
}

export function Composer(props: ComposerProps) {
  const text = useDraft(props.drafts, props.chatId);
  const quotes = props.quotes ?? NO_QUOTES;
  const attachments = props.attachments ?? NO_ATTACHMENTS;
  const picker = useRef<HTMLInputElement>(null);
  const onPick = (event: ChangeEvent<HTMLInputElement>): void => {
    for (const file of event.target.files ?? []) props.onAttach?.(file);
    event.target.value = "";
  };
  const catchLongPaste = (event: ClipboardEvent<HTMLTextAreaElement>): void => {
    const pasted = event.clipboardData.getData("text/plain");
    if (pasted.length <= LONG_PASTE_CHARS) return;
    event.preventDefault();
    const box = event.currentTarget;
    const lines = pasted.replace(/\r\n?/g, "\n");
    const caret = box.selectionStart + lines.length;
    box.value = box.value.slice(0, box.selectionStart) + lines + box.value.slice(box.selectionEnd);
    box.setSelectionRange(caret, caret);
    if (caret === box.value.length) box.scrollTop = box.scrollHeight;
    props.drafts.setDraft(props.chatId, box.value);
  };
  const send = (): void => {
    if (props.onSend?.(text) === true) props.drafts.setDraft(props.chatId, "");
  };
  const onSubmit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault();
    send();
  };
  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>): void => {
    if (event.key !== "Enter" || props.onSend === undefined) return;
    const box = event.currentTarget;
    const action = enterAction({
      shift: event.shiftKey,
      alt: event.altKey,
      mod: event.ctrlKey || event.metaKey,
      composing: event.nativeEvent.isComposing || event.keyCode === 229,
      repeat: event.repeat,
      openFence: box.value.length < LONG_PASTE_CHARS && hasOpenFence(box.value.slice(0, box.selectionStart)),
    });
    if (action === "newline") return;
    event.preventDefault();
    if (action === "send") send();
  };
  return (
    <form className="composer" onSubmit={onSubmit}>
      <div className="composer-box">
        {quotes.length === 0 ? null : (
          <div className="qd-chips">
            {quotes.map((quote, index) => (
              <div key={`${quote.messageId}:${quote.start}:${quote.end}`} className="qd-chip" data-testid="quote-chip">
                <p>
                  <b>{quote.author}</b> {quote.text}
                </p>
                <button
                  type="button"
                  className="qd-icon"
                  aria-label={`Remove quote from ${quote.author}`}
                  data-testid="quote-chip-remove"
                  onClick={() => props.onDropQuote?.(index)}
                >
                  ×
                </button>
              </div>
            ))}
          </div>
        )}
        {attachments.length === 0 ? null : (
          <div className="qd-chips">
            {attachments.map((item, index) => (
              <div key={item.sha256} className="qd-chip" data-testid="attachment-chip">
                <img src={props.mediaUrl?.(item.sha256)} alt="" />
                <p>{item.name}</p>
                <button
                  type="button"
                  className="qd-icon"
                  aria-label={`Remove ${item.name}`}
                  data-testid="attachment-chip-remove"
                  onClick={() => props.onDropAttachment?.(index)}
                >
                  ×
                </button>
              </div>
            ))}
          </div>
        )}
        <div className="composer-row">
          <textarea
            className="tx-input w-full"
            data-testid="composer-input"
            aria-label={`Message ${props.chatName}`}
            placeholder={`Message ${props.chatName}`}
            rows={2}
            enterKeyHint="send"
            value={text}
            onChange={(event) => props.drafts.setDraft(props.chatId, event.target.value)}
            onPaste={catchLongPaste}
            onKeyDown={onKeyDown}
          />
          {props.onAttach === undefined ? null : (
            <>
              <input
                ref={picker}
                type="file"
                accept="image/*"
                multiple
                hidden
                data-testid="composer-file"
                aria-label={`Attach a picture for ${props.chatName}`}
                onChange={onPick}
              />
              <button type="button" className="qd-key" data-testid="composer-attach" onClick={() => picker.current?.click()}>
                Picture
              </button>
            </>
          )}
          {props.onSend === undefined ? null : (
            <button type="submit" className="qd-key qd-key-lit" data-testid="composer-send" aria-label="Send message">
              Send
            </button>
          )}
        </div>
      </div>
    </form>
  );
}
