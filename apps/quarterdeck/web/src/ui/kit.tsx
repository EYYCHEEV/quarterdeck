import { type ReactNode, useEffect, useRef } from "react";
import { createPortal } from "react-dom";

const PATHS = {
  reply: "M9 14 4 9l5-5M4 9h9a7 7 0 0 1 7 7v3",
  copy: "M9 9h11v11H9zM5 15V4h11",
  forward: "m15 14 5-5-5-5M20 9h-9a7 7 0 0 0-7 7v3",
  select: "M4 4h16v16H4zM8 12l3 3 5-6",
  more: "M5 12h.01M12 12h.01M19 12h.01",
  close: "M6 6l12 12M18 6 6 18",
  back: "M15 5l-7 7 7 7",
  gear: "M12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6zM12 2v3M12 19v3M4.2 4.2l2.1 2.1M17.7 17.7l2.1 2.1M2 12h3M19 12h3M4.2 19.8l2.1-2.1M17.7 6.3l2.1-2.1",
  menu: "M4 7h16M4 12h16M4 17h16",
  search: "M11 4a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM20 20l-4-4",
  plus: "M12 5v14M5 12h14",
  bell: "M6 16V11a6 6 0 0 1 12 0v5l2 2H4zM3 3l18 18",
  broken: "M12 3 2 20h20zM12 10v5M12 17.5v.5",
  down: "M12 5v14M6 13l6 6 6-6",
  text: "M5 6h14M12 6v13M9 19h6",
  check: "M5 12l5 5 9-10",
  up: "M6 15l6-6 6 6",
} as const;

export type IconName = keyof typeof PATHS;

export function Icon(props: { readonly name: IconName }) {
  return (
    <svg className="qd-glyph" viewBox="0 0 24 24" aria-hidden="true">
      <path d={PATHS[props.name]} />
    </svg>
  );
}

const FOCUSABLE = 'button:not(:disabled), a[href], input, textarea, select, [tabindex]:not([tabindex="-1"])';

interface LayerProps {
  readonly label: string;
  readonly dock: "center" | "bottom" | "top" | "left";
  readonly onClose: () => void;
  readonly children: ReactNode;
  readonly focus?: "panel";
  readonly testId?: string;
}

export function Layer(props: LayerProps) {
  const panel = useRef<HTMLDivElement>(null);
  const toPanel = props.focus === "panel";
  useEffect(() => {
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const node = panel.current;
    if (node !== null && !node.contains(document.activeElement)) {
      const first = toPanel
        ? node
        : (node.querySelector<HTMLElement>("[data-autofocus]") ?? node.querySelector<HTMLElement>(FOCUSABLE) ?? node);
      first.focus({ preventScroll: true });
    }
    return () => {
      const inside = node !== null && (node.contains(document.activeElement) || document.activeElement === document.body);
      if (opener !== null && opener.isConnected && inside) opener.focus({ preventScroll: true });
    };
  }, [toPanel]);
  const trap = (event: React.KeyboardEvent<HTMLDivElement>): void => {
    if (event.key !== "Tab") return;
    const stops = [...event.currentTarget.querySelectorAll<HTMLElement>(FOCUSABLE)];
    const first = stops[0];
    const last = stops.at(-1);
    if (first === undefined || last === undefined) return;
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  };
  return createPortal(
    <div className="qd-layer" data-testid="layer">
      <div className="qd-scrim" data-testid="scrim" onClick={props.onClose} />
      <div
        ref={panel}
        className={props.dock === "left" ? "qd-drawer qd-rail" : "qd-sheet"}
        data-dock={props.dock}
        data-testid={props.testId}
        role="dialog"
        aria-modal="true"
        aria-label={props.label}
        tabIndex={-1}
        onKeyDown={trap}
      >
        {props.children}
      </div>
    </div>,
    document.body,
  );
}

export function SheetHead(props: { readonly title: string; readonly onClose: () => void }) {
  return (
    <div className="qd-sheet-head">
      <h2>{props.title}</h2>
      <button type="button" className="qd-icon" aria-label="Close" data-testid="layer-close" onClick={props.onClose}>
        <Icon name="close" />
      </button>
    </div>
  );
}

export const isEditable = (target: EventTarget | null): boolean => {
  let node: Element | null = target instanceof Element ? target : null;
  let active: Element | null = document.activeElement;
  while (active !== null && active.shadowRoot !== null && active.shadowRoot.activeElement !== null) {
    active = active.shadowRoot.activeElement;
  }
  node = node ?? active;
  for (const candidate of [node, active]) {
    if (!(candidate instanceof HTMLElement)) continue;
    if (candidate.isContentEditable) return true;
    if (candidate.matches('input, textarea, select, [role="textbox"], [contenteditable=""], [contenteditable="true"]')) {
      return true;
    }
  }
  return false;
};

export const focusComposer = (): void => {
  document.querySelector<HTMLTextAreaElement>('[data-testid="composer-input"]')?.focus({ preventScroll: true });
};

export function StepUpLink(props: { readonly href: string | null }) {
  if (props.href === null) return null;
  return (
    <>
      {" "}
      <a className="qd-link" href={props.href} target="_blank" rel="noopener" data-testid="step-up-link">
        Sign in again
      </a>
    </>
  );
}
