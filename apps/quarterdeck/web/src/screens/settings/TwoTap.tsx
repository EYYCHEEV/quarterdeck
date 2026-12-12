import { useState } from "react";

import type { Notice } from "../../state/app.ts";
import { useAppState } from "../../state/context.tsx";
import { StepUpLink } from "../../ui/kit.tsx";

export function TwoTap(props: {
  readonly testId: string;
  readonly idle: string;
  readonly confirm: string;
  readonly busy: string;
  readonly warning: string;
  readonly run: () => Promise<Notice | null>;
}) {
  const offline = useAppState((state) => state.linkDownSince !== null);
  const [step, setStep] = useState<"idle" | "armed" | "busy">("idle");
  const [notice, setNotice] = useState<Notice | null>(null);
  const press = (): void => {
    setNotice(null);
    if (step === "idle") {
      setStep("armed");
      return;
    }
    setStep("busy");
    void props.run().then((result) => {
      setNotice(result);
      setStep("idle");
    });
  };
  return (
    <span className="qd-hint qd-wide" data-testid={props.testId}>
      <button
        type="button"
        className="qd-key"
        data-testid={`${props.testId}-button`}
        data-armed={step === "armed" ? "true" : undefined}
        disabled={offline || step === "busy"}
        onClick={press}
      >
        {step === "busy" ? props.busy : step === "armed" ? props.confirm : props.idle}
      </button>
      {step === "armed" ? (
        <span role="alert" data-testid={`${props.testId}-armed`}>
          {" "}
          ONE-WAY · {props.warning} Tap again to confirm.
        </span>
      ) : null}
      {notice === null ? null : (
        <span role="status" data-testid={`${props.testId}-notice`}>
          {" "}
          {notice.text}
          <StepUpLink href={notice.stepUp} />
        </span>
      )}
    </span>
  );
}
