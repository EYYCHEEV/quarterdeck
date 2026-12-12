import { readFileSync } from "node:fs";
import { join } from "node:path";

import { describe, expect, it } from "vite-plus/test";

import {
  answerFromWire,
  credentialsFromWire,
  eventFromWire,
  fleetsFromWire,
  kindOfMime,
  messageFromWire,
  metaFromWire,
  mintFromWire,
  revokeFromWire,
  seatsFromWire,
  STEP_UP_HREF,
  stepUpFromWire,
  themeFromWire,
  threadFromWire,
  uploadFromWire,
} from "./index.ts";

const sha = "a".repeat(64);
const card2 = JSON.parse(
  readFileSync(join(import.meta.dirname, "..", "..", "..", "..", "server", "api", "contracts-v1", "card-2.json"), "utf8"),
) as { readonly fleetCard: unknown; readonly seatCard: unknown };

describe("reading home-api/2 replies", () => {
  it("reads chat rows and drops rows without a seat id", () => {
    const seats = seatsFromWire([
      { bot: { id: "alba", name: "Alba" }, preview: "hi", at: "2026-12-10T14:00:00Z", last: "m2", unread: true, rev: 7 },
      { bot: { id: "iris" }, preview: "", at: "", last: "", unread: false, rev: 0, undelivered: { since: "2026-12-10T14:15:00Z" } },
      { bot: {}, preview: "no id" },
      "nonsense",
    ]);
    expect(seats).toEqual([
      { seatId: "alba", name: "Alba", preview: "hi", lastAt: "2026-12-10T14:00:00Z", lastId: "m2", unread: true, rev: 7, health: null },
      {
        seatId: "iris",
        name: "iris",
        preview: "",
        lastAt: null,
        lastId: null,
        unread: false,
        rev: 0,
        health: { kind: "not_delivered", since: "2026-12-10T14:15:00Z" },
      },
    ]);
    expect(seatsFromWire({ not: "a list" })).toEqual([]);
  });

  it("reads a waiter-down alert on a chat row ahead of every other alert, and none when the key is absent, null or malformed", () => {
    const since = "2026-12-10T14:09:00Z";
    const healthOf = (extra: Readonly<Record<string, unknown>>) =>
      seatsFromWire([{ bot: { id: "alba", name: "Alba" }, rev: 1, ...extra }])[0]?.health;
    expect(healthOf({ waiterDown: { since } })).toEqual({ kind: "waiter_down", since });
    expect(healthOf({ undelivered: { since: "2026-12-10T14:15:00Z" }, quiet: { since: "2026-12-10T14:16:00Z" }, waiterDown: { since } })).toEqual({
      kind: "waiter_down",
      since,
    });
    expect(healthOf({})).toBeNull();
    for (const malformed of [null, false, true, "down", 7, [], {}, { since: null }, { since: 7 }, [{ since }]]) {
      expect(healthOf({ waiterDown: malformed })).toBeNull();
      expect(healthOf({ waiterDown: malformed, undelivered: { since } })).toEqual({ kind: "not_delivered", since });
    }
  });

  it("reads a waiter-down alert on a ledger, and none when the key is absent, null or malformed", () => {
    const since = "2026-12-10T14:09:00Z";
    const sinceOf = (extra: Readonly<Record<string, unknown>>) =>
      fleetsFromWire({ machines: [{ machineUid: "u1", ledgers: [{ ledgerId: "l1", ledgerState: "current", ...extra }] }] }, null).machines[0]
        ?.ledgers[0]?.waiterDownSince;
    expect(sinceOf({ waiterDown: { since } })).toBe(since);
    expect(sinceOf({})).toBeNull();
    for (const malformed of [null, false, true, "down", 7, [], {}, { since: null }, { since: 7 }, [{ since }]]) {
      expect(sinceOf({ waiterDown: malformed })).toBeNull();
    }
    expect(metaFromWire({ mode: "local", machines: [{ machineUid: "u1", ledgers: [{ ledgerId: "l1" }] }] })?.machines[0]?.ledgers[0]?.waiterDownSince).toBeNull();
  });

  it("reads a captain message with its receipt, quote, files and forward origin", () => {
    const message = messageFromWire(
      {
        id: "m9",
        from: "captain",
        text: "agreed",
        at: "2026-12-10T14:00:00Z",
        clientId: "k1",
        quote: { id: "m1", from: "bot", at: "2026-12-10T13:00:00Z", text: "the suite" },
        attachments: [
          { sha256: sha, mime: "image/png", size: 12, name: "shot.png" },
          { sha256: "short", mime: "image/png", size: 1, name: "bad.png" },
        ],
        forwardedFrom: { seatId: "dale", messageId: "d4", from: "bot", at: "2026-12-10T12:00:00Z", textSha256: sha },
        receipt: { state: "delivered", sentAt: "2026-12-10T14:00:01Z", deliveredAt: "2026-12-10T14:00:02Z", readAt: null },
      },
      "alba",
      "Alba",
    );
    expect(message).toMatchObject({
      id: "m9",
      seatId: "alba",
      sender: "captain",
      clientId: "k1",
      sentAt: "2026-12-10T14:00:01Z",
      deliveredAt: "2026-12-10T14:00:02Z",
      readAt: null,
      cardRef: null,
      quotes: [{ messageId: "m1", author: "Alba", text: "the suite" }],
      attachments: [{ kind: "image", sha256: sha, name: "shot.png", bytes: 12 }],
      forwardedFrom: { seatId: "dale", messageId: "d4", sender: "seat", sentAt: "2026-12-10T12:00:00Z" },
    });
  });

  it("reads a docket citation as a card reference, not as a message quote", () => {
    const message = messageFromWire({ id: "m3", from: "bot", text: "see card", at: "", quote: { cardId: "seat:dale:card-7", version: 2 } }, "dale", "Dale");
    expect(message).toMatchObject({ sender: "seat", quotes: [], cardRef: { cardId: "seat:dale:card-7", version: 2 }, sentAt: null });
  });

  it("reads a thread page and refuses a reply that is not one", () => {
    const page = threadFromWire({ bot: { id: "alba", name: "Alba" }, messages: [{ id: "m1", from: "bot", text: "x", at: "" }, {}], older: true }, "alba");
    expect(page?.messages.map((message) => message.id)).toEqual(["m1"]);
    expect(page?.older).toBe(true);
    expect(threadFromWire({ error: "not_found" }, "alba")).toBeNull();
  });

  it("joins fleet cards and plain seat cards, with the project taken from the ask", () => {
    const fleets = fleetsFromWire(
      {
        machines: [{ machineUid: "u1", label: "devbox-s1", machineState: "connected", ledgers: [{ ledgerId: "l1", ledgerState: "current", epoch: 3 }] }],
        asks: [{ id: "l1:3:a42", askId: "a42", ledgerId: "l1", epoch: 3, project: "workstation", stage: 9, cardId: "fleet:l1:3:c1", door: "one_way" }],
        projects: [{ project: "workstation", counts: { active: 0, waiting: 1, stalled: 0, done: 0 }, lanes: ["l1:3:a42", 7] }, { counts: {} }],
        queue: [
          { cardId: "fleet:l1:3:c1", kind: "fleet", sort: [0, 1, -2, 5], askId: "l1:3:a42", ledgerId: "l1", actionable: false },
          { cardId: "seat:dale:card-7", kind: "seat", sort: [1, 1, 0, 9], askId: null, ledgerId: null, actionable: true },
          { kind: "fleet" },
        ],
        cards: [
          {
            id: "fleet:l1:3:c1",
            epoch: 3,
            rev: 3,
            offerHash: "h3",
            door: "one_way",
            title: "Deploy",
            effect: "Deploys the fix",
            sort: [0, 1, -2, 5],
            answerState: "pending",
            ledgerState: "offline",
            origin: { ledgerId: "l1", machineLabel: "devbox-s1", fleet: "main", askId: "a42", rawCardId: "c1", commander: "alba", commanderHome: "local" },
            options: [{ key: "A", label: "Deploy now" }, { label: "no key" }],
            risk: [{ axis: "Undo", level: 3, source: "LEDGER", detail: "none" }, { axis: "Novelty", level: 9 }],
            proof: [{ kind: "html", label: "Report", sha256: sha, bytes: 10, verified: true, available: false }],
          },
        ],
      },
      { cards: [{ id: "seat:dale:card-7", seatId: "dale", title: "Pick one", body: "Which?", options: [{ key: "A" }], answerState: "applied", sentAt: "2026-12-10T13:00:00Z" }] },
    );
    expect(fleets.machines[0]?.ledgers[0]).toMatchObject({ ledgerId: "l1", ledgerState: "current", fleet: "main" });
    expect(fleets.asks[0]).toMatchObject({ stage: 5, stageName: "closure", door: "one_way", ledgerState: "syncing" });
    expect(fleets.projects).toEqual([{ project: "workstation", counts: { active: 0, waiting: 1, stalled: 0, done: 0 }, lanes: ["l1:3:a42"] }]);
    expect(fleets.queue).toEqual([
      { cardId: "fleet:l1:3:c1", kind: "fleet", sort: [0, 1, -2, 5], askId: "l1:3:a42", ledgerId: "l1", actionable: false },
      { cardId: "seat:dale:card-7", kind: "seat", sort: [1, 1, 0, 9], askId: null, ledgerId: null, actionable: true },
    ]);
    expect(fleets.cards[0]).toMatchObject({
      id: "fleet:l1:3:c1",
      project: "workstation",
      door: "one_way",
      answerState: "open",
      ledgerState: "offline",
      resolution: null,
      asOf: null,
      origin: { kind: "fleet", askRef: "l1:3:a42", asker: { seatId: "alba", home: "local" } },
      options: [{ key: "A", label: "Deploy now", door: "one_way" }],
      risk: [
        { axis: "Undo", level: 3, source: "LEDGER" },
        { axis: "Novelty", level: null, source: "CLAIMED" },
      ],
      proof: [{ sha256: sha, verified: true, here: false }],
    });
    expect(fleets.cards[1]).toMatchObject({
      id: "seat:dale:card-7",
      origin: { kind: "seat", rawCardId: "card-7", asker: { seatId: "dale" } },
      answerState: "applied",
      ledgerState: "current",
      asOf: "2026-12-10T13:00:00Z",
      options: [{ key: "A", label: "A", door: "two_way" }],
    });
  });

  it("treats a fleet card with an unknown ledger state as not answerable", () => {
    const fleets = fleetsFromWire({ cards: [{ id: "fleet:l1:1:c1", origin: {}, ledgerState: "brand-new-state" }] }, null);
    expect(fleets.cards[0]?.ledgerState).toBe("syncing");
    expect(fleets.projects).toEqual([]);
    expect(fleets.queue).toEqual([]);
  });

  it("reads the card/2 samples: a Unix sentAt becomes a time, and a plain seat card keeps its whole id", () => {
    const fleets = fleetsFromWire({ cards: [card2.fleetCard] }, { cards: [card2.seatCard] });
    expect(fleets.cards[0]).toMatchObject({
      id: "fleet:00000000-0000-4000-8000-000000000001:3:card-a42-3",
      asOf: null,
      origin: { kind: "fleet", rawCardId: "card-a42-3" },
    });
    expect(fleets.cards[1]).toMatchObject({
      id: "card-bot-b-7",
      asOf: "2026-12-09T20:20:00.000Z",
      origin: { kind: "seat", rawCardId: "card-bot-b-7", asker: { seatId: "seat_bot-b" } },
    });
  });

  it("reads a source time given as Unix seconds or as text, and has none where the server sent none", () => {
    const fleets = fleetsFromWire(
      {
        machines: [
          { machineUid: "u1", heardAt: 1796847000 },
          { machineUid: "u2", heardAt: "2026-12-09T21:00:00Z" },
          { machineUid: "u3", heardAt: 0 },
          { machineUid: "u4" },
        ],
        asks: [{ id: "l1:3:a1", stageEnteredAt: 1796847000 }],
        cards: [
          { id: "fleet:l1:3:c1", origin: {}, asOf: 1796847000, updatedAt: 1796847600 },
          { id: "fleet:l1:3:c2", origin: {}, updatedAt: 1796847600 },
          { id: "fleet:l1:3:c3", origin: {}, asOf: Number.NaN, sentAt: "2026-12-10T13:00:00Z" },
          { id: "fleet:l1:3:c4", origin: {}, asOf: 9e15 },
        ],
      },
      null,
    );
    expect(fleets.machines.map((machine) => machine.heardAt)).toEqual([
      "2026-12-09T20:10:00.000Z",
      "2026-12-09T21:00:00Z",
      null,
      null,
    ]);
    expect(fleets.asks[0]?.stageEnteredAt).toBe("2026-12-09T20:10:00.000Z");
    expect(fleets.cards.map((card) => card.asOf)).toEqual([
      "2026-12-09T20:10:00.000Z",
      "2026-12-09T20:20:00.000Z",
      "2026-12-10T13:00:00Z",
      null,
    ]);
  });

  it("maps every answer reply to one outcome", () => {
    expect(answerFromWire(200, { answerState: "applied" })).toEqual({ outcome: "applied" });
    expect(answerFromWire(200, { answerState: "already_resolved", detail: { by: "terminal", option: "B", at: "t" } })).toEqual({
      outcome: "already_resolved",
      resolution: { by: "terminal", option: "B", at: "t" },
    });
    expect(answerFromWire(409, { error: "hold_superseded", currentRev: 4 })).toEqual({ outcome: "hold_superseded", currentRev: 4 });
    expect(answerFromWire(409, { error: "ledger_not_current", ledgerState: "stale" })).toEqual({
      outcome: "ledger_not_current",
      ledgerState: "stale",
    });
    expect(answerFromWire(403, { error: "read_only_decisions" })).toEqual({ outcome: "read_only" });
    expect(answerFromWire(500, { answerState: "applied" })).toEqual({ outcome: "unknown" });
    expect(answerFromWire(409, { error: "key_conflict" })).toEqual({ outcome: "key_conflict" });
    expect(answerFromWire(200, { answerState: "pending" })).toEqual({ outcome: "pending" });
    expect(answerFromWire(200, { answerState: "unknown" })).toEqual({ outcome: "unknown" });
    expect(answerFromWire(200, { answerState: "voided" })).toEqual({ outcome: "refused", state: "voided", reason: "" });
    expect(answerFromWire(200, { answerState: "rejected", detail: { result: "rejected", reason: "signature_required" } })).toEqual({
      outcome: "refused",
      state: "rejected",
      reason: "signature_required",
    });
    expect(answerFromWire(200, null)).toEqual({ outcome: "unknown" });
  });

  it("keeps a fleet card open after an attempt that did not apply and says why, and leaves a withdrawn seat card closed", () => {
    const fleets = fleetsFromWire(
      {
        cards: [
          {
            id: "fleet:l1:3:c1",
            origin: {},
            answerState: "rejected",
            answer: { answerState: "rejected", detail: { result: "rejected", reason: "signature_required" }, at: 1796847000 },
          },
          { id: "fleet:l1:3:c2", origin: {}, answerState: "voided", answer: { answerState: "voided", detail: {}, at: 1796847000 } },
          { id: "fleet:l1:3:c3", origin: {}, answerState: "expired" },
          { id: "fleet:l1:3:c4", origin: {}, answerState: "unverifiable", answer: { detail: { reason: "owner_fenced" }, at: 1796847000 } },
        ],
      },
      { cards: [{ id: "card-7", seatId: "bot-a", answerState: "voided" }] },
    );
    expect(fleets.cards.map((card) => [card.answerState, card.lastAttempt, card.resolution === null])).toEqual([
      ["open", { state: "rejected", reason: "signature_required" }, true],
      ["open", { state: "voided", reason: "" }, true],
      ["open", { state: "expired", reason: "" }, true],
      ["unverifiable", null, false],
      ["voided", null, false],
    ]);
  });

  it("keeps the revision of a hosted seat card, the Unix time of a recorded answer, and an upload reply", () => {
    const fleets = fleetsFromWire(
      { cards: [{ id: "fleet:l1:3:c1", origin: {}, answerState: "applied", answer: { detail: {}, at: 1796847000 } }] },
      { cards: [{ id: "card-7", seatId: "bot-a", rev: 4 }] },
    );
    expect(fleets.cards[0]?.resolution).toEqual({ by: "", option: "", at: "2026-12-09T20:10:00.000Z" });
    expect(fleets.cards[1]?.rev).toBe(4);
    const sha256 = "c".repeat(64);
    expect(uploadFromWire({ sha256, mime: "image/png", size: 7, csrf: "word" }, "shot.png")).toEqual({
      kind: "image",
      sha256,
      name: "shot.png",
      mime: "image/png",
      bytes: 7,
    });
    expect(uploadFromWire({ sha256: "short" }, "shot.png")).toBeNull();
  });

  it("keeps a step-up link only when it is the same-origin step-up page", () => {
    expect(stepUpFromWire("/captain/step-up?next=%2Fcaptain%2Fcards")).toBe("/captain/step-up?next=%2Fcaptain%2Fcards");
    for (const location of [null, "", "/captain/login", "//example.test/captain/step-up?next=x", "https://example.test/captain/step-up?next=x", "/captain/step-up?next=x#y", "/captain/step-up?next=javascript:1"]) {
      expect(stepUpFromWire(location)).toBe(STEP_UP_HREF);
    }
  });

  it("reads the access token list, and a mint reply only when it carries the bearer", () => {
    const row = { credentialId: "0123456789abcdef", kind: "machine", seatId: null, realm: null, machineUid: "m-1", pushTier: "B", label: "devbox", createdAt: 1796847000, revokedAt: null };
    const listed = credentialsFromWire({
      credentials: [
        row,
        { ...row, credentialId: "fedcba9876543210", kind: "commander", seatId: "bot-a", realm: "seat:bot-a", machineUid: null, pushTier: "A", label: "Bot A", revokedAt: 1796847060 },
        { ...row, credentialId: "" },
        "nonsense",
      ],
      csrf: "word",
    });
    expect(listed).toEqual([
      { credentialId: "0123456789abcdef", kind: "machine", label: "devbox", seatId: null, realm: null, machineUid: "m-1", pushTier: "B", createdAt: "2026-12-09T20:10:00.000Z", revokedAt: null },
      { credentialId: "fedcba9876543210", kind: "commander", label: "Bot A", seatId: "bot-a", realm: "seat:bot-a", machineUid: null, pushTier: "A", createdAt: "2026-12-09T20:10:00.000Z", revokedAt: "2026-12-09T20:11:00.000Z" },
    ]);
    expect(credentialsFromWire({ credentials: [{ ...row, realm: 7 }, { ...row, realm: "" }] }).map((item) => item.realm)).toEqual([null, null]);
    expect(credentialsFromWire("<!doctype html>")).toEqual([]);
    const minted = { credentialId: "0123456789abcdef", token: "example-bearer", csrf: "word" };
    expect(mintFromWire(200, minted)).toEqual({ outcome: "minted", credentialId: "0123456789abcdef", token: "example-bearer" });
    expect(mintFromWire(200, { credentialId: "0123456789abcdef" })).toEqual({ outcome: "unknown" });
    expect(mintFromWire(400, { error: "bad_request" })).toEqual({ outcome: "invalid" });
    expect(mintFromWire(500, minted)).toEqual({ outcome: "unknown" });
  });

  it("reads a revoke reply as revoked or already revoked only when it says which", () => {
    const reply = { credentialId: "0123456789abcdef", csrf: "word" };
    expect(revokeFromWire(200, { ...reply, revoked: true })).toEqual({ outcome: "revoked" });
    expect(revokeFromWire(200, { ...reply, revoked: false })).toEqual({ outcome: "already_revoked" });
    for (const revoked of ["true", 1, 0, null]) {
      expect(revokeFromWire(200, { ...reply, revoked })).toEqual({ outcome: "unknown" });
    }
    expect(revokeFromWire(200, reply)).toEqual({ outcome: "unknown" });
    expect(revokeFromWire(200, "<!doctype html>")).toEqual({ outcome: "unknown" });
    expect(revokeFromWire(404, { error: "not_found" })).toEqual({ outcome: "unknown" });
    expect(revokeFromWire(500, { ...reply, revoked: true })).toEqual({ outcome: "unknown" });
  });

  it("turns server events into refresh notices and ignores names it does not know", () => {
    expect(eventFromWire("refresh", { chats: true, cards: false })).toEqual({ kind: "stale", chats: true, threads: true, fleets: false });
    expect(eventFromWire("refresh", { chats: false, cards: true })).toEqual({ kind: "stale", chats: false, threads: false, fleets: true });
    expect(eventFromWire("fleets", {})).toEqual({ kind: "stale", chats: true, threads: false, fleets: true });
    expect(eventFromWire("answer", {})).toEqual({ kind: "stale", chats: false, threads: false, fleets: true });
    expect(eventFromWire("media", {})).toEqual({ kind: "stale", chats: false, threads: false, fleets: true });
    expect(eventFromWire("preferences", { theme: "light" })).toEqual({ kind: "preferences", theme: "light" });
    expect(eventFromWire("preferences", { theme: "sepia" })).toBeNull();
    expect(eventFromWire("reset_required", {})).toEqual({ kind: "reset" });
    expect(eventFromWire("something-new", {})).toBeNull();
  });

  it("reads the theme from meta and from a preferences reply, and rejects other values", () => {
    expect(themeFromWire({ preferences: { theme: "dark" } })).toBe("dark");
    expect(themeFromWire({ theme: "system" })).toBe("system");
    expect(themeFromWire({ theme: "blue" })).toBeNull();
    expect(metaFromWire({ mode: "local", oneWayPolicy: "surprise", preferences: { theme: "light" } })).toMatchObject({
      mode: "local",
      oneWayPolicy: "read-only",
      theme: "light",
    });
    expect(metaFromWire("<!doctype html>")).toBeNull();
  });

  it("classifies files by type for preview", () => {
    expect([kindOfMime("image/svg+xml"), kindOfMime("video/mp4"), kindOfMime("text/html; charset=utf-8"), kindOfMime("text/plain")]).toEqual([
      "image",
      "video",
      "html",
      "file",
    ]);
  });
});
