import assert from "node:assert/strict";
import test from "node:test";
import { loadTs } from "../../tools/load-ts.mjs";

const { quietFirst, quietText, quietBanner, quietTitle } = await loadTs("src/domain/quiet.ts");

const at = (day, hhmm) => Date.parse("2026-11-" + day + "T" + hhmm + ":00-05:00");

test("quiet rows come first and each group keeps its own order", () => {
  const rows = [{ id: "a" }, { id: "b", quiet: "2026-11-06T09:00:00-05:00" }, { id: "c" }, { id: "d", quiet: "2026-11-06T08:00:00-05:00" }];
  assert.deepEqual(quietFirst(rows).map((row) => row.id), ["b", "d", "a", "c"]);
});

test("rows with no quiet one come back in their order, and the list given is left as it was", () => {
  const plain = [{ id: "a" }, { id: "b" }];
  assert.deepEqual(quietFirst(plain), plain);
  const mixed = [{ id: "a" }, { id: "b", quiet: "2026-11-06T09:00:00-05:00" }];
  quietFirst(mixed);
  assert.deepEqual(mixed.map((row) => row.id), ["a", "b"]);
  assert.deepEqual(quietFirst([]), []);
});

test("the line names the bot, the hour and the time of the first unanswered message in the app's time words, labelled ET", () => {
  assert.equal(quietText("Alba", "2026-11-06T09:12:00-05:00", at("06", "11:00")), "No answer from Alba for 1 hour (since 9:12 AM ET). Check Alba's setup.");
  assert.equal(quietText("Alba", "2026-11-05T09:12:00-05:00", at("06", "11:00")), "No answer from Alba for 1 hour (since Thu 9:12 AM ET). Check Alba's setup.");
  assert.equal(quietText("Dr. Kivo", "2026-11-02T09:12:00-05:00", at("11", "11:00")), "No answer from Dr. Kivo for 1 hour (since Nov 2, 9:12 AM ET). Check Dr. Kivo's setup.");
});

test("the banner and the tab title word the quiet commander as the new message ones word a new message", () => {
  assert.equal(quietBanner("Alba"), "No answer from Alba for 1 hour");
  assert.equal(quietTitle("Alba"), "● No answer from Alba · Quarterdeck");
});
