import { RegistryContext, useAtomValue } from "@effect/atom-react";
import type { Message } from "@quarterdeck/contracts";
import { createContext, type ReactNode, use } from "react";
import { useStore } from "zustand";

import { type App, type AppState, messageAtom } from "./app.ts";

const AppContext = createContext<App | null>(null);

export function AppProvider(props: { readonly app: App; readonly children: ReactNode }) {
  return (
    <RegistryContext.Provider value={props.app.registry}>
      <AppContext.Provider value={props.app}>{props.children}</AppContext.Provider>
    </RegistryContext.Provider>
  );
}

export const useApp = (): App => {
  const app = use(AppContext);
  if (app === null) throw new Error("the app is not provided here");
  return app;
};

export const useAppState = <T,>(select: (state: AppState) => T): T => useStore(useApp().store, select);

export const useMessage = (key: string): Message | null => useAtomValue(messageAtom(key));
