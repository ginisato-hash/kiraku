// dispatchRelay.test.mjs — GITHUB_DISPATCH_TRANSPORT=relay (kiraku-guest-os #72 TD 7254808224): the crons keep
// every decision, write the decided dispatch to the private bucket, and never call GitHub.
import assert from "node:assert/strict";
import worker from "../src/worker.js";
import { MF_BANK_CRON } from "../src/mfBankCron.js";
import { RELAY_PREFIX } from "../src/dispatchRelay.js";
import { makeCoordinatorNamespace } from "./testDoNamespace.js";

let passed = 0;
async function check(name, fn) { await fn(); passed++; console.log("ok -", name); }
function bucket(fail = false) {
  const objects = new Map();
  return { objects, async put(key, value) { if (fail) throw new Error("synthetic_r2_failure"); objects.set(key, JSON.parse(value)); } };
}
async function noFetch(fn) {
  const original = globalThis.fetch;
  globalThis.fetch = async () => { throw new Error("relay mode must not call GitHub"); };
  try { await fn(); } finally { globalThis.fetch = original; }
}
async function run(env, cron, iso) {
  const ctx = { waitUntil(p) { ctx.pending = p; } };
  await worker.scheduled({ cron, scheduledTime: Date.parse(iso) }, env, ctx);
  return ctx.pending;
}
async function status(env) { return (await env.BI_REFRESH_COORDINATOR.get("singleton").fetch(new Request("https://do/internal/status"))).json(); }
async function primed() {
  const namespace = makeCoordinatorNamespace({ BI_REFRESH_DEFAULT_MODE: "active" }),stub = namespace.get("singleton");
  await stub.fetch(new Request("https://do/internal/complete", { method: "POST", body: JSON.stringify({ dispatch_id: "00000000-0000-4000-8000-000000000000",
    target_seq: 0, status: "success", completed_at: "2026-09-20T00:00:00.000Z" }) }));
  return namespace;
}

await check("BI: a reserved dispatch is written for the relay, stays in flight, and GitHub is never called", async () => {
  const namespace = await primed(),r2 = bucket();
  await namespace.get("singleton").fetch(new Request("https://do/internal/event", { method: "POST" }));
  const env = { GITHUB_DISPATCH_TRANSPORT: "relay", BI_REFRESH_COORDINATOR: namespace, BI_DATA: r2 };
  await noFetch(() => run(env, "3,18,33,48 * * * *", "2026-09-20T00:18:00Z"));
  const o = r2.objects.get(RELAY_PREFIX + "bi.json");
  assert.equal(o.workflow, "refresh-bi-r2.yml");assert.equal(o.ref, "main");assert.equal(o.kind, "bi");
  assert.equal(o.inputs.reason, "booking_webhook");assert.equal(o.inputs.target_seq, "1");assert.ok(o.inputs.dispatch_id);
  assert.equal(o.created_at, "2026-09-20T00:18:00.000Z");
  const s = await status(env);
  assert.equal(s.in_flight?.dispatch_id, o.inputs.dispatch_id, "the reservation stays in flight until its callback or lease timeout");
  // The next tick while in flight writes nothing new.
  r2.objects.clear();
  await noFetch(() => run(env, "3,18,33,48 * * * *", "2026-09-20T00:33:00Z"));
  assert.equal(r2.objects.size, 0);
});

await check("BI: a clean coordinator writes nothing; a bucket failure returns the reservation like a failed dispatch", async () => {
  const clean = { GITHUB_DISPATCH_TRANSPORT: "relay", BI_REFRESH_COORDINATOR: await primed(), BI_DATA: bucket() };
  await noFetch(() => run(clean, "3,18,33,48 * * * *", "2026-09-20T00:03:00Z"));
  assert.equal(clean.BI_DATA.objects.size, 0);
  const namespace = await primed();
  await namespace.get("singleton").fetch(new Request("https://do/internal/event", { method: "POST" }));
  const broken = { GITHUB_DISPATCH_TRANSPORT: "relay", BI_REFRESH_COORDINATOR: namespace, BI_DATA: bucket(true) };
  await noFetch(() => run(broken, "3,18,33,48 * * * *", "2026-09-20T00:18:00Z"));
  assert.equal((await status(broken)).in_flight, null);
});

await check("MF: the decided inputs are written with the full-confirmation flag; maintenance still defers with no write", async () => {
  const r2 = bucket(),env = { GITHUB_DISPATCH_TRANSPORT: "relay", MF_NIGHTLY_MAINTENANCE: "true", BI_DATA: r2,
    get BI_REFRESH_COORDINATOR() { throw new Error("MF must not access BI"); } };
  await noFetch(async () => {
    assert.equal((await run(env, MF_BANK_CRON, "2026-11-16T18:17:39.696Z")).deferred, true);
    assert.equal(r2.objects.size, 0);
    assert.equal((await run(env, MF_BANK_CRON, "2026-11-16T21:17:39.696Z")).relayed, true);
  });
  assert.deepEqual(r2.objects.get(RELAY_PREFIX + "mf.json"), { version: 1, kind: "mf", workflow: "sync-mf-banks.yml", ref: "main",
    inputs: { full: "true", scheduled_at: "2026-11-16T21:17:39.696Z", dispatch_id: "mf-2026111621", full_planned_at: "2026-11-16T18:17:00.000Z" },
    created_at: "2026-11-16T21:17:39.696Z", needs_full_confirmation: true });
  const day = { GITHUB_DISPATCH_TRANSPORT: "relay", BI_DATA: bucket() };
  await noFetch(() => run(day, MF_BANK_CRON, "2026-11-17T01:17:00Z"));
  const o = day.BI_DATA.objects.get(RELAY_PREFIX + "mf.json");
  assert.equal(o.inputs.full, "false");assert.equal(o.needs_full_confirmation, false);
});

console.log(`dispatchRelay: ${passed} passed`);
