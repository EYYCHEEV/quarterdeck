import { afterEach, expect, it } from "vite-plus/test";

import { swallowRelease } from "../screens/chat/longPress.ts";
import { installTapFallback } from "./tapFallback.ts";

const undo: Array<() => void> = [];

afterEach(() => {
  for (const run of undo.splice(0)) run();
});

const pause = (ms: number): Promise<void> => {
  const { promise, resolve } = Promise.withResolvers<void>();
  setTimeout(resolve, ms);
  return promise;
};

const button = (): { readonly node: HTMLButtonElement; readonly clicks: Array<boolean> } => {
  const node = document.createElement("button");
  const clicks: Array<boolean> = [];
  node.textContent = "Reply";
  node.addEventListener("click", (event) => clicks.push(event.isTrusted));
  document.body.append(node);
  undo.push(() => node.remove());
  return { node, clicks };
};

const fire = (node: Element, type: string, init: MouseEventInit = {}): void => {
  const shared = { bubbles: true, cancelable: true, clientX: 10, clientY: 10, ...init };
  node.dispatchEvent(type.startsWith("touch") ? new Event(type, shared) : new MouseEvent(type, shared));
};

const fromScript = (event: Event): boolean => !(event instanceof MouseEvent && event.type === "click" && event.detail === 1);

it("tap fallback: a tap whose click the browser never sends still activates the control, once", async () => {
  undo.push(installTapFallback(fromScript));
  const { node, clicks } = button();
  fire(node, "touchend");
  fire(node, "mousedown");
  fire(node, "mouseup");
  expect(clicks).toEqual([]);
  await pause(30);
  expect(clicks).toEqual([false]);
});

it("tap fallback: a tap the browser does click is left alone", async () => {
  undo.push(installTapFallback(() => true));
  const { node, clicks } = button();
  fire(node, "touchend");
  fire(node, "mousedown");
  fire(node, "mouseup");
  fire(node, "click");
  await pause(30);
  expect(clicks.length).toBe(1);
});

it("tap fallback: mouse presses, long presses, drags, other buttons and disabled controls are never clicked for the user", async () => {
  undo.push(installTapFallback(fromScript));
  const mouse = button();
  fire(mouse.node, "mousedown");
  fire(mouse.node, "mouseup");
  const slow = button();
  fire(slow.node, "mousedown");
  await pause(450);
  fire(slow.node, "touchend");
  fire(slow.node, "mouseup");
  const dragged = button();
  fire(dragged.node, "touchend");
  fire(dragged.node, "mousedown");
  fire(dragged.node, "mouseup", { clientX: 40 });
  const right = button();
  fire(right.node, "touchend");
  fire(right.node, "mousedown", { button: 2 });
  fire(right.node, "mouseup", { button: 2 });
  const off = button();
  off.node.disabled = true;
  const label = document.createElement("span");
  off.node.append(label);
  fire(label, "touchend");
  fire(label, "mousedown");
  fire(label, "mouseup");
  await pause(30);
  expect([mouse.clicks, slow.clicks, dragged.clicks, right.clicks, off.clicks]).toEqual([[], [], [], [], []]);
});

it("long press release: the lift that ends a hold is swallowed, the next tap is not", () => {
  const { node, clicks } = button();
  swallowRelease();
  fire(node, "touchend");
  fire(node, "click");
  expect(clicks).toEqual([]);
});

it("long press release: a new touch disarms the swallow even when the hold's lift never arrived", () => {
  const { node, clicks } = button();
  swallowRelease();
  fire(node, "touchstart");
  fire(node, "touchend");
  fire(node, "click");
  expect(clicks.length).toBe(1);
});
