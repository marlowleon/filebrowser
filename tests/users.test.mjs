import assert from "node:assert/strict";
import { test } from "node:test";
import { bulkShareChanges } from "../app/web/users.js";

const team = { id: "team", writable: true };
const archive = { id: "archive", writable: false };
const matches = [team, archive, { id: "local", writable: true }, { id: "gone", unavailable: true }];
const selected = new Map([
  ["team", { location: "team", path: "", writable: true }],
  ["outside-filter", { location: "outside-filter", path: "", writable: false }],
]);

test("Select all adds read access without downgrading existing edits", () => {
  assert.deepEqual(bulkShareChanges(matches, selected, "select"), [[archive, "read"]]);
  assert.deepEqual(bulkShareChanges([team], new Map(), "select"), [[team, "read"]]);
});

test("bulk levels and clear affect only eligible matches and respect read-only shares", () => {
  assert.deepEqual(bulkShareChanges(matches, selected, "edit"), [[team, "edit"], [archive, "read"]]);
  assert.deepEqual(bulkShareChanges(matches, selected, "read"), [[team, "read"], [archive, "read"]]);
  assert.deepEqual(bulkShareChanges(matches, selected, "none"), [[team, "none"], [archive, "none"]]);
  assert.deepEqual(bulkShareChanges([], selected, "none"), []);
});
