import "./styles/index.css";

import {
  createExampleClient,
  createHttpClient,
  createWorld,
  isHostedOrigin,
  parseTheme,
  THEME_KEY,
} from "@quarterdeck/client-runtime";
import { RouterProvider } from "@tanstack/react-router";
import { createRoot } from "react-dom/client";

import { shareLink } from "./platform/eventsLink.ts";
import { installTapFallback } from "./platform/tapFallback.ts";
import { makeRouter } from "./router.tsx";
import { type App, createApp } from "./state/app.ts";
import { AppProvider } from "./state/context.tsx";
import { saveOnLeave } from "./stores/draftStore.ts";

const mount = document.getElementById("root");
if (mount === null) throw new Error("the page has no root element");

const bootstrap = /^#bootstrap=([0-9a-f]{32})$/.exec(window.location.hash)?.[1] ?? null;
if (bootstrap !== null) {
  window.history.replaceState(window.history.state, "", window.location.pathname + window.location.search);
}

let mounted = false;
const show = (): void => {
  if (mounted) return;
  mounted = true;
  createRoot(mount).render(
    <AppProvider app={app}>
      <RouterProvider router={makeRouter()} />
    </AppProvider>,
  );
};

const http = createHttpClient({
  fetch: (input, init) => window.fetch(input, init),
  online: () => window.navigator.onLine,
  onOnline: (run) => {
    window.addEventListener("online", run);
    window.addEventListener("offline", run);
    return () => {
      window.removeEventListener("online", run);
      window.removeEventListener("offline", run);
    };
  },
  later: (run, ms) => {
    const timer = setTimeout(run, ms);
    return () => clearTimeout(timer);
  },
  bootstrap,
});

const app: App = createApp({
  client: shareLink(http),
  eager: bootstrap === null,
  hosted: isHostedOrigin(window.location),
  example: () =>
    createExampleClient(
      createWorld({
        mode: "example",
        seed: "example",
        now: () => Date.now(),
        later: (run, ms) => {
          setTimeout(run, ms);
        },
        theme: app.store.getState().theme,
      }),
    ),
  onMeta: show,
});

installTapFallback();
saveOnLeave(app.drafts);
if (parseTheme(window.localStorage.getItem(THEME_KEY)) !== null) show();
void app.boot();
