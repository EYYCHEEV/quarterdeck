#!/usr/bin/env bun
import { appendFileSync, readFileSync, renameSync, writeFileSync } from "node:fs";

type Response = {
  exitCode?: number;
  holdAfterMs?: number;
  holdMs?: number;
  ignoreTerm?: boolean;
  messages?: unknown[];
  raw?: string;
  stderr?: string;
  trickle?: boolean;
};

type OwedAnswer = {
  exitCode?: number;
  holdMs?: number;
  lines?: unknown[];
  raw?: string;
};

type Scenario = {
  responses: Response[];
  statePath: string;
  stoppedPath?: string;
  envPath?: string;
  mailbox?: unknown[];
  pipeClosedPath?: string;
  owed?: OwedAnswer;
  owedLogPath?: string;
  owedEnvPath?: string;
  owedStoppedPath?: string;
  unacked?: unknown[];
  unackedExit?: number;
  unackedHoldMs?: number;
  unackedLogPath?: string;
};

type State = {
  calls: number;
  invocations: Array<{ argv: string[]; at: number; pid: number }>;
};

const configIndex = process.argv.indexOf("--config");
if (configIndex < 0 || !process.argv[configIndex + 1]) process.exit(64);

const loadScenario = () => JSON.parse(readFileSync(process.argv[configIndex + 1], "utf8")) as Scenario;
const scenario = loadScenario();
const argumentAfter = (name: string) => {
  const index = process.argv.indexOf(name);
  return index >= 0 ? process.argv[index + 1] : undefined;
};

if (process.argv[configIndex + 2] === "owed") {
  const answer = scenario.owed ?? {};
  if (scenario.owedLogPath) {
    appendFileSync(scenario.owedLogPath, `${JSON.stringify({ argv: process.argv.slice(2), at: Date.now() })}\n`, { mode: 0o600 });
  }
  if (scenario.owedEnvPath) writeFileSync(scenario.owedEnvPath, JSON.stringify(Object.keys(process.env).sort()), { mode: 0o600 });
  process.on("SIGTERM", () => {
    if (scenario.owedStoppedPath) appendFileSync(scenario.owedStoppedPath, `${process.pid}\n`, { mode: 0o600 });
    process.exit(0);
  });
  if (answer.holdMs) await Bun.sleep(answer.holdMs);
  const text = (answer.lines ?? []).map((line) => `${typeof line === "string" ? line : JSON.stringify(line)}\n`).join("") + (answer.raw ?? "");
  const written = Promise.withResolvers<void>();
  process.stdout.write(text, () => written.resolve());
  await written.promise;
  process.exit(answer.exitCode ?? 0);
}

if (scenario.unacked !== undefined && process.argv[configIndex + 2] === "wait" && argumentAfter("--timeout") === "0" && argumentAfter("--after") === undefined) {
  if (scenario.unackedLogPath) {
    appendFileSync(scenario.unackedLogPath, `${JSON.stringify({ argv: process.argv.slice(2), at: Date.now() })}\n`, { mode: 0o600 });
  }
  process.on("SIGTERM", () => process.exit(0));
  if (scenario.unackedHoldMs) await Bun.sleep(scenario.unackedHoldMs);
  const written = Promise.withResolvers<void>();
  process.stdout.write(scenario.unacked.map((message) => `${JSON.stringify(message)}\n`).join(""), () => written.resolve());
  await written.promise;
  process.exit(scenario.unackedExit ?? 0);
}

let state: State = { calls: 0, invocations: [] };
try {
  state = JSON.parse(readFileSync(scenario.statePath, "utf8")) as State;
} catch (error) {
  const missing = typeof error === "object" && error !== null && "code" in error && error.code === "ENOENT";
  if (!missing) throw error;
}

const callIndex = state.calls;
state.calls += 1;
state.invocations.push({ argv: process.argv.slice(2), at: Date.now(), pid: process.pid });
const writeAtomic = (path: string, text: string) => {
  const temporary = `${path}.${process.pid}.tmp`;
  writeFileSync(temporary, text, { mode: 0o600 });
  renameSync(temporary, path);
};
if (scenario.envPath) writeAtomic(scenario.envPath, JSON.stringify(Object.keys(process.env).sort()));
writeAtomic(scenario.statePath, JSON.stringify(state));

const response = scenario.responses[Math.min(callIndex, scenario.responses.length - 1)] ?? { holdMs: 300_000 };
const markStopped = () => {
  if (scenario.stoppedPath) appendFileSync(scenario.stoppedPath, `${process.pid}\n`, { mode: 0o600 });
};
process.on("SIGTERM", () => {
  markStopped();
  if (!response.ignoreTerm) process.exit(0);
});
process.on("SIGINT", () => {
  markStopped();
  process.exit(0);
});
const markPipeClosed = () => {
  if (scenario.pipeClosedPath) appendFileSync(scenario.pipeClosedPath, `${process.pid}\n`, { mode: 0o600 });
  process.exit(32);
};
process.stdout.on("error", markPipeClosed);
const writeOut = (text: string) => {
  const { promise, resolve } = Promise.withResolvers<void>();
  process.stdout.write(text, (error) => (error ? markPipeClosed() : resolve()));
  return promise;
};
const writeChunks = async (text: string) => {
  for (let at = 0; at < text.length; at += 32_768) await writeOut(text.slice(at, at + 32_768));
};
const serveMailbox = async () => {
  const after = argumentAfter("--after");
  const longPoll = argumentAfter("--timeout") !== "0";
  const deadline = Date.now() + 300_000;
  while (true) {
    const mailbox = loadScenario().mailbox ?? [];
    const start = after === undefined ? 0 : mailbox.findIndex((message) => typeof message === "object" && message !== null && "id" in message && message.id === after) + 1;
    const selected = mailbox.slice(start);
    if (selected.length > 0 || !longPoll || Date.now() >= deadline) {
      await writeChunks(selected.map((message) => `${JSON.stringify(message)}\n`).join(""));
      process.exit(0);
    }
    await Bun.sleep(20);
  }
};
if (scenario.mailbox) await serveMailbox();
if (response.ignoreTerm) setTimeout(() => process.exit(33), response.holdAfterMs ?? 3_000);

if (response.stderr) process.stderr.write(response.stderr);
if (response.holdMs) await Bun.sleep(response.holdMs);
for (const message of response.messages ?? []) process.stdout.write(`${JSON.stringify(message)}\n`);
if (response.raw) await writeChunks(response.raw);
if (response.trickle) {
  await Bun.sleep(300);
  for (let step = 0; step < 40; step += 1) {
    await writeOut("z".repeat(1_024));
    await Bun.sleep(50);
  }
}
if (response.holdAfterMs) await Bun.sleep(response.holdAfterMs);
process.exit(response.exitCode ?? 0);
