# quark8s deployment options

|                                    | Managed AWS (`eks-quark8s-1`)                                            | Minimal AWS (`eks-quark8s-min-1`)                                                                     | Local Kind                                                                  |
| ---------------------------------- | --------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------- |
| Kubernetes                         | Amazon EKS on EC2                                                     | Amazon EKS on EC2, with separate Terraform state and cluster name                                   | Kind on Docker, with Colima on macOS                                        |
| Kubernetes API                     | Private endpoint only, reached through an SSM tunnel                  | Same private endpoint and SSM tunnel                                                                | Local                                                                       |
| Browser access                     | Network Load Balancer, Route 53, ACM, Envoy Gateway, and oauth2-proxy | Same public ingress and SSO stack                                                                   | Local port-forward to `dev-sso`, which injects a configured identity        |
| Substrate database                 | Amazon RDS for PostgreSQL                                             | In-cluster PostgreSQL based on the Kind setup, with TLS and an EBS-backed volume                    | PostgreSQL bundled with Substrate                                           |
| Workspace records and request logs | Amazon DynamoDB                                                       | In-cluster Moto, reached over mutual TLS. Workspace records disappear if the Moto process restarts. | In-memory Moto                                                              |
| Application encryption             | AWS KMS                                                               | Moto KMS. Keys share the emulator’s lifetime.                                                       | In-memory Moto KMS                                                          |
| Runtime secrets                    | Kubernetes Secrets (plus Secrets Manager for OIDC/CA/SSH backups)     | Kubernetes Secrets bootstrapped from an encrypted copy stored outside the cluster                   | Optional Kubernetes Secret `github-app` (from `.env`) or `/quark8s/admin/github` |
| Container images                   | Amazon ECR                                                            | GHCR by default, with ECR and Docker Hub selectable                                                 | `kind-registry` at `localhost:5001`                                         |
| Workspace snapshots                | Amazon S3                                                             | Amazon S3                                                                                           | RustFS                                                                      |
| Bedrock                            | Deployed by the eks-quark8s-1 recipes.                                  | `bedrock_enabled = false` by default                                                                | Omitted                                                                     |
| Monitoring                         | `just monitoring`, included in `just up-all`                            | Optional: `just monitoring-minimal` (same chart). `just grafana-minimal` forwards Grafana           | `just kind-monitoring`, included in `just kind-up-all`. `just kind-grafana` forwards Grafana |
| Lifecycle                          | `just up` (AWS infra), `just up-all` (full stack), `just sleep`, `just wake`, and `just ws-deploy` | `just minimal-plan`, `just minimal-up`, `just minimal-deploy`, `just monitoring-minimal`, and `just minimal-netpol-probe` | `just kind-up`, `just kind-open`, `just kind-migrate`, and `just kind-down` |

## Managed AWS (`eks-quark8s-1`)

```mermaid
flowchart LR
    Browser --> Edge["AWS public edge and SSO"]
    Edge --> App["quark8s and Substrate on EKS"]
    Registry["ECR"] --> App
    App --> DB["RDS PostgreSQL"]
    App --> State["DynamoDB, KMS, and Secrets Manager"]
    App --> Snapshots["S3 workspace snapshots"]
    App -. "when enabled" .-> Bedrock["Bedrock via the FinOps proxy"]
```

## Minimal AWS (`eks-quark8s-min-1`)

```mermaid
flowchart LR
    Browser --> Edge["AWS public edge and SSO"]
    Registry["GHCR by default"] --> App
    Edge --> App
    subgraph EKS["EKS"]
        App["quark8s and Substrate"] --> DB["PostgreSQL on EBS"]
        App --> State["Moto workspace records and application keys"]
        App --> Secrets["Kubernetes Secrets"]
    end
    App --> Snapshots["S3 workspace snapshots"]
    DB -. "planned backups" .-> Backup["Encrypted storage outside EKS"]
    State -. "planned backups" .-> Backup
    Backup -. "bootstrap and restore" .-> Secrets
```

## Local Kind

```mermaid
flowchart LR
    Browser --> Forward["localhost port-forward"]
    Registry["kind-registry"] --> App
    subgraph Kind["Kind"]
        Forward --> SSO["dev-sso"]
        SSO --> App["quark8s and Substrate"]
        App --> DB["Bundled PostgreSQL"]
        App --> Moto["Moto"]
        App --> Snapshots["RustFS workspace snapshots"]
    end
```

## Run minimal AWS

Use this profile for disposable workspaces. A Moto restart loses the registry, request history, metering and application keys. The deploy command detects lost initialized state and stops. S3 workspace snapshots and the PostgreSQL volume can outlive a Moto restart, but they cannot reconstruct the registry or decrypt credentials.

1. Copy [the sample variables](../infra/terraform/envs/eks-quark8s-min-1/example.tfvars) to a local file. Set the Route 53 zone, a dedicated domain and workspace hostname, the registry namespace, the OIDC issuer, and the email domains. The callback is `https://<platform_hostname>/oauth2/callback`. `oidc_groups_claim` and `oidc_allowed_groups` have defaults. Install the AWS Session Manager plugin, which `kubectl` needs to reach the private EKS API. If this account has no Terraform state bucket yet, run `just tf-bootstrap` once. The minimal environment has its own state key and `eks-quark8s-min-1` kube context.
2. Register `https://<workspace-hostname>/oauth2/callback` with the managed cluster’s OIDC provider. If using GitHub, also register `https://<workspace-hostname>/github/callback` with the GitHub App. Encrypt the bootstrap JSON with `age` and keep the encrypted copy outside EKS. Keep the age identity separately and set `MINIMAL_BOOTSTRAP_IDENTITY` to its path for recipient-encrypted files.
3. Authenticate to the selected image registry. For GHCR or Docker Hub, make the published repositories public so EKS and Substrate can pull by digest. First-time GHCR packages may need their visibility set after publishing. The manual `minimal-images` workflow and `just minimal-publish` use the same image naming and build code.

The encrypted JSON has this shape. Omit the `github` object to omit the integration. A restore bundle may also include an `egress_ca` object containing the base64 `data` entries from the Substrate egress CA Secret.

```json
{
  "oidc": {
    "client-id": "<OIDC client ID>",
    "client-secret": "<OIDC client secret>",
    "cookie-secret": "<base64-encoded 32-byte cookie key>"
  },
  "github": {
    "client_id": "<GitHub App OAuth client ID>",
    "client_secret": "<GitHub App OAuth client secret>",
    "slug": "<GitHub App slug>"
  }
}
```

| Command                                                          | Purpose                                                                                                                                 |
| ---------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| `just minimal-plan /path/to/minimal.tfvars`                      | Preview infrastructure and registry selections.                                                                                         |
| `just minimal-up /path/to/minimal.tfvars /path/to/bootstrap.age` | Apply Terraform, install Substrate and quark8s, then configure edge DNS and SSO. Later runs can reuse the in-cluster bootstrap secrets. |
| `just minimal-publish ghcr your-org --github`                    | Build and publish images separately. Omit `--github` when GitHub is disabled. Add `--bedrock` for the optional FinOps image.            |
| `just minimal-deploy`                                            | Roll out images and settings using the applied Terraform configuration. Existing actors stay on their current templates. A later deploy keeps `PROMETHEUS_URL` once monitoring is installed. |
| `just monitoring-minimal`                                        | Install or upgrade Prometheus, Grafana, kube-state-metrics and node-exporter. Reapplies network policy for this VPC, then points workspace-gateway at Prometheus. Workspaces stay as they are. |
| `just grafana-minimal`                                           | Forward Grafana to localhost:3000 and print the admin password. Ctrl-C stops it.                                                        |
| `just minimal-netpol`                                            | Reapply the baseline and minimal-specific network policies.                                                                             |
| `just minimal-netpol-probe`                                      | Verify network policy on the running cluster. Add `--with-github`, `--with-bedrock`, and `--with-monitoring` for the enabled services. |

### Registry and Bedrock

- `image_registry` accepts `ghcr` (default), `dockerhub`, and `ecr`. GHCR and Docker Hub use `registry_namespace` as the public owner. With ECR, Terraform creates the image repositories and uses the account’s ECR registry. In the publishing workflow, Docker Hub uses the `DOCKERHUB_USERNAME` variable and `DOCKERHUB_TOKEN` secret. ECR uses the `MINIMAL_ECR_PUBLISH_ROLE_ARN` secret and an IAM role that trusts the workflow via GitHub OIDC.
- `minimal-up` pins the linux/amd64 digest of the workspace images this repo publishes, `ghcr.io/<owner>/<repo>/workspace-base:<IMAGE_VERSION>` and `workspace-agents:<IMAGE_VERSION>`. Platform images are built from this checkout and pushed to `image_registry` (`registry_namespace` for GHCR/Docker Hub, or the account ECR registry).
- `bedrock_enabled` defaults to `false`. Set it to `true` to enable the proxy, SSO group grant and actor egress rule, tagged application inference profiles and IAM roles. Metering uses Moto. Set `bedrock_prompt_logs = true` separately to retain prompts in S3 for 90 days. Turning off Bedrock leaves the configured log bucket in place.
- Managed (`eks-quark8s-1`) and Kind commands remain available. The minimal environment omits the optional public landing page. Monitoring is optional and uses the same chart as the managed cluster.

### Planned recovery and durability

Tracked in [ROADMAP.md](../ROADMAP.md): add durable workspace and request storage that preserves conditional writes and transactions, plus persistent application encryption keys with rotation. Back up those stores, PostgreSQL, optional metering, bootstrap secrets, and the Substrate egress CA to encrypted storage outside EKS, and verify restoration into a fresh cluster before adding `minimal-backup`, `minimal-restore`, `minimal-sleep`, and `minimal-wake`. The PostgreSQL volume’s availability zone limits failover even with backups.

Before migrating any managed workspaces, rehearse recovery and rollback. Existing managed-cluster ciphertext and KMS-encrypted S3 objects still need their original keys.

See the [AWS architecture](architecture.md), [Kind setup](../README.md), [eks-quark8s-1 recipes](../justfile), [Kind recipes](../kind.just), and [minimal AWS recipes](../minimal.just).
