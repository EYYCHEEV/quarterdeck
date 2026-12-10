import { COMMANDS, ESCAPE_ORDER } from "@quarterdeck/client-runtime";
import { useNavigate, useRouter } from "@tanstack/react-router";
import { type KeyboardEvent, useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

import { act, replyTo, type RowAction } from "../screens/chat/actions.ts";
import type { Overlay } from "../state/app.ts";
import { useApp, useAppState } from "../state/context.tsx";
import { Layer, SheetHead } from "../ui/kit.tsx";
import { Rail } from "./Rail.tsx";

type Of<T extends Overlay["t"]> = Extract<Overlay, { readonly t: T }>;

const stepFocus = (event: KeyboardEvent<HTMLElement>, selector: string): void => {
  if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
  const items = [...event.currentTarget.querySelectorAll<HTMLElement>(selector)];
  if (items.length === 0) return;
  event.preventDefault();
  const at = items.findIndex((item) => item === document.activeElement);
  const next =
    event.key === "Home"
      ? 0
      : event.key === "End"
        ? items.length - 1
        : (at + (event.key === "ArrowDown" ? 1 : -1) + items.length) % items.length;
  items[next]?.focus();
};

const SHEET_ITEMS: ReadonlyArray<readonly [RowAction, string, string, string]> = [
  ["reply", "msg-action-reply", "Reply", "Quote this message"],
  ["copy", "msg-action-copy", "Copy", "Copy the message text"],
  ["forward", "msg-action-forward", "Forward", "Send it to another seat, source attached"],
  ["select-text", "msg-action-select-text", "Select text", "Pick a passage to quote or copy"],
  ["select", "msg-action-select", "Select messages", "Pick several to copy, quote or forward"],
];

function ActionSheet(props: { readonly overlay: Of<"sheet"> }) {
  const app = useApp();
  const phone = useAppState((state) => state.layout === "phone");
  const close = (): void => app.setOverlay(null);
  const run = (action: RowAction): void => {
    if (action !== "forward") close();
    if (action === "reply") replyTo(app, props.overlay.key);
    else act(app, action, props.overlay.key, null, false);
  };
  return (
    <Layer label="Message actions" dock={phone ? "bottom" : "center"} onClose={close} focus="panel" testId="action-sheet">
      <SheetHead title="Message" onClose={close} />
      <div className="qd-sheet-body" role="menu" onKeyDown={(event) => stepFocus(event, ".qd-item")}>
        {SHEET_ITEMS.map(([action, testId, label, hint]) => (
          <button key={action} type="button" role="menuitem" className="qd-item" data-testid={testId} onClick={() => run(action)}>
            <span>{label}</span>
            <small className="qd-hint">{hint}</small>
          </button>
        ))}
      </div>
    </Layer>
  );
}

const MENU_ITEMS: ReadonlyArray<readonly [RowAction, string]> = [
  ["copy-quote", "Copy as a quote"],
  ["select-to", "Select from the last pick to here"],
  ["select-text", "Select this message's text"],
];

function RowMenu(props: { readonly overlay: Of<"menu"> }) {
  const app = useApp();
  const menu = useRef<HTMLDivElement>(null);
  const { overlay } = props;
  useLayoutEffect(() => {
    const node = menu.current;
    if (node === null) return;
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const below = overlay.top + node.offsetHeight + 8 <= window.innerHeight;
    node.style.top = `${below ? overlay.top + 4 : Math.max(8, overlay.bottom - node.offsetHeight - 4)}px`;
    node.style.left = `${Math.max(8, Math.min(overlay.left - node.offsetWidth, window.innerWidth - node.offsetWidth - 8))}px`;
    node.dataset.side = below ? "below" : "above";
    node.querySelector<HTMLElement>(".qd-item")?.focus({ preventScroll: true });
    const close = (): void => app.setOverlay(null);
    const outside = (event: PointerEvent): void => {
      if (event.target instanceof Node && !node.contains(event.target)) close();
    };
    window.addEventListener("resize", close);
    document.addEventListener("scroll", close, true);
    document.addEventListener("pointerdown", outside, true);
    return () => {
      window.removeEventListener("resize", close);
      document.removeEventListener("scroll", close, true);
      document.removeEventListener("pointerdown", outside, true);
      if (opener !== null && opener.isConnected) opener.focus({ preventScroll: true });
    };
  }, [app, overlay]);
  return createPortal(
    <div ref={menu} className="qd-menu" role="menu" aria-label="More actions" data-testid="row-menu" onKeyDown={(event) => stepFocus(event, ".qd-item")}>
      {MENU_ITEMS.map(([action, label]) => (
        <button
          key={action}
          type="button"
          role="menuitem"
          className="qd-item"
          data-testid={`row-menu-${action}`}
          onClick={() => {
            app.setOverlay(null);
            act(app, action, overlay.key, null, false);
          }}
        >
          <span>{label}</span>
        </button>
      ))}
    </div>,
    document.body,
  );
}

function ForwardDialog(props: { readonly overlay: Of<"forward"> }) {
  const app = useApp();
  const seats = useAppState((state) => state.seats);
  const phone = useAppState((state) => state.layout === "phone");
  const [target, setTarget] = useState<string | null>(null);
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const close = (): void => app.setOverlay(null);
  const count = props.overlay.keys.length;
  const send = (): void => {
    if (target === null || busy) return;
    setBusy(true);
    void app.forward(target, note).then((done) => {
      if (!done) setBusy(false);
    });
  };
  return (
    <Layer label="Forward" dock={phone ? "bottom" : "center"} onClose={close} focus="panel" testId="forward-dialog">
      <SheetHead title={count === 1 ? "Forward 1 message" : `Forward ${count} messages`} onClose={close} />
      <form
        className="qd-sheet-body"
        onSubmit={(event) => {
          event.preventDefault();
          send();
        }}
      >
        <p className="qd-hint">
          From your chat with {app.seatName(props.overlay.seatId)}. The source stays attached and is never shown as written by you.
        </p>
        <div role="listbox" aria-label="Forward to" onKeyDown={(event) => stepFocus(event, ".qd-item")}>
          {seats
            .filter((seat) => seat.seatId !== props.overlay.seatId)
            .map((seat) => (
              <button
                key={seat.seatId}
                type="button"
                role="option"
                className="qd-item"
                aria-selected={target === seat.seatId}
                aria-label={seat.name}
                data-testid="forward-target"
                data-seat-id={seat.seatId}
                onClick={() => setTarget(seat.seatId)}
              >
                <span>{seat.name}</span>
              </button>
            ))}
        </div>
        <input
          className="qd-field"
          style={{ width: "100%", marginTop: 8 }}
          data-testid="forward-note"
          aria-label="Add a note (optional)"
          placeholder="Add a note (optional)"
          value={note}
          onChange={(event) => setNote(event.target.value)}
        />
      </form>
      <div className="qd-sheet-foot">
        <button type="button" className="qd-key" data-testid="forward-cancel" onClick={close}>
          Cancel
        </button>
        <button type="button" className="qd-key qd-key-lit" data-testid="forward-send" disabled={target === null || busy} onClick={send}>
          Forward
        </button>
      </div>
    </Layer>
  );
}

interface PaletteItem {
  readonly id: string;
  readonly label: string;
  readonly hint: string;
  readonly run: () => void;
}

function Palette() {
  const app = useApp();
  const navigate = useNavigate();
  const seats = useAppState((state) => state.seats);
  const cards = useAppState((state) => state.cards);
  const [query, setQuery] = useState("");
  const [at, setAt] = useState(0);
  const close = (): void => app.setOverlay(null);
  const go = (run: () => Promise<void>): (() => void) => () => {
    close();
    void run();
  };
  const all: ReadonlyArray<PaletteItem> = [
    ...seats.map((seat) => ({
      id: `seat:${seat.seatId}`,
      label: seat.name,
      hint: "Chat",
      run: go(() => navigate({ to: "/chat/$seatId", params: { seatId: seat.seatId } })),
    })),
    ...cards.map((card) => ({
      id: `card:${card.id}`,
      label: card.title,
      hint: "Docket",
      run: go(() => navigate({ to: "/queue/$cardId", params: { cardId: card.id } })),
    })),
    { id: "go:dockets", label: "Dockets", hint: "Screen", run: go(() => navigate({ to: "/queue" })) },
    { id: "go:projects", label: "Projects", hint: "Screen", run: go(() => navigate({ to: "/projects" })) },
    { id: "go:appearance", label: "Appearance", hint: "Settings", run: go(() => navigate({ to: "/settings" })) },
    {
      id: "go:machines",
      label: "Machines & Sources",
      hint: "Settings",
      run: go(() => navigate({ to: "/settings/$section", params: { section: "machines" } })),
    },
    {
      id: "go:incidents",
      label: "Incidents & Recovery",
      hint: "Settings",
      run: go(() => navigate({ to: "/settings/$section", params: { section: "incidents" } })),
    },
    {
      id: "go:shortcuts",
      label: "Shortcuts",
      hint: "Settings",
      run: go(() => navigate({ to: "/settings/$section", params: { section: "shortcuts" } })),
    },
  ];
  const needle = query.trim().toLowerCase();
  const items = needle === "" ? all : all.filter((item) => item.label.toLowerCase().includes(needle));
  const active = Math.min(at, Math.max(0, items.length - 1));
  const onKeyDown = (event: KeyboardEvent<HTMLInputElement>): void => {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      setAt((active + (event.key === "ArrowDown" ? 1 : -1) + items.length) % Math.max(1, items.length));
    }
    if (event.key === "Enter") {
      event.preventDefault();
      items[active]?.run();
    }
  };
  return (
    <Layer label="Search" dock="top" onClose={close} testId="command-palette">
      <input
        className="qd-palette-input"
        data-testid="command-input"
        data-autofocus=""
        role="combobox"
        aria-expanded="true"
        aria-controls="qd-palette-list"
        aria-label="Go to a seat, docket or screen"
        placeholder="Search seats, dockets and screens"
        value={query}
        onChange={(event) => {
          setQuery(event.target.value);
          setAt(0);
        }}
        onKeyDown={onKeyDown}
      />
      <div id="qd-palette-list" className="qd-sheet-body" role="listbox">
        {items.map((item, index) => (
          <button
            key={item.id}
            type="button"
            role="option"
            aria-selected={index === active}
            className="qd-item"
            data-active={index === active ? "true" : undefined}
            data-testid="command-item"
            tabIndex={-1}
            onClick={item.run}
          >
            <span>{item.label}</span>
            <small className="qd-hint">{item.hint}</small>
          </button>
        ))}
        {items.length === 0 ? <p className="qd-empty">Nothing matches.</p> : null}
      </div>
    </Layer>
  );
}

export const ESCAPE_WORDS: Readonly<Record<(typeof ESCAPE_ORDER)[number], string>> = {
  overlay: "Close the open menu, sheet, dialog or search",
  armed: "Disarm a one-way confirmation",
  offer: "Drop the text selection offer",
  find: "Close find in chat",
  selection: "Clear selected messages",
  quotes: "Remove quotes from the message box",
  leave: "Leave the message box or the focused message",
};

export function ShortcutList() {
  return (
    <div className="qd-rows" data-testid="shortcut-list">
      {COMMANDS.map((command) => (
        <div key={command.id}>
          <span className="grow">{command.label}</span>
          <span>
            {command.chords.map((chord) => (
              <kbd key={chord}>{chord.replace("Mod+", "Ctrl or ⌘ + ")}</kbd>
            ))}
          </span>
        </div>
      ))}
      {ESCAPE_ORDER.map((level, index) => (
        <div key={level}>
          <span className="grow">{ESCAPE_WORDS[level]}</span>
          <span>
            <kbd>Esc</kbd> <span className="qd-hint">step {index + 1}</span>
          </span>
        </div>
      ))}
    </div>
  );
}

function Toast() {
  const app = useApp();
  const toast = useAppState((state) => state.toast);
  const router = useRouter();
  if (toast === null) return null;
  return createPortal(
    <div className="qd-toast" role="status" aria-live="polite" data-testid="toast">
      <span>{toast.text}</span>
      {toast.href === null ? null : (
        <a
          href={toast.href}
          data-testid="toast-link"
          onClick={(event) => {
            event.preventDefault();
            router.history.push(toast.href ?? "/");
            app.dismissToast();
          }}
        >
          {toast.link}
        </a>
      )}
    </div>,
    document.body,
  );
}

export function Overlays() {
  const app = useApp();
  const overlay = useAppState((state) => state.overlay);
  const close = (): void => app.setOverlay(null);
  useEffect(() => {
    if (overlay?.t !== "drawer") return;
    const onClick = (event: MouseEvent): void => {
      if (event.target instanceof Element && event.target.closest(".qd-drawer a") !== null) close();
    };
    document.addEventListener("click", onClick);
    return () => document.removeEventListener("click", onClick);
  });
  let layer = null;
  if (overlay !== null) {
    switch (overlay.t) {
      case "sheet":
        layer = <ActionSheet overlay={overlay} />;
        break;
      case "menu":
        layer = <RowMenu overlay={overlay} />;
        break;
      case "forward":
        layer = <ForwardDialog overlay={overlay} />;
        break;
      case "palette":
        layer = <Palette />;
        break;
      case "help":
        layer = (
          <Layer label="Shortcuts" dock="center" onClose={close} testId="shortcuts-help">
            <SheetHead title="Shortcuts" onClose={close} />
            <div className="qd-sheet-body">
              <ShortcutList />
            </div>
          </Layer>
        );
        break;
      case "drawer":
        layer = (
          <Layer label="Quarterdeck" dock="left" onClose={close} focus="panel" testId="rail-drawer">
            <Rail tagged={false} />
          </Layer>
        );
        break;
      case "lightbox":
        layer = (
          <Layer label={overlay.alt || "Image"} dock="center" onClose={close} testId="lightbox">
            <SheetHead title={overlay.alt || "Image"} onClose={close} />
            <img src={overlay.src} alt={overlay.alt} style={{ maxWidth: "100%", maxHeight: "70dvh", objectFit: "contain" }} />
          </Layer>
        );
        break;
      case "proof":
        layer = (
          <Layer label={overlay.title} dock="center" onClose={close} testId="proof-preview">
            <SheetHead title={`${overlay.title} · inert preview, scripts off`} onClose={close} />
            <iframe className="qd-proof-frame" sandbox="" referrerPolicy="no-referrer" src={overlay.src} title={overlay.title} />
          </Layer>
        );
    }
  }
  return (
    <>
      {layer}
      <Toast />
    </>
  );
}
