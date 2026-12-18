# Agent notes

## Bedrock models: always through an application inference profile

Never call a Bedrock model directly or through a system profile (`us.`/`global.`). Every call goes through a
tagged application inference profile, so cost is attributed by tag:

- `owner=engineering`, `workload=quark8s`, `github-org=<your GitHub org>`
- copied from the `global.` system profile; name `anthropic-<family>-engineering-quark8s-t4`

Create a missing one with `scripts/aws-create-inference-profiles.py` (one `--model` per model), e.g.:

```
./scripts/aws-create-inference-profiles.py --github-org my-org --owner engineering \
  --workload quark8s-t4 --geo global --model global.anthropic.claude-haiku-5-5 --profile default
```

Then add the family to `bedrock_families` (infra/terraform/envs/eks-quark8s-1/bedrock_models.tf) and its price to
`services/bedrock-finops-proxy/meter.go`. The proxy rejects any model without both, and IAM only allows the profiles.

## quark8s pages: under /quark8s/, in the settings theme

Every page quark8s serves itself (settings, admin, notices, errors, anything new) follows these rules:

- **Path:** under `/quark8s/` (`/quark8s/settings`, `/quark8s/admin`, ...). The rest of the host
  belongs to the selected orchestrator, which owns `/settings/*` and other top-level paths. When a page moves, add its old path to
  `legacyRedirect` (services/workspace-gateway/gateway.go). The one exception is a URL registered with an outside
  service, like the GitHub App's `/github/callback`; leave it where it is and note why next to the route.
- **Theme:** the one `/quark8s/settings` uses, from services/workspace-gateway/ui.go: `pageHead` + `pageBar` (or
  `adminBar(<path>)` for admin pages) + content + `pageEnd`, with `pageCSS` classes (`.box`, `.btn`, `.flash`, `.pill`,
  `.desc`, ...) and the Primer dark palette variables, not a page-local palette. Page-specific CSS may add layout but uses
  those variables.
- **Admin pages** check `isAdmin` in the gateway: membership in an `ADMIN_GROUPS` SSO group (`quark8s_admins`;
  oauth2-proxy's `allowed_groups` also let `quark8s_users` and the team groups in, so being signed in is not enough).
  They get a link in the Admin section of the settings nav and in `adminBar`.
- **Advanced settings** (`/quark8s/settings/advanced`: Quark app pairing, creating extra workspaces, SSH keys) are admins
  only, the same `isAdmin` check (`adminGroups`, services/workspace-gateway/persona.go). Whether to open app pairing to all
  users (`quark8s_users`) is TBD; don't widen or drop that gate until it is decided.
- **Extra workspaces** that already exist (listing, opening, updating, deleting) follow `mayUseExtraWorkspaces`
  (`extraWorkspaceAccess`, persona.go): admins, plus `MULTI_WORKSPACE_GROUPS` (`quark8s_multi_workspaces`, a placeholder
  nobody is in yet). Code that lists or acts on a user's workspaces must handle more than one for any user, not only admins.
- **Dashboard** (`/quark8s/dashboard`, where `/quark8s` lands): each workspace's orchestrator, tools, persona and version, and a self-service
  update to the version its persona pins (services/workspace-gateway/dashboard.go). Its notes come from
  `k8s/workspaces/changelog.yaml` (drafted by `scripts/image-changelog.py` in each image bump; edit it for users) and
  `k8s/workspaces/image-versions.yaml` (written by `scripts/image-push.py`).
- **SSH gateway access** also requires admin membership. Group and user settings can further restrict access.
  `SSH_ACCESS` selects the transport (`disabled` by default).

## Provisioning rules

- New users land on `/quark8s/setup`. Require an explicit `quark`, `t3` or `paperclip` orchestrator for **every** new
  workspace, including admin-created extras. Store it per workspace. Start only the selected orchestrator.
  Switch from Dashboard or Settings with a same-origin POST, the existing update lock and a durable home.
  Preserve the choice on retries, image updates and persona changes. Only T3 needs browser pairing.
- Personas describe installed tools only. Show the team assignment and tools read-only to regular users.
  Keep `PERSONA_GROUPS` ordered, admin overrides and extra-only SRE. Never add an orchestrator or access
  entitlement as a persona. Keep the tool summary in setup.go aligned with the images.
- Bedrock is a separate SSO grant. At claim time check `BEDROCK_GROUPS` against authenticated groups,
  default deny. Only granted workspaces get both `bedrock-env.yaml` and `egress-rules-bedrock.yaml`.
  Never infer a grant from admin access, tool selection, a submitted form or an orchestrator.
- Keep immutable template variants in sync across gateway, kind and EKS fleet updates. The name is
  optional `t3-` or `paperclip-`, then optional `br-`, then the versioned persona template name. Bump the underlying
  template version when changing shared variant settings. See docs/personas.md.
- Paperclip runs privately on loopback with its own embedded PostgreSQL under the workspace home.
  Keep the read-only probe in `images/base/paperclip/activity.mjs` aligned with the pinned server.
  Use `/quark8s/ready` for Paperclip readiness. Verify wake deadlines with the image smoke test. Send only aggregate activity and deadlines to
  the gateway. A failed probe must prevent idle suspension. Clear stale wakes on orchestrator switches.

## Workspace telemetry: off

Disable tool telemetry in the workspace images using tool settings and environment variables. Bob telemetry
is forced off in `/etc/bob/policy.json`. Kiro CLI defaults to telemetry off, and the entrypoint applies the opt-out
once to existing workspace settings. Keep the first-visit notice (services/workspace-gateway/notice.go) and
`scripts/image-build-test.py` aligned with the image settings.

## Security policies in code: optimize for readability

Security-sensitive policy code (access control, port/routing rules, peer/identity checks, SSH key and token validation,
SSO freshness gates, IAM/NetworkPolicy/egress rules) must be as readable and auditable as possible:

- Express allow/deny decisions as explicit, declarative policy tables or named guard functions with plain-English names
  and comments stating *why* each rule exists, failing closed by default.
- Avoid clever shortcuts, dense regexes, or buried inline conditionals for security decisions—a reviewer should be able
  to verify the entire policy in one glance.
- Keep policy evaluation pure (no I/O or hidden state) and unit-test every allow/deny boundary case directly.

## Network policy: default deny, named allow rules, caller identity in the protocol

Every namespace we run workloads in is default deny, ingress and egress, except DNS
(k8s/platform/network-policy/baseline.yaml). Model in docs/architecture.md "Network security". When you add or change a
workload:

- **New namespace:** copy a `default-deny` + `allow-dns` pair in baseline.yaml for it. Not ate-system (Substrate's) or
  kube-system.
- **New service of ours:** its `networkpolicy.yaml` next to its deployment, `policyTypes: [Ingress, Egress]`, a header
  comment listing every peer and why. Ingress names the caller by namespace + pod labels. Egress names in-cluster peers
  the same way, plus only what it needs from: the Pod Identity agent (`169.254.170.23/32:80`), the kube API ClusterIP
  (`172.20.0.1/32:443`, only if it really uses the kube API), and public HTTPS (`0.0.0.0/0` minus the private/link-local
  `except` list copied from an existing policy, port 443). Never `10.42.0.0/16` or a whole namespace unless the comment
  says why (Prometheus scraping, API-server webhooks). Add it to the `netpol` recipe (ate.just) and update the
  caller's egress rule too: both ends must allow a flow.
- **Third-party chart:** its rules go in k8s/platform/network-policy/. Find what it dials before writing them (netstat
  from an ephemeral container in the pod, as scripts/netpol-probe.py does) and note the date you observed it.
- **Ports are the pod's container port,** not the Service port (`idp:443` is pod `:8443`). vpc-cni matches a Service's
  ClusterIP for podSelector rules and for an `ipBlock` of that ClusterIP; a VPC-CIDR `ipBlock` does not cover ClusterIPs.
- **A server that acts on what the caller says** (identity headers, enrollment, credentials) must also authenticate the
  caller in the protocol, not just by NetworkPolicy: mTLS with the caller's SPIFFE ID pinned (copy
  services/github-credential-provider/main.go `serverTLS`: servicedns serving cert + podidentity trust bundle, files re-read per handshake,
  fail closed at startup), an actor JWT, an HMAC, or a verified ID token. No service mesh (docs/architecture.md says why).
- **Verify:** `just netpol`, then `scripts/netpol-probe.py`. Add rows to its `PROBES` table for every new allow and the
  denies that matter (it is the policy written as tests); change the table with the policy, never to make a run pass.
  It needs a live cluster, so it is not in CI.
- **Public routes:** the edge Gateway's `https` listener admits HTTPRoutes only from the namespaces in its selector
  (k8s/platform/edge/gateway.yaml). Adding one makes its routes public: give it its own auth and add its backend to the
  `edge-proxy` egress rule.

## CI runners: self-hosted, `[self-hosted, quark8s-builder]`

Every workflow runs on the self-hosted runners from github.com/jessegoodier/gh-hosted-runner (private; one always-on VM,
16 CPUs). A new job uses `runs-on: [self-hosted, quark8s-builder]`, not `ubuntu-*`. What differs from GitHub-hosted:

- **No sudo, no apt.** Jobs run as an unprivileged user inside rootless Docker's namespaces. Install tools with a setup
  action or a checksummed download into `$RUNNER_TEMP`; ask for a host package in gh-hosted-runner's `config.env`.
- **No host network.** A job reaches the internet, and ports its own containers publish on its `localhost`. It cannot
  reach the VM, its LAN, Tailscale or metadata. Don't add a step that needs them.
- **One shared Docker daemon and build cache** across concurrent jobs. That's what makes image rebuilds fast (no
  `type=gha` cache). Tag local images per run (`workspace-image-build.yml` uses `LOCAL_SUFFIX`), never
  `docker system prune`, and serialize anything with fixed container names or ports (`kind-pre-release.yml`).
- **arm64 builds run under QEMU** on the same amd64 VM: correct but several times slower than native.
- **Fork PRs need approval** (repo setting: all external contributors) before they run here.

## Before pushing or creating a PR: run what CI runs

`.github/workflows/ci.yml` must stay green and under 5 minutes, with no AWS access. Before pushing or opening a PR:

- Run the pre-commit hooks: `SKIP=terraform_fmt,terraform_validate uvx pre-commit run --all-files` (ruff, gofmt, yaml,
  whitespace, secret scan, and Python tests). Plain `ruff check .` skips extensionless Python like
  `images/base/rootfs/usr/local/bin/workspace-pairing`; pre-commit finds it by shebang.
- Run `go vet ./...` and `go test -race -count=1 ./...` in each `services/<go module>`. A new Go service goes in
  the `go` job's matrix; a new kustomization under `k8s/platform/` is picked up automatically.
- Run `terraform fmt -check -recursive infra/terraform`.
- Consider running `just kind-up` (and `just kind-migrate` if workspace images or templates changed) to test end to end
  locally before opening the PR.

Install the local hooks with `uvx pre-commit install`. Gitleaks scans staged changes at commit time.
CI scans Git history. Run that scan locally with `uvx pre-commit run gitleaks-history --hook-stage manual --all-files`.

## Clean up local branches after PRs merge

After a PR merges, run `git fetch --prune` and delete its local branch once you confirm the final PR changes
landed in the target branch and the local branch has no additional work. Check linked worktrees first. Switch a
clean worktree off the merged branch when it is safe to do so, and leave branches with uncommitted changes or
active worktrees for review.

Use `git branch -d <branch>` for normal deletion. For a squash or rebase merge, confirm the PR is marked merged
and verify the local tip matches the final PR head or that its changes are included in the merge before using
`git branch -D <branch>`. A missing upstream alone is insufficient.

## Rolling out merged changes

- **The EKS API is private by default.** `just kubeconfig` sets up a context that tunnels through SSM (scripts/eks_tunnel.py; needs
  `session-manager-plugin`). If the tunnel fails, fix it; don't open a public endpoint for operators. `api_public_cidrs` is only for a read-only scanner's fixed addresses.
- **Cluster asleep?** `aws eks describe-cluster --name eks-quark8s-1` says ResourceNotFound. A fresh worktree has no
  `.terraform/`: run `just tf-init` first (state is in S3). Before `just wake yes`, review
  `terraform plan -var hibernate=false`; `yes` auto-approves both applies. On a fresh cluster, PR steps like "delete the
  old route" are already moot. In wake's output, `AccessPolicy already exists` is expected (it falls back to update).
- **Image changes:** anything under `images/` merged after the current `IMAGE_VERSION` isn't live until a new image is
  built: `gh workflow run update-workspace-images -f force=true`, merge its PR once its image build passes, then
  `just kind-up` and `just kind-migrate` (EKS: `just ws-deploy` and `just ws-migrate`). A PR that changes `images/` should
  say so in its rollout steps.
- **Substrate changes:** the release is pinned in `k8s/substrate/release.json` (commit, image digests, gVisor sums),
  written only by `scripts/substrate-bump.py`. A merged bump isn't live until `just substrate-mirror`, `terraform apply`
  (`substrate_image_tag`), `just substrate`, then `just ws-deploy` / `just ws-migrate` for the worker image.
- **Downloads by URL** (image build, CI tools) are checked against `images/base/scripts/sha256sums.txt`. After moving a
  version `ARG` by hand, run `scripts/image-checksums.py`; never edit the sums or fetch a checksum at build time.
- **Verify:** nodes and the WorkerPool are Ready (`kubectl get workerpools -A`), and the gateway logs show no
  `idle probe; not suspending` or `eviction probe` warnings a minute after rollout (those mean the image lacks
  `/activity` or `/eviction`).
