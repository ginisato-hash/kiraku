// Offline regression for the relay's send path (TD #7256040564): stub wrangler and gh, never the live CLIs.
import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync, readFileSync, existsSync, rmSync, mkdirSync, chmodSync, utimesSync, readdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const root = mkdtempSync(join(tmpdir(), "relay-test-")), DIR = join(root, "agent"), STUB = join(root, "stub");
mkdirSync(DIR); mkdirSync(STUB);
const stub = (name, body) => { const p = join(STUB, name); writeFileSync(p, "#!/usr/bin/env node\n" + body); chmodSync(p, 0o755); return p; };
// wrangler: serves STUB/<kind>.json; on the Nth read of a kind, STUB/<kind>.json.<N> wins if present.
const WR = stub("wrangler", `const fs=require("fs"),path=require("path"),S=${JSON.stringify(STUB)};
const kind=/dispatch-relay\\/(bi|mf)\\.json/.exec(process.argv.join(" "))[1],c=path.join(S,kind+".count"),n=(fs.existsSync(c)?+fs.readFileSync(c,"utf8"):0)+1;
fs.writeFileSync(c,String(n));const f=[path.join(S,kind+".json."+n),path.join(S,kind+".json")].find(x=>fs.existsSync(x));
if(!f){process.stderr.write("✘ [ERROR] The specified key does not exist.");process.exit(1);}process.stdout.write(fs.readFileSync(f,"utf8"));`);
const GH = stub("gh", `require("fs").appendFileSync(${JSON.stringify(join(STUB, "gh.log"))},JSON.stringify(process.argv.slice(2))+"\\n");
if(process.argv[2]==="api")process.stdout.write('{"workflow_runs":[]}');`);
Object.assign(process.env, { KIRAKU_RELAY_DIR: DIR, KIRAKU_RELAY_WRANGLER: WR, KIRAKU_RELAY_GH: GH });
const { main } = await import("./relay.mjs");

const T0 = Date.parse("2026-11-29T13:20:00Z");
const bi = (id = "2deaff67-0230-40de-8f7d-03f4c7c14416", created = "2026-11-29T13:18:00.000Z") => JSON.stringify({ version: 1, kind: "bi",
  workflow: "refresh-bi-r2.yml", ref: "main", created_at: created, inputs: { dispatch_id: id, target_seq: "12", reason: "booking_webhook" } });
const reset = () => { for (const d of [DIR, STUB]) for (const f of ["state.json", "relay.log", "heartbeat.json", "gh.log", "bi.json", "bi.count", "bi.json.2", "mf.count"]) rmSync(join(d, f), { force: true }); rmSync(join(DIR, "relay.lock"), { recursive: true, force: true }); };
const sends = () => existsSync(join(STUB, "gh.log")) ? readFileSync(join(STUB, "gh.log"), "utf8").trim().split("\n").map(JSON.parse).filter(a => a[0] === "workflow") : [];
const events = () => existsSync(join(DIR, "relay.log")) ? readFileSync(join(DIR, "relay.log"), "utf8").trim().split("\n").map(l => JSON.parse(l)) : [];
const at = ms => () => ms;

// 1. A current decision is sent once; the next run does not resend it.
reset(); writeFileSync(join(STUB, "bi.json"), bi());
main(at(T0)); main(at(T0 + 60000));
assert.equal(sends().length, 1);
assert.deepEqual(JSON.parse(readFileSync(join(DIR, "state.json"), "utf8")).sent, ["bi:2deaff67-0230-40de-8f7d-03f4c7c14416"]);

// 2. Expired by the clock at POST time (run started while still current): not sent, marked so it is never sent later.
reset(); writeFileSync(join(STUB, "bi.json"), bi());
let calls = 0; main(() => (calls++ < 2 ? T0 : T0 + 30 * 60000)); // start and first check current; the POST-time check late
assert.equal(sends().length, 0);
assert.ok(events().some(e => e.event === "skipped" && e.reason === "expired" && e.at_post));
main(at(T0)); assert.equal(sends().length, 0, "an expired-at-post id stays unsent");

// 3. Replaced by a newer Worker decision between the read and the POST: the stale one is not sent.
reset(); writeFileSync(join(STUB, "bi.json"), bi()); writeFileSync(join(STUB, "bi.json.2"), bi("9f1c2b3a-0000-4000-8000-000000000001", "2026-11-29T13:19:30.000Z"));
main(at(T0));
assert.equal(sends().length, 0);
assert.ok(events().some(e => e.reason === "superseded"));

// 4. A corrupt or unreadable state file fails closed: nothing is sent and the file is not replaced.
for (const bad of ["{\"sent\":[\"bi:x\"", "{\"sent\":\"bi:x\"}", "null"]) {
  reset(); writeFileSync(join(STUB, "bi.json"), bi()); writeFileSync(join(DIR, "state.json"), bad);
  main(at(T0));
  assert.equal(sends().length, 0, bad);
  assert.equal(readFileSync(join(DIR, "state.json"), "utf8"), bad);
  assert.ok(events().some(e => e.event === "state_corrupt"));
}

// 5. Another run holding the lock: nothing is read or sent. A lock older than 10 minutes is reclaimed.
reset(); writeFileSync(join(STUB, "bi.json"), bi()); mkdirSync(join(DIR, "relay.lock"));
main(at(Date.now())); assert.equal(sends().length, 0); assert.ok(events().some(e => e.event === "locked"));
const old = (Date.now() - 11 * 60000) / 1000; utimesSync(join(DIR, "relay.lock"), old, old);
main(at(T0)); assert.equal(sends().length, 1);
assert.equal(existsSync(join(DIR, "relay.lock")), false, "the lock is released");

// 6. State is replaced by rename: no temp file is left behind.
assert.deepEqual(readdirSync(DIR).filter(f => f.includes(".tmp-")), []);

rmSync(root, { recursive: true, force: true });
console.log("relay main (stubbed, no live send): ok");
