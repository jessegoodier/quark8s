# workspace-gateway

The HTTP and WebSocket reverse proxy between oauth2-proxy and each user's Quark actor.

```
browser ─▶ Envoy Gateway `edge` ─▶ oauth2-proxy (SSO) ─▶ workspace-gateway:8080 ─CONNECT-TLS─▶ atenet-router:8444 ─▶ actor :8080 (quarkd serve --hosted-listen :8080)
```

* **Identity.** It trusts exactly one header, `EMAIL_HEADER` (default `X-Forwarded-Email`), which oauth2-proxy sets
  and overwrites (`--pass-user-headers`, on by default). The NetworkPolicy admits only pods labelled
  `app.kubernetes.io/name=oauth2-proxy` in namespace `oauth2-proxy`. With no header it returns 401. A user without a ready
  workspace is redirected to `/quark8s/settings`. Quark serves `/settings/*`. The probes use `/quark8s/healthz`.
* **ID token check** (`idtoken.go`). The header alone could be forged by anything that reaches :8080, so oauth2-proxy
  also forwards the user's OIDC ID token (`pass_authorization_header`: `Authorization: Bearer <id_token>`). The gateway
  verifies its signature against the issuer's JWKS (found by OIDC discovery on first use, then cached; `OIDC_ISSUER_URL`),
  `aud` = oauth2-proxy's client id (`OIDC_CLIENT_ID`, filled by `just gateway-deploy` from Secrets Manager
  `agent-platform/oauth2-proxy`) and requires the token's `email` to equal the header's (case-insensitive). Every group
  in `X-Forwarded-Groups`, which grants admin and picks the persona, must be in the token's groups claim
  (`OIDC_GROUPS_CLAIM`, = oauth2-proxy's `oidc_groups_claim`; exact names), so a real token can't carry a forged
  `quark8s_admins`. The decision is the pure function `idTokenProblem`; `/quark8s/healthz` is exempt. It needs egress to the configured issuer on port 443.
  * **Shadow mode** (`ID_TOKEN_ENFORCE=false`, the default): a failure logs `id token check failed` (WARN: reason,
    email, never the token; once a minute per user and reason) and the request continues. Once an hour per user,
    `id token ok` (INFO) logs the token's `lifetime` (`exp - iat`), `age` and `remaining` validity so you can measure
    your provider's real token lifetime. `ID_TOKEN_ENFORCE=true` answers 401 instead, and 401s too while the JWKS can't be fetched
    (fail closed).
  * **Expiry.** oauth2-proxy refreshes the session, and with it the ID token, on the first request after
    `cookie_refresh` (30m), before proxying it, so a forwarded token is at most 30 minutes old and `exp` is checked
    strictly (`ID_TOKEN_EXPIRY_GRACE`, default 0). In enforce mode an expired token on a page load is sent through a
    fresh sign-in once (`reauthOnFailure`: GET/HEAD with `Sec-Fetch-Mode: navigate`, at most every 5 minutes per
    browser via the `t4_reauth` cookie, which is never forwarded); other failures get a 401 page with a sign-in link.
    Turning enforcement on: [docs/id-token-enforcement.md](../../docs/id-token-enforcement.md) and
    `just gateway-id-token-report`.
* **Registry** (`registry.go`, users table). `EMAIL#<email>` → `{user}`, and `USER#<id>` holds `email`,
  `ws_atespace` (`u-<id>`), `ws_actor`, `ws_status` (`creating` / `ready` / `failed` / `updating`) next to the GitHub attributes.
  `<id>` is the email's local part as a DNS label (`jane.doe` → `jane-doe`, then `-2` … `-9` on a clash).
  `META#workspaces.n` counts workspaces against `WORKSPACE_CAP`. Claiming writes all three items in one transaction, so
  there is at most one workspace per email, even with double clicks or two replicas. Ready mappings are cached
  for 10 s (`readyTTL`). `just gateway-assign <email> <id> <atespace>` registers a workspace that was made by hand.
* **Self-service** (`onboard.go`, `provision.go`).
  * `GET /quark8s/settings` shows the user's state as numbered setup steps: workspace, GitHub (connectable while the
    workspace is still being created), git identity, and the optional Bob and Kiro keys, each checked off when done.
  * `GET /quark8s/settings/advanced` (Quark app pairing, extra workspaces) and its forms are only for
    admins (`ADMIN_GROUPS`, `isAdmin`, from oauth2-proxy's `X-Forwarded-Groups`); everyone else gets 403, and the
    settings nav only links it for admins.
  * **SSH** (`ssh_policy.go`, `ssh_keys.go`): keys and the `~/.ssh/config` block on the settings page, per-group and
    per-person switches on `/quark8s/admin/groups`. `workspace-gateway ssh` (`ssh_gateway.go`) is the SSH gateway, a separate
    Deployment: [docs/architecture.md](../../docs/architecture.md#ssh).
  * **Extra workspaces** (`extra.go`, admins, on the advanced page): any number beside the main one, e.g. one per
    persona. Each is actor `<name>` in the owner's atespace `u-<id>`, so Bedrock spend (one daily quota), the GitHub
    token and the Bob and Kiro keys are the owner's; the owner's idle timeout and SSO freshness apply (`idle.go` scans
    `WS#<id>#<name>` too), and SSH keys and git identity are pushed to each running one. `<name>` is unique across
    users (`NAME#<name>`; it will be a hostname) and counts toward `WORKSPACE_CAP`. Delete removes the actor and its
    egress policy and marks the record deleted (the gateway has no DeleteItem), freeing the name and the slot. Way in: the
    browser, with **Open in this browser** (`POST /quark8s/workspaces/open`): it sets cookie `t4_ws=<name>` and pairs
    Quark there, and the gateway then proxies the whole host to that workspace (looked up under the signed-in user's own
    id, admins only; anything else clears the cookie) until **Back to main workspace** (`name=""`, or the settings
    page's pair button). Quark can't run under a sub path, so it's one workspace per browser at a time. The cookie is
    stripped before Quark. `/quark8s/admin` lists them, the Groups page has an extra workspaces column, and
    `scripts/workspace.py migrate` moves them too (marking each one's own record updating).
  * `POST /quark8s/create` claims a workspace and provisions it in the background. The page refreshes until it's
    done. Provisioning goes through ate-api as the gateway's own ServiceAccount (projected token, audience
    `api.ate-system.svc`): atespace, the persona's template (below; the base image can be overridden by
    `WORKSPACE_IMAGE`), the actor, the egress policy (`egress-policy.yaml` plus the rules of
    `egress-policy-<persona>.yaml` when that exists, and `egress-rules-kiro-api-key.yaml` when the user saved a Kiro
    key; an existing policy is replaced), then resume until RUNNING.
  * **Personas** (`persona.go`). A persona is `k8s/workspaces/template-<persona>.yaml`; `WORKSPACE_TEMPLATE_DIR`
    (`/etc/workspace-gateway`) is scanned at start, `DEFAULT_PERSONA` (`base`) must be one of them. How to assign and add them: [docs/personas.md](../../docs/personas.md). Today:

    | Persona | Image | Tools | Bedrock |
    | :-- | :-- | :-- | :-- |
    | `base` (default) | `workspace/base` | Quark, Claude Code, Codex, Kiro, Chrome | no: users sign in themselves |
    | `engineering` | `workspace/base` | same tools as `base` | no: users sign in themselves |
    | `bedrock-users` | `workspace/base` | same tools as `base` | yes (`egress-policy-bedrock-users.yaml`) |
    | `sre` | `workspace/sre` | Pi and the AWS, Google Cloud and Azure CLIs | no |

    **Who gets which:** `PERSONA_GROUPS` (`group=persona,…`) maps OIDC group claims, from oauth2-proxy's
    `X-Forwarded-Groups`, to personas; the first listed group the user is in wins, no match gets `DEFAULT_PERSONA`.
    Today: `quark8s_profile_bedrock_users` → `bedrock-users`, then `quark8s_profile_engineering` → `engineering`, else
    `base` (`k8s/platform/workspace-gateway/deployment.yaml`). Admins see the rules, in
    order, under Persona rules on `/quark8s/settings/advanced`.
    A group must also be in oauth2-proxy's `allowed_groups` (`k8s/platform/oauth2-proxy/values.yaml`) or its members
    can't sign in. Admins (members of an `ADMIN_GROUPS` group, comma list, default `quark8s_admins`; no header or no
    match: not an admin) also get a persona select ("team default" preselected); a forged `persona` from a non-admin is refused. The
    persona is stored as `persona` on `USER#<id>` (missing = `base`) and kept on a retry. This only picks the
    template for a **new** workspace: moving an existing one is `scripts/workspace.py migrate --assign OLD=NEW` (all
    actors on OLD), not built into the gateway. Bedrock access is the persona's egress rule, not its env: without the
    rule the proxy never sees an actor JWT.
  * `CreateAtespace` needs a Substrate **global owner**, which comes from `ate-access-policy.yaml`
    (`just gateway-ate-owner`; revoke it with `gateway-ate-owner-revoke`).
  * `POST /quark8s/pair` clears the extra-workspace cookie, logs the open, and redirects to `/`. quarkd in hosted mode has
    no login, session cookie or pairing token: SSO at the edge plus this gateway are the only authentication. quarkd
    rejects requests whose `Origin` host:port differs from `Host`, so the reverse proxy keeps the original `Host`.
  * `POST /quark8s/git` saves the user's git identity (`git_name`/`git_email` on `USER#<id>`) and sets it in the
    workspace (`git config --global` through the same endpoint, `POST /git-identity`). The form is prefilled with the
    GitHub login and `<id>+<login>@users.noreply.github.com` (else the SSO address); a new workspace gets that
    default when it's provisioned.
  * A `GET /` from a browser that has not acknowledged the first-visit notice is sent to `/quark8s/settings`; otherwise it is proxied.
  * `POST /quark8s/bob` (on when `GITHUB_TOKEN_KMS_KEY` is set) saves or removes the user's Bob API key: KMS
    `Encrypt` with the GitHub token key, context `{purpose: bob-api-key, user: <id>}`, as `bob_ct` (+ `bob_updated`) on
    `USER#<id>`. The page only shows when it was saved. github-credential-provider hands it to atenet-egress for
    `api.us-east.bob.ibm.com` (`Authorization: apikey …`); the workspace only has `BOB_API_KEY=placeholder`.
  * `POST /quark8s/kiro` (same switch, `kiro.go`) saves or removes the user's Kiro API key (`ksk_…`) the same way:
    `kiro_ct` (+ `kiro_updated`), context `{purpose: kiro-api-key, user: <id>}`. Unlike Bob's, its egress rule
    (`k8s/workspaces/egress-rules-kiro-api-key.yaml`, `Authorization: Bearer …` on Kiro's hosts) is only in the
    policies of users who saved a key: egress overwrites the header whatever it holds, which would break `kiro-cli
    login` for everyone else. So saving the key also replaces the egress policy of each of the user's workspaces
    (`UpdateActorEgressPolicy`, running ones included), removing it takes the rules out first, and provisioning adds
    them for a user who has a key. The image's `kiro-cli` wrapper sets `KIRO_API_KEY=ksk_placeholder` only when its
    probe shows a key is put in.
  * **First-visit notice** (`notice.go`). Until a browser has the `t4_notice` cookie (value `noticeVersion`; bump it
    when the text changes), `GET /quark8s/settings` shows the usage and telemetry notice and `GET /` redirects
    there. `POST /quark8s/notice` sets the cookie (1 year, Secure, HttpOnly) and logs `notice-ack`. The cookie is
    stripped before requests reach Quark.
  * `POST /quark8s/idle` saves the user's idle timeout (see **Idle suspend**); shown only while idle suspend is on.
  * The POST forms require `Origin` to match `Host` (CSRF).
  * Every create and pair is logged in the requests table: user, email, action, result, the worker pod and the
    node, kept for 90 days.
* **Router.** For each upstream connection it opens a TLS connection to `atenet-router.ate-system.svc:8444` and sends
  `CONNECT <actor>:8080` with `ate-target-actor: <atespace>/<actor>`. It presents the pod's `podidentity` pod
  certificate, `spiffe://cluster.local/ns/agent-system/sa/workspace-gateway`, which must be on the router's
  `--ingress-allowed-spiffe-ids` (`scripts/install_substrate.py`). It verifies the router against the `servicedns`
  ClusterTrustBundle. Both files are re-read on every dial, so kubelet rotation needs no restart.
* **Resume.** The router resumes a suspended actor on CONNECT, but it parks the request for only 5s
  (`--parked-request-budget`). The gateway retries 503/504 responses for up to `RESUME_WAIT` (90s).
* **Forwarded to the actor.** The client's `Host` header and Quark's own cookies, so Quark pairing still applies.
  **Stripped** (`stripForwarded`): `Authorization` (oauth2-proxy puts the OIDC ID token
  there), `X-Auth-Request-*`, `_oauth2_proxy*` cookies, `X-Forwarded-Access-Token`, `X-Forwarded-Id-Token`, the gateway's own
  `t4_notice`, `t4_ws` and `t4_reauth` cookies, and any client-sent `ate-target-actor`.
* **Updating.** While `scripts/workspace.py` (`just ws-up`, `ws-deploy`, `ws-migrate`) moves a workspace to a new
  template it sets `ws_status=updating` (`ws_detail`: the current step) and waits 15 s for the cache, so no replica
  proxies to it. Every request for that workspace, desktop hosts included, then gets a 503 status page with
  `Retry-After: 5` that reloads itself. It's never cached, so it clears as soon as the script sets it back to `ready`.
  If the script died, an `updating` flag older than 30 min (`staleUpdate`) reads as `ready`. Quark tabs that are already
  open show Quark's own reconnecting state until the workspace is back.
* **Idle suspend** (`idle.go`, on unless `IDLE_TIMEOUT=0`). Substrate never suspends an actor by itself, so one replica
  at a time (lease `META#idle-leader` in the users table, renewed each tick) checks every `ready` workspace each
  `IDLE_CHECK_EVERY` (1m) and suspends a RUNNING actor (`DURABILITY_MODE_SYNCHRONOUS`) once its agents have been quiet
  for its timeout: `IDLE_TIMEOUT` (30m), or the user's choice on `/quark8s/settings` (15 min to 4 h, capped at
  `IDLE_TIMEOUT_MAX`; `idle_timeout_min` on `USER#<id>`). Quiet means:
  * no Bedrock request in flight and none for the timeout (bedrock-finops-proxy's `actor:activity:<atespace>/<actor>`
    in the realtime table; an `in_flight` older than 1 h is a crashed proxy pod);
  * no Quark run in progress and no Quark event for the timeout, from `GET /activity` on the workspace endpoint (port 8081,
    `workspace-pairing`, read-only on Quark's `statev2.sqlite`). A run waiting on the user (approval, question) counts as
    idle: the snapshot keeps the prompt. A run in progress with no event for 6 h is stuck and counts as idle too.
    Agents Quark doesn't run (Claude Code in a terminal) only show up through Bedrock;
  * the actor has been up for the timeout since the controller first saw it RUNNING (`idle_awake_since`). Substrate has
    no resume time, and a resumed actor would otherwise look idle at once. It also gives every workspace a full
    timeout after the first deploy.

  Open tabs don't keep a workspace up: Quark reconnects, the router resumes the actor and the clock restarts. A probe that
  fails (image 0.3.0 and older have no `/activity`) never suspends. Before suspending, the next enabled Quark scheduled
  task goes into `idle_wake_at`, and the controller resumes the actor 2 min before it (it skips the suspend when one is
  due within 5 min; a wake that fails, e.g. pool full, retries for an hour). `creating`, `failed` and `updating`
  workspaces are left alone. Suspends and wakes go to the request log (`idle-suspend`, `scheduled-wake`, shown on
  `/quark8s/admin`); `idle_suspended` is shown as "Last paused" on the settings page. Suspending only frees the actor's
  worker; worker pods and nodes don't scale down with it yet ([roadmap](../../ROADMAP.md)).
* **Eviction suspend** (`idle.go`, always on, even with `IDLE_TIMEOUT=0`). When a worker goes away (WorkerPool roll or
  scale-down, node drain), Substrate sends SIGTERM to each of its actors, which then has 30 min to be suspended or is
  killed and loses everything since its last snapshot. The workspace's PID1 (`workspace-entrypoint`) traps it without
  exiting, and `GET /eviction` on port 8081 reports when. Each tick the controller asks every RUNNING `ready` workspace
  and sync-suspends one whose SIGTERM came after its last eviction suspend (`evict_suspended` on `USER#<id>`: a memory
  snapshot keeps the workspace's record of the old one). It waits for a Bedrock stream to end, for at most 10 min after
  the SIGTERM. A workspace that was working (Quark run or Bedrock request in progress) is resumed on another worker at once;
  if the pool is full, `idle_wake_at` retries it like a scheduled wake, for an hour. One that wasn't stays suspended
  until the user comes back, or wakes for its next scheduled task. Logged as `evict-suspend`. Images 0.3.0 and older
  answer 404 (their PID1 is the old app server, which exits on SIGTERM). On shutdown the controller expires its lease, so the
  other replica takes over at its next tick instead of after 12 min.
* The gateway serves `/quark8s/healthz` directly and accepts `/_gateway/healthz` for older probe manifests.
* **quark8s pages live under `/quark8s/`** and share the theme in `ui.go`. Old `/quark8s/` links redirect to their
  new paths with their query strings. Forms preserve their method and body through a 308 redirect.
  `/github/callback` stays at the URL registered on the GitHub App.
* **Admin** (`admin.go`, on when `LEDGER_TABLE` and `REALTIME_TABLE` are set). `GET /quark8s/admin` is a dashboard and
  `GET /quark8s/admin/stats.json` the same data: workspaces used against `WORKSPACE_CAP` and their status, GitHub links,
  Bedrock spend today and per day for 7 days (UTC), per model and per user against each daily limit, requests in
  flight, the newest 50 request-log rows, and this replica's settings. It reads the tables directly (Scan on users
  without `github_ct`, Query on requests and ledger, BatchGetItem on realtime; IAM in `github.tf`) and caches the
  result for 30 s per replica. Admins only (`ADMIN_GROUPS`, 403 for anyone else);
  it shows every user's email. `/quark8s/admin/groups` (`groups.go`) is the same data by SSO group: every group and
  its members, and every person seen (workspace users, plus `SEEN#<email>` visitors without a workspace, recorded at
  most hourly per replica on a settings visit) with their groups, persona, workspace status, last login and last
  activity. Only `quark8s_*` groups are recorded (`storedGroups`). Read only; a search box and a column picker (kept in localStorage) run in `groups.js` (CSP `script-src 'self'`).
* **Resources** (`resources.go`, `prometheus.go`, `static/resources.js`; data when `PROMETHEUS_URL` is set). Admins only.
  `/quark8s/admin/resources` shows CPU, memory and storage over 24h/7d/30d/90d: usage by workspace (or persona, user,
  node), pod or node; a table of every workspace's peaks against its limits; node disks and volumes, with when they fill
  up. The gateway queries Prometheus with fixed PromQL and the page draws it with uPlot (vendored, `static/vendor`).
  Workspace usage is atelet's (`k8s/platform/monitoring/podmonitors.yaml`), which is per user and persona: a user's two
  workspaces of one persona share a row.
* **Quark desktop/phone apps** (`onboard.go`, on when `APP_WORKSPACE_HOST` is set; unset until the VPC-level VPN gives the
  apps a private path to workspaces). `POST /quark8s/pair-desktop` (admins) currently only
  says app pairing is not available with Quark yet: Quark has no pairing tokens (quark-repo-todo.md Q12-Q14). All
  internet-facing workspace routes stay behind `oauth2-proxy`.
* **GitHub onboarding** (`github.go`, on when `GITHUB_APP_SECRET_ID` is set). `GET /quark8s/github/connect` redirects to
  GitHub's authorize page with `client_id`, `redirect_uri` = `<PUBLIC_URL>/github/callback` and a `state`. `PUBLIC_URL` may list several addresses, comma-separated: the one
  the browser is using is picked, else the first. The state
  is an HMAC over the SSO email and a 10 min expiry, keyed from the client secret, so it is the same on every replica.
  There is no `scope`. `GET /github/callback` checks the state against the same email, exchanges the code, and stores
  the access + refresh token KMS-encrypted in the users table for user `<id>` (atespace `u-<id>`). It then probes `/user` and the
  every installation of the app the user can reach, and shows a page
  that never contains the token. For each org SAML blocks, the page links `https://github.com/orgs/<org>/sso`
  and says to connect again. If the app is installed nowhere, it links the install page (`slug` in the app secret). github-credential-provider reads and
  refreshes the tokens. The OAuth client is read from `agent-platform/github-app` once at startup. Pod Identity
  role: `eks-quark8s-1-workspace-gateway` (`github.tf`).

`just gateway-test` runs the tests and `just gateway-deploy` deploys (test, push to ECR, apply).
