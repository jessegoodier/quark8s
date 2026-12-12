# quark8s

quark8s runs browser-accessible coding workspaces on Kubernetes. Each user chooses Quark, T3 Code or Paperclip to orchestrate coding agents. Agent Substrate runs the workspaces in gVisor sandboxes and keeps their files across restarts.

## Choose your orchestrator

At `/quark8s/setup`, pick one app for your workspace. Only the selected app starts.

| ◯ **Quark** | ◯ **T3 Code** | ◯ **Paperclip** |
| :---: | :---: | :---: |
| Organize projects and coordinate agents across tasks. | Start a conversation with a coding agent, with or without a project. | Build a team of agents, assign issues and schedule recurring work. |
| ![Quark project list](services/workspace-gateway/static/quark-preview.png) | ![T3 Code conversation setup](services/workspace-gateway/static/t3-preview.png) | ![Paperclip organization setup](services/workspace-gateway/static/paperclip-preview.png) |
| ↓ **Create Quark workspace** | ↓ **Create T3 Code workspace** | ↓ **Create Paperclip workspace** |

Use **Switch orchestrator** in Dashboard or Settings to change apps later. Save your work first.
The switch stops running tasks and keeps your files in `/home/dev`. Each app keeps its own history
and schedules. Your [persona and Bedrock access](docs/personas.md) stay the same.

## Local kind cluster

You can try quark8s locally without AWS, a registry login, or a GitHub App. Install `just`, `uv`, Go, `kubectl`, and Docker with Buildx. On macOS, also install Colima. The default workspace includes Claude Code and Codex.

- **Linux:** it runs in the local Docker. By default pods get all but 2 of the host's CPUs and half its memory; change that in `just install`, and `just kind-up` resizes the live cluster.
- **macOS:** it needs Colima and runs in its own VM (profile `quark8s-kind`, 8 CPU / 16 GiB, created on first run), so the default Colima VM and its containers are untouched.

Your current Docker and kubectl contexts are restored afterwards. Use `kubectl --context kind-quark8s` to inspect the cluster.

```sh
just install                    # asks for your settings, saves them in .env, and offers to run kind-up
just kind-up                    # creates the cluster and builds workspace images from this checkout
just kind-up-all                # kind-up plus every optional add-on (Prometheus + Grafana usage dashboards; needs helm)
just kind-open                  # http://localhost:8080/quark8s/dashboard (Chrome or Firefox), until Ctrl-C
just kind-as jane@example.com quark8s_users   # until the next kind-up, sign every browser in as someone else (here: not an admin)
just kind-ssh                   # optional: SSH to workspaces, once QUARK8S_SSH is set (`just install`) and kind-up has run
just kind-monitoring            # optional, needs helm: Prometheus + Grafana usage dashboards (/quark8s/admin/resources, kind-grafana)
just kind-grafana               # forward Grafana usage dashboards to http://localhost:3000 and print the admin password
just kind-migrate               # after an image change and kind-up: move existing workspaces to the new image
just kind-down                  # delete the cluster (macOS: stop the VM); `just kind-down all` deletes the cached images too
```

Open the dashboard URL, accept the first-visit notice, then select Quark, T3 Code or Paperclip and create your workspace. Open it from the dashboard. Kind uses a fixed local identity. Keep this endpoint private.

- **Startup screen.** Keep `just kind-open` running while you start or update the cluster in another terminal. It holds the browser port open and reconnects to dev-sso. During a restart the dashboard shows which connection is pending and retries automatically every three seconds. Tailscale Serve can keep pointing at the same port. If `kind-open` itself is stopped, Tailscale can still return a 502.
- **Settings.** `just install` saves them in `.env` (not in git); re-run it to change them. [.env-template](.env-template) lists them all.
- **Personas.** Which tools a workspace has, by group: [docs/personas.md](docs/personas.md).
- **Identity.** `dev-sso` (k8s/kind/base/dev-sso.yaml), an nginx in namespace `oauth2-proxy`, stands in for oauth2-proxy: it overwrites `X-Forwarded-Email`, `-User` and `-Groups` with the identity you gave (`QUARK8S_EMAIL` and `QUARK8S_GROUPS` in `.env`). There is no login and no ID token; the gateway's ID token check is in shadow mode, so it only logs `no Authorization header`. dev-sso exists only under `k8s/kind/`.
- **What's real.** Substrate (kind profile: bundled Postgres, rustfs for snapshots, gVisor without KVM, from the released `ghcr.io/agent-substrate/substrate` images), the gateway built from this checkout, its NetworkPolicy, the `base` and `engineering` personas, idle and eviction suspend. The router allowlist and credential provider match eks-quark8s-1 (`scripts/install_substrate.py`), so identities match EKS.
- **What's faked or smaller.** moto stands in for DynamoDB, KMS and Secrets Manager. Its state is in memory: when its pod restarts (a Docker or VM restart included), the gateway forgets every workspace, so delete the cluster (`just kind-down`) rather than reuse it. One worker; two workspaces of 2 CPU / 4 GiB (`WORKSPACE_CAP=2`). Kind builds workspace images from this checkout and pins them by digest in its local registry. Set `QUARK8S_IMAGES` to use already published images, or clear it to return to local builds.
- **Not here.** The EKS deployment adds group-based Bedrock access, the Bedrock proxy, and the edge gateway.
- **GitHub (optional).** `just kind-github-app <name>` registers your own GitHub App, which can be installed on any account or org ([docs/github-app.md](docs/github-app.md)), and keeps its OAuth client in `~/.config/quark8s/github-app.json`. After that `kind-up` copies it into moto and deploys `k8s/kind/github`: GitHub connect, github-credential-provider and the real egress policy, so git push and Bob work from the workspace. Without it, GitHub is off and egress is plain passthrough.
- `just kind-demo` checks Substrate alone: upstream's counter actor is incremented, sync-suspended to rustfs and resumed with its memory intact. `just kind-up-substrate` installs only Substrate.

For managed AWS (`eks-quark8s-1`) and the minimal AWS option (`eks-quark8s-min-1`), see [Deployment options](docs/deployment-options.md). For what comes next, see the [roadmap](ROADMAP.md).

## How it works

```mermaid
flowchart LR
    User["Browser"] -->|SSO| Gateway["workspace-gateway"]
    Gateway -->|resume and route| Workspace["Per-user workspace<br/>Quark, T3 Code or Paperclip + agents · gVisor<br/>persistent /home/dev"]
    Workspace --> Egress["Substrate egress gateway"]
    Egress -->|actor JWT| FinOps["Bedrock FinOps proxy"] --> Bedrock["Amazon Bedrock"]
    Egress -->|user token injected| GitHub["GitHub"]
    Egress --> Internet["Internet"]
```

1. Sign in through corporate SSO. `workspace-gateway` maps your identity to your workspace and serves the setup pages under `/quark8s/` (workspace creation, GitHub connection, git identity, Bob and Kiro keys).
2. Substrate's router connects to that workspace, resuming it if suspended. HTTP and WebSocket traffic reach the selected orchestrator through `workspace-web` on port 8080; agents and tools run in the container. The Quark desktop/phone apps wait for VPN access at the VPC level. SSH goes through its own gateway ([docs/architecture.md](docs/architecture.md#ssh)) and is off until set up.
3. For workspaces granted Bedrock access, the egress gateway swaps the placeholder token for an actor JWT. The FinOps proxy checks quotas, records usage, and calls Bedrock through tagged application inference profiles.
4. GitHub and Bob requests get the user's token injected at the egress layer by `github-credential-provider`. The sandbox only holds placeholders; tokens and AWS credentials stay outside it.
5. The gateway suspends idle workspaces to S3; the next request resumes them.

`/home/dev` is a Substrate durable directory. It holds repositories, user configuration, and orchestrator state across workspace restarts and image upgrades. Tools baked into the image live under `/usr/local` and `/opt`.

## Repository map

| Path                                                                                  | Purpose                                                                                                        |
| ------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------- |
| [docs/](docs/architecture.md)                                                         | Architecture deep dive, GitHub App setup                                                                       |
| [images/](images/README.md)                                                           | Base, SRE and persona images, installed tools, and smoke checks                                             |
| [services/workspace-gateway/](services/workspace-gateway/README.md)                   | User routing, onboarding, pairing, GitHub OAuth, admin pages, idle suspend                                     |
| [services/bedrock-finops-proxy/](services/bedrock-finops-proxy/README.md)             | Bedrock authentication, quotas, metering, and logging                                                          |
| [services/github-credential-provider/](services/github-credential-provider/README.md) | GitHub token and Bob key retrieval for egress injection                                                        |
| [website/](website/)                                                                  | Landing page (`just website-deploy`)                                                                           |
| [k8s/](k8s/)                                                                          | Platform manifests (`platform/`, incl. monitoring) and workspace templates and egress policies (`workspaces/`) |
| [k8s/substrate/](k8s/substrate/README.md)                                             | Substrate installation and AWS integration                                                                     |
| [infra/terraform/envs/eks-quark8s-1/](infra/terraform/envs/eks-quark8s-1/)                            | Managed AWS (`eks-quark8s-1`) infrastructure                                                                                       |
| [scripts/workspace.py](scripts/workspace.py)                                          | Workspace lifecycle and local access                                                                           |
| [scripts/kind.py](scripts/kind.py), [k8s/kind/](k8s/kind/)                            | quark8s on a local kind cluster without SSO (`just kind-up`, `kind-open`, `kind-as`, `kind-down`)                |

## Common commands

Run from the repository root. Operator commands need the configured AWS credentials and cluster access; the root `justfile` pins the eks-quark8s-1 AWS profile, region, and Kubernetes context. Local image builds require Docker with Buildx.

```sh
just --list            # Available operations
just images-build     # Build base and all persona images locally
just images-lint      # Lint Containerfiles
just ws-open          # Local browser access to the eks-quark8s-1 workspace
just ws-suspend       # Snapshot and suspend the eks-quark8s-1 workspace
just ws-resume        # Resume the eks-quark8s-1 workspace
just gateway-test     # Gateway vet and race tests
just finops-test      # FinOps proxy vet and race tests
just github-test      # GitHub provider and gateway checks
```

## eks-quark8s-1 AWS settings

Copy `infra/terraform/envs/eks-quark8s-1/example.tfvars` to `infra/terraform/envs/eks-quark8s-1/eks-quark8s-1.local.auto.tfvars`.
Set the image-build repository in that gitignored file.

The EKS API has no public endpoint. Install the
[AWS Session Manager plugin](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html):
after `just kubeconfig`, `kubectl` and the recipes open an SSM tunnel through a small bastion by themselves.

The state bucket defaults to the bucket for the AWS account selected by the `default` profile.
The workspace image registry comes from Terraform. Set `QUARK8S_STATE_BUCKET` or `QUARK8S_ECR_REGISTRY`
in the environment when your deployment uses different values.

## Turning eks-quark8s-1 off

`just sleep` suspends every workspace to S3, removes the edge NLB and the monitoring volume, then destroys EKS and the NAT gateway (Terraform `hibernate = true`). RDS keeps running; S3, DynamoDB, KMS keys, Secrets Manager, ECR, ACM and IAM roles are untouched. `just wake` rebuilds the cluster and redeploys Substrate and the platform services; workspaces restore from their S3 memory snapshots on their first request. The egress MITM CA (`ate-system/egress-mitm-ca-pool`) is backed up to Secrets Manager (`agent-platform/egress-mitm-ca-pool`) and restored before Substrate is installed, because resumed processes such as Quark's server keep trusting the CA they started with.

Data stores, KMS keys, secrets and ECR repositories carry `prevent_destroy`, so `terraform destroy` fails instead of deleting them. `just tf-plan` keeps whichever state the environment is in; only `sleep` and `wake` change it.

## Updating the workspace image

1. `just images-bump` updates `CLAUDE_CODE_VERSION`, `BOB_VERSION`, `CODEX_VERSION`, `PI_VERSION`, `KIRO_VERSION`/`KIRO_SHA256`/`KIRO_SHA256_ARM64` in `images/base/Containerfile` to the latest releases, and raises the patch of `IMAGE_VERSION` (the image tag) on every run (`--check` only reports). Quark is built from `QUARK_REF` as it is at image-build time. Runtime auto-updates are disabled, so upgrades happen through image releases.
2. `just ws-deploy` does the rest, step by step:
   - `images-base-test`: builds `workspace/base:<IMAGE_VERSION>` and `workspace/sre:<IMAGE_VERSION>` (semver; each lists its contents in `/versions.txt`) for `linux/amd64` and runs the [smoke checks](images/README.md#smoke-test).
   - `images-base-push`: pushes both tags to ECR (immutable; if present it warns and pins the existing digest, so a rebuild without a bump is not deployed), pins the digests in the persona templates (`k8s/workspaces/template-*.yaml`) and bumps their names (`scripts/workspace.py` and the gateway both read them from there).
   - Scales `workspace-gateway` to 0 so browser reconnects can't resume actors mid-switch, runs `ws-up` (suspend, repoint, resume the eks-quark8s-1 actor; `/home/dev` kept), then `gateway-deploy` (new-workspace template, replicas restored).
3. `scripts/workspace.py migrate` moves the other workspaces to their persona's new template (they cold-boot on next use).
4. Verify the Quark page and the gateway rollout, then commit the bumped templates.

Use `just images-update` (bump + build + test) to check a release before deploying it.

The `update-workspace-images` workflow does step 1 daily: it opens a bump PR and starts `ci-workspace-image-build` on it, which tests the image and publishes it to GHCR. On kind, run `just kind-up` and `just kind-migrate` after updating your checkout. For EKS, continue with step 2 after merging.

A rebuild or gateway deployment alone does not migrate existing actors. `just ws-up` handles the eks-quark8s-1 actor's template migration and `just ws-migrate` every workspace's. During the suspend-and-switch step they mark each workspace `updating`, so the gateway shows its users a status page instead of resuming the actor. Keep the previous template and image digest available for rollback.

The `base` image ships Quark, T3 Code, Paperclip, Claude Code, Codex, Kiro and Bob. The `base` and `engineering` personas use it. `BEDROCK_GROUPS` independently grants access through `bedrock-finops-proxy`. The opt-in `sre` persona adds Pi and the AWS, Google Cloud and Azure CLIs. An admin can create an extra SRE workspace under Advanced settings. See [personas](docs/personas.md).

## Pre-release check

Run **Kind pre-release check** from GitHub Actions on the release candidate. It builds the workspace images from that ref, starts kind, creates a default workspace, and opens Quark in it. It runs on the standard `ubuntu-24.04` runner, which provides 4 CPUs and 16 GB of RAM on public repositories.
