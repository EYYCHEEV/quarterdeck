import { createHttpClient } from "@quarterdeck/client-runtime";
import type { Theme } from "@quarterdeck/contracts";

import type { LinkMessage, LinkRequest } from "./eventsLink.ts";

const ports = new Set<MessagePort>();
let up: boolean | null = null;
let started = false;
let primed: Promise<unknown> | null = null;

const tell = (message: LinkMessage): void => {
  for (const port of ports) port.postMessage(message);
};

const client = createHttpClient({
  fetch: (input, init) => fetch(input, init),
  online: () => navigator.onLine,
  onOnline: (run) => {
    self.addEventListener("online", run);
    self.addEventListener("offline", run);
    return () => {
      self.removeEventListener("online", run);
      self.removeEventListener("offline", run);
    };
  },
  later: (run, ms) => {
    const timer = setTimeout(run, ms);
    return () => clearTimeout(timer);
  },
  now: () => Date.now(),
  bootstrap: null,
});

const prime = (): Promise<unknown> => {
  primed ??= client.meta().catch(() => null);
  return primed;
};

const saveTheme = async (theme: Theme): Promise<void> => {
  await prime();
  try {
    await client.putTheme(theme);
  } catch {
    primed = null;
    await prime();
    await client.putTheme(theme).catch(() => undefined);
  }
};

const start = (): void => {
  if (started) return;
  started = true;
  void prime();
  client.subscribe(
    (event) => tell({ t: "event", event }),
    (next) => {
      up = next;
      tell({ t: "link", up: next });
    },
  );
};

self.addEventListener("connect", (event) => {
  const port = event instanceof MessageEvent ? event.ports[0] : undefined;
  if (port === undefined) return;
  port.addEventListener("message", (message: MessageEvent<LinkRequest>) => {
    const request = message.data;
    if (request === "leave") {
      ports.delete(port);
      return;
    }
    if (request !== "join") {
      void saveTheme(request.theme);
      return;
    }
    ports.add(port);
    if (up !== null) {
      const hello: LinkMessage = { t: "link", up };
      port.postMessage(hello);
    }
    start();
  });
  port.start();
});
