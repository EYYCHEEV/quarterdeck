import { type CommandId, escapeLevel, resolveCommand } from "@quarterdeck/client-runtime";
import { SIGN_IN_HREF } from "@quarterdeck/contracts";
import { Outlet, useNavigate } from "@tanstack/react-router";
import { useEffect } from "react";

import { forwardKeys, replyTo } from "../screens/chat/actions.ts";
import type { App } from "../state/app.ts";
import { useApp, useAppState } from "../state/context.tsx";
import { focusComposer, isEditable } from "../ui/kit.tsx";
import { Overlays } from "./Overlays.tsx";
import { Rail, Tabs } from "./Rail.tsx";

export const escapeOnce = (app: App): boolean => {
  const state = app.store.getState();
  const seatId = state.openSeat;
  const active = document.activeElement;
  const level = escapeLevel({
    overlay: state.overlay !== null,
    armed: state.deck !== null && state.deck.state.armedAt !== null,
    offer: state.offer !== null,
    find: state.find.open,
    selection: state.selecting,
    quotes: seatId !== null && (state.quotes[seatId]?.length ?? 0) > 0,
    leave: state.focusKey !== null || state.selectText !== null || (active instanceof HTMLElement && active !== document.body),
  });
  switch (level) {
    case null:
      return false;
    case "overlay":
      app.setOverlay(null);
      return true;
    case "armed": {
      const card = state.cards.find((item) => item.id === state.deck?.cardId);
      if (card !== undefined) app.deckEvent(card, { t: "clear" });
      return true;
    }
    case "offer":
      window.getSelection()?.removeAllRanges();
      app.setOffer(null);
      return true;
    case "find":
      app.setFind({ open: false, query: "", at: 0 });
      document.querySelector<HTMLElement>('[data-testid="thread"]')?.focus({ preventScroll: true });
      return true;
    case "selection":
      app.clearSelection();
      return true;
    case "quotes":
      if (seatId !== null) app.dropQuote(seatId, -1);
      return true;
    case "leave":
      app.setFocus(null);
      app.setSelectText(null);
      if (active instanceof HTMLElement) active.blur();
      return true;
  }
};

const run = (app: App, command: CommandId, settings: () => void): void => {
  const state = app.store.getState();
  const focused = state.focusKey;
  switch (command) {
    case "palette":
      app.setOverlay(state.overlay?.t === "palette" ? null : { t: "palette" });
      return;
    case "help":
      app.setOverlay(state.overlay?.t === "help" ? null : { t: "help" });
      return;
    case "settings":
      app.setOverlay(null);
      settings();
      return;
    case "rail":
      app.toggleRail();
      return;
    case "find":
      app.setFind({ open: true });
      requestAnimationFrame(() => document.querySelector<HTMLElement>('[data-testid="thread-find-input"]')?.focus());
      return;
    case "compose":
      focusComposer();
      return;
    case "next":
      app.stepFocus(1);
      return;
    case "prev":
      app.stepFocus(-1);
      return;
    case "extend-next":
      app.extendSelect(1);
      return;
    case "extend-prev":
      app.extendSelect(-1);
      return;
    case "reply":
      if (focused !== null) replyTo(app, focused);
      return;
    case "forward":
      forwardKeys(app, focused);
      return;
    case "copy":
      void app.copyKeys(state.selecting ? app.selectedKeys() : focused === null ? [] : [focused]);
      return;
    case "select":
      if (focused !== null) app.toggleSelect(focused, false);
      return;
    case "select-all":
      app.selectEvery();
  }
};

function Keys() {
  const app = useApp();
  const navigate = useNavigate();
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent): void => {
      if (event.defaultPrevented) return;
      const composing = event.isComposing || event.keyCode === 229;
      if (event.key === "Escape") {
        if (!composing && escapeOnce(app)) event.preventDefault();
        return;
      }
      const state = app.store.getState();
      if (event.key === "Tab" && !event.shiftKey && state.offer !== null) {
        const offer = document.querySelector<HTMLElement>('[data-testid="quote-offer"]');
        if (offer !== null && document.activeElement !== offer) {
          event.preventDefault();
          offer.focus();
        }
        return;
      }
      const command = resolveCommand(
        { key: event.key, mod: event.ctrlKey || event.metaKey, shift: event.shiftKey, alt: event.altKey },
        {
          editable: isEditable(event.composedPath()[0] ?? event.target),
          composing,
          chat: state.openSeat !== null,
          overlay: state.overlay !== null,
        },
      );
      if (command === null) return;
      event.preventDefault();
      run(app, command, () => void navigate({ to: "/settings" }));
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [app, navigate]);
  return null;
}

export function Shell() {
  const app = useApp();
  const layout = useAppState((state) => state.layout);
  const status = useAppState((state) => state.status);
  const railed = useAppState((state) => state.railed);
  return (
    <div className="qd-shell" data-layout={layout} data-railed={railed ? "true" : "false"} data-status={status} data-testid="shell">
      {railed ? (
        <aside className="qd-rail" data-testid="rail">
          <Rail tagged />
        </aside>
      ) : (
        <Tabs />
      )}
      <main className="qd-main">
        {status === "locked" ? (
          <div className="qd-empty" role="alert" data-testid="locked">
            {app.hosted ? (
              <>
                <p>This browser is not signed in to Quarterdeck.</p>
                <p>Sign in with your Captain Google account to open it.</p>
                <p>
                  <a href={SIGN_IN_HREF} className="qd-key qd-key-lit" data-testid="hosted-sign-in">
                    Sign in with Google
                  </a>
                </p>
              </>
            ) : (
              <>
                <p>This browser has no Quarterdeck session yet.</p>
                <p>Open Quarterdeck from the machine it runs on. The link it prints signs this browser in once.</p>
              </>
            )}
          </div>
        ) : status === "unreachable" ? (
          <div className="qd-empty" role="alert" data-testid="unreachable">
            <p>Quarterdeck cannot reach its server. Nothing you see here would be current, so nothing is shown.</p>
            <p>
              <button type="button" className="qd-key" data-testid="retry-boot" onClick={() => void app.boot()}>
                Try again
              </button>
            </p>
          </div>
        ) : (
          <Outlet />
        )}
      </main>
      <Overlays />
      <Keys />
    </div>
  );
}
