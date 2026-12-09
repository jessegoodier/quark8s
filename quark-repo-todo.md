# Quark changes for Quark8s

Quark8s is a greenfield deployment. Each workspace actor runs one Quark daemon and its local workers. The platform owns
identity, actor routing, workspace lifecycle and managed credentials. This list tracks what has to change in the Quark
repository, plus the few platform changes the first test depends on.

Paths are in the Quark repo unless marked **(platform)**. Sizes are guesses: S is under a day, M is a few days.
Quark tracks its work in Beads, so file an item there when someone picks it up.

## Where the plan stands

Checked 2026-12-08 against Quark `8c88253` and the `v0.4.1` Linux release, by running it in a throwaway kind cluster
with Substrate and gVisor. The agent was the fake one from `verify-quark`, so nothing here proves a real agent works.

**The core idea holds.** One daemon per actor works today, without changing Quark's engine:

| Tested in a gVisor actor | Result |
| :--- | :--- |
| Daemon, tmux, PTY supervisor and SQLite on the durable home | Works, about 140 MiB with one project |
| Project from a local repo, coordinator, worker in its own worktree | Works |
| App and WebSocket through one origin | Works, but only with `?daemon=<origin>` in the URL (Q3) |
| Suspend and resume from memory | Same processes, terminals still take input, first answer in 0.2 s |
| Cold boot on a new template | Uncommitted files kept, coordinator resumed its conversation, worker restarted from its brief |
| Timed rule that came due four times while asleep | Fired once on wake |

**What changed in the plan:**

- **An open tab defeats suspend.** A browser tab woke the actor within 4 seconds of suspending it (Q4).
- **The daemon trusts any website.** This affects desktop users today, not just hosting (Q1).
- **Nobody can sign in to an agent.** Hosted users have no shell, and Quark can't open one (Q5).
- **`just kind-up-substrate` can't run the browser test.** It skips the gateway. Use the steps at the end.
- **Dropped:** worker sandboxing (workers run as plain processes, the actor is the boundary), update controls (the Linux
  release ships with updates off), missed-schedule rules (already defined, see Q7) and WSS URL handling (already right).

## Now: security fix for every install

- [ ] **Q1. Check `Origin` and `Host` on every request.** (S)
  - **Why:** a WebSocket upgrade to `/v1/events?cursor=0` with `Origin: https://evil.example` gets a 101 and the whole
    event log, which includes terminal output. `Host: evil.example` gets a 200, so DNS rebinding reaches the full API,
    including terminal input. CORS covers neither (`crates/quarkd/src/api/mod.rs:240`).
  - **Change:** one middleware over the final router in `crates/quarkd/src/lib.rs`, so nested routes are covered too.
    - `Host` must be a loopback name. Ignore the port, because worker hosts reach the daemon through a tunnel.
    - A request with no `Origin` passes (CLIs, hooks, the menu bar app). One with an `Origin` must be in `APP_ORIGINS`.
    - Add a flag for extra origins. `verify-quark` serves the app on a random port and would break without it.
  - **Done when:** tests beside `crates/quarkd/tests/api.rs:1366` show both requests above get 403, and the desktop app,
    worker hosts and `verify-quark` still connect.

## For the first kind test

- [ ] **Q2. Add a hosted listener that serves the app and the browser API.** (M)
  - **Why:** the daemon refuses non-loopback addresses and serves no web files (`/` is a 404).
  - **Change:** keep the loopback listener and its guard as they are. Add a second, opt-in listener (for example
    `--hosted-listen 0.0.0.0:8080 --web-dir <dist>`) that mounts `api::router` and the web files, and nothing else.
    - This keeps agent callbacks private by construction. `/v1/worker` and `/v1/coordinator` are nested on afterwards
      (`lib.rs:520`), so the hosted listener never has them. A proxy in front of loopback exposes them: in the test, a
      coordinator callback answered through the browser path.
    - Accept a request only if its `Origin` host matches its `Host`. The gateway passes `Host` through unchanged, so
      this needs no per-deployment setting.
    - No user identity is needed. The actor has one owner, and only the platform router can reach the port.
  - **Done when:** the app loads from the listener, `/v1/health` is 200, `/v1/worker/*` and `/v1/coordinator/*` are 404,
    and a cross-origin write or WebSocket is 403.

- [ ] **Q3. Make the web app use the origin it was served from.** (S)
  - **Why:** it defaults to the viewer's own `127.0.0.1:7380` (`app/src/api/client.ts:16`). `?daemon=` and saved settings
    can also point it at any server, so a crafted link could show a user someone else's data on our domain.
  - **Change:** the hosted listener marks the page as hosted. The app then uses `location.origin`, ignores `?daemon=` and
    the saved address, and makes the status bar address read-only (`app/src/App.tsx:81`).
    - Send `Accept: application/json`, so an expired sign-in returns a 401 instead of a redirect `fetch` can't follow.
      Show "Sign in again" on a 401. Today that looks like the daemon being down.
    - Return a daemon instance id from `/v1/health`, and reload everything when it changes. Workspaces share one origin,
      so a tab that outlives a workspace switch would otherwise resume from the wrong daemon's event position.
  - **Done when:** the app works with a plain URL, `?daemon=https://example.org` has no effect, and switching workspaces
    in one tab shows nothing from the old one in another.

- [ ] **Q4. Let a workspace sleep while a tab is open.** (M, with the platform)
  - **Why:** the app reconnects forever, at most 5 seconds apart, even in a hidden tab (`app/src/store.ts:612`). Several
    screens also poll. Any request wakes the actor, so one forgotten tab keeps a workspace running.
  - **Change (platform):** only a page load or a request marked as user-initiated may start a resume. Anything else gets
    a 503 with a header saying the workspace is asleep. Check the actor's real state for those requests: the gateway
    trusts a "running" answer for 15 seconds, and the tab reconnects in a quarter of a second (`waking.go`).
  - **Change (Quark):** on that header, stop reconnecting and polling, and show "Workspace asleep" with a Resume button.
  - **Done when:** an actor suspended with a tab open is still suspended 10 minutes later, and Resume brings the tab back
    with nothing lost.

- [ ] **Q5. Let a hosted user sign in to their agent.** (M)
  - **Why:** Claude Code and Codex need a one-time login in a terminal. Quark only has coordinator and worker terminals,
    and its Setup page says to run the login in your own. Platform SSH is off by default and limited to admins.
  - **Change:** add a plain shell terminal in the app. It reuses the existing terminal streaming and also covers the
    everyday tasks a hosted user has no other shell for.
  - **Done when:** a new user goes from an empty workspace to a signed-in coordinator using only the browser.

- [ ] **Q6. Publish a matching Linux daemon and web build.** (S)
  - **Why:** releases have an amd64 Linux daemon but no web files, so the two can drift apart.
  - **Change:** in the `quarkd-linux` job (`.github/workflows/release.yml:68`), also build `app/dist` (5 MB) and attach it.
    - Pin the runner to `ubuntu-24.04`. The binary needs glibc 2.39, exactly what the workspace image has, so a newer
      `ubuntu-latest` would produce one that won't start.
    - Add arm64 before supporting local clusters on Apple silicon.
  - **Done when:** the image build downloads both by version and checks them against `SHA256SUMS`.

## Before a hosted pilot

- [ ] **Q7. Report whether the workspace is busy.** (M)
  - **Why:** the platform needs one reliable answer before it suspends. `/v1/status` and `/v1/activity` are for people.
  - **Change:** add a versioned loopback endpoint with four fields. An error or missing field means "don't suspend".
    - `busy`: an agent is mid-turn, or a setup, verification or merge is running. Don't use "has a running task". An idle
      worker at its prompt still counts as running, so the workspace would never sleep.
    - `waiting`: a decision is open. This allows sleep.
    - `last_activity`: the latest user message, terminal input or agent turn. Don't use the event counter, which also
      moves for quota checks.
    - `next_due`: the earliest enabled timed rule. For `every`, that is `(floor(now / secs) + 1) * secs`.
  - **Already settled in Quark:** missed `every` slots collapse into one run on wake, a late `at` still runs, and no run
    happens twice. `every` follows UTC, so "daily" means midnight UTC.
  - **Done when:** tests cover an idle worker, a mid-turn worker, an open decision, each rule type and a failed read.

- [ ] **Q8. Make Setup fit a hosted workspace.** (S)
  - **Why:** the first screen a hosted user sees is "What this Mac needs", with `brew install` commands.
  - **Change** (`crates/quarkd/src/setup.rs`), in hosted mode:
    - Skip the SSH-to-GitHub check. Workspaces have no SSH egress, and git already rewrites those URLs to HTTPS.
    - Send a failed GitHub check to the platform's connect page instead of `gh auth login`.
    - Recognise Bedrock as signed in. The Claude Code manifest only knows `ANTHROPIC_API_KEY`.
    - Treat free disk as unknown. gVisor reports 9 billion GB, so low-disk cleanup never runs.
    - Use wording that doesn't assume a Mac.
  - **Done when:** a fresh hosted workspace with GitHub connected opens on projects, not Setup.

- [ ] **Q9. Handle API keys without the macOS Keychain.** (S)
  - **Why:** every saved key goes through `/usr/bin/security`, on Linux too (`crates/quarkd/src/secrets.rs:39`).
  - **Change:** in hosted mode, hide the key forms and rely on environment variables and platform-injected credentials.
    Add a Linux secret store only if a pilot user needs one.
  - **Done when:** no hosted screen offers a key form that fails, and no key appears in events or logs.

- [ ] **Q10. Turn off live HTML previews when hosted.** (S)
  - **Why:** the preview address is the actor's own `127.0.0.1`, which the viewer's browser can't reach.
  - **Change:** return no sandbox origin in hosted mode. The app already falls back to a static view
    (`app/src/components/artifacts/ArtifactView.tsx:169`). Live previews need their own hostname, later.
  - **Done when:** opening an HTML artifact shows the static view with no failed requests.

- [ ] **Q11. Repair the `verify-quark` journeys.** (S)
  - **Why:** they should be the acceptance test, but they fail on Linux today: 13 of 16 native checks pass, and 26 of 33
    durability checks. The durability script passes `agent` to `start_task`, which now refuses it. In the native run, the
    first message to the worker was never sent, and the later failures follow from that.
  - **Done when:** both pass on Linux, and can run against a hosted URL as well as a local one.

## Later: native client pairing

Browser users sign in through platform SSO, so pairing only matters if a desktop or phone client needs in. Quark has no
phone client today. Decide that first.

- [ ] **Q12. Choose the client, what it may do and how it connects.** Cover read-only, approvals or full terminal; private
  network or public endpoint; whether it can wake a workspace; and when it must sign in again.
- [ ] **Q13. Build pairing.** Use a short-lived, single-use code bound to the signed-in account and workspace, shown as a
  QR code and a copyable link. Redeem it over TLS, keep it out of URLs sent to the server and out of logs, and issue a
  scoped session the user can revoke. Confirm identity before attaching a client that can run commands or approve work.
- [ ] **Q14. Test expiry, two redemptions at once, the wrong workspace, revocation and lost access,** on the real client.

## Platform changes the first test needs

- [x] **P1. Open the workspace at `/`.** Done: the gateway only holds `/` for the first-visit notice, Open and
  `/quark8s/pair` go straight to `/`, and desktop app pairing says it isn't available yet (Q12–Q14).
- [x] **P2. Build the Quark image.** Done: `images/base/scripts/build-quark.sh` builds quarkd and the web app from
  `QUARK_REPO` at `QUARK_REF` in the Containerfile's `quark-build` stage, `bd` and `dolt` come from mise,
  the entrypoint runs `quarkd serve --hosted-listen 0.0.0.0:8080`, and `scripts/image-build-test.py` probes `/v1/health`.
  PID 1 still catches SIGTERM without passing it on. Switch `QUARK_REPO` to the upstream repo once the branch merges.
- [x] **P3. Read Q7 for idle suspend.** Done: workspace-pairing's `GET /activity` maps quarkd's loopback `/v1/internal/activity`; a failed probe still never suspends.
- [ ] **P4. Do the platform half of Q4.**

## Kind test

**Stage 1: Quark in an actor.** Done 2026-12-08, with the results above.

**Stage 2: the browser path.** Needs Q2, Q3, Q6, P1 and P2.

1. Run `just kind-up`. It includes the gateway and test sign-in. The cluster has room for two workspaces.
2. Run `just kind-open`, create a workspace and open it. The app should load and show as connected with a plain URL.
3. Create a project from a bare repo inside the workspace, given as an absolute path. This needs no GitHub.
4. Suspend the workspace, reopen it, and check the project and terminals are unchanged.
5. Run `just kind-as` with a second identity. It should get its own empty workspace and see nothing from the first.
   The test sign-in switches every browser at once, so check one identity at a time.

**Stage 3: a real agent.** Needs Q5. Sign in from the browser, then have the coordinator give a worker a small change.
Cold-boot the actor mid-task: the fake worker restarted from its brief, and a real one should resume its conversation.

**Stage 4: sleep.** Needs Q4, Q7, P3 and P4. Leave a tab open on an idle workspace and confirm it sleeps and stays asleep.
Set a timed rule and confirm it wakes the workspace and runs once.

**Stage 5: GitHub.** Needs Q8 and `just kind-github-app`. Clone, push and open a PR on a disposable repository. Check that
Beads sync works with the injected credential.

**Not tested yet:** the real gateway path, two identities, real agents, GitHub, Beads, arm64, and memory use with real
agents and Dolt.

## Decisions needed

| Decision | Recommendation |
| :--- | :--- |
| Should green PRs auto-merge while the workspace sleeps? | No. Quark polls GitHub only while awake, so merges wait for the next wake. Say so in the app. |
| Can a frequent timed rule keep a workspace awake? | No. The platform won't suspend within 5 minutes of a due rule, so a one-minute rule would run it forever. Only let rules an hour or more apart wake it. |
| Do rules that poll a command wake the workspace? | No. They have no due time, so they resume polling when it's next awake. |
| Who owns the hosted listener, Quark or a proxy? | Quark (Q2). It keeps agent callbacks private without a route list to maintain. |
