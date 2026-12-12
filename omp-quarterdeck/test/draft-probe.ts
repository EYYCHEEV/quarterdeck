import { renameSync, writeFileSync } from "node:fs";

export type DraftProbeContext = {
  setTimeout(callback: () => void, delay: number): unknown;
  agent?: { kind: "main" | "sub" };
  ui: { getEditorText(): string };
};

export type DraftProbeApi = {
  on(name: string, handler: (event: unknown, context: DraftProbeContext) => unknown): void;
};

export const SNAPSHOT_INTERVAL_MS = 200;

export function writeDraftSnapshot(path: string, draft: string, at: number) {
  const pending = `${path}.tmp-${process.pid}`;
  writeFileSync(pending, `${JSON.stringify({ at_unix_ms: at, draft })}\n`, { mode: 0o600 });
  renameSync(pending, path);
}

export default function draftProbe(pi: DraftProbeApi) {
  const path = process.env.QD_SMOKE_DRAFT_FILE;
  if (!path) return;
  let watch = 0;

  pi.on("session_start", (_event, context) => {
    if (context.agent?.kind === "sub") return;
    const mine = ++watch;
    const snapshot = () => {
      if (mine !== watch) return;
      writeDraftSnapshot(path, context.ui.getEditorText(), Date.now());
      context.setTimeout(snapshot, SNAPSHOT_INTERVAL_MS);
    };
    snapshot();
  });

  pi.on("session_shutdown", () => {
    watch += 1;
  });
}
