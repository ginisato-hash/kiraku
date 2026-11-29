# Dispatch relay (operator Mac)

GitHub rejects the kiraku-bi Worker's workflow_dispatch token (401 since 2026-11-27 23:17 JST, kiraku-guest-os #72).
No new GitHub credential is issued and none is copied into the Worker. With `GITHUB_DISPATCH_TRANSPORT = "relay"`
(`cloudflare/bi-web/wrangler.toml`) the BI and MF crons keep every decision and write the decided dispatch to the
private bucket `kiraku-bi-data` under `_ops/dispatch-relay/{bi,mf}.json`. This agent, on the operator Mac that is
already signed in to Cloudflare (wrangler) and GitHub (gh), reads it every 2 minutes and sends exactly that dispatch.

- Sends each dispatch at most once (`state.json`), only `refresh-bi-r2.yml` / `sync-mf-banks.yml` with their exact
  input shapes, only while current (BI under 24 minutes, inside the Coordinator's 25-minute lease; MF under 55).
- The MF daily-full confirmation runs here with `gh api`, the same rule as the Worker's `confirmedDailyFull`.
- Logs (`relay.log`) carry ids and outcomes only, never a credential or a payload.
- While the Mac sleeps nothing is sent: a BI reservation expires and the Coordinator reissues it; the legacy MF
  GitHub schedule (still on main) keeps running as before.

Install: copy `relay.mjs` to `~/Library/Application Support/kiraku-dispatch-relay/`, `npm i wrangler@4` there, and
load `com.zao.kiraku.dispatch-relay.plist` from `~/Library/LaunchAgents`. Remove the plist and the wrangler var to
return to direct dispatch.
