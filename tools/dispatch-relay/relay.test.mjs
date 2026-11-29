import assert from "node:assert/strict";
import { validate, isMissingObject } from "./relay.mjs";
const now = Date.parse("2026-11-29T11:20:00Z");
const bi = { version: 1, kind: "bi", workflow: "refresh-bi-r2.yml", ref: "main", created_at: "2026-11-29T11:18:00.000Z",
  inputs: { dispatch_id: "2deaff67-0230-40de-8f7d-03f4c7c14416", target_seq: "12", reason: "booking_webhook" } };
assert.equal(validate("bi", bi, now), null);
assert.equal(validate("bi", { ...bi, inputs: {} }, now), "no_tracked_dispatch");
assert.equal(validate("bi", { ...bi, workflow: "deploy-worker.yml" }, now), "shape");
assert.equal(validate("bi", { ...bi, inputs: { ...bi.inputs, reason: "x; rm -rf /" } }, now), "inputs");
assert.equal(validate("bi", { ...bi, inputs: { ...bi.inputs, extra: "1" } }, now), "inputs");
assert.equal(validate("bi", { ...bi, created_at: "2026-11-29T10:50:00.000Z" }, now), "expired");
const mf = { version: 1, kind: "mf", workflow: "sync-mf-banks.yml", ref: "main", created_at: "2026-11-29T11:17:00.000Z", needs_full_confirmation: true,
  inputs: { full: "false", scheduled_at: "2026-11-29T11:17:00.000Z", dispatch_id: "mf-2026112911", full_planned_at: "" } };
assert.equal(validate("mf", mf, now), null);
assert.equal(validate("mf", { ...mf, needs_full_confirmation: undefined }, now), "shape");
assert.equal(validate("mf", { ...mf, created_at: "2026-11-29T10:17:00.000Z" }, now), "expired");
assert.equal(validate("mf", { ...mf, kind: "bi" }, now), "shape");
assert.equal(isMissingObject("✘ [ERROR] The specified key does not exist."), true);
assert.equal(isMissingObject("✘ [ERROR] A file or directory could not be found.\n  Missing file or directory: /.wrangler/cache"), false);
assert.equal(isMissingObject("Authentication error [code: 10000]"), false);
console.log("relay validate: ok");
