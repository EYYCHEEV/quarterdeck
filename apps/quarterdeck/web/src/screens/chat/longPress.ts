import { ROW } from "./dom.ts";

export const HOLD_MS = 500;
export const MOVE_PX = 10;

interface Hold {
  readonly row: HTMLElement;
  readonly x: number;
  readonly y: number;
  readonly timer: ReturnType<typeof setTimeout>;
}

export const swallowRelease = (): void => {
  const stop = (event: Event): void => {
    event.preventDefault();
    event.stopPropagation();
  };
  const off = (): void => {
    window.removeEventListener("click", stop, true);
    window.removeEventListener("touchend", onTouchEnd, true);
    window.removeEventListener("pointerup", release, true);
    window.removeEventListener("pointercancel", release, true);
    window.removeEventListener("touchcancel", release, true);
    window.removeEventListener("touchstart", off, true);
    window.removeEventListener("pointerdown", off, true);
  };
  const release = (): void => {
    setTimeout(off, 0);
  };
  const onTouchEnd = (event: Event): void => {
    stop(event);
    release();
  };
  window.addEventListener("click", stop, true);
  window.addEventListener("touchend", onTouchEnd, { capture: true, passive: false });
  window.addEventListener("pointerup", release, true);
  window.addEventListener("pointercancel", release, true);
  window.addEventListener("touchcancel", release, true);
  window.addEventListener("touchstart", off, true);
  window.addEventListener("pointerdown", off, true);
};

export const attachLongPress = (
  scroller: HTMLElement,
  allowMouse: () => boolean,
  onHold: (key: string) => void,
): (() => void) => {
  let hold: Hold | null = null;
  let touched = false;

  const cancel = (): void => {
    if (hold === null) return;
    clearTimeout(hold.timer);
    hold.row.removeAttribute("data-holding");
    hold = null;
  };

  const rowAt = (target: EventTarget | null): HTMLElement | null => {
    if (!(target instanceof Element)) return null;
    if (target.closest("button, a, input, textarea, video, summary, [data-chrome]") !== null) return null;
    return target.closest<HTMLElement>(ROW);
  };

  const begin = (target: EventTarget | null, x: number, y: number): void => {
    if (hold !== null) return;
    const row = rowAt(target);
    const key = row?.dataset.key;
    if (row === null || key === undefined) return;
    row.setAttribute("data-holding", "true");
    const timer = setTimeout(() => {
      cancel();
      swallowRelease();
      window.getSelection()?.removeAllRanges();
      if ("vibrate" in navigator) navigator.vibrate(10);
      onHold(key);
    }, HOLD_MS);
    hold = { row, x, y, timer };
  };

  const moved = (x: number, y: number): void => {
    if (hold !== null && Math.hypot(x - hold.x, y - hold.y) > MOVE_PX) cancel();
  };

  const onPointerDown = (event: PointerEvent): void => {
    touched = event.pointerType !== "mouse";
    if (!touched && (event.button !== 0 || !allowMouse())) return;
    begin(event.target, event.clientX, event.clientY);
  };
  const onPointerMove = (event: PointerEvent): void => moved(event.clientX, event.clientY);
  const onTouchStart = (event: TouchEvent): void => {
    touched = true;
    const touch = event.touches[0];
    if (event.touches.length !== 1 || touch === undefined) {
      cancel();
      return;
    }
    begin(event.target, touch.clientX, touch.clientY);
  };
  const onTouchMove = (event: TouchEvent): void => {
    const touch = event.touches[0];
    if (touch !== undefined) moved(touch.clientX, touch.clientY);
  };
  const onContextMenu = (event: MouseEvent): void => {
    const row = rowAt(event.target);
    const key = row?.dataset.key;
    if (key === undefined || !(touched || allowMouse())) return;
    event.preventDefault();
    if (hold === null && touched) return;
    cancel();
    if (touched) swallowRelease();
    onHold(key);
  };

  scroller.addEventListener("pointerdown", onPointerDown);
  scroller.addEventListener("pointermove", onPointerMove);
  scroller.addEventListener("pointerup", cancel);
  scroller.addEventListener("pointercancel", cancel);
  scroller.addEventListener("pointerleave", cancel);
  scroller.addEventListener("touchstart", onTouchStart, { passive: true });
  scroller.addEventListener("touchmove", onTouchMove, { passive: true });
  scroller.addEventListener("touchend", cancel);
  scroller.addEventListener("touchcancel", cancel);
  scroller.addEventListener("scroll", cancel, { passive: true });
  scroller.addEventListener("contextmenu", onContextMenu);

  return () => {
    cancel();
    scroller.removeEventListener("pointerdown", onPointerDown);
    scroller.removeEventListener("pointermove", onPointerMove);
    scroller.removeEventListener("pointerup", cancel);
    scroller.removeEventListener("pointercancel", cancel);
    scroller.removeEventListener("pointerleave", cancel);
    scroller.removeEventListener("touchstart", onTouchStart);
    scroller.removeEventListener("touchmove", onTouchMove);
    scroller.removeEventListener("touchend", cancel);
    scroller.removeEventListener("touchcancel", cancel);
    scroller.removeEventListener("scroll", cancel);
    scroller.removeEventListener("contextmenu", onContextMenu);
  };
};
