import { createRootRoute, createRoute, createRouter, redirect, type RouterHistory } from "@tanstack/react-router";

import { ChatScreen } from "./screens/chat/ChatScreen.tsx";
import { DocketsScreen } from "./screens/dockets/DocketsScreen.tsx";
import { ProjectsScreen } from "./screens/projects/ProjectsScreen.tsx";
import { SettingsScreen } from "./screens/settings/SettingsScreen.tsx";
import { Shell } from "./shell/Shell.tsx";

const rootRoute = createRootRoute({ component: Shell });
const at = <Path extends string>(path: Path, component: () => React.JSX.Element) =>
  createRoute({ getParentRoute: () => rootRoute, path, component });

const routeTree = rootRoute.addChildren([
  createRoute({
    getParentRoute: () => rootRoute,
    path: "/",
    beforeLoad: () => {
      throw redirect({ to: "/queue", replace: true });
    },
  }),
  at("/queue", DocketsScreen),
  at("/queue/$cardId", DocketsScreen),
  at("/projects", ProjectsScreen),
  at("/lanes/$askId", ProjectsScreen),
  at("/chat/$seatId", ChatScreen),
  at("/settings", SettingsScreen),
  at("/settings/$section", SettingsScreen),
]);

export const makeRouter = (history?: RouterHistory) =>
  createRouter({ routeTree, defaultPreload: false, ...(history === undefined ? {} : { history }) });

declare module "@tanstack/react-router" {
  interface Register {
    router: ReturnType<typeof makeRouter>;
  }
}
