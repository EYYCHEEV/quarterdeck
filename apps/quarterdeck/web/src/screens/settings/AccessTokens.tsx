import { plainDateTime } from "@quarterdeck/client-runtime";
import {
  CREDENTIAL_KINDS,
  type Credential,
  type CredentialKind,
  type MintRequest,
  PUSH_TIERS,
  type PushTier,
} from "@quarterdeck/contracts";
import { type FormEvent, useCallback, useEffect, useState } from "react";

import { copyText, type Notice } from "../../state/app.ts";
import { useApp, useAppState } from "../../state/context.tsx";
import { StepUpLink } from "../../ui/kit.tsx";
import { TwoTap } from "./TwoTap.tsx";

type Listing = ReadonlyArray<Credential> | "loading" | "failed";

const COPIED_MS = 1600;

const KIND_WORDS: Readonly<Record<CredentialKind, string>> = {
  machine: "Machine",
  commander: "Commander seat",
  plain: "Plain seat",
};

function MintedToken(props: { readonly token: string; readonly onDismiss: () => void }) {
  const [copy, setCopy] = useState<"idle" | "copied" | "refused">("idle");
  const press = (): void => {
    void copyText(props.token).then((done) => {
      setCopy(done ? "copied" : "refused");
      if (done) setTimeout(() => setCopy("idle"), COPIED_MS);
    });
  };
  return (
    <div className="qd-note qd-token" data-tone="wait" role="status" data-testid="minted-token-once">
      <p>
        <b>Copy this token now.</b> It is shown once and cannot be read again. Dismiss it when it is stored.
      </p>
      <code className="mono" data-testid="minted-token-value">
        {props.token}
      </code>
      <span className="qd-proof-acts">
        <button type="button" className="qd-key qd-key-lit" data-testid="minted-token-copy" onClick={press}>
          {copy === "copied" ? "Copied" : "Copy token"}
        </button>
        <button type="button" className="qd-key" data-testid="minted-token-dismiss" onClick={props.onDismiss}>
          Dismiss
        </button>
      </span>
      {copy === "refused" ? (
        <span className="qd-hint" role="alert" data-testid="minted-token-copy-refused">
          Copy was refused by the browser. Select the token and copy it by hand.
        </span>
      ) : null}
    </div>
  );
}

function Mint(props: { readonly onMinted: (token: string) => void }) {
  const app = useApp();
  const offline = useAppState((state) => state.linkDownSince !== null);
  const machines = useAppState((state) => state.machines);
  const seats = useAppState((state) => state.seats);
  const [kind, setKind] = useState<CredentialKind>("machine");
  const [label, setLabel] = useState("");
  const [machineUid, setMachineUid] = useState("");
  const [seatId, setSeatId] = useState("");
  const [pushTier, setPushTier] = useState<PushTier>("B");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<Notice | null>(null);
  const named = label.trim();
  const target = (kind === "machine" ? machineUid : seatId).trim();
  const submit = (event: FormEvent): void => {
    event.preventDefault();
    const request: MintRequest =
      kind === "machine" ? { kind, label: named, machineUid: target } : { kind, label: named, seatId: target, pushTier };
    setBusy(true);
    setNotice(null);
    void app.mintCredential(request).then((result) => {
      setBusy(false);
      if (!("token" in result)) {
        setNotice(result);
        return;
      }
      setLabel("");
      setMachineUid("");
      setSeatId("");
      props.onMinted(result.token);
    });
  };
  return (
    <form className="qd-token-form" data-testid="mint-form" onSubmit={submit}>
      <label>
        <span className="qd-label">Kind</span>
        <select
          className="qd-field"
          data-testid="mint-kind"
          value={kind}
          onChange={(event) => setKind(CREDENTIAL_KINDS.find((item) => item === event.target.value) ?? kind)}
        >
          {CREDENTIAL_KINDS.map((item) => (
            <option key={item} value={item}>
              {KIND_WORDS[item]}
            </option>
          ))}
        </select>
      </label>
      <label>
        <span className="qd-label">Label</span>
        <input
          className="qd-field"
          data-testid="mint-label"
          autoComplete="off"
          value={label}
          onChange={(event) => setLabel(event.target.value)}
        />
      </label>
      {kind === "machine" ? (
        <label>
          <span className="qd-label">Machine id</span>
          <input
            className="qd-field mono"
            data-testid="mint-machine-uid"
            list="mint-machines"
            autoComplete="off"
            value={machineUid}
            onChange={(event) => setMachineUid(event.target.value)}
          />
          <datalist id="mint-machines">
            {machines.map((machine) => (
              <option key={machine.machineUid} value={machine.machineUid}>
                {machine.label}
              </option>
            ))}
          </datalist>
        </label>
      ) : (
        <>
          <label>
            <span className="qd-label">Seat id</span>
            <input
              className="qd-field mono"
              data-testid="mint-seat-id"
              list="mint-seats"
              autoComplete="off"
              value={seatId}
              onChange={(event) => setSeatId(event.target.value)}
            />
            <datalist id="mint-seats">
              {seats.map((seat) => (
                <option key={seat.seatId} value={seat.seatId}>
                  {seat.name}
                </option>
              ))}
            </datalist>
          </label>
          <label>
            <span className="qd-label">Push tier</span>
            <select
              className="qd-field"
              data-testid="mint-push-tier"
              value={pushTier}
              onChange={(event) => setPushTier(PUSH_TIERS.find((item) => item === event.target.value) ?? pushTier)}
            >
              {PUSH_TIERS.map((item) => (
                <option key={item} value={item}>
                  {item}
                </option>
              ))}
            </select>
          </label>
        </>
      )}
      <button
        type="submit"
        className="qd-key qd-key-lit"
        data-testid="mint-submit"
        disabled={offline || busy || named === "" || target === ""}
      >
        {busy ? "Minting" : "Mint token"}
      </button>
      {notice === null ? null : (
        <span className="qd-hint qd-token-wide" role="status" data-testid="mint-notice">
          {notice.text}
          <StepUpLink href={notice.stepUp} />
        </span>
      )}
    </form>
  );
}

export function AccessTokens() {
  const app = useApp();
  const [listing, setListing] = useState<Listing>("loading");
  const [token, setToken] = useState<string | null>(null);
  const [lastRevoke, setLastRevoke] = useState<boolean | null>(null);
  const reload = useCallback((): void => {
    void app.listCredentials().then((list) => setListing(list ?? "failed"));
  }, [app]);
  useEffect(reload, [reload]);
  return (
    <div className="qd-tokens" data-testid="settings-credentials">
      <h2 className="qd-label qd-rule">Access tokens</h2>
      {token === null ? null : <MintedToken token={token} onDismiss={() => setToken(null)} />}
      {listing === "loading" ? (
        <p className="qd-hint">Reading the access tokens.</p>
      ) : listing === "failed" ? (
        <p className="qd-hint" role="alert" data-testid="credentials-failed">
          The access tokens could not be read.{" "}
          <button type="button" className="qd-key" data-testid="credentials-retry" onClick={reload}>
            Try again
          </button>
        </p>
      ) : listing.length === 0 ? (
        <p className="qd-hint" data-testid="credentials-empty">
          No access token has been minted yet.
        </p>
      ) : (
        <ul className="qd-rows">
          {listing.map((credential) => {
            const revoked = credential.revokedAt !== null;
            return (
              <li key={credential.credentialId} data-testid="credential-row" data-state={revoked ? "revoked" : "active"}>
                <b className="grow">{credential.label}</b>
                <span className="qd-tag">{credential.kind}</span>
                <span className="qd-tag" data-tone={revoked ? "stop" : "moving"} data-testid="credential-state">
                  {revoked ? "revoked" : "active"}
                </span>
                <span className="qd-hint qd-wide">
                  {credential.machineUid === null
                    ? `seat ${credential.seatId ?? "unknown"} · push tier ${credential.pushTier}`
                    : `machine ${credential.machineUid}`}{" "}
                  · minted {plainDateTime(credential.createdAt)}
                  {revoked ? ` · revoked ${plainDateTime(credential.revokedAt)}` : ""}
                </span>
                {revoked ? null : (
                  <TwoTap
                    testId="credential-revoke"
                    idle="Revoke"
                    confirm={`Confirm: revoke ${credential.label}`}
                    busy="Revoking"
                    warning={`Whatever signs in with ${credential.label} is refused from now on.`}
                    run={() => {
                      setLastRevoke(null);
                      return app.revokeCredential(credential).then((result) => {
                        reload();
                        if ("text" in result) return result;
                        setLastRevoke(result.revoked);
                        return null;
                      });
                    }}
                  />
                )}
              </li>
            );
          })}
        </ul>
      )}
      {lastRevoke === null ? null : (
        <p className="qd-hint" role="status" data-testid="revoke-result">
          {lastRevoke ? "Token revoked." : "Token was already revoked."}
        </p>
      )}
      <Mint
        onMinted={(minted) => {
          setToken(minted);
          reload();
        }}
      />
    </div>
  );
}
