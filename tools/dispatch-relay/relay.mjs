#!/usr/bin/env node
// Dispatch relay agent (kiraku-guest-os #72 TD 7254808224). Runs on the operator Mac every few minutes (launchd).
// It reads the dispatch the kiraku-bi Worker decided (private R2 bucket kiraku-bi-data, _ops/dispatch-relay/) with the
// host's existing wrangler sign-in, and sends exactly that workflow_dispatch with the host's existing gh sign-in.
// No credential is read, printed, copied or stored here; both CLIs use their own stored sign-ins.
// Every dispatch is sent at most once (state file), only for whitelisted workflows and input shapes, and only while
// it is current (a BI reservation's lease is 25 minutes; an MF slot is superseded by the next hour).
import { execFileSync } from "node:child_process";
import { readFileSync, writeFileSync, mkdirSync, appendFileSync, renameSync, rmSync, statSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const REPO = "ginisato-hash/kiraku", BUCKET = "kiraku-bi-data", PREFIX = "_ops/dispatch-relay/";
const HOME = process.env.HOME, DIR = process.env.KIRAKU_RELAY_DIR || join(HOME, "Library/Application Support/kiraku-dispatch-relay");
const STATE = join(DIR, "state.json"), LOG = join(DIR, "relay.log"), LOCK = join(DIR, "relay.lock");
const LOCK_STALE_MS = 10 * 60 * 1000;
const GH = process.env.KIRAKU_RELAY_GH || "/usr/local/bin/gh";
const WRANGLER = process.env.KIRAKU_RELAY_WRANGLER || join(DIR, "node_modules/.bin/wrangler");
const MAX_AGE_MS = { bi: 24 * 60 * 1000, mf: 55 * 60 * 1000 };
const ISO = /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{3})?Z$/;
const SHAPES = {
  bi: { workflow: "refresh-bi-r2.yml", inputs: { dispatch_id: /^[0-9a-f-]{36}$/, target_seq: /^\d{1,12}$/, reason: /^[a-z_]{1,40}$/ }, optional: true },
  mf: { workflow: "sync-mf-banks.yml", inputs: { full: /^(true|false)$/, scheduled_at: ISO, dispatch_id: /^mf-\d{10}$/, full_planned_at: /^(|\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{3})?Z)$/ } },
};

const log = event => { mkdirSync(DIR, { recursive: true }); appendFileSync(LOG, JSON.stringify({ at: new Date().toISOString(), ...event }) + "\n"); };
// launchd starts the agent with cwd "/", where wrangler cannot create its .wrangler cache: always run in DIR.
const run = (cmd, args) => { mkdirSync(DIR, { recursive: true }); return execFileSync(cmd, args, { cwd: DIR, encoding: "utf8", stdio: ["ignore", "pipe", "pipe"], timeout: 60000, env: { ...process.env, CI: "1" } }); };
// Fail closed: only a state file that does not exist yet is an empty history. A file that cannot be read or parsed
// throws, and the run sends nothing until it is looked at — a lost history must never turn into re-sends.
function loadState() {
  let raw;
  try { raw = readFileSync(STATE, "utf8"); } catch (e) { if (e.code === "ENOENT") return { sent: [] }; throw new Error("state_unreadable"); }
  let s; try { s = JSON.parse(raw); } catch { throw new Error("state_corrupt"); }
  if (!s || !Array.isArray(s.sent) || !s.sent.every(x => typeof x === "string")) throw new Error("state_corrupt");
  return s;
}
// Atomic: a crash mid-write leaves the previous complete file, never a truncated one.
function saveState(s) {
  mkdirSync(dirname(STATE), { recursive: true }); s.sent = s.sent.slice(-300);
  const tmp = STATE + ".tmp-" + process.pid; writeFileSync(tmp, JSON.stringify(s)); renameSync(tmp, STATE);
}
// One run at a time (launchd does not overlap a job with itself, but a manual run could): mkdir is atomic. A lock left
// by a crashed run is reclaimed after 10 minutes, well past the 60 s command timeouts.
function acquireLock(nowMs) {
  mkdirSync(DIR, { recursive: true });
  try { mkdirSync(LOCK); return true; } catch (e) { if (e.code !== "EEXIST") throw e; }
  let age; try { age = nowMs - statSync(LOCK).mtimeMs; } catch { return false; }
  if (age <= LOCK_STALE_MS) return false;
  rmSync(LOCK, { recursive: true, force: true });
  try { mkdirSync(LOCK); return true; } catch { return false; }
}

export function validate(kind, o, nowMs) {
  const shape = SHAPES[kind];
  if (!o || o.version !== 1 || o.kind !== kind || o.workflow !== shape.workflow || o.ref !== "main" || typeof o.created_at !== "string" || !ISO.test(o.created_at)) return "shape";
  const inputs = o.inputs || {}, keys = Object.keys(inputs);
  if (kind === "bi" && keys.length === 0) return "no_tracked_dispatch";
  if (keys.length !== Object.keys(shape.inputs).length || !keys.every(k => shape.inputs[k] && typeof inputs[k] === "string" && shape.inputs[k].test(inputs[k]))) return "inputs";
  if (kind === "mf" && typeof o.needs_full_confirmation !== "boolean") return "shape";
  const age = nowMs - Date.parse(o.created_at);
  if (!(age >= -5 * 60 * 1000) || age > MAX_AGE_MS[kind]) return "expired";
  return null;
}

// The same rule as the Worker's confirmedDailyFull: today's planned full counts as done only when a successful
// sync-mf-banks job ran the restore, fetch and commit steps for that planned slot.
function confirmedDailyFull(plannedAt) {
  const runs = JSON.parse(run(GH, ["api", `repos/${REPO}/actions/workflows/sync-mf-banks.yml/runs?event=workflow_dispatch&status=success&per_page=50`])).workflow_runs;
  if (!Array.isArray(runs)) throw new Error("mf_full_status_invalid");
  const candidates = runs.filter(r => r.head_branch === "main" && r.conclusion === "success" && typeof r.display_title === "string" &&
    r.display_title.endsWith(`full@${plannedAt}`) && Number.isSafeInteger(r.id) && r.id > 0).slice(0, 3);
  for (const r of candidates) {
    const jobs = JSON.parse(run(GH, ["api", `repos/${REPO}/actions/runs/${r.id}/jobs?per_page=100`])).jobs;
    if (!Array.isArray(jobs)) throw new Error("mf_full_jobs_invalid");
    if (jobs.some(j => j.name === "sync-mf-banks" && j.conclusion === "success" &&
      ["Restore private ledger", "Fetch bank records from MF", "Commit private ledger generation"].every(n => j.steps?.some(s => s.name === n && s.conclusion === "success")))) return true;
  }
  return false;
}

// Only R2's own "no such key" answer means there is nothing to relay; any other failure (a local file error, sign-in,
// network) is a read failure and is logged, never silently taken as "nothing to do".
export const isMissingObject = msg => /The specified key does not exist|NoSuchKey|\[code: 10007\]/.test(msg);
function readRelay(kind) {
  let out;
  try { out = run(WRANGLER, ["r2", "object", "get", `${BUCKET}/${PREFIX}${kind}.json`, "--remote", "--pipe"]); }
  catch (e) { if (isMissingObject(String(e.stderr || ""))) return null; throw new Error("relay_read_failed"); }
  return JSON.parse(out);
}

export function main(clock = () => Date.now()) {
  const started = clock(), seen = {};
  // The lock age is a file time, so it is measured against the real clock, never the injected one.
  if (!acquireLock(Date.now())) { log({ event: "locked" }); return; }
  try {
    let state;
    try { state = loadState(); } catch (e) { seen.state = e.message; log({ event: e.message }); return; }
    for (const kind of ["bi", "mf"]) {
      let o;
      try { o = readRelay(kind); } catch (e) { seen[kind] = "read_failed"; log({ kind, event: "read_failed", detail: String(e.message).slice(0, 80) }); continue; }
      seen[kind] = o ? (o.inputs?.dispatch_id ?? "untracked") : "none";
      if (!o) continue;
      const id = o.inputs?.dispatch_id ? `${kind}:${o.inputs.dispatch_id}` : null;
      if (id && state.sent.includes(id)) continue;
      const invalid = validate(kind, o, clock());
      if (invalid) { if (id && invalid === "expired") { state.sent.push(id); saveState(state); } if (invalid !== "no_tracked_dispatch") log({ kind, event: "skipped", reason: invalid, dispatch_id: o.inputs?.dispatch_id ?? null }); continue; }
      const inputs = { ...o.inputs };
      if (kind === "mf" && o.needs_full_confirmation) {
        try { if (confirmedDailyFull(inputs.full_planned_at)) { inputs.full = "false"; inputs.full_planned_at = ""; } }
        catch { log({ kind, event: "mf_full_confirmation_unavailable", dispatch_id: inputs.dispatch_id }); }
      }
      // Right before the POST: the Worker's decision must still be this exact one (not replaced by a newer decision)
      // and still current by the clock now, not by the time this run started.
      let current;
      try { current = readRelay(kind); } catch { log({ kind, event: "recheck_failed", dispatch_id: inputs.dispatch_id }); continue; }
      if (!current || current.inputs?.dispatch_id !== o.inputs.dispatch_id || current.created_at !== o.created_at || current.workflow !== o.workflow) {
        log({ kind, event: "skipped", reason: "superseded", dispatch_id: inputs.dispatch_id }); continue;
      }
      const late = validate(kind, current, clock());
      if (late) { if (late === "expired") { state.sent.push(id); saveState(state); } log({ kind, event: "skipped", reason: late, at_post: true, dispatch_id: inputs.dispatch_id }); continue; }
      // Recorded (atomically) before sending: a lost answer is never re-sent (the Worker's next decision supersedes it).
      state.sent.push(id); saveState(state);
      try {
        run(GH, ["workflow", "run", o.workflow, "--repo", REPO, "--ref", "main", ...Object.entries(inputs).flatMap(([k, v]) => ["-f", `${k}=${v}`])]);
        log({ kind, event: "dispatched", dispatch_id: inputs.dispatch_id, workflow: o.workflow, full: inputs.full ?? null, created_at: o.created_at });
      } catch (e) { log({ kind, event: "dispatch_failed", dispatch_id: inputs.dispatch_id, status: /HTTP (\d{3})/.exec(String(e.stderr || ""))?.[1] ?? null }); }
    }
  } finally {
    // Heartbeat: every run leaves what it read, so a silent agent is visible.
    try { writeFileSync(join(DIR, "heartbeat.json"), JSON.stringify({ at: new Date(started).toISOString(), seen })); } catch {}
    rmSync(LOCK, { recursive: true, force: true });
  }
}

if (fileURLToPath(import.meta.url) === process.argv[1]) main();
