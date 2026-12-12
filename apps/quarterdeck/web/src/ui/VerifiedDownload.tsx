import { sha256Hex } from "@quarterdeck/client-runtime";
import { useState } from "react";

export type SaveResult = "saved" | "mismatch" | "failed";

export const REVOKE_AFTER_MS = 60_000;

export const saveVerified = async (url: string, sha256: string, name: string): Promise<SaveResult> => {
  try {
    const response = await fetch(url, { credentials: "same-origin" });
    if (!response.ok) return "failed";
    const bytes = await response.arrayBuffer();
    if ((await sha256Hex(bytes)) !== sha256) return "mismatch";
    const blobUrl = URL.createObjectURL(new Blob([bytes], { type: "application/octet-stream" }));
    const link = document.createElement("a");
    link.href = blobUrl;
    link.download = name.replace(/[^\w.-]+/g, "-") || sha256.slice(0, 12);
    link.click();
    setTimeout(() => URL.revokeObjectURL(blobUrl), REVOKE_AFTER_MS);
    return "saved";
  } catch {
    return "failed";
  }
};

const LABELS = {
  idle: "Download · verify SHA-256",
  busy: "Download · verify SHA-256",
  saved: "Saved · SHA-256 verified",
  mismatch: "Hash mismatch · not saved",
  failed: "Download failed · try again",
} as const;

export function VerifiedDownload(props: {
  readonly url: string;
  readonly sha256: string;
  readonly name: string;
  readonly testId: string;
  readonly className?: string;
}) {
  const [state, setState] = useState<keyof typeof LABELS>("idle");
  const save = (): void => {
    setState("busy");
    void saveVerified(props.url, props.sha256, props.name).then(setState);
  };
  return (
    <>
      <button
        type="button"
        className={props.className}
        data-testid={props.testId}
        data-state={state}
        disabled={state === "busy"}
        onClick={save}
      >
        {LABELS[state]}
      </button>
      {state === "mismatch" ? (
        <span className="qd-warn" role="alert" data-testid={`${props.testId}-mismatch`}>
          These bytes do not match the recorded SHA-256. Nothing was saved.
        </span>
      ) : null}
    </>
  );
}
