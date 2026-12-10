import { FOLLOWING, type FollowEffect, type FollowEvent, type FollowState, REARM_PX, reduceFollow } from "@quarterdeck/client-runtime";

import { ROW, rowByKey } from "./dom.ts";

const TOP_PAD = 8;
const QUIET_MS = 120;

interface Anchor {
  readonly node: Node;
  readonly offset: number;
  readonly dy: number;
}

export interface Follower {
  readonly arrive: (keys: ReadonlyArray<string>, own: boolean) => void;
  readonly reset: () => void;
  readonly jumpUnread: () => void;
  readonly jumpEnd: () => void;
  readonly showKey: (key: string, range: Range | null) => void;
  readonly nearKey: (key: string) => void;
  readonly state: () => FollowState;
  readonly dispose: () => void;
}

const caretAt = (x: number, y: number): { readonly node: Node; readonly offset: number } | null => {
  if ("caretPositionFromPoint" in document) {
    const found = document.caretPositionFromPoint(x, y);
    if (found !== null) return { node: found.offsetNode, offset: found.offset };
  }
  if ("caretRangeFromPoint" in document) {
    const found = document.caretRangeFromPoint(x, y);
    if (found !== null) return { node: found.startContainer, offset: found.startOffset };
  }
  return null;
};

const topOf = (node: Node, offset: number): number | null => {
  if (!node.isConnected) return null;
  if (node instanceof Text && node.length > 0) {
    const range = document.createRange();
    const at = Math.min(offset, node.length - 1);
    range.setStart(node, at);
    range.setEnd(node, at + 1);
    const box = range.getClientRects()[0] ?? range.getBoundingClientRect();
    if (box.height > 0) return box.top;
  }
  const element = node instanceof Element ? node : node.parentElement;
  return element === null ? null : element.getBoundingClientRect().top;
};

export const createFollower = (
  scroller: HTMLElement,
  inner: HTMLElement,
  publish: (state: FollowState) => void,
): Follower => {
  let state: FollowState = FOLLOWING;
  let anchor: Anchor | null = null;
  let quietUntil = 0;
  let lastTop = scroller.scrollTop;
  let frame = 0;
  let touchY: number | null = null;
  let spacer = 0;
  let content = inner.offsetHeight;

  const pad = (extra: number): void => {
    const next = Math.max(0, Math.round(extra));
    if (next === spacer) return;
    spacer = next;
    inner.style.setProperty("--tail", `${spacer}px`);
    content = inner.offsetHeight - spacer;
  };

  const setTop = (top: number): void => {
    quietUntil = performance.now() + QUIET_MS;
    scroller.scrollTop = top;
    lastTop = scroller.scrollTop;
  };

  const capture = (): void => {
    const box = scroller.getBoundingClientRect();
    const rows = scroller.querySelectorAll<HTMLElement>(ROW);
    let low = 0;
    let high = rows.length - 1;
    let row: HTMLElement | null = null;
    while (low <= high) {
      const middle = (low + high) >> 1;
      const candidate = rows[middle];
      if (candidate === undefined) break;
      if (candidate.getBoundingClientRect().bottom > box.top + 1) {
        row = candidate;
        high = middle - 1;
      } else {
        low = middle + 1;
      }
    }
    if (row === null) {
      anchor = null;
      return;
    }
    const rowBox = row.getBoundingClientRect();
    const body = row.querySelector<HTMLElement>("[data-msg-body]") ?? row;
    const bodyBox = body.getBoundingClientRect();
    const caret = caretAt(bodyBox.left + 2, Math.max(box.top, rowBox.top) + 4);
    const picked = caret !== null && row.contains(caret.node) ? caret : { node: row, offset: 0 };
    const top = topOf(picked.node, picked.offset);
    anchor = top === null ? null : { node: picked.node, offset: picked.offset, dy: top - box.top };
  };

  const restore = (): void => {
    if (anchor === null) return;
    const top = topOf(anchor.node, anchor.offset);
    if (top === null) return;
    const drift = top - scroller.getBoundingClientRect().top - anchor.dy;
    if (Math.abs(drift) >= 0.5) setTop(scroller.scrollTop + drift);
  };

  const settle = (): void => {
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(() => {
      restore();
      frame = requestAnimationFrame(restore);
    });
  };

  const run = (effect: FollowEffect): void => {
    if (effect.t === "none") return;
    if (effect.t === "end") {
      setTop(scroller.scrollHeight);
      return;
    }
    const row = rowByKey(scroller, effect.key);
    if (row === null) {
      if (effect.t === "land") setTop(scroller.scrollHeight);
      return;
    }
    const top = scroller.scrollTop + row.getBoundingClientRect().top - scroller.getBoundingClientRect().top;
    if (effect.t === "land" && scroller.scrollHeight - top <= scroller.clientHeight) {
      setTop(scroller.scrollHeight);
      return;
    }
    if (effect.t === "top") pad(spacer + top - TOP_PAD - (scroller.scrollHeight - scroller.clientHeight));
    setTop(Math.max(0, top - TOP_PAD));
    if (effect.t === "land") step({ t: "landed" });
    capture();
    if (effect.t === "top" && atEnd()) {
      state = FOLLOWING;
      publish(state);
    }
  };

  const step = (event: FollowEvent): void => {
    const next = reduceFollow(state, event);
    const changed = next.state !== state;
    state = next.state;
    if (changed) publish(state);
    run(next.effect);
  };

  const atEnd = (): boolean => scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight <= REARM_PX;
  const overflows = (): boolean => scroller.scrollHeight > scroller.clientHeight + 1;

  const onScroll = (): void => {
    const top = scroller.scrollTop;
    if (performance.now() < quietUntil && Math.abs(top - lastTop) < 2) {
      lastTop = top;
      return;
    }
    step({ t: "scroll", atEnd: atEnd(), down: top > lastTop });
    lastTop = top;
    if (!state.following) capture();
  };

  const onWheel = (event: WheelEvent): void => {
    if (event.deltaY >= 0 || !overflows()) return;
    let node = event.target instanceof Element ? event.target : null;
    while (node !== null && node !== scroller) {
      if (node.scrollHeight > node.clientHeight + 1 && getComputedStyle(node).overflowY !== "visible" && node.scrollTop > 0) {
        return;
      }
      node = node.parentElement;
    }
    step({ t: "intent-up" });
  };

  const onTouchStart = (event: TouchEvent): void => {
    touchY = event.touches[0]?.clientY ?? null;
  };
  const onTouchMove = (event: TouchEvent): void => {
    const y = event.touches[0]?.clientY;
    if (touchY !== null && y !== undefined && y - touchY > 4 && overflows()) step({ t: "intent-up" });
  };
  const onKey = (event: KeyboardEvent): void => {
    if (["PageUp", "Home", "ArrowUp"].includes(event.key) && overflows() && event.target === scroller) {
      step({ t: "intent-up" });
    }
  };

  const observer = new ResizeObserver(() => {
    const grown = inner.offsetHeight - spacer - content;
    if (spacer > 0 && grown > 0) pad(spacer - grown);
    content = inner.offsetHeight - spacer;
    if (state.following) {
      step({ t: "grow" });
      return;
    }
    restore();
    settle();
  });
  observer.observe(scroller);
  observer.observe(inner);
  scroller.addEventListener("scroll", onScroll, { passive: true });
  scroller.addEventListener("wheel", onWheel, { passive: true });
  scroller.addEventListener("touchstart", onTouchStart, { passive: true });
  scroller.addEventListener("touchmove", onTouchMove, { passive: true });
  scroller.addEventListener("keydown", onKey);

  const showAt = (top: number): void => {
    if (state.following) {
      state = { ...state, following: false, left: true, landKey: null };
      publish(state);
    }
    setTop(Math.max(0, top));
    capture();
  };

  return {
    arrive: (keys, own) => {
      if (own) pad(0);
      step({ t: "arrive", keys, own });
    },
    reset: () => {
      pad(0);
      state = FOLLOWING;
      publish(state);
      setTop(scroller.scrollHeight);
    },
    jumpUnread: () => step({ t: "jump-unread" }),
    jumpEnd: () => {
      pad(0);
      step({ t: "jump-end" });
    },
    showKey: (key, range) => {
      const row = rowByKey(scroller, key);
      if (row === null) return;
      const box = scroller.getBoundingClientRect();
      const target = (range?.getClientRects()[0] ?? row.getBoundingClientRect()).top;
      showAt(scroller.scrollTop + target - box.top - Math.min(120, scroller.clientHeight / 3));
      if (atEnd()) step({ t: "scroll", atEnd: true, down: true });
    },
    nearKey: (key) => {
      const row = rowByKey(scroller, key);
      if (row === null) return;
      const box = scroller.getBoundingClientRect();
      const rowBox = row.getBoundingClientRect();
      if (rowBox.top < box.top + TOP_PAD) showAt(scroller.scrollTop + rowBox.top - box.top - TOP_PAD);
      else if (rowBox.bottom > box.bottom - TOP_PAD) {
        showAt(scroller.scrollTop + Math.min(rowBox.top - box.top - TOP_PAD, rowBox.bottom - box.bottom + TOP_PAD));
        if (atEnd()) step({ t: "scroll", atEnd: true, down: true });
      }
    },
    state: () => state,
    dispose: () => {
      cancelAnimationFrame(frame);
      observer.disconnect();
      scroller.removeEventListener("scroll", onScroll);
      scroller.removeEventListener("wheel", onWheel);
      scroller.removeEventListener("touchstart", onTouchStart);
      scroller.removeEventListener("touchmove", onTouchMove);
      scroller.removeEventListener("keydown", onKey);
    },
  };
};
