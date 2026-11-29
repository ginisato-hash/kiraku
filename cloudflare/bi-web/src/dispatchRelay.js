// Dispatch relay (kiraku-guest-os #72 TD 7254808224). GitHub rejected the Worker's dispatch token (401 from
// 2026-11-27 23:17 JST). No new GitHub credential is issued and none is copied here: in relay mode the Worker
// keeps every scheduling decision (BI Coordinator reservation, MF slot/maintenance inputs) and only writes the
// decided workflow_dispatch request to this private bucket. An operator-host agent that is already signed in to
// GitHub (tools/dispatch-relay) reads it and sends that exact dispatch. The bucket has no public access.
// Only scheduling metadata is written: workflow file, ref and the workflow's own string inputs. No token, no data.
export const RELAY_WORKFLOWS = Object.freeze({ bi: "refresh-bi-r2.yml", mf: "sync-mf-banks.yml" });
export const RELAY_PREFIX = "_ops/dispatch-relay/";

export function relayEnabled(env) {
  return env.GITHUB_DISPATCH_TRANSPORT === "relay";
}

export async function writeDispatchRelay(env, kind, inputs, createdAt, extra = {}) {
  const workflow = RELAY_WORKFLOWS[kind];
  if (!workflow) throw new Error("relay_kind_invalid");
  if (!env.BI_DATA || typeof env.BI_DATA.put !== "function") throw new Error("relay_bucket_missing");
  const body = { version: 1, kind, workflow, ref: "main", inputs: inputs || {}, created_at: createdAt, ...extra };
  await env.BI_DATA.put(RELAY_PREFIX + kind + ".json", JSON.stringify(body), {
    httpMetadata: { contentType: "application/json" },
  });
  return body;
}
