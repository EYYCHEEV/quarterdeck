import { waiterRecoveryCommand } from "@quarterdeck/client-runtime";
import { useState } from "react";

import { copyText } from "../state/app.ts";
import { useApp } from "../state/context.tsx";

const COPIED_MS = 1600;

export function CopyRecovery(props: { readonly seatId: string }) {
  const app = useApp();
  const [copied, setCopied] = useState(false);
  const command = waiterRecoveryCommand(props.seatId);
  if (command === null) return null;
  const copy = (): void => {
    void copyText(command).then((done) => {
      if (!done) {
        app.say(`Copy was refused by the browser. The command is ${command}`);
        return;
      }
      setCopied(true);
      setTimeout(() => setCopied(false), COPIED_MS);
    });
  };
  return (
    <button type="button" className="qd-key" data-testid="copy-recovery-command" title={command} onClick={copy}>
      {copied ? "Copied" : "Copy recovery command"}
    </button>
  );
}
