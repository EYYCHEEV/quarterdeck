import { coverage } from "@quarterdeck/client-runtime";
import { Link, useRouterState } from "@tanstack/react-router";

import { CHAT_LIST, SeatRow } from "../screens/chat/ChatScreen.tsx";
import { useApp, useAppState } from "../state/context.tsx";
import { Icon } from "../ui/kit.tsx";

export const useSection = (): "dockets" | "projects" | "chats" | "settings" => {
  const path = useRouterState({ select: (state) => state.location.pathname });
  if (path.startsWith("/chat")) return "chats";
  if (path.startsWith("/projects") || path.startsWith("/lanes")) return "projects";
  if (path.startsWith("/settings")) return "settings";
  return "dockets";
};

export const useActionable = (): number =>
  useAppState(
    (state) =>
      state.cards.filter((card) => card.answerState === "open" && card.ledgerState === "current").length,
  );

function Brand() {
  return (
    <div className="qd-brand">
      <svg viewBox="0 0 24 24" aria-hidden="true">
        <path d="M3 18h18M6 18V8h12v10M12 8V3M9 13h6" />
      </svg>
      QUARTERDECK
    </div>
  );
}

export function Rail(props: { readonly tagged: boolean }) {
  const app = useApp();
  const section = useSection();
  const meta = useAppState((state) => state.meta);
  const machines = useAppState((state) => state.machines);
  const seats = useAppState((state) => state.seats);
  const openSeat = useAppState((state) => state.openSeat);
  const rich = useAppState((state) => state.layout === "phone");
  const actionable = useActionable();
  const tag = (name: string): string | undefined => (props.tagged ? name : undefined);
  const partial = machines.some(
    (machine) => machine.machineState !== "connected" || machine.ledgers.some((ledger) => ledger.ledgerState !== "current"),
  );
  return (
    <>
      <div className="qd-rail-head">
        <Brand />
        {meta === null ? null : (
          <Link
            to="/settings/$section"
            params={{ section: "machines" }}
            className="qd-pill"
            data-testid={tag("coverage-pill")}
            data-tone={partial ? "wait" : undefined}
          >
            {coverage(meta.mode, machines)}
          </Link>
        )}
        <button type="button" className="qd-search" data-testid={tag("open-search")} onClick={() => app.setOverlay({ t: "palette" })}>
          Search
          <span>
            <kbd>Ctrl</kbd> <kbd>K</kbd>
          </span>
        </button>
      </div>
      <nav className="qd-nav" aria-label="Sections">
        <Link to="/queue" className={section === "dockets" ? "qd-nav-row is-here" : "qd-nav-row"} data-testid={tag("nav-dockets")}>
          <span>Dockets</span>
          {actionable > 0 ? (
            <span className="qd-count" data-testid={tag("dockets-count")} aria-label={`${actionable} waiting on you`}>
              {actionable}
            </span>
          ) : null}
        </Link>
        <Link to="/projects" className={section === "projects" ? "qd-nav-row is-here" : "qd-nav-row"} data-testid={tag("nav-projects")}>
          <span>Projects</span>
        </Link>
      </nav>
      <div className="qd-rail-label">
        <Link to="/chat/$seatId" params={{ seatId: CHAT_LIST }} className="qd-label" data-testid={tag("nav-chats")}>
          Chats
        </Link>
        <button type="button" className="qd-icon" aria-label="New chat" data-testid={tag("new-chat")} onClick={() => app.setOverlay({ t: "palette" })}>
          <Icon name="plus" />
        </button>
        <Link
          to="/settings/$section"
          params={{ section: "machines" }}
          className="qd-icon"
          aria-label={meta?.mode === "local" ? "Local seats" : "Bot joins"}
          data-testid={tag("seat-admin")}
        >
          <Icon name="more" />
        </Link>
      </div>
      <nav className="qd-seats" aria-label="Chats">
        {seats.map((seat) => (
          <SeatRow key={seat.seatId} seat={seat} here={seat.seatId === openSeat} rich={rich} tagged={props.tagged} />
        ))}
      </nav>
      <div className="qd-rail-foot">
        <span className="qd-me">
          <span className="qd-avatar" aria-hidden="true">
            C
          </span>
          Captain
        </span>
        <Link to="/settings" className="qd-icon" aria-label="Settings" data-testid={tag("open-settings")}>
          <Icon name="gear" />
        </Link>
      </div>
    </>
  );
}

export function Tabs() {
  const app = useApp();
  const section = useSection();
  const actionable = useActionable();
  return (
    <nav className="qd-tabs" aria-label="Sections" data-testid="tabs">
      <button type="button" className="qd-tab qd-tab-slim" aria-label="Open the rail" data-testid="open-rail" onClick={app.toggleRail}>
        <Icon name="menu" />
      </button>
      <Link to="/queue" className={section === "dockets" ? "qd-tab is-here" : "qd-tab"} data-testid="nav-dockets">
        Dockets
        {actionable > 0 ? (
          <span className="qd-count" data-testid="dockets-count" aria-label={`${actionable} waiting on you`}>
            {actionable}
          </span>
        ) : null}
      </Link>
      <Link to="/projects" className={section === "projects" ? "qd-tab is-here" : "qd-tab"} data-testid="nav-projects">
        Projects
      </Link>
      <Link to="/chat/$seatId" params={{ seatId: CHAT_LIST }} className={section === "chats" ? "qd-tab is-here" : "qd-tab"} data-testid="nav-chats">
        Chats
      </Link>
      <Link to="/settings" className={section === "settings" ? "qd-tab qd-tab-slim is-here" : "qd-tab qd-tab-slim"} aria-label="Settings" data-testid="open-settings">
        <Icon name="gear" />
      </Link>
    </nav>
  );
}
