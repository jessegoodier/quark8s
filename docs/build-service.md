# Shared build service: BuildKit for workspaces

**Status: proposed, not built.** This is a future goal: container image builds from workspaces, on shared builders that
are fast because they keep a warm cache and build each architecture on native hardware. [build-service.html](build-service.html)
shows the same design as a diagram.

Workspaces can't build images today. Actors are unprivileged gVisor sandboxes with no container runtime
([images/README.md](../images/README.md)), so builds run in CI. The design keeps that true: the workspace runs only the
buildx client, and the builds run on BuildKit daemons on dedicated nodes. It reuses atenet-egress and the actor JWT, and
adds one small service and the builder nodes.

## The rule

**A builder is shared only by people who already trust each other, and nothing it builds ships to production.**

BuildKit has no tenancy. Everyone who can reach a daemon shares its cache, and its cache can be poisoned (see
[Tenancy](#tenancy-why-one-builder-per-group)). So the unit of sharing is a **build group** (a team), each group gets its
own builders, and images that ship are still built in CI from reviewed code.

## Goals and non-goals

Goals:

- `docker buildx build --platform linux/amd64,linux/arm64 --push` from a workspace, with no Docker daemon in it.
- Fast repeat builds: a warm local cache per group, native amd64 and arm64 nodes (no QEMU), registry-backed cache that
  survives `just sleep`.
- Same security bar as the rest of quark8s: default-deny network, caller identity in the protocol, no AWS credentials in
  the sandbox beyond one narrowly scoped registry token (an exception, see [Registry](#registry-where-images-go)).

Non-goals for the first version:

- Running the built image in the workspace (`--load`, `docker run`): actors have no runtime. Preview environments are a
  separate design.
- Production or release builds. Those stay in GitHub Actions.
- Private dependencies fetched by `RUN` steps on the builder (see [Private dependencies](#private-dependencies)).
- Autoscaling builders to zero.

## How a user builds

Once per workspace (seeded by the image, refreshed by a helper every few hours):

```sh
workspace-build-login            # actor JWT → 12 h client certificate for this user's build group
docker buildx create --name quark8s --driver remote --platform linux/amd64 \
  --driver-opt cacert=…,cert=…,key=…,servername=build-amd64.agent-system.svc.cluster.local \
  tcp://build-amd64.agent-system.svc.cluster.local:8443
docker buildx create --name quark8s --append --driver remote --platform linux/arm64 \
  --driver-opt cacert=…,cert=…,key=…,servername=build-arm64.agent-system.svc.cluster.local \
  tcp://build-arm64.agent-system.svc.cluster.local:8443
```

Then, for every build:

```sh
docker buildx build --builder quark8s --platform linux/amd64,linux/arm64 \
  -t <account>.dkr.ecr.<region>.amazonaws.com/builds/<group>/<name>:<tag> --push .
```

buildx sends each platform to the node that matches it. Both daemons push their layers and per-platform manifests, and
buildx then pushes the multi-arch index itself. That is the same result `workspace-image-build.yml` gets today with two
runners and `buildx imagetools create`.

## Components

```mermaid
flowchart LR
    subgraph Sandbox["workspace actor · gVisor"]
        B["buildx (remote driver)<br/>client cert, 12 h"]
    end
    subgraph Substrate["ate-system"]
        EG["atenet-egress"]
    end
    subgraph Platform["agent-system"]
        BG["build-gateway (new)<br/>cert issuance, group → builder"]
        DB[("DynamoDB users<br/>groups, build access")]
    end
    subgraph Builders["build-system · tainted builder nodes"]
        A["buildkitd amd64 (new)<br/>NVMe cache"]
        R["buildkitd arm64 (new)<br/>NVMe cache"]
    end
    subgraph AWS
        ECR[("ECR builds/&lt;group&gt;/*<br/>build-cache/&lt;group&gt;/*<br/>pull-through mirrors")]
    end
    NET["public internet<br/>apt, npm, PyPI, …"]

    B -->|1 cert request, actor JWT| EG --> BG
    BG -.->|group lookup| DB
    B -->|2 mTLS, passthrough by SNI| EG -->|3| BG
    BG -->|4 mTLS| A & R
    A & R -->|5 RUN steps| NET
    A & R -->|6 layers, cache| ECR
    B -->|7 multi-arch index| EG --> ECR
```

| Component | New or changed | Holds | Cannot |
| --- | --- | --- | --- |
| `build-gateway` | new service, `agent-system` | the build CA key; a client cert the builders trust; the `build-push` role | reach ate-api, KMS, any actor |
| `buildkitd` per group and architecture | new StatefulSets, `build-system` | that group's build cache | reach the kube API, Pod Identity, IMDS, the VPC or any cluster service |
| builder node groups | new, `builders-amd64` and `builders-arm64` | the node role (ECR read, CNI) | run anything but builders: own taint, so `atelet` and workspaces stay off |
| workspace image | adds buildx, `workspace-build-login`, a credential helper | a 12 h client key and cert; an ECR token scoped to its group's repositories | (unchanged otherwise: no runtime, no other AWS credentials) |
| workspace egress policy | adds an `http` rule for `build-gateway` with an actor JWT | (data) | (data) |
| `workspace-gateway` | adds `/quark8s/admin/builds` and `BUILD_GROUPS` | its existing access | (unchanged) |

### Why a gateway, and why a certificate

The obvious path is the one Bedrock uses: the workspace sends a placeholder `Authorization` header and atenet-egress
swaps in an actor JWT. That doesn't work here. Substrate replaces a header only when the request already carries it
(Substrate `docs/guides/egress-credential-injection.md`), and buildx's remote driver sends no `Authorization` header.
BuildKit's API is also long-lived bidirectional gRPC streams, which is a poor fit for an HTTP rule.

What does work with stock buildx is TLS: a `tls_passthrough` rule relays any TLS by SNI on the port the actor dialed
(Substrate `docs/guides/egress-traffic.md`), and the workspace egress policy already has `tlsPassthrough "*"`. So the
workspace makes **one** HTTP call with an actor JWT to get a short-lived client certificate, and every build connection
is then mTLS that `build-gateway` verifies. The private key is generated in the workspace and never leaves it.

`build-gateway` terminates that TLS, checks the certificate against its policy, and relays the bytes to the group's
`buildkitd` over a second mTLS connection with its own client certificate. The daemons trust only the gateway, so the
gateway is the single place that decides who builds where. It doesn't parse BuildKit's gRPC in the first version.

## Flow

```mermaid
sequenceDiagram
    participant W as workspace (buildx)
    participant E as atenet-egress
    participant G as build-gateway
    participant D as DynamoDB users
    participant K as buildkitd (group, arch)
    participant R as ECR

    W->>E: POST /v1/cert (CSR, Authorization: placeholder)
    E->>G: actor JWT (aud build-gateway)
    G->>D: USER#id → groups, build access
    G-->>W: client cert: user, group; 12 h
    W->>E: TLS, SNI build-amd64.agent-system.svc.cluster.local, client cert
    E->>G: passthrough (bytes unread)
    G->>G: verify cert, re-check access (cached 1 min), pick builder by group + SNI
    G->>K: mTLS (gateway cert), relay
    W->>K: Solve + session: context, secrets, registry auth
    K->>K: RUN steps (sandboxed in the daemon's user namespace)
    K->>R: push layers and platform manifest, export cache
    W->>E: push multi-arch index (credential helper token)
    E->>R: passthrough
```

## Security mechanisms

### Who may build: certificate issuance

`POST /v1/cert` on `build-gateway`, reached only through atenet-egress with an actor JWT. A pure policy function,
unit-tested at every boundary:

| Check | Rule | Why |
| --- | --- | --- |
| Token | actor JWT verified against the Substrate IdP JWKS, audience `build-gateway`, `sub` starts with `actor/` | the caller is a real actor, not a pod that reached the port |
| Principal | atespace is `u-<id>`, and `USER#<id>` exists with a ready workspace | only user workspaces build; team agents and anything else fail closed |
| Group | the user's stored SSO groups map to a build group in `BUILD_GROUPS` | sharing is per group, decided by SSO, not by the user |
| Access | admins only at first, the same `isAdmin` check as SSH; the Groups page can disable builds for a person or group | start narrow, like SSH gateway access |
| SSO freshness | an SSO visit within `SSO_STALE_AFTER` (24 h) | the same gate SSH uses for a long-lived credential |
| CSR | ECDSA P-256 key, no requested names or extensions honored | the gateway writes every field of the certificate itself |
| Certificate | subject = user id, build group, actor; 12 h; client-auth only | short enough that losing a snapshot doesn't matter for long |
| Kill switch | `CONFIG#builds.enabled` | one switch stops new certificates and new connections |
| Anything else | refuse | fail closed |

### Who may build: every connection

| Check | Rule | Why |
| --- | --- | --- |
| Certificate | chains to the build CA, client-auth usage, not expired | only issued certificates connect |
| Still allowed | the issuance checks re-run on connect (cached for 1 minute) | removing someone from a group takes effect within a minute, not 12 hours |
| Builder | SNI names a known architecture, and a builder exists for (group, architecture) | the user cannot pick another group's builder |
| Concurrency | at most N open connections per user and M per group | one runaway agent can't starve the group |
| Anything else | close the connection | fail closed |

### Tenancy: why one builder per group

A shared `buildkitd` is shared trust. Anyone who can submit a build to it can affect everyone else's builds:

- **Cache poisoning.** BuildKit leaves the proxy environment out of a step's cache key (`op.Meta.ProxyEnv = nil` in
  BuildKit `solver/llbsolver/ops/exec.go`), so one user can run `RUN curl … | sh` through a proxy they control and
  leave a cached layer that another user's identical step reuses. Imported registry cache (`--cache-from`) is trusted
  the same way.
- **Cache mounts are shared.** `RUN --mount=type=cache` is keyed by its ID, which defaults to the target path, so
  `/root/.cache/go-build` or `~/.npm` is one directory for everyone. `BUILDKIT_CACHE_MOUNT_NS` namespaces it, but the
  client sets it, so it's a convenience, not a boundary.
- **Build history is readable.** The daemon serves build history and its content store to every client (BuildKit
  `control/control.go`), including other users' build arguments and logs. Within a group, pass secrets with `--secret`,
  never `--build-arg`.

So: one pair of daemons per group, sharing within a group is by design, and anything that ships is built in CI. A
group can be a single person when that's the right answer.

### Containment: builder nodes

`RUN` steps are arbitrary code from a workspace, and they run as ordinary containers sharing the builder node's kernel.
The node is the boundary, so builder nodes get nothing worth stealing:

- **Own node groups, own taint** (`quark8s.dev/builder=true:NoSchedule`). `atelet` tolerates only `ate.dev/sandboxClass`
  (Substrate `manifests/ate-install/atelet.yaml`), so it never lands on a builder. It matters: `atelet`'s role can read
  and write every workspace snapshot in S3.
- **User namespace.** `buildkitd` runs with `hostUsers: false`, so it is root only inside its own user namespace
  (BuildKit `examples/kubernetes/*.userns.yaml`). Root in a step isn't root on the node.
- **No credentials in the pod.** No ServiceAccount token (`automountServiceAccountToken: false`), no Pod Identity
  association, IMDSv2 with hop limit 1 (already the node default, `imds_locked`).
- **Registry credentials come from the client,** per build, through BuildKit's session. The daemon holds none.
- **No kube API, no VPC, no cluster services** (NetworkPolicy below).

A kernel exploit on a builder reaches the node role (ECR pull, CNI) and that group's cache. It doesn't reach workspace
snapshots, other groups' caches, or the control plane.

### Builder egress

`RUN` steps share the daemon's network, so the builder's NetworkPolicy is what every build step can reach. That
also means builds don't pass through atenet-egress: no per-actor egress policy, and no GitHub token injection.

| Destination | Allowed | Why |
| --- | --- | --- |
| public internet, TCP 443 | yes | registries, package indexes, downloads |
| public internet, TCP 80 | yes | `apt` and other package mirrors still use plain HTTP; without it most Dockerfiles fail |
| cluster DNS | yes | name resolution |
| ECR and pull-through mirrors | yes (public 443) | layers and cache |
| VPC, Service CIDR, IMDS, Pod Identity, link-local | no | the usual `except` list; a build step must not reach the cluster |
| `build-gateway` | ingress only | the daemons accept connections, never dial it |

### Private dependencies

The workspace's GitHub token is injected at atenet-egress, and builds don't pass through it, so a `RUN go mod download`
of a private module fails on the builder. In the first version, fetch private dependencies in the workspace (where the
token works) and `COPY` them in, or vendor them. A build-side credential path is an open question.

### Registry: where images go

ECR, in two prefixes per group created by Terraform:

- `builds/<group>/<name>`: images, immutable tags, lifecycle keeps the last 30 per repository.
- `build-cache/<group>/<name>`: `--cache-to type=registry,mode=max,image-manifest=true,oci-mediatypes=true`, mutable
  tags (cache refs are overwritten), expire after 14 days.

ECR authenticates with Basic auth, so whatever pushes needs a real token. A credential helper in the workspace
(`docker-credential-quark8s`) asks `build-gateway` (actor JWT again) for one. The gateway assumes a `build-push` role with a
session policy limited to that group's two prefixes and returns the ECR token. buildx hands it to the daemon for the
push and uses it itself for the index.

This is the one exception to "no credentials in the sandbox": a 12-hour registry token that can push only to the
group's own repositories. It can't read other groups' images, deploy anything, or reach any other AWS API. Images in
`builds/` are never deployed by quark8s.

Pull-through cache rules mirror Docker Hub, `public.ecr.aws`, `ghcr.io` and `quay.io` into ECR. Every builder egresses
through the one NAT gateway, so anonymous Docker Hub pulls would hit its rate limit quickly. `buildkitd.toml` points its
`mirrors` at them.

### Platform: caller identity on every new hop

| Hop | Transport | Caller authenticated by |
| --- | --- | --- |
| actor → atenet-egress → build-gateway `:8080` (`/v1/cert`, `/v1/registry-token`) | HTTP (Nitro) | actor JWT, audience `build-gateway` |
| actor → atenet-egress → build-gateway `:8443` | mTLS end to end (passthrough) | client certificate from the build CA |
| build-gateway → buildkitd `:1234` | mTLS | gateway client certificate; the daemon's `--tlscacert` trusts only it |
| build-gateway → DynamoDB, STS | HTTPS | Pod Identity role |
| buildkitd → ECR | HTTPS | the client's token, per build |
| buildx (actor) → atenet-egress → ECR (index push) | TLS passthrough | the same token |

### Network policy

- New namespace `build-system`: a `default-deny` + `allow-dns` pair in `k8s/platform/network-policy/baseline.yaml`.
- `build-gateway` (`k8s/platform/build-gateway/networkpolicy.yaml`): ingress from atenet-egress pods on `:8080` and
  `:8443`; egress to the builders on `:1234`, DynamoDB and STS (public 443 with the usual `except` list) and the Pod
  Identity agent.
- `buildkitd` (`k8s/platform/builders/networkpolicy.yaml`): ingress from `build-gateway` only; egress per the table
  above.
- `atenet-egress` (`k8s/platform/egress/networkpolicy.yaml`): add `build-gateway` `:8080` and `:8443`.
- Add both to the `netpol` recipe. `scripts/netpol-probe.py` gets rows for each allow and for the denies that matter: a
  workspace worker and any new pod to `buildkitd`; `buildkitd` to the kube API, IMDS, Pod Identity, ate-api,
  `bedrock-proxy` and a workspace; `build-gateway` to ate-api and KMS.

### Abuse, cost and audit

- Every connection is logged with user, group, architecture, duration and bytes. buildkitd's Prometheus metrics give
  per-daemon load. The admin page shows recent builds per group.
- Builders are always on while the cluster is awake and go away with it on `just sleep`.
- buildkitd's garbage collection (`gckeepstorage` / `maxUsedSpace`) keeps the cache within the NVMe disk.
- One kill switch, `CONFIG#builds.enabled`, checked on issuance and on every connection.

## What makes it fast

| Layer | Effect | Note |
| --- | --- | --- |
| Native nodes per architecture | no QEMU; arm64 builds as fast as amd64 | the biggest win for multi-arch |
| Warm local cache on NVMe | unchanged steps don't run again, for anyone in the group | one daemon per (group, architecture), so every build hits the same cache |
| Concurrent builds share work | two people building the same base at once run its steps once | BuildKit deduplicates in-flight steps |
| Registry cache in ECR | a cold daemon (after `just sleep` or a node replacement) starts warm | `mode=max` exports intermediate layers too |
| Pull-through mirrors | base image pulls stay in the region and off Docker Hub's limits | ECR layer downloads use the existing S3 gateway endpoint |
| Cache mounts | package manager caches persist between builds in the group | shared within the group by design |
| Incremental context | buildx sends only files that changed since the last build | build contexts still pass through atenet-egress; see open questions |

## Sizing and cost

One builder per node, with the NVMe instance store as the BuildKit root (RAID0 via nodeadm local storage). Nitro
instances, so traffic between nodes is encrypted in the VPC like the rest of the cluster. On-demand list prices, from:

| Per group (amd64 + arm64) | Per node | NVMe | Hourly | ~Monthly, always on |
| --- | --- | --- | --- | --- |
| m6id.2xlarge + m7gd.2xlarge | 8 vCPU, 32 GiB | 474 GB | $0.47 + $0.43 | ~$660 |
| c8id.4xlarge + c8gd.4xlarge | 16 vCPU, 32 GiB | 950 GB | $0.89 + $0.78 | ~$1,220 |

amd64 only halves it. Several small groups could share a node with one daemon each (separate caches, shared kernel).

## Data

| Store | What | Writer |
| --- | --- | --- |
| DynamoDB users | `CONFIG#builds` (enabled, group map overrides), per-user build disable flags | workspace-gateway admin pages |
| Secrets Manager | build CA key, gateway client key for the daemons | Terraform (`prevent_destroy`) |
| ECR | `builds/<group>/*`, `build-cache/<group>/*`, pull-through repositories | builds; Terraform creates the repositories |
| builder NVMe | local BuildKit cache | buildkitd; lost when the node goes |

## Changes to existing code

- `images/`: buildx (standalone or the Docker CLI plugin, no daemon) in `base/mise.toml`;
  `/usr/local/bin/workspace-build-login` and `docker-credential-quark8s`; the entrypoint seeds the `quark8s` builder.
  `images/README.md`'s "no container runtime" stays true.
- `k8s/workspaces/egress-policy.yaml`: an `http` rule for `build-gateway.agent-system.svc.cluster.local:8080` with
  `actorJwt` audience `build-gateway`. The `:8443` connections already match `tlsPassthrough "*"`.
- New: `services/build-gateway` (CI `go` matrix), `k8s/platform/build-gateway/`, `k8s/platform/builders/` (StatefulSet
  per group and architecture, `buildkitd.toml`, NetworkPolicy).
- `services/workspace-gateway`: `BUILD_GROUPS` (SSO group → build group, like `PERSONA_GROUPS`), build access on the
  Groups page, and `/quark8s/admin/builds` (`isAdmin`, `adminBar`, settings theme): groups, builders, recent builds, the
  kill switch.
- Terraform (`infra/terraform/envs/eks-quark8s-1`): `builders-amd64` and `builders-arm64` node groups (taint, label, NVMe
  local storage, `imds_locked`), ECR repositories and lifecycle rules, pull-through cache rules (Docker Hub credentials
  in Secrets Manager), the `build-push` role, the `build-gateway` Pod Identity role, the CA secret.
- `scripts/netpol-probe.py` rows and the `netpol` recipe in `ate.just`.

## Local kind cluster

One `buildkitd` for the host's architecture, privileged inside kind, no second architecture (on an arm64 Mac, amd64
would need QEMU and isn't offered). The same gateway, certificates and egress rule, so the whole path runs locally,
pushing to `kind-registry`.

## Rollout

1. **Spike, nothing merged.** One amd64 `buildkitd` on a temporary tainted node, a certificate issued by hand, buildx in
   one workspace. Prove: a 30-minute build survives the path through atenet-egress; `hostUsers: false` works on the
   AL2023 nodes; warm-cache timings against GitHub Actions; atenet-egress CPU during a large context upload.
2. **amd64, admins only,** one build group, pushes to `builds/admins/*`.
3. **arm64 and multi-platform builds.**
4. **More groups,** registry cache export and pull-through mirrors.
5. **Later:** scale builders to zero when idle, build-side private dependencies, per-user ephemeral builders for
   untrusted groups.

## Open questions

- **Trust groups.** Which SSO groups map to which build group? Is anyone's group a single person?
- **Registry.** ECR as above, or GHCR? GHCR's token exchange would keep the real credential out of the sandbox
  (egress could inject the GitHub token into `ghcr.io/token`), but the workspace GitHub App doesn't request `packages`,
  and GitHub App user tokens' GHCR push support needs testing.
- **Does an ECR authorization token honor the session policy** of the role session that requested it? The design
  depends on it; test before relying on it.
- **Running images.** Do users need to run what they build? If so, that is a preview-environment design, not this one.
- **Private dependencies.** Is "fetch in the workspace, `COPY` in" enough, or do builds need a token?
- **arm64.** EKS nodes are all amd64; arm64 images are used only for kind on arm64 Macs. Who needs it on day one?
- **Throughput through atenet-egress.** Every build context and index push passes through it (one replica by default).
  Measure in the spike; it may need more replicas or resources.
- **Idle suspend mid-build.** A build started by an agent counts as activity; one started by hand in a terminal doesn't
  (`/activity` sees Quark runs and SSH input). The idle controller could suspend the workspace and cut the build.
- **Concurrency limits.** Per-user and per-group connection caps, and `max-parallelism` per daemon.

## Alternatives considered

- **One shared daemon for everyone.** Fastest cache, but one workspace could poison every other user's builds
  ([Tenancy](#tenancy-why-one-builder-per-group)).
- **buildx's `kubernetes` driver.** It creates builder pods through the kube API, which workspaces can't reach.
- **Docker or Podman in the workspace.** gVisor actors are unprivileged and have no runtime; a nested runtime in gVisor
  is slow and fragile.
- **One builder pod per build** (kaniko style). Isolated, but every build starts cold, which defeats the goal.
- **A managed service** (Depot, Docker Build Cloud). Quickest to adopt and fast, but source code leaves the VPC, and
  access is checked outside quark8s's SSO.
