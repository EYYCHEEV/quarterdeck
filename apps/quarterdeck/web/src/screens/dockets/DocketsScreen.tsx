import { age, cardHeader, isArmed, sha256Hex, sizeOf, stamp } from "@quarterdeck/client-runtime";
import { type Ask, type Card, type ProofItem, RISK_AXES, type RiskRow } from "@quarterdeck/contracts";
import { Link, useNavigate, useParams } from "@tanstack/react-router";
import { useEffect, useState } from "react";
import { useStore } from "zustand";
import { createStore } from "zustand/vanilla";

import { useApp, useAppState } from "../../state/context.tsx";
import { useDraft } from "../../stores/draftStore.ts";
import { Icon } from "../../ui/kit.tsx";
import { Markdown } from "../chat/Markdown.tsx";

interface Filters {
  readonly tab: "decisions" | "asks";
  readonly machine: string;
  readonly project: string;
}

const filters = createStore<Filters>(() => ({ tab: "decisions", machine: "", project: "" }));

const LIFE_TONE = { waiting: "wait", active: "moving", stalled: "stop", done: undefined } as const;

function DocketRow(props: { readonly card: Card; readonly here: boolean }) {
  const { card } = props;
  const [now] = useState(() => Date.now());
  const held = card.ledgerState !== "current";
  const done = card.answerState !== "open";
  return (
    <Link
      to="/queue/$cardId"
      params={{ cardId: card.id }}
      className={props.here ? "qd-docket-row is-here" : "qd-docket-row"}
      data-testid="docket-row"
      data-card-id={card.id}
      data-door={card.door}
      data-state={card.answerState}
      data-held={held || done ? "true" : undefined}
      aria-current={props.here ? "page" : undefined}
    >
      <span className="qd-pri" data-pri={card.sort[1]}>
        P{card.sort[1]}
      </span>
      <span className="qd-docket-title">{card.title}</span>
      <span className="qd-docket-meta">
        <span className="qd-tag" data-tone={card.door === "one_way" ? "stop" : undefined}>
          {card.door === "one_way" ? "One-way" : "Two-way"}
        </span>
        {card.origin.kind === "seat" ? (
          <span className="qd-tag" data-testid="plain-seat-badge">
            Plain seat
          </span>
        ) : (
          <span>
            {card.origin.machineLabel}/{card.origin.fleet}/{card.origin.askId}
          </span>
        )}
        <span>REV {card.rev}</span>
        <span>{age(card.asOf, now)}</span>
        {held ? (
          <span className="qd-tag" data-tone="wait">
            Not current
          </span>
        ) : null}
        {done ? (
          <span className="qd-tag" data-tone="moving">
            {card.answerState.replace("_", " ")}
          </span>
        ) : null}
      </span>
    </Link>
  );
}

function AskRow(props: { readonly ask: Ask }) {
  const { ask } = props;
  return (
    <Link to="/lanes/$askId" params={{ askId: ask.id }} className="qd-docket-row" data-testid="ask-row" data-ask-id={ask.id}>
      <span className="qd-pri">{ask.stage}/5</span>
      <span className="qd-docket-title">{ask.title}</span>
      <span className="qd-docket-meta">
        <span>
          {ask.machineLabel}/{ask.fleet}/{ask.askId}
        </span>
        <span>{ask.stageName}</span>
        <span className="qd-tag" data-tone={LIFE_TONE[ask.lifecycle]}>
          {ask.lifecycle}
        </span>
        {ask.ledgerState === "current" ? null : (
          <span className="qd-tag" data-tone="wait">
            {ask.ledgerState.replace("_", " ")}
          </span>
        )}
      </span>
    </Link>
  );
}

function Chips(props: {
  readonly label: string;
  readonly testid: string;
  readonly values: ReadonlyArray<string>;
  readonly value: string;
  readonly onPick: (value: string) => void;
}) {
  if (props.values.length < 2) return null;
  return (
    <div className="qd-chips" role="group" aria-label={props.label} data-testid={props.testid}>
      {props.values.map((value) => (
        <button key={value} type="button" aria-pressed={props.value === value} onClick={() => props.onPick(props.value === value ? "" : value)}>
          {value}
        </button>
      ))}
    </div>
  );
}

function DocketList(props: { readonly activeId: string | null }) {
  const cards = useAppState((state) => state.cards);
  const asks = useAppState((state) => state.asks);
  const ready = useAppState((state) => state.status === "ready");
  const view = useStore(filters);
  const machines = [...new Set([...cards.map((card) => card.origin.machineLabel), ...asks.map((ask) => ask.machineLabel)])].filter(
    (label) => label !== "",
  );
  const projects = [...new Set([...cards.map((card) => card.project), ...asks.map((ask) => ask.project)])].filter(
    (name) => name !== "",
  );
  const machine = machines.includes(view.machine) ? view.machine : "";
  const project = projects.includes(view.project) ? view.project : "";
  const shownCards = cards.filter(
    (card) => (machine === "" || card.origin.machineLabel === machine) && (project === "" || card.project === project),
  );
  const shownAsks = asks.filter(
    (ask) => (machine === "" || ask.machineLabel === machine) && (project === "" || ask.project === project),
  );
  const open = shownCards.filter((card) => card.answerState === "open");
  const closed = shownCards.filter((card) => card.answerState !== "open");
  return (
    <div className="qd-col qd-col-list" data-testid="docket-list">
      <header className="qd-head">
        <h1>Dockets</h1>
        <div className="qd-seg" role="group" aria-label="Docket view">
          <button
            type="button"
            aria-pressed={view.tab === "decisions"}
            data-testid="dockets-tab-decisions"
            onClick={() => filters.setState({ tab: "decisions" })}
          >
            Decisions
          </button>
          <button
            type="button"
            aria-pressed={view.tab === "asks"}
            data-testid="dockets-tab-asks"
            onClick={() => filters.setState({ tab: "asks" })}
          >
            All asks
          </button>
        </div>
      </header>
      {machines.length > 1 || projects.length > 1 ? (
        <div className="qd-filters">
          <Chips label="Machine" testid="filter-machine" values={machines} value={machine} onPick={(value) => filters.setState({ machine: value })} />
          <Chips label="Project" testid="filter-project" values={projects} value={project} onPick={(value) => filters.setState({ project: value })} />
        </div>
      ) : null}
      <div className="qd-scroll">
        {view.tab === "decisions" ? (
          <>
            {open.map((card) => (
              <DocketRow key={card.id} card={card} here={card.id === props.activeId} />
            ))}
            {ready && open.length === 0 ? <p className="qd-empty">Nothing is waiting on you.</p> : null}
            {closed.length > 0 ? <p className="qd-label qd-project">Answered</p> : null}
            {closed.map((card) => (
              <DocketRow key={card.id} card={card} here={card.id === props.activeId} />
            ))}
          </>
        ) : (
          <>
            {shownAsks.map((ask) => (
              <AskRow key={`${ask.ledgerId}:${ask.id}`} ask={ask} />
            ))}
            {ready && shownAsks.length === 0 ? <p className="qd-empty">No asks match these filters.</p> : null}
          </>
        )}
      </div>
    </div>
  );
}

function Proof(props: { readonly card: Card; readonly proof: ProofItem; readonly writable: boolean }) {
  const app = useApp();
  const { proof } = props;
  const [state, setState] = useState<"idle" | "busy" | "saved" | "mismatch" | "failed">("idle");
  const download = async (): Promise<void> => {
    setState("busy");
    try {
      const response = await fetch(app.mediaUrl(proof.sha256), { credentials: "same-origin" });
      if (!response.ok) throw new Error("not served");
      const bytes = await response.arrayBuffer();
      if ((await sha256Hex(bytes)) !== proof.sha256) {
        setState("mismatch");
        return;
      }
      const url = URL.createObjectURL(new Blob([bytes], { type: "application/octet-stream" }));
      const link = document.createElement("a");
      link.href = url;
      link.download = proof.label.replace(/[^\w.-]+/g, "-") || proof.sha256.slice(0, 12);
      link.click();
      URL.revokeObjectURL(url);
      setState("saved");
    } catch {
      setState("failed");
    }
  };
  const fetchHere = (): void => {
    setState("busy");
    void app.fetchProof(props.card, proof).then(() => setState("idle"));
  };
  return (
    <li className="qd-proof" data-testid="proof-item" data-kind={proof.kind}>
      <b>{proof.label}</b>
      <span data-verified={proof.verified ? "true" : "false"}>
        {proof.kind} · {proof.verified ? "✓ verified" : "△ not verified"}
      </span>
      <span>
        sha256 {proof.sha256.slice(0, 12)}… · {sizeOf(proof.bytes)}
      </span>
      {proof.here ? (
        <span className="qd-proof-acts">
          {proof.kind === "image" ? (
            <button
              type="button"
              data-testid="proof-view"
              onClick={() => app.setOverlay({ t: "lightbox", src: app.mediaUrl(proof.sha256), alt: proof.label })}
            >
              View
            </button>
          ) : null}
          <button type="button" data-testid="proof-download" disabled={state === "busy"} onClick={() => void download()}>
            {state === "saved"
              ? "Saved · SHA-256 verified"
              : state === "mismatch"
                ? "Hash mismatch · not saved"
                : state === "failed"
                  ? "Download failed · try again"
                  : "Download · verify SHA-256"}
          </button>
        </span>
      ) : (
        <button type="button" data-testid="proof-fetch" disabled={!props.writable || state === "busy"} onClick={fetchHere}>
          On {props.card.origin.machineLabel} only ({sizeOf(proof.bytes)}) · Fetch on demand
        </button>
      )}
    </li>
  );
}

function Ticks(props: { readonly level: 1 | 2 | 3 | null }) {
  if (props.level === null) return <span className="mono">unknown</span>;
  return (
    <span className="qd-ticks" data-level={props.level} role="img" aria-label={`${props.level} of 3`}>
      {[1, 2, 3].map((step) => (
        <i key={step} data-on={step <= (props.level ?? 0) ? "true" : "false"} />
      ))}
    </span>
  );
}

const riskRows = (card: Card): ReadonlyArray<RiskRow> => {
  const named = (axis: string): RiskRow | undefined =>
    card.risk.find((row) => row.axis.toLowerCase() === axis.toLowerCase());
  const known = new Set<string>(RISK_AXES.map((axis) => axis.toLowerCase()));
  return [
    ...RISK_AXES.map((axis) => named(axis) ?? { axis, level: null, source: "CLAIMED" as const, detail: "" }),
    ...card.risk.filter((row) => !known.has(row.axis.toLowerCase())),
  ].map((row, index) => ({ ...row, axis: RISK_AXES[index] ?? row.axis }));
};

const STATE_WORDS: Readonly<Record<Card["answerState"], string>> = {
  open: "Open",
  applied: "Resolved",
  already_resolved: "Already resolved",
  superseded: "Superseded",
  expired: "Expired",
  voided: "Voided",
  rejected: "Rejected",
  unknown: "Outcome unknown",
  unverifiable: "Unverifiable",
};

function ActionDeck(props: { readonly card: Card; readonly nextId: string | null }) {
  const app = useApp();
  const navigate = useNavigate();
  const { card } = props;
  const mode = useAppState((state) => state.meta?.mode ?? "local");
  const refusal = useAppState(() => app.refusalFor(card));
  const held = useAppState((state) => (state.deck !== null && state.deck.cardId === card.id ? state.deck : null));
  const asker = card.origin.asker;
  const askerName = useAppState((state) => state.seats.find((seat) => seat.seatId === asker?.seatId)?.name ?? null);
  const note = useDraft(app.drafts, `card:${card.id}`);
  const [now, setNow] = useState(() => Date.now());
  const deck = held ?? app.deckFor(card);
  const armedAt = deck.state.armedAt;

  useEffect(() => {
    if (armedAt === null) return;
    const timer = setInterval(() => {
      const at = Date.now();
      setNow(at);
      app.deckEvent(card, { t: "tick", now: at });
    }, 200);
    return () => clearInterval(timer);
  }, [app, armedAt, card]);

  const askHere = asker !== null && askerName !== null && (mode === "hosted" ? asker.home === "hosted" : true);
  const ask = (): void => {
    if (asker === null) return;
    app.addQuotes(asker.seatId, [
      {
        messageId: `card:${card.id}`,
        seatId: asker.seatId,
        author: "Docket",
        text: card.title,
        start: card.rev,
        end: card.rev,
        prefix: "",
        suffix: "",
      },
    ]);
    if (note.trim() !== "" && (app.drafts.state.getState().drafts.get(asker.seatId) ?? "") === "") {
      app.drafts.setDraft(asker.seatId, note);
    }
    void navigate({ to: "/chat/$seatId", params: { seatId: asker.seatId } });
  };

  if (card.answerState !== "open") {
    const resolution = card.resolution;
    const option = card.options.find((item) => item.key === resolution?.option);
    const facts = [
      resolution === null || resolution.option === "" ? "" : `Option ${resolution.option}${option === undefined ? "" : ` · ${option.label}`}`,
      resolution === null || resolution.by === "" ? "" : `by ${resolution.by}`,
      resolution === null ? "" : stamp(resolution.at),
    ].filter((fact) => fact !== "");
    return (
      <section className="qd-deck" data-testid="action-deck" aria-label="Decision">
        <div className="qd-deck-inner">
          <p
            className="qd-note"
            data-tone={card.answerState === "applied" || card.answerState === "already_resolved" ? "moving" : "wait"}
            data-testid="docket-resolved"
            data-state={card.answerState}
            role="status"
          >
            <b>{STATE_WORDS[card.answerState]}</b>
            <span>{facts.length === 0 ? "" : ` · ${facts.join(" · ")}`}</span>
          </p>
          {deck.receipt ? (
            <p className="qd-hint" data-testid="docket-receipt">
              {card.origin.kind === "seat" ? "Plain seat card" : `${card.origin.machineLabel}/${card.origin.fleet}/${card.origin.askId}`} · REV{" "}
              {card.rev}
              {card.offerHash === "" ? "" : ` · offer ${card.offerHash.slice(0, 16)}`} ·{" "}
              {resolution === null || resolution.at === "" ? "no receipt time" : resolution.at}
            </p>
          ) : null}
          <div className="qd-deck-bar">
            <button type="button" className="qd-key" data-testid="docket-receipt-toggle" aria-expanded={deck.receipt} onClick={() => app.toggleReceipt(card)}>
              Receipt
            </button>
            {props.nextId === null ? (
              <Link to="/queue" className="qd-key qd-key-lit" data-testid="docket-next">
                Back to Dockets
              </Link>
            ) : (
              <Link to="/queue/$cardId" params={{ cardId: props.nextId }} className="qd-key qd-key-lit" data-testid="docket-next">
                Next docket
              </Link>
            )}
          </div>
        </div>
      </section>
    );
  }

  const picked = card.options.find((option) => option.key === deck.state.picked) ?? null;
  const oneWay = picked !== null && picked.door === "one_way";
  const armed = oneWay && isArmed(deck.state, now);
  const blocked = refusal !== null || deck.busy;
  return (
    <section className="qd-deck" data-testid="action-deck" aria-label="Decision">
      <div className="qd-deck-inner">
        {refusal === null ? null : (
          <p className="qd-note" data-tone="stop" data-testid="docket-refusal" role="status">
            <b>HOLDS DISABLED</b> · {refusal}
          </p>
        )}
        {deck.notice === null ? null : (
          <p className="qd-note" data-tone="new" data-testid="docket-notice" role="status">
            {deck.notice}
          </p>
        )}
        <div className="qd-options" role="group" aria-label="Options">
          {card.options.map((option) => (
            <button
              key={option.key}
              type="button"
              className="qd-opt"
              data-testid={`docket-option-${option.key}`}
              data-door={option.door}
              aria-pressed={deck.state.picked === option.key}
              disabled={blocked}
              onClick={() => app.deckEvent(card, { t: "pick", optionKey: option.key, door: option.door, now: Date.now() })}
            >
              <span className="qd-opt-key">{option.key}</span>
              <span className="qd-opt-text">{option.label}</span>
            </button>
          ))}
        </div>
        {armed && picked !== null ? (
          <p className="qd-note" data-tone="stop" data-testid="docket-armed" role="alert">
            <b>ONE-WAY · ARMED</b> · Tap again within 5 seconds to send {picked.key} · {picked.label}.
            {card.effect === "" ? "" : ` Effect: ${card.effect}.`} This cannot be undone.
          </p>
        ) : null}
        {oneWay && deck.state.lapsed ? (
          <p className="qd-note" data-tone="wait" data-testid="docket-lapsed" role="status">
            The confirmation lapsed. Nothing was sent. Arm it again to confirm.
          </p>
        ) : null}
        <textarea
          data-testid="docket-more-input"
          aria-label="More input"
          placeholder={askerName === null ? "More input (optional)" : `More input for ${askerName} (optional)`}
          rows={2}
          value={note}
          onChange={(event) => app.drafts.setDraft(`card:${card.id}`, event.target.value)}
        />
        <div className="qd-deck-bar">
          {asker === null ? null : (
            <button type="button" className="qd-key" data-testid="docket-ask" disabled={!askHere} onClick={ask}>
              Ask {askerName ?? asker.seatId}
            </button>
          )}
          {asker !== null && !askHere ? (
            <span className="qd-hint" data-testid="docket-ask-refusal">
              {askerName === null ? "This commander has no chat here" : `Commander chat lives locally on ${card.origin.machineLabel}`}
            </span>
          ) : null}
          <button
            type="button"
            className="qd-key qd-key-lit"
            data-testid="docket-submit"
            data-armed={armed ? "true" : undefined}
            disabled={blocked || picked === null}
            onClick={() => app.deckEvent(card, { t: "submit", now: Date.now() })}
          >
            {deck.busy
              ? "Sending"
              : picked === null
                ? "Choose an option"
                : armed
                  ? `Confirm ${picked.key}`
                  : oneWay
                    ? `Arm ${picked.key} · ${picked.label}`
                    : `Send ${picked.key} · ${picked.label}`}
          </button>
        </div>
      </div>
    </section>
  );
}

function DocketDetail(props: { readonly card: Card; readonly nextId: string | null }) {
  const app = useApp();
  const { card } = props;
  const layout = useAppState((state) => state.layout);
  const viewed = useAppState((state) => state.viewedRev[card.id]);
  const writable = useAppState(() => app.refusalFor(card) === null);
  const askerName = useAppState((state) => state.seats.find((seat) => seat.seatId === card.origin.asker?.seatId)?.name ?? "");
  const [seenRev] = useState(viewed);
  const [preview, setPreview] = useState(false);
  const html = card.proof.find((proof) => proof.kind === "html" && proof.here);

  useEffect(() => () => app.markViewed(card), [app, card]);

  return (
    <div className="qd-col" data-testid="docket-detail" data-card-id={card.id} data-rev={card.rev}>
      <header className="qd-head">
        {layout === "desk" ? null : (
          <Link to="/queue" className="qd-icon qd-back" aria-label="Back to Dockets" data-testid="docket-back">
            <Icon name="back" />
          </Link>
        )}
        <span className="qd-mono-head" data-testid="docket-header">
          {cardHeader(card, askerName === "" ? (card.origin.asker?.seatId ?? "seat") : askerName)}
        </span>
      </header>
      <div className="qd-scroll" data-testid="docket-scroll" onScroll={() => app.deckEvent(card, { t: "scroll" })}>
        <article className="qd-detail">
          <h1 className="qd-title" data-testid="docket-title">
            {card.title}
          </h1>
          {card.effect === "" ? null : (
            <p className="qd-effect" data-testid="docket-effect">
              <span className="qd-label">Effect</span> {card.effect}
            </p>
          )}
          {card.whatChanged.length === 0 ? null : (
            <section className="qd-sec">
              <h2 className="qd-label qd-rule">What changed</h2>
              <ul className="qd-changes" data-testid="what-changed">
                {card.whatChanged.map((line) => (
                  <li key={line} data-changed={seenRev === undefined || card.rev > seenRev ? "true" : "false"}>
                    {line}
                  </li>
                ))}
              </ul>
            </section>
          )}
          {card.body === "" ? null : (
            <section className="qd-sec qd-msg-body">
              <Markdown text={card.body} />
            </section>
          )}
          {html === undefined ? null : (
            <section className="qd-sec">
              <h2 className="qd-label qd-rule">Proof preview · inert, scripts off</h2>
              <button type="button" className="qd-link" data-testid="proof-preview-toggle" aria-expanded={preview} onClick={() => setPreview(!preview)}>
                {preview ? "Hide the preview" : `Show ${html.label} here`}
              </button>
            </section>
          )}
          {html === undefined || !preview ? null : (
            <section className="qd-sec">
              <iframe
                className="qd-proof-frame"
                data-testid="proof-frame"
                sandbox=""
                referrerPolicy="no-referrer"
                src={app.mediaUrl(html.sha256)}
                title={`${html.label}: inert preview`}
              />
            </section>
          )}
          {card.proof.length === 0 ? null : (
            <section className="qd-sec">
              <h2 className="qd-label qd-rule">Proof</h2>
              <ul className="qd-strip" data-testid="proof-strip">
                {card.proof.map((proof, index) => (
                  <Proof key={`${proof.sha256}:${index}`} card={card} proof={proof} writable={writable} />
                ))}
              </ul>
            </section>
          )}
          {card.origin.kind === "seat" ? null : (
            <section className="qd-sec">
              <h2 className="qd-label qd-rule">Risk</h2>
              <table className="qd-risk" data-testid="risk-table">
                <tbody>
                  {riskRows(card).map((row) => (
                    <tr key={row.axis} data-testid="risk-row" data-source={row.level === null ? undefined : row.source}>
                      <th scope="row">{row.axis}</th>
                      <td>
                        <Ticks level={row.level} />
                        {row.level === null ? null : <span className="qd-risk-detail">{row.detail}</span>}
                      </td>
                      <td>
                        {row.level === null ? null : (
                          <span className="qd-tag" data-tone={row.source === "LEDGER" ? "moving" : undefined}>
                            {row.source}
                          </span>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </section>
          )}
        </article>
      </div>
      <ActionDeck card={card} nextId={props.nextId} />
    </div>
  );
}

export function DocketsScreen() {
  const params = useParams({ strict: false });
  const layout = useAppState((state) => state.layout);
  const cards = useAppState((state) => state.cards);
  const ready = useAppState((state) => state.status === "ready");
  const routed = params.cardId ?? null;
  const open = cards.filter((card) => card.answerState === "open");
  const active = routed === null ? null : (cards.find((card) => card.id === routed) ?? null);
  const next = open.find((card) => card.id !== active?.id) ?? null;
  const showList = layout === "desk" || routed === null;
  return (
    <div className="qd-screen" data-testid="dockets">
      {showList ? <DocketList activeId={active?.id ?? null} /> : null}
      {active !== null ? (
        <DocketDetail key={active.id} card={active} nextId={next?.id ?? null} />
      ) : routed !== null || layout === "desk" ? (
        <div className="qd-col" data-testid="docket-pick">
          <p className="qd-empty" data-testid={routed === null ? undefined : "docket-missing"}>
            {!ready
              ? "Loading dockets."
              : routed !== null
                ? "This docket is not on the ledger any more."
                : open.length === 0
                  ? "Nothing is waiting on you."
                  : `${open.length} waiting on you. Pick a docket to see its proof, risk and choices.`}
          </p>
        </div>
      ) : null}
    </div>
  );
}
