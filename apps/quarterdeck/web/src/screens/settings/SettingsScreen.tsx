import { healthIsRed, healthLine, ledgerWords, plainTime, waiterDownLine } from "@quarterdeck/client-runtime";
import type { Machine, Theme } from "@quarterdeck/contracts";
import { Link, useParams } from "@tanstack/react-router";
import { type KeyboardEvent, useState } from "react";

import { ShortcutList } from "../../shell/Overlays.tsx";
import type { Notice } from "../../state/app.ts";
import { useApp, useAppState } from "../../state/context.tsx";
import { CopyRecovery } from "../../ui/CopyRecovery.tsx";
import { StepUpLink } from "../../ui/kit.tsx";

const SECTIONS = [
  ["appearance", "Appearance"],
  ["machines", "Machines & Sources"],
  ["incidents", "Incidents & Recovery"],
  ["shortcuts", "Shortcuts"],
] as const;

type SectionId = (typeof SECTIONS)[number][0];

const THEMES: ReadonlyArray<readonly [Theme, string, string]> = [
  ["system", "System", "Follows this device"],
  ["light", "Light", "Warm paper"],
  ["dark", "Dark", "Signal room"],
];

const SWATCH: Readonly<Record<Theme, readonly [string, string]>> = {
  system: ["#05090d", "#f7f4ed"],
  light: ["#efebe2", "#f7f4ed"],
  dark: ["#0a1118", "#05090d"],
};

const STATE_TONE: Readonly<Record<string, string | undefined>> = {
  connected: "moving",
  syncing: "wait",
  stale: "wait",
  offline: "stop",
};

function Appearance() {
  const app = useApp();
  const theme = useAppState((state) => state.theme);
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>): void => {
    const step = event.key === "ArrowRight" || event.key === "ArrowDown" ? 1 : event.key === "ArrowLeft" || event.key === "ArrowUp" ? -1 : 0;
    if (step === 0) return;
    event.preventDefault();
    const at = THEMES.findIndex(([id]) => id === theme);
    const next = THEMES[(at + step + THEMES.length) % THEMES.length];
    if (next === undefined) return;
    app.setTheme(next[0]);
    event.currentTarget.querySelector<HTMLElement>(`[data-testid="theme-option-${next[0]}"]`)?.focus();
  };
  return (
    <section className="qd-panel" data-testid="settings-appearance">
      <h2 className="qd-label qd-rule">Theme</h2>
      <div className="qd-theme-options" role="radiogroup" aria-label="Theme" onKeyDown={onKeyDown}>
        {THEMES.map(([id, label, hint]) => (
          <button
            key={id}
            type="button"
            role="radio"
            className="qd-theme-option"
            aria-checked={theme === id}
            tabIndex={theme === id ? 0 : -1}
            data-testid={`theme-option-${id}`}
            onClick={() => app.setTheme(id)}
          >
            <span className="qd-swatch" data-swatch={id} aria-hidden="true">
              <span style={{ background: SWATCH[id][0] }} />
              <span style={{ background: SWATCH[id][1] }} />
            </span>
            <b>{label}</b>
            <span className="qd-hint">{hint}</span>
          </button>
        ))}
      </div>
      <p className="qd-hint">Your choice is kept on the server and follows you to every device and session.</p>
    </section>
  );
}

function Fence(props: { readonly machine: Machine }) {
  const app = useApp();
  const offline = useAppState((state) => state.linkDownSince !== null);
  const [step, setStep] = useState<"idle" | "armed" | "busy">("idle");
  const [notice, setNotice] = useState<Notice | null>(null);
  const { label } = props.machine;
  const press = (): void => {
    setNotice(null);
    if (step === "idle") {
      setStep("armed");
      return;
    }
    setStep("busy");
    void app.fenceMachine(props.machine).then((result) => {
      setNotice(result);
      setStep("idle");
    });
  };
  return (
    <span className="qd-hint qd-wide" data-testid="machine-fence">
      <button
        type="button"
        className="qd-key"
        data-testid="machine-fence-button"
        data-armed={step === "armed" ? "true" : undefined}
        disabled={offline || step === "busy"}
        onClick={press}
      >
        {step === "busy" ? "Fencing" : step === "armed" ? `Confirm: fence ${label}` : `Fence ${label}`}
      </button>
      {step === "armed" ? (
        <span role="alert" data-testid="machine-fence-armed">
          {" "}
          ONE-WAY · {label} loses its credentials and its ledgers pass to the other machine. Tap again to confirm.
        </span>
      ) : null}
      {notice === null ? null : (
        <span role="status" data-testid="machine-fence-notice">
          {" "}
          {notice.text}
          <StepUpLink href={notice.stepUp} />
        </span>
      )}
    </span>
  );
}

function Machines() {
  const meta = useAppState((state) => state.meta);
  const machines = useAppState((state) => state.machines);
  const seats = useAppState((state) => state.seats);
  const fencing = meta?.mode === "hosted" && machines.some((machine) => machine.ledgers.some((ledger) => ledger.ledgerState === "claimed_twice"));
  return (
    <section className="qd-panel" data-testid="settings-machines">
      <h2 className="qd-label qd-rule">Machines</h2>
      <ul className="qd-rows">
        {machines.map((machine) => (
          <li key={machine.machineUid} data-testid="machine-row" data-state={machine.machineState}>
            <b className="grow">{machine.label}</b>
            <span className="qd-tag" data-tone={STATE_TONE[machine.machineState]}>
              {machine.machineState}
            </span>
            <span className="qd-hint">heard {plainTime(machine.heardAt)}</span>
            {machine.ledgers.map((ledger) => (
              <span key={ledger.ledgerId} className="qd-hint qd-wide" data-testid="ledger-row" data-state={ledger.ledgerState}>
                fleet {ledger.fleet} · {ledgerWords(ledger.ledgerState)} · epoch {ledger.epoch} · seq {ledger.seq} · {ledger.actionableCount} waiting
                {ledger.ledgerState === "claimed_twice"
                  ? fencing
                    ? " · writes stay off until you fence one machine here"
                    : " · writes stay off until one machine is fenced at the machine"
                  : ""}
                {ledger.ledgerState === "mismatch" ? " · last verified data is shown read-only" : ""}
                {ledger.waiterDownSince === null ? null : (
                  <>
                    {" "}
                    <span className="qd-tag" data-tone="stop" data-testid="ledger-waiter-down">
                      {waiterDownLine(ledger.waiterDownSince)}
                    </span>
                  </>
                )}
              </span>
            ))}
            {fencing ? <Fence machine={machine} /> : null}
          </li>
        ))}
      </ul>
      {machines.length === 0 ? <p className="qd-hint">No machine has reported a fleet yet.</p> : null}
      <h2 className="qd-label qd-rule">{meta?.mode === "hosted" ? "Seats" : "Local seats"}</h2>
      <ul className="qd-rows">
        {seats.map((seat) => (
          <li key={seat.seatId}>
            <b className="grow">{seat.name}</b>
            <span className="qd-hint mono">{seat.seatId}</span>
            {seat.health === null ? null : (
              <span className="qd-tag" data-tone={healthIsRed(seat.health) ? "stop" : "wait"}>
                {healthLine(seat.health)}
              </span>
            )}
          </li>
        ))}
      </ul>
      <p className="qd-hint">
        Mode {meta?.mode ?? "unknown"} · one-way policy {meta?.oneWayPolicy ?? "unknown"}
      </p>
    </section>
  );
}

function Incidents() {
  const machines = useAppState((state) => state.machines);
  const seats = useAppState((state) => state.seats);
  const linkDownSince = useAppState((state) => state.linkDownSince);
  const broken = seats.filter((seat) => seat.health !== null);
  const ledgers = machines.flatMap((machine) =>
    machine.ledgers.filter((ledger) => ledger.ledgerState !== "current").map((ledger) => ({ machine, ledger })),
  );
  const waiters = machines.flatMap((machine) =>
    machine.ledgers.flatMap((ledger) => (ledger.waiterDownSince === null ? [] : [{ machine, ledger, since: ledger.waiterDownSince }])),
  );
  const quiet = broken.length === 0 && ledgers.length === 0 && waiters.length === 0 && linkDownSince === null;
  return (
    <section className="qd-panel" data-testid="settings-incidents">
      <h2 className="qd-label qd-rule">Open incidents</h2>
      {quiet ? <p data-testid="no-incidents">No incidents. Every seat and fleet is reachable.</p> : null}
      <ul className="qd-rows">
        {linkDownSince === null ? null : (
          <li data-testid="incident" data-kind="link">
            <span className="grow">This browser lost its link to Quarterdeck at {plainTime(linkDownSince)}.</span>
          </li>
        )}
        {ledgers.map(({ machine, ledger }) => (
          <li key={ledger.ledgerId} data-testid="incident" data-kind="ledger">
            <span className="grow">
              {machine.label}/{ledger.fleet} {ledgerWords(ledger.ledgerState)}. Its holds are disabled; nothing is queued.
            </span>
          </li>
        ))}
        {waiters.map(({ machine, ledger, since }) => (
          <li key={`waiter:${ledger.ledgerId}`} data-testid="incident" data-kind="waiter">
            <span className="grow">
              {machine.label}/{ledger.fleet} · {waiterDownLine(since)}
            </span>
          </li>
        ))}
        {broken.map((seat) =>
          seat.health === null ? null : (
            <li key={seat.seatId} data-testid="incident" data-kind="seat">
              <span className="grow">
                <b>{seat.name}</b> · {healthLine(seat.health)}
              </span>
              {seat.health.kind === "waiter_down" ? <CopyRecovery seatId={seat.seatId} /> : null}
            </li>
          ),
        )}
      </ul>
    </section>
  );
}

export function SettingsScreen() {
  const params = useParams({ strict: false });
  const section: SectionId = SECTIONS.find(([id]) => id === params.section)?.[0] ?? "appearance";
  return (
    <div className="qd-col" data-testid="settings">
      <header className="qd-head">
        <h1>Settings</h1>
      </header>
      <div className="qd-settings">
        <div className="qd-settings-nav" role="tablist" aria-label="Settings sections">
          {SECTIONS.map(([id, label]) => (
            <Link
              key={id}
              to="/settings/$section"
              params={{ section: id }}
              role="tab"
              className={id === section ? "qd-nav-row is-here" : "qd-nav-row"}
              data-testid={`settings-nav-${id}`}
              aria-selected={id === section}
            >
              {label}
            </Link>
          ))}
        </div>
        <div className="qd-scroll">
          {section === "appearance" ? <Appearance /> : null}
          {section === "machines" ? <Machines /> : null}
          {section === "incidents" ? <Incidents /> : null}
          {section === "shortcuts" ? (
            <section className="qd-panel" data-testid="settings-shortcuts">
              <h2 className="qd-label qd-rule">Shortcuts</h2>
              <ShortcutList />
            </section>
          ) : null}
        </div>
      </div>
    </div>
  );
}
