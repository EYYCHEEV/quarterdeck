import { age, stamp } from "@quarterdeck/client-runtime";
import { type Ask, STAGES } from "@quarterdeck/contracts";
import { Link, useParams } from "@tanstack/react-router";
import { useState } from "react";
import { useStore } from "zustand";
import { createStore } from "zustand/vanilla";

import type { Notice } from "../../state/app.ts";
import { useApp, useAppState } from "../../state/context.tsx";
import { Icon, StepUpLink } from "../../ui/kit.tsx";

const view = createStore<{ readonly mode: "cards" | "list" }>(() => ({ mode: "cards" }));

const LIFE_WORDS = { waiting: "Waiting on you", active: "Active", stalled: "Stalled", done: "Done" } as const;
const LIFE_TONE = { waiting: "wait", active: "moving", stalled: "stop", done: undefined } as const;
const COUNTS = [
  ["active", "Active", "moving"],
  ["waiting", "Waiting on you", "wait"],
  ["stalled", "Stalled", "stop"],
  ["done", "Done", undefined],
] as const;

function Stages(props: { readonly ask: Ask }) {
  return (
    <span className="qd-stages" role="img" aria-label={`Stage ${props.ask.stage} of 5: ${props.ask.stageName}`} data-testid="lane-stages">
      {STAGES.map((name, index) => (
        <i
          key={name}
          data-on={index + 1 < props.ask.stage || props.ask.lifecycle === "done" ? "true" : "false"}
          data-now={index + 1 === props.ask.stage && props.ask.lifecycle !== "done" ? "true" : "false"}
        />
      ))}
    </span>
  );
}

function Lane(props: { readonly ask: Ask; readonly here: boolean; readonly now: number }) {
  const { ask } = props;
  return (
    <Link
      to="/lanes/$askId"
      params={{ askId: ask.id }}
      className={props.here ? "qd-lane is-here" : "qd-lane"}
      data-testid="lane"
      data-ask-id={ask.id}
      data-life={ask.lifecycle}
      aria-current={props.here ? "page" : undefined}
    >
      <b>{ask.title}</b>
      <span className="qd-lane-meta">
        <Stages ask={ask} />
        <span>{ask.stageName}</span>
        {ask.stageEnteredAt === null ? null : <span title="Time in this stage">{age(ask.stageEnteredAt, props.now)}</span>}
      </span>
    </Link>
  );
}

function Rank(props: { readonly ask: Ask }) {
  const app = useApp();
  const { ask } = props;
  const refusal = useAppState(() => app.rankRefusalFor(ask));
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<Notice | null>(null);
  const rank = ask.sort[1];
  const off = busy || refusal !== null || ask.lifecycle === "done";
  const move = (captainRank: number): void => {
    setBusy(true);
    void app.rankAsk(ask, captainRank).then((result) => {
      setNotice(result);
      setBusy(false);
    });
  };
  return (
    <>
      <span className="qd-pri" data-pri={rank} data-testid="lane-rank">
        P{rank}
      </span>{" "}
      <button
        type="button"
        className="qd-key"
        data-testid="lane-rank-raise"
        aria-label={`Raise priority to P${rank - 1}`}
        disabled={off || rank <= 0}
        onClick={() => move(rank - 1)}
      >
        Raise
      </button>{" "}
      <button
        type="button"
        className="qd-key"
        data-testid="lane-rank-lower"
        aria-label={`Lower priority to P${rank + 1}`}
        disabled={off || rank >= 2}
        onClick={() => move(rank + 1)}
      >
        Lower
      </button>
      {refusal === null ? null : (
        <span className="qd-hint" role="status" data-testid="lane-rank-refusal">
          {" "}
          {refusal}
        </span>
      )}
      {refusal !== null || notice === null ? null : (
        <span className="qd-hint" role="status" data-testid="lane-rank-notice">
          {" "}
          {notice.text}
          <StepUpLink href={notice.stepUp} />
        </span>
      )}
    </>
  );
}

function LaneSheet(props: { readonly ask: Ask }) {
  const { ask } = props;
  return (
    <aside className="qd-lane-sheet" data-testid="lane-sheet" aria-label={`Lane status: ${ask.title}`}>
      <header className="qd-head">
        <Link to="/projects" className="qd-icon qd-back" aria-label="Close lane status" data-testid="lane-close">
          <Icon name="back" />
        </Link>
        <h1>{ask.title}</h1>
      </header>
      <div className="qd-scroll">
        <dl className="qd-facts">
          <dt>Stage</dt>
          <dd>
            {ask.stage} of 5 · {ask.stageName}
          </dd>
          <dt>Progress</dt>
          <dd>
            <Stages ask={ask} />
          </dd>
          <dt>State</dt>
          <dd>
            <span className="qd-tag" data-tone={LIFE_TONE[ask.lifecycle]}>
              {LIFE_WORDS[ask.lifecycle]}
            </span>
          </dd>
          <dt>Waiting on</dt>
          <dd>{ask.waitingOn === "none" ? "Nobody" : ask.waitingOn}</dd>
          <dt>Priority</dt>
          <dd>
            <Rank ask={ask} />
          </dd>
          <dt>Source</dt>
          <dd className="mono">
            {ask.machineLabel}/{ask.fleet}/{ask.askId}
          </dd>
          <dt>Door</dt>
          <dd>{ask.door === "one_way" ? "One-way" : "Two-way"}</dd>
          <dt>In stage since</dt>
          <dd className="mono">{ask.stageEnteredAt === null ? "unknown" : stamp(ask.stageEnteredAt)}</dd>
        </dl>
        {ask.cardId === null ? null : (
          <p className="qd-facts">
            <Link to="/queue/$cardId" params={{ cardId: ask.cardId }} className="qd-key" data-testid="lane-docket">
              Open the docket
            </Link>
          </p>
        )}
      </div>
    </aside>
  );
}

export function ProjectsScreen() {
  const params = useParams({ strict: false });
  const asks = useAppState((state) => state.asks);
  const layout = useAppState((state) => state.layout);
  const ready = useAppState((state) => state.status === "ready");
  const { mode } = useStore(view);
  const [now] = useState(() => Date.now());
  const open = asks.find((ask) => ask.id === params.askId) ?? null;
  const projects = useAppState((state) => state.projects);
  const showLanes = layout === "desk" || open === null;
  return (
    <div className="qd-screen" data-testid="projects">
      {showLanes ? (
        <div className="qd-col">
          <header className="qd-head">
            <h1>Projects</h1>
            <div className="qd-seg" role="group" aria-label="Lane layout">
              <button type="button" aria-pressed={mode === "cards"} data-testid="projects-view-cards" onClick={() => view.setState({ mode: "cards" })}>
                Cards
              </button>
              <button type="button" aria-pressed={mode === "list"} data-testid="projects-view-list" onClick={() => view.setState({ mode: "list" })}>
                List
              </button>
            </div>
          </header>
          <div className="qd-counts" data-testid="project-counts">
            {COUNTS.map(([life, label, tone]) => (
              <div key={life} className="qd-countbox" data-tone={tone} data-testid={`count-${life}`}>
                <b>{projects.reduce((sum, project) => sum + project.counts[life], 0)}</b>
                <span className="qd-label">{label}</span>
              </div>
            ))}
          </div>
          <div className="qd-scroll">
            {projects.map(({ project, lanes }) => (
              <section key={project} aria-label={project}>
                <h2 className="qd-label qd-project">{project}</h2>
                <div className="qd-lanes" data-view={mode} data-testid="lanes">
                  {asks
                    .filter((ask) => lanes.includes(ask.id))
                    .map((ask) => (
                      <Lane key={`${ask.ledgerId}:${ask.id}`} ask={ask} here={ask.id === open?.id} now={now} />
                    ))}
                </div>
              </section>
            ))}
            {ready && asks.length === 0 ? <p className="qd-empty">No fleet has reported an ask yet.</p> : null}
          </div>
        </div>
      ) : null}
      {open === null ? null : <LaneSheet key={open.id} ask={open} />}
      {open === null && params.askId !== undefined && ready ? (
        <p className="qd-empty" data-testid="lane-missing">
          This ask is not on the ledger any more.
        </p>
      ) : null}
    </div>
  );
}
