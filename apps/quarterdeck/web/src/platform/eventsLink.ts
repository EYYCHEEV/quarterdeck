import type { QdClient } from "@quarterdeck/client-runtime";
import type { QdEvent, Theme } from "@quarterdeck/contracts";

export type LinkMessage =
  | { readonly t: "event"; readonly event: QdEvent }
  | { readonly t: "link"; readonly up: boolean };

export type LinkRequest = "join" | "leave" | { readonly theme: Theme };

export const shareLink = (http: QdClient): QdClient => {
  if (typeof SharedWorker !== "function") return http;
  let worker: SharedWorker | null = null;
  const ask = (request: LinkRequest): void => worker?.port.postMessage(request);

  return {
    ...http,
    putTheme: async (theme) => {
      if (worker === null) return http.putTheme(theme);
      ask({ theme });
    },
    subscribe: (onEvent, onLink) => {
      let stopDirect: (() => void) | null = null;
      let stopped = false;
      const made = new SharedWorker(new URL("./events.worker.ts", import.meta.url), {
        type: "module",
        name: "quarterdeck-events",
      });
      worker = made;
      const fallBack = (): void => {
        if (stopped || stopDirect !== null) return;
        made.port.close();
        worker = null;
        stopDirect = http.subscribe(onEvent, onLink);
      };
      const onHide = (): void => ask("leave");
      const onShow = (event: PageTransitionEvent): void => {
        if (event.persisted) ask("join");
      };
      made.addEventListener("error", fallBack);
      made.port.addEventListener("message", (event: MessageEvent<LinkMessage>) => {
        if (stopDirect !== null) return;
        if (event.data.t === "event") onEvent(event.data.event);
        else onLink(event.data.up);
      });
      made.port.start();
      ask("join");
      window.addEventListener("pagehide", onHide);
      window.addEventListener("pageshow", onShow);
      return () => {
        stopped = true;
        window.removeEventListener("pagehide", onHide);
        window.removeEventListener("pageshow", onShow);
        made.removeEventListener("error", fallBack);
        ask("leave");
        made.port.close();
        worker = null;
        stopDirect?.();
      };
    },
  };
};
