const TAP_MS = 400;
const TAP_PX = 10;
const TOUCH_GAP_MS = 80;

interface Press {
  readonly target: EventTarget | null;
  readonly x: number;
  readonly y: number;
  readonly at: number;
}

export const installTapFallback = (trusted: (event: Event) => boolean = (event) => event.isTrusted): (() => void) => {
  let press: Press | null = null;
  let touchEndedAt = Number.NEGATIVE_INFINITY;
  let clicked = false;

  const onTouchEnd = (event: TouchEvent): void => {
    if (trusted(event)) touchEndedAt = event.timeStamp;
  };
  const onDown = (event: MouseEvent): void => {
    press =
      trusted(event) && event.button === 0
        ? { target: event.target, x: event.clientX, y: event.clientY, at: event.timeStamp }
        : null;
  };
  const onClick = (event: MouseEvent): void => {
    if (trusted(event)) clicked = true;
  };
  const forget = (): void => {
    press = null;
  };
  const onUp = (event: MouseEvent): void => {
    const held = press;
    press = null;
    const target = event.target;
    if (held === null || !trusted(event) || event.button !== 0 || target !== held.target) return;
    if (!(target instanceof Element) || target.closest(":disabled") !== null) return;
    if (event.timeStamp - touchEndedAt > TOUCH_GAP_MS || event.timeStamp - held.at > TAP_MS) return;
    if (Math.hypot(event.clientX - held.x, event.clientY - held.y) > TAP_PX) return;
    const init: MouseEventInit = {
      bubbles: true,
      cancelable: true,
      composed: true,
      view: window,
      detail: 1,
      button: 0,
      clientX: event.clientX,
      clientY: event.clientY,
      screenX: event.screenX,
      screenY: event.screenY,
    };
    clicked = false;
    setTimeout(() => {
      if (!clicked && target.isConnected) target.dispatchEvent(new MouseEvent("click", init));
    }, 0);
  };

  window.addEventListener("touchend", onTouchEnd, { capture: true, passive: true });
  window.addEventListener("mousedown", onDown, true);
  window.addEventListener("mouseup", onUp, true);
  window.addEventListener("click", onClick, true);
  window.addEventListener("contextmenu", forget, true);
  return () => {
    window.removeEventListener("touchend", onTouchEnd, true);
    window.removeEventListener("mousedown", onDown, true);
    window.removeEventListener("mouseup", onUp, true);
    window.removeEventListener("click", onClick, true);
    window.removeEventListener("contextmenu", forget, true);
  };
};
