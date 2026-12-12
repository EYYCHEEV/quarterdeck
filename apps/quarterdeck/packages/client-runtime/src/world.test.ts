import { describe, expect, it } from "vite-plus/test";

import { fleetRealm, seatRealm } from "./api.ts";
import {
  BENCH_CARD_TITLE,
  BENCH_PROOF_LINE,
  CARD_DEPLOY,
  CARD_PLAIN,
  CARD_STUDIO,
  EXAMPLE_MEDIA,
  LEDGER_MAIN,
  LEDGER_STUDIO,
} from "./fixture.ts";
import { receiptOf } from "./receipts.ts";
import { createExampleClient, createWorld, DELIVER_AFTER_MS, READ_AFTER_MS } from "./world.ts";

const make = (seed: "example" | "bench" = "example") => {
  const timers: Array<{ readonly run: () => void; readonly ms: number }> = [];
  const world = createWorld({
    mode: "local",
    seed,
    now: () => Date.parse("2026-12-10T15:00:00Z"),
    later: (run, ms) => {
      timers.push({ run, ms });
    },
    theme: "dark",
  });
  return { world, timers };
};
const draft = (clientId: string, text: string) => ({ clientId, text, quote: null, cardRef: null, attachments: [] });
const cardOf = (world: ReturnType<typeof make>["world"], id: string) => {
  const card = world.fleets().cards.find((item) => item.id === id);
  if (card === undefined) throw new Error(`no card ${id}`);
  return card;
};

describe("the example world", () => {
  it("moves a sent message through delivered and read, and tells listeners each time", () => {
    const { world, timers } = make();
    const kinds: Array<string> = [];
    world.subscribe((event) => kinds.push(event.kind));
    const sent = world.send("alba", draft("k1", "hello"));
    expect(sent === null ? null : receiptOf(sent)).toBe("sent");
    expect(timers.map((timer) => timer.ms)).toEqual([DELIVER_AFTER_MS, READ_AFTER_MS]);
    timers[0]?.run();
    expect(world.thread("alba")?.at(-1)).toMatchObject({ clientId: "k1", readAt: null });
    expect(world.thread("alba")?.at(-1)?.deliveredAt).not.toBeNull();
    timers[1]?.run();
    expect(world.thread("alba")?.at(-1)?.readAt).not.toBeNull();
    expect(kinds).toEqual(["message", "seat", "message", "seat", "message", "seat"]);
  });

  it("answers a repeated send with the first message instead of a second copy", () => {
    const { world } = make();
    const before = world.thread("alba")?.length ?? 0;
    const first = world.send("alba", draft("k1", "hello"));
    expect(world.send("alba", draft("k1", "hello"))).toBe(first);
    expect(world.thread("alba")?.length).toBe(before + 1);
  });

  it("never marks a message delivered to a seat that cannot be reached", () => {
    const { world, timers } = make();
    world.send("iris", draft("k1", "are you there"));
    expect(timers).toEqual([]);
  });

  it("forwards one message with its origin kept apart from the captain as sender", () => {
    const { world } = make();
    const original = world.thread("alba")?.find((message) => message.sender === "seat");
    if (original === undefined) throw new Error("the fixture has no seat message");
    const copy = world.forward("dale", { fromSeatId: "alba", messageId: original.id, clientId: "f1" });
    expect(copy).toMatchObject({
      seatId: "dale",
      sender: "captain",
      text: original.text,
      forwardedFrom: { seatId: "alba", messageId: original.id, sender: "seat" },
    });
    expect(world.forward("dale", { fromSeatId: "alba", messageId: "missing", clientId: "f2" })).toBeNull();
  });

  it("applies an answer once and reports the same outcome for the same request key", () => {
    const { world } = make();
    const card = cardOf(world, CARD_DEPLOY);
    const request = { optionKey: "A", note: "", rev: card.rev, offerHash: card.offerHash, requestKey: "r1" };
    expect(world.answer(CARD_DEPLOY, request)).toEqual({ outcome: "applied" });
    expect(world.answer(CARD_DEPLOY, request)).toEqual({ outcome: "applied" });
    expect(world.answer(CARD_DEPLOY, { ...request, requestKey: "r2" })).toMatchObject({ outcome: "already_resolved" });
    expect(cardOf(world, CARD_DEPLOY).answerState).toBe("applied");
  });

  it("refuses an answer made against an older revision and leaves the card open", () => {
    const { world } = make();
    const stale = cardOf(world, CARD_DEPLOY);
    world.bumpRev(CARD_DEPLOY);
    const outcome = world.answer(CARD_DEPLOY, {
      optionKey: "A",
      note: "",
      rev: stale.rev,
      offerHash: stale.offerHash,
      requestKey: "r1",
    });
    expect(outcome).toEqual({ outcome: "hold_superseded", currentRev: stale.rev + 1 });
    expect(cardOf(world, CARD_DEPLOY).answerState).toBe("open");
  });

  it("refuses every answer while the card's ledger is not current, and allows it again after", () => {
    const { world } = make();
    const card = cardOf(world, CARD_STUDIO);
    const request = { optionKey: card.options[0]?.key ?? "A", note: "", rev: card.rev, offerHash: card.offerHash, requestKey: "r1" };
    expect(world.answer(CARD_STUDIO, request)).toEqual({ outcome: "ledger_not_current", ledgerState: "offline" });
    expect(world.setMachine("m3-max", "connected")).toBe(true);
    expect(world.answer(CARD_STUDIO, request)).toEqual({ outcome: "applied" });
  });

  it("sends a plain seat card's answer to the seat that asked", () => {
    const { world } = make();
    const card = cardOf(world, CARD_PLAIN);
    const before = world.thread("dale")?.length ?? 0;
    world.answer(CARD_PLAIN, { optionKey: card.options[0]?.key ?? "A", note: "go on", rev: 0, offerHash: "", requestKey: "r1" });
    const told = world.thread("dale")?.at(-1);
    expect(world.thread("dale")?.length).toBe(before + 1);
    expect(told?.sender).toBe("captain");
    expect(told?.text).toContain("go on");
  });

  it("seeds the benchmark names without changing the example seed", () => {
    const bench = make("bench").world;
    expect(cardOf(bench, CARD_DEPLOY).title).toBe(BENCH_CARD_TITLE);
    expect(bench.thread("alba")?.at(-1)?.text).toBe(BENCH_PROOF_LINE);
    expect(cardOf(make().world, CARD_DEPLOY).title).not.toBe(BENCH_CARD_TITLE);
  });

  it("re-ranks an ask and its card together, and refuses while the ledger is not current", () => {
    const { world } = make();
    const kinds: Array<string> = [];
    world.subscribe((event) => kinds.push(event.kind));
    expect(world.rank(`${LEDGER_MAIN}:3:a42`, 4)).toEqual({ outcome: "applied" });
    expect(world.fleets().asks.find((ask) => ask.askId === "a42")?.sort[1]).toBe(4);
    expect(cardOf(world, CARD_DEPLOY).sort[1]).toBe(4);
    expect(kinds).toEqual(["stale"]);
    expect(world.rank(`${LEDGER_STUDIO}:1:a12`, 1)).toEqual({ outcome: "ledger_not_current", ledgerState: "offline" });
    expect(world.rank("no-such-ask", 1)).toBeNull();
  });

  it("lists projects by name with their lane counts, and queues only open cards that wait on the captain", () => {
    const { world } = make();
    const fleets = world.fleets();
    expect(fleets.projects.map((project) => [project.project, project.counts, project.lanes.length])).toEqual([
      ["quarterdeck", { waiting: 1, active: 2, stalled: 0, done: 0 }, 3],
      ["studio", { waiting: 1, active: 1, stalled: 0, done: 1 }, 3],
      ["workstation", { waiting: 1, active: 0, stalled: 1, done: 1 }, 3],
    ]);
    expect(fleets.queue.map((entry) => [entry.cardId, entry.kind, entry.actionable])).toEqual([
      [CARD_DEPLOY, "fleet", true],
      [`fleet:${LEDGER_MAIN}:3:card-a57-1`, "fleet", true],
      [CARD_PLAIN, "seat", true],
      [CARD_STUDIO, "fleet", false],
    ]);
    const card = cardOf(world, CARD_DEPLOY);
    world.answer(CARD_DEPLOY, { optionKey: "A", note: "", rev: card.rev, offerHash: card.offerHash, requestKey: "r1" });
    expect(world.fleets().queue.map((entry) => entry.cardId)).not.toContain(CARD_DEPLOY);
  });

  it("keeps a ledger claimed by two machines unwritable until one machine is fenced", () => {
    const { world } = make();
    const card = cardOf(world, CARD_DEPLOY);
    const request = { optionKey: "B", note: "", rev: card.rev, offerHash: card.offerHash, requestKey: "r1" };
    expect(world.claimTwice(LEDGER_MAIN)).toBe(true);
    expect(world.answer(CARD_DEPLOY, request)).toEqual({ outcome: "ledger_not_current", ledgerState: "claimed_twice" });
    const other = world.fleets().machines.find((machine) => machine.label === "m3-max");
    expect(world.fence("no-such-machine")).toBe(false);
    expect(world.fence(other?.machineUid ?? "")).toBe(true);
    expect(world.fleets().machines.map((machine) => [machine.label, machine.machineState, machine.ledgers[0]?.ledgerState])).toEqual([
      ["devbox-s1", "connected", "current"],
      ["m3-max", "offline", "offline"],
    ]);
    expect(world.answer(CARD_DEPLOY, request)).toEqual({ outcome: "applied" });
  });

  it("mints an access token once, lists it without the bearer, and revokes it once", async () => {
    const { world } = make();
    expect(world.mint({ kind: "machine", label: "", machineUid: "m-1" })).toBeNull();
    expect(world.mint({ kind: "plain", label: "Bot B", seatId: "no/such", pushTier: "B" })).toBeNull();
    const machine = world.mint({ kind: "machine", label: "devbox", machineUid: "m-1" });
    const commander = world.mint({ kind: "commander", label: "Bot A", seatId: "bot-a", pushTier: "A" });
    if (machine === null || commander === null) throw new Error("the world refused a well-formed token");
    expect(machine.token).not.toBe(commander.token);
    expect(JSON.stringify(world.credentials())).not.toContain(machine.token);
    expect(world.credentials().map((item) => [item.kind, item.machineUid, item.seatId, item.realm, item.pushTier, item.revokedAt])).toEqual([
      ["machine", "m-1", null, null, "B", null],
      ["commander", null, "bot-a", "seat:bot-a", "A", null],
    ]);
    expect(world.revoke(machine.credentialId)).toBe(true);
    expect(world.revoke(machine.credentialId)).toBe(false);
    expect(world.revoke("no-such-token")).toBe(false);
    expect(world.credentials().map((item) => item.revokedAt)).toEqual(["2026-12-10T15:00:00.000Z", null]);
    const client = createExampleClient(world);
    expect(await client.revokeCredential(commander.credentialId)).toEqual({ outcome: "revoked" });
    expect(await client.revokeCredential(commander.credentialId)).toEqual({ outcome: "already_revoked" });
    expect((await client.listCredentials()).map((item) => [item.realm, item.revokedAt === null])).toEqual([
      [null, false],
      ["seat:bot-a", false],
    ]);
  });

  it("shows an example file from its bundled copy whatever realm is named, and asks the named realm for any other file", () => {
    const client = createExampleClient(make().world);
    const bundled = EXAMPLE_MEDIA.diagram;
    expect(client.mediaUrl(bundled.sha256)).toBe(`/example/${bundled.file}`);
    expect(client.mediaUrl(bundled.sha256, seatRealm("alba"))).toBe(`/example/${bundled.file}`);
    expect(client.mediaUrl(bundled.sha256, fleetRealm(LEDGER_MAIN), true)).toBe(`/example/${bundled.file}`);
    const other = "c".repeat(64);
    expect(client.mediaUrl(other)).toBe(`/captain/media/${other}`);
    expect(client.mediaUrl(other, seatRealm("dale"))).toBe(`/captain/media/${other}?realm=seat%3Adale`);
  });
});
