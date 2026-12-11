# Roadmap

quark8s is in early development. Local kind clusters are tested end to end; the AWS deployments are under active validation. Items are grouped by priority, without dates, and may shift as we learn. See [docs/architecture.md](docs/architecture.md) for how the system works.

## Available today

- **Workspaces:** Quark and coding agents in the browser, in gVisor sandboxes with a persistent `/home/dev`
- **Deployment:** local kind cluster (with optional GitHub App, SSH gateway, and Prometheus)
- **Onboarding:** self-service workspaces, group-based personas, and admin usage/resource dashboards
- **Credentials:** GitHub tokens and Bob and Kiro API keys injected at the egress layer; never stored inside the sandbox
- **Cost control:** idle and eviction suspend to object storage with automatic resume on next request

## Now: a dependable managed AWS deployment

- **First AWS deployment:** bring up EKS ([managed or minimal](docs/deployment-options.md)) and validate OIDC SSO and Bedrock spend limits end to end
- **Turnkey configuration:** parameterize OIDC issuer, allowed email domains, AWS region, and Bedrock inference profile naming through Terraform/config rather than editing manifests
- **Durable minimal AWS:** persistent workspace and request storage with conditional writes/transactions, plus persistent application encryption keys with rotation
- **Backup and restore:** prove full recovery of workspace records, PostgreSQL, secrets, and the egress CA into a fresh cluster (`minimal-backup`/`restore`/`sleep`/`wake`)
- **Suspend and resume at scale:** validate node drains, cold restores from S3, and workspace density per node
- **Verified identity:** enforce OIDC ID token verification in `workspace-gateway` (`ID_TOKEN_ENFORCE=true`) with `cookie_refresh` aligned to provider token lifetimes
- **CI image publishing to ECR:** automate workspace image builds and digest pinning to ECR from GitHub Actions instead of local pushes
- **Offboarding:** cleanly delete a user's workspace, snapshots, and stored credentials

## Next: ready for more teams

- **Production HA and node tuning:** per-AZ NAT gateways, Multi-AZ RDS, dedicated worker snapshot volumes with `noatime`, and tag-prefix ECR lifecycle policies
- **Autoscaling:** scale worker pools and EKS worker nodes up and down with active workspace demand
- **Workspace disk quotas and CA trust:** enforce disk usage limits on `/home/dev` (`durableDir`) and import the Substrate egress MITM CA into Chrome (NSS) and Java trust stores
- **Security hardening:** WAF and rate limits, mTLS across all internal hops, automatic CA bundle reload in `bedrock-finops-proxy`, and least-privilege gateway permissions
- **Observability and alerting:** OTLP/ADOT metrics and traces for Substrate, plus Alertmanager routing for cluster and workspace alerts
- **Role-specific workspaces:** build, test, and wire the `frontend-dev`, `backend-dev`, and `sre-ops` images into CI, persona templates, and local kind
- **Fleet scaling:** batched workspace migrations (avoiding `staleUpdate` timeouts), shared per-persona templates, LRU credential caching in `bedrock-finops-proxy`, optional Valkey/ElastiCache realtime store, and non-streaming Bedrock `Converse` support
- **Unattended run limits:** cap wall-clock duration and spend per unattended run
- **T3 Code in the browser:** route `t3.<host>` to the workspace's T3 (already in the image, on loopback), add **Open Quark** and **Open T3** links to the dashboard, and sign the browser in with one click: the gateway gets a short-lived token from the workspace (`t3 auth pairing create`) and redirects to T3's `/pair`, and a browser without a T3 session is sent to that button instead of T3's own sign-in page
- **T3 policy load check:** have the image smoke test run `t3 policy show` in the running workspace to prove `t3 serve` loaded `/etc/t3code/policy.json`, not just that the file is valid

## Later

- **Native apps:** Quark desktop and mobile clients over VPC-level VPN
- **T3 app pairing:** pair the T3 Code desktop and mobile apps with a workspace (the image's T3 policy allows browsers only today)
- **SSH for everyone:** open SSH gateway access beyond admins with granular team controls
- **Multiple workspaces:** let any user run multiple workspaces side by side (e.g., per-workspace subdomains). T3's session cookie is per hostname, so T3 in an extra workspace needs its own hostname (or a new sign-in on every switch)
- **Additional LLM providers:** metering and policy enforcement for non-Bedrock enterprise model endpoints
- **Notifications:** Slack or email alerts when unattended runs finish, wait for approval, or reach limits
