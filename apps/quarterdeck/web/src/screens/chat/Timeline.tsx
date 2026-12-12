import { findQuote, type FollowState, PILL_DELAY_MS } from "@quarterdeck/client-runtime";
import { type MouseEvent, useEffect, useLayoutEffect, useRef, useState } from "react";

import { useApp, useAppState } from "../../state/context.tsx";
import { Icon, isEditable } from "../../ui/kit.tsx";
import { act, type RowAction } from "./actions.ts";
import { bodyOf, modelOf, paint, rangeIn, ROW, rowByKey } from "./dom.ts";
import { createFollower, type Follower } from "./follower.ts";
import { attachLongPress } from "./longPress.ts";
import { MessageRow } from "./MessageRow.tsx";

const NO_KEYS: ReadonlyArray<string> = [];
const WINDOW_MIN = 160;
const ESTIMATE = 96;
const OVERSCAN = 900;
const OLDER_PX = 600;

interface Span {
  readonly start: number;
  readonly end: number;
  readonly before: number;
  readonly after: number;
}

const WHOLE: Span = { start: 0, end: Number.MAX_SAFE_INTEGER, before: 0, after: 0 };

let pulseTimers: Array<ReturnType<typeof setTimeout>> = [];

const pulse = (range: Range): void => {
  for (const timer of pulseTimers) clearTimeout(timer);
  paint("qd-quote-soft", []);
  paint("qd-quote", [range]);
  pulseTimers = [
    setTimeout(() => paint("qd-quote", []), 320),
    setTimeout(() => paint("qd-quote", [range]), 480),
    setTimeout(() => {
      paint("qd-quote", []);
      paint("qd-quote-soft", [range]);
    }, 1100),
    setTimeout(() => paint("qd-quote-soft", []), 2600),
  ];
};

export function Timeline(props: { readonly seatId: string; readonly name: string }) {
  const app = useApp();
  const keys = useAppState((state) => state.threads[props.seatId]?.keys ?? NO_KEYS);
  const loaded = useAppState((state) => state.threads[props.seatId]?.loaded === true);
  const failed = useAppState((state) => state.threads[props.seatId]?.failed === true);
  const older = useAppState((state) => state.threads[props.seatId]?.older === true);
  const selecting = useAppState((state) => state.selecting);
  const jump = useAppState((state) => state.jump);
  const focusKey = useAppState((state) => state.focusKey);
  const pill = useAppState((state) => state.pill);
  const scroller = useRef<HTMLDivElement>(null);
  const inner = useRef<HTMLDivElement>(null);
  const follower = useRef<Follower | null>(null);
  const counted = useRef(-1);
  const tail = useRef<string | null>(null);
  const jumped = useRef(0);
  const [heights] = useState(() => new Map<string, number>());
  const [span, setSpan] = useState<Span>(WHOLE);
  const [pillShown, setPillShown] = useState(false);
  const windowed = keys.length > WINDOW_MIN;

  const respan = (): void => {
    const node = scroller.current;
    if (node === null) return;
    if (!windowed) {
      setSpan((held) => (held === WHOLE ? held : WHOLE));
      return;
    }
    const top = node.scrollTop - OVERSCAN;
    const bottom = node.scrollTop + node.clientHeight + OVERSCAN;
    let offset = 0;
    let start = -1;
    let end = keys.length;
    let before = 0;
    let after = 0;
    keys.forEach((key, index) => {
      const height = heights.get(key) ?? ESTIMATE;
      if (start === -1 && offset + height >= top) {
        start = index;
        before = offset;
      }
      if (end === keys.length && offset > bottom) end = index;
      if (index >= end) after += height;
      offset += height;
    });
    const next: Span = { start: Math.max(0, start), end, before: start === -1 ? 0 : before, after };
    setSpan((held) =>
      held.start === next.start && held.end === next.end && held.before === next.before && held.after === next.after
        ? held
        : next,
    );
  };

  useLayoutEffect(() => {
    const node = scroller.current;
    const content = inner.current;
    if (node === null || content === null) return;
    const publish = (state: FollowState): void =>
      app.setPill({ count: state.unreadCount, from: state.unreadFrom, away: !state.following });
    const made = createFollower(node, content, publish);
    follower.current = made;
    const stopHold = attachLongPress(
      node,
      () => app.store.getState().layout === "phone",
      (key) => app.setOverlay({ t: "sheet", key }),
    );
    return () => {
      stopHold();
      made.dispose();
      follower.current = null;
    };
  }, [app]);

  useLayoutEffect(() => {
    const follow = follower.current;
    if (follow === null) return;
    const before = counted.current;
    const last = tail.current;
    counted.current = loaded ? keys.length : -1;
    tail.current = keys.at(-1) ?? null;
    if (!loaded) return;
    if (before === -1) {
      follow.reset();
      return;
    }
    const added = last === null ? (before === 0 ? keys : []) : keys.slice(keys.lastIndexOf(last) + 1);
    if (added.length === 0 || !keys.includes(last ?? added[0] ?? "")) return;
    follow.arrive(
      added,
      added.some((key) => app.message(key)?.sender === "captain"),
    );
  }, [app, keys, loaded]);

  useLayoutEffect(() => {
    const node = scroller.current;
    if (node === null) return;
    let frame = 0;
    const measure = (): void => {
      let changed = false;
      for (const row of node.querySelectorAll<HTMLElement>(ROW)) {
        const height = row.offsetHeight;
        const key = row.dataset.key;
        if (key !== undefined && height > 0 && heights.get(key) !== height) {
          heights.set(key, height);
          changed = true;
        }
      }
      if (changed || windowed) respan();
    };
    const onScroll = (): void => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(measure);
    };
    if (windowed) {
      measure();
      node.addEventListener("scroll", onScroll, { passive: true });
    } else {
      respan();
    }
    return () => {
      cancelAnimationFrame(frame);
      node.removeEventListener("scroll", onScroll);
    };
  });

  useEffect(() => {
    if (jump === null || jump.seatId !== props.seatId || !loaded || jumped.current === jump.nonce) return;
    jumped.current = jump.nonce;
    const node = scroller.current;
    const follow = follower.current;
    const key = app.keyOfId(jump.messageId);
    if (node === null || follow === null) return;
    if (key === null || !keys.includes(key)) {
      app.say("That message is no longer in this chat.");
      return;
    }
    const show = (): boolean => {
      const row = rowByKey(node, key);
      if (row === null) return false;
      const body = bodyOf(row);
      let range: Range | null = null;
      if (jump.quote !== null && body !== null && jump.quote.end > jump.quote.start) {
        const model = modelOf(body);
        const found = findQuote(model.text, jump.quote);
        range = found === null ? null : rangeIn(model, found.start, found.end);
        if (range === null) app.say("The quoted passage changed since it was quoted.");
      }
      follow.showKey(key, range);
      app.land(key);
      if (range !== null) pulse(range);
      return true;
    };
    if (show()) return;
    let offset = 0;
    for (const other of keys) {
      if (other === key) break;
      offset += heights.get(other) ?? ESTIMATE;
    }
    node.scrollTop = offset;
    let tries = 0;
    let frame = requestAnimationFrame(function attempt() {
      tries += 1;
      if (!show() && tries < 20) frame = requestAnimationFrame(attempt);
    });
    return () => cancelAnimationFrame(frame);
  }, [app, heights, jump, keys, loaded, props.seatId]);

  useEffect(() => {
    const node = scroller.current;
    if (node === null || !older || !loaded) return;
    const more = (): void => {
      if (node.scrollTop < OLDER_PX) void app.loadOlder(props.seatId);
    };
    more();
    node.addEventListener("scroll", more, { passive: true });
    return () => node.removeEventListener("scroll", more);
  }, [app, keys, loaded, older, props.seatId]);

  useEffect(() => {
    const node = scroller.current;
    if (focusKey === null || node === null) return;
    follower.current?.nearKey(focusKey);
    if (!isEditable(null)) rowByKey(node, focusKey)?.focus({ preventScroll: true });
  }, [focusKey]);

  const wanted = pill.count > 0 || pill.away;
  useEffect(() => {
    if (!wanted) return;
    const timer = setTimeout(() => setPillShown(true), PILL_DELAY_MS);
    return () => {
      clearTimeout(timer);
      setPillShown(false);
    };
  }, [wanted]);

  const onClick = (event: MouseEvent<HTMLDivElement>): void => {
    const target = event.target instanceof Element ? event.target : null;
    const row = target?.closest<HTMLElement>(ROW) ?? null;
    const key = row?.dataset.key;
    if (target === null || row === null || key === undefined) return;
    const actor = target.closest<HTMLElement>("[data-action]");
    if (actor !== null && row.contains(actor)) {
      event.preventDefault();
      act(app, actor.dataset.action as RowAction, key, actor, event.shiftKey);
      return;
    }
    if (target.closest("a, button, input, video, summary") !== null) return;
    if (app.store.getState().selecting || event.shiftKey) {
      event.preventDefault();
      app.toggleSelect(key, event.shiftKey);
      return;
    }
    if (window.getSelection()?.isCollapsed !== false) app.setFocus(key);
  };

  const onMouseDown = (event: MouseEvent<HTMLDivElement>): void => {
    if (event.shiftKey || (app.store.getState().selecting && event.detail > 1)) event.preventDefault();
  };

  const shown = windowed ? keys.slice(span.start, span.end) : keys;
  return (
    <>
      <div
        ref={scroller}
        className="qd-thread"
        data-testid="thread"
        data-selecting={selecting ? "true" : undefined}
        role="log"
        aria-label={`Messages with ${props.name}`}
        tabIndex={-1}
        onClick={onClick}
        onMouseDown={onMouseDown}
      >
        <div ref={inner} className="qd-thread-inner">
          {windowed && span.before > 0 ? <div style={{ height: span.before }} aria-hidden="true" /> : null}
          {shown.map((key) => (
            <MessageRow key={key} rowKey={key} />
          ))}
          {windowed && span.after > 0 ? <div style={{ height: span.after }} aria-hidden="true" /> : null}
          {loaded && keys.length === 0 ? <p className="qd-empty">No messages yet. Say hello to {props.name}.</p> : null}
          {failed ? (
            <p className="qd-empty" data-testid="thread-failed">
              This chat could not be loaded. It will load again when the link is back.
            </p>
          ) : null}
        </div>
      </div>
      <div className="qd-float-wrap">
        {pillShown && wanted ? (
          <button
            type="button"
            className="qd-float"
            data-testid={pill.count > 0 ? "unread-pill" : "jump-latest"}
            aria-label={pill.count > 0 ? `${pill.count} new messages. Jump to the first` : "Jump to the latest message"}
            onMouseDown={(event) => event.preventDefault()}
            onClick={() => (pill.count > 0 ? follower.current?.jumpUnread() : follower.current?.jumpEnd())}
          >
            <Icon name="down" />
            {pill.count > 0 ? `${pill.count} new` : "Latest"}
          </button>
        ) : null}
      </div>
    </>
  );
}
