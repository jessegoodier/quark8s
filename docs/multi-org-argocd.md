# Multi-organization deployment with Terraform, Helm and Argo CD

**Proposed design.** The current [deployment options](deployment-options.md) and recipes remain in effect.
The paths, values and Argo CD objects below describe the target implementation.

Run one Argo CD Application per organization per cluster. Each Application renders the same Helm chart
into a dedicated namespace. An organization can change its identity provider, budget, workspace images
or gateway version without deploying any other organization.

Argo CD changes who deploys and rolls back the software. [Helm renders manifests](https://argo-cd.readthedocs.io/en/stable/user-guide/helm/)
and Argo CD reconciles them. There is no Helm release history to roll back with the Helm CLI.
Operators promote and revert Git commits. Terraform continues to provision AWS resources independently.

## Ownership

| Owner | Scope | Resources |
| --- | --- | --- |
| Cluster Terraform state | One per cluster | VPC, private EKS, SSM access, system and gVisor node groups, ECR, ACM, DNS, Substrate RDS and snapshot storage, cluster IAM |
| Organization Terraform state | One per cluster and immutable org ID | DynamoDB tables, application KMS key, log storage, secret containers, service IAM roles and Pod Identity associations, optional Bedrock profiles and budgets |
| Bootstrap operator | Once per cluster, repeated on recovery | Pinned Argo CD installation, repository access and root Application |
| Platform Applications | Once per cluster | Controllers and CRDs, Substrate, shared WorkerPools, Envoy Gateway, monitoring, secret synchronization and provisioning service |
| Platform-managed org prerequisites | Once per org | Namespace, quotas, baseline policies, approved routes and peer rules, secret bindings and AppProject |
| Organization Application | Once per org | OAuth2 Proxy, workspace gateway, GitHub provider, optional FinOps proxy and SSH gateway, Services, ServiceAccounts, workload policies and workspace configuration |
| Runtime services | Per workspace | Substrate API records, durable homes, identity bindings, user choices, activity and migration state |

Give each object one writer. For example, Terraform supplies the ACM ARN, the platform configures Envoy,
the AWS controller creates the NLB and Terraform publishes DNS once the load balancer exists.
Keep DNS attachment separate from cluster creation to avoid a circular dependency. Keep runtime data
outside Argo CD pruning and the lifecycle of the application namespace.

## Repositories and promotion

Keep application code and charts in this repository. Use a private, platform-controlled GitOps repository
for environment configuration. Start with separate directories in that repository for each cluster.

```text
quark8s/
  infra/terraform/modules/organization/
  infra/terraform/envs/<cluster>/cluster/
  infra/terraform/envs/<cluster>/organizations/<id>/
  charts/quark8s-platform/
  charts/quark8s/
    Chart.yaml
    values.yaml
    values.schema.json
    templates/
    files/workspaces/
  services/
  images/

quark8s-gitops/
  clusters/prod/
    bootstrap/                   # root Application and project
    platform/                    # shared Applications and pinned versions
    prerequisites/acme/          # namespace, AppProject, policy, secret references
    applicationsets/orgs.yaml
    organizations/acme/
      release.yaml               # enable reconciliation after prerequisites pass
      values.yaml                # org preferences
      infrastructure.yaml        # generated, non-secret Terraform outputs
    organizations/globex/
      ...
  clusters/kind/
    ...
```

Use a separate Application for each independently upgraded platform component. Keep the
[Substrate release pin](../k8s/substrate/release.json) authoritative. Generate platform inputs from
that pin. Separate platform, application chart and workspace image promotions. Pin chart source by
commit and container images by digest. A change to the chart on the development branch has no effect
until an org's release pin advances.

## Argo CD reconciliation

Install Argo CD inside the private cluster through the existing SSM access path. Bootstrap from a
trusted operator context. Keep repository credentials outside Git and give Argo read-only access.
The root Application manages platform Applications, organization prerequisites and the ApplicationSet.
Keep Argo administration, project definitions and release registration under platform review.

Use a [Git files generator](https://argo-cd.readthedocs.io/en/stable/operator-manual/applicationset/Generators-Git/)
to discover only release descriptors. A directory containing draft values cannot trigger installation.
For example, the Acme descriptor contains these fields.

```yaml
org: acme
chartRevision: "0123456789abcdef0123456789abcdef01234567" # illustrative Git SHA
```

The following example assumes a protected GitOps main branch, a local cluster destination and
a pre-created project for each organization. Replace the example URLs and SHA before use.

```yaml
apiVersion: argoproj.io/v1alpha1
kind: ApplicationSet
metadata:
  name: quark8s-prod
  namespace: argocd
spec:
  goTemplate: true
  goTemplateOptions: ["missingkey=error"]
  syncPolicy:
    preserveResourcesOnDeletion: true
  generators:
    - git:
        repoURL: https://git.example.com/platform/quark8s-gitops.git
        revision: main
        files:
          - path: clusters/prod/organizations/*/release.yaml
  template:
    metadata:
      name: 'quark8s-{{ .org }}'
    spec:
      project: 'quark8s-{{ .org }}'
      destination:
        server: https://kubernetes.default.svc
        namespace: 'quark8s-{{ .org }}'
      sources:
        - repoURL: https://git.example.com/platform/quark8s.git
          targetRevision: '{{ .chartRevision }}'
          path: charts/quark8s
          helm:
            valueFiles:
              - '$values/clusters/prod/organizations/{{ .org }}/values.yaml'
              - '$values/clusters/prod/organizations/{{ .org }}/infrastructure.yaml'
        - repoURL: https://git.example.com/platform/quark8s-gitops.git
          targetRevision: main
          ref: values
      syncPolicy:
        automated:
          prune: false
          selfHeal: true
          allowEmpty: false
        syncOptions:
          - FailOnSharedResource=true
```

Use [multiple sources](https://argo-cd.readthedocs.io/en/stable/user-guide/multiple_sources/) for a
pinned chart and independently reviewed values. Require both files. Infrastructure values load last.
Reject overlapping keys in CI. Derive the org ID from the registered namespace and validate it against
the descriptor, directory and generated infrastructure metadata.

The templated project field makes the generator repository privileged. Only platform maintainers may
approve descriptors, chart revisions, generated outputs or project changes. Validate IDs against a
registry, reject duplicate IDs and hostnames, and restrict revisions to reviewed releases. Each
[AppProject](https://argo-cd.readthedocs.io/en/stable/user-guide/projects/) allows only the two approved
sources, the exact destination namespace and required namespaced kinds. Deny cluster resources,
Argo objects, namespace changes and arbitrary RBAC. Protect the default project too. Restrict who can
sync, override or delete Applications. Treat chart code as privileged because it selects workload identities.

Start with automatic self-healing and reviewed manual pruning. Review removed resources during every
upgrade, especially obsolete allow policies and routes. Apply the same deletion protections to the root
and prerequisite Applications. [Preserving resources on deletion](https://argo-cd.readthedocs.io/en/stable/operator-manual/applicationset/Application-Deletion/)
leaves workloads running if a descriptor disappears. Alert on orphaned workloads. This setting cannot
protect resources from namespace deletion or an explicit prune.

## Organization configuration

Example proposed values for Acme follow. The chart schema should reject unknown fields and unsafe
defaults. Keep immutable identity, role bindings, approved domains and maximum entitlements under
platform control. Organization preferences can narrow those grants.

```yaml
displayName: Acme Corporation
hostname: acme.quark8s.example.com
auth:
  issuerUrl: https://sso.acme.example.com
  existingSecret: acme-oidc
  allowedGroups: [acme_users, acme_admins]
  adminGroups: [acme_admins]
  multiWorkspaceGroups: [acme_multi_workspace]
gateway:
  replicas: 2
workspaces:
  capacity: 25
  idleTimeout: 30m
  workerPool:
    mode: shared
  orchestrators: [quark, t3, paperclip]
  defaultPersona: base
  personas:
    - name: engineering
      groups: [acme_engineering]
    - name: base
      groups: [acme_users]
  imageCatalogVersion: "v42"
github:
  organization: acme
  existingSecret: github-app
bedrock:
  enabled: true
  allowedGroups: [acme_bedrock_users]
ssh:
  enabled: false
```

The organization Terraform module takes the cluster name, org ID, namespace, GitHub org, enabled AWS
features, budget and retention settings. Extract the org-specific parts of
[FinOps](../infra/terraform/envs/eks-quark8s-1/finops.tf),
[GitHub](../infra/terraform/envs/eks-quark8s-1/github.tf) and
[SSH](../infra/terraform/envs/eks-quark8s-1/ssh.tf). Bind each role to its exact namespace and
ServiceAccount. Keep AWS credentials and Terraform state inaccessible to the chart renderer.

After apply, export an allowlist of outputs into a reviewed GitOps change. Example infrastructure values
use placeholders for AWS identifiers.

```yaml
infrastructure:
  organizationId: acme
  region: us-east-1
  tables:
    users: quark8s-acme-users
    requests: quark8s-acme-requests
  applicationKeyArn: "<org KMS key ARN>"
  promptLogsBucket: "<org log bucket>"
  bedrockProfiles:
    sonnet: "<tagged application inference profile ARN>"
```

Never export raw state, credentials or secret values. Populate Secrets Manager separately and use
platform-managed External Secrets with org-scoped access. Verify secrets are ready before registration.
Follow the [GitHub App rotation procedure](github-app.md) and choose one writer for each managed secret.
For Kind, supply local service endpoints and test secrets instead of AWS bindings.

Provision tagged Bedrock application inference profiles per org using the existing profile creation
workflow and import or reference them from Terraform with one lifecycle owner. Keep the model allowlist
and proxy pricing aligned. Permit only that org's application profiles. Check Bedrock group membership
at claim time, default deny and attach both Bedrock environment and egress rules only on grant.

## Isolation requirements before a second organization

### Substrate authorization

The current [access policy](../k8s/platform/workspace-gateway/ate-access-policy.yaml) grants global
owner to the gateway because creating an atespace requires that privilege. Every existing atespace
is in scope. **Do not duplicate that grant across gateways.** Validate the pinned Substrate version
with two service identities before choosing the final design.

1. Prefer native scoped creation and delegation if the API can enforce org ownership.
2. Otherwise give global creation authority to a single platform provisioning service. Authenticate
   gateways over mTLS with pinned workload identities. Map each caller to an immutable org ID using
   platform-owned registration. Ignore caller-supplied organization claims.
3. Have the service enforce capacity atomically, create atespaces idempotently and grant access only
   to the caller's org resources. Mediate any operation that cannot be delegated narrowly. Test direct
   API access as well as gateway paths. Revoke the old global gateway grant after cutover.
4. If ownership cannot be enforced across creation, routing, credentials, snapshots and lifecycle
   operations, keep independent organizations on separate clusters until the gap is resolved.

Scope user identity by org, issuer and subject. Use stable opaque IDs in atespace names, for example
`o-<org-id>-u-<user-id>`. Bind actor identity, durable homes, snapshots, credentials, billing and
audit events to the same ownership record. Verify ownership on every lookup, including idle scans,
wake scheduling, updates, exports and deletes. Preserve existing IDs through an explicit legacy
ownership mapping during migration. Never infer ownership from a name prefix alone.

### Networking, identity and visibility

- Admit only platform-approved hostnames through the shared [edge](../k8s/platform/edge/gateway.yaml).
  Route each host through its own OAuth2 Proxy. Use distinct cookie secrets, host-only cookies, exact
  callbacks and issuer checks. Keep public routes disabled until authentication passes. Allocate
  separate SSH endpoints or ports before enabling SSH for multiple orgs.
- Apply default deny and DNS before workloads start. Authorize both ends of each flow by namespace,
  pod labels and container port. Authenticate privileged peers in the protocol. Update the baseline,
  edge egress, [probe matrix](../scripts/netpol-probe.py) and deployment recipes together.
- Scope credential requests to verified actor identities and their organization. Keep GitHub App
  installations and tokens separate even when two users have identical names.
- Replace cluster-wide [resource queries](../services/workspace-gateway/resources.go) with enforced
  tenant-scoped access or precomputed aggregates. Reserve global dashboards and raw logs for platform
  operators. Test exports, cost reports and administrative views for cross-org data.
- Separate platform operators from org admins. Preserve the existing admin gates for advanced
  settings and SSH, and the separate extra-workspace entitlement. An org admin has no Argo or
  Kubernetes administration privileges by default.

### Worker capacity and workspace lifecycle

Use a shared pool only after proving actor isolation, per-org credential routing and quota enforcement.
The [current pool](../k8s/workspaces/workerpool.yaml) targets 19 actors per worker. Track aggregate
capacity and rollout headroom separately from org limits. Namespace quotas alone cannot count actors
inside shared workers. Enforce workspace limits at provisioning and resume, including concurrent requests.

For dedicated capacity, provision a tainted node group in Terraform and a platform-owned WorkerPool
with matching selectors and tolerations. Enforce permitted pool selection in provisioning, including
on migration. Dedicated workers still share the control plane. Offer a separate cluster when required.

Package [workspace templates](../k8s/workspaces/template-base.yaml) as configuration. ActorTemplates
and AccessPolicies are Substrate API records. Keep their creation in the runtime or platform reconciler.
Preserve [persona ordering and immutable variants](personas.md), explicit orchestrator choice, durable
homes and existing update locks. Keep Bedrock grants separate from personas. Limit fleet migration
to the selected org and preserve each workspace's orchestrator and grant handling on retry.

## Operating procedures

### Bootstrap and onboard

1. Apply cluster Terraform, establish private access and bootstrap Argo CD. On recovery, restore
   existing data and identity mappings before enabling workspace reconciliation.
2. Sync platform controllers and CRDs first, then Substrate, edge, monitoring and provisioning.
   Verify controller readiness, database connectivity, WorkerPools and capacity. Complete DNS attachment.
   Use explicit readiness checks across Applications. Sync waves only order resources within a sync.
3. Reserve an org ID and hostname. Review the org Terraform plan, apply it and generate infrastructure
   values. Populate secrets and submit prerequisites and preferences without a release descriptor.
4. Verify namespace protections, Pod Identity, secret readiness, project restrictions and Substrate
   registration. Merge the release descriptor. Wait for the generated Application to be Synced and
   Healthy. Test SSO and a disposable workspace through a restricted route before opening access.
5. Check per-org metrics, billing and denied cross-org requests. Record the deployed revisions.
   If onboarding fails, keep ingress closed and retry the failed stage using the same org ID.

### Upgrade and roll back

Build and test once. Promote the reviewed chart SHA to Kind, an internal canary org and then selected
orgs by pull request. Gate each batch on health, SSO, workspace creation, suspend/resume and error
rates. Check compatibility with every deployed chart before upgrading shared services. Use maintenance
windows for disruptive changes. Route emergency changes through Git or pause reconciliation at the
owning ApplicationSet before a manual intervention. Restore reconciliation after recording the fix.

Revert the affected Git pin or values and verify the resulting sync. Reconcile any manually pruned
resources. A Git revert cannot undo a database migration, AWS change or workspace migration. Use
backward-compatible schema changes, independent Terraform plans and tested restore procedures.
Promote workspace images separately through the existing catalog and changelog. Preserve self-service
updates and run explicit org-scoped fleet migrations only after testing home preservation.

### Suspend and retire

Removing a descriptor alone leaves services running. First close routes, disable login and new claims,
stop scheduled wakes, drain actors and verify snapshots and exports. Revoke runtime grants, sessions
and credential access. Remove the descriptor, confirm reconciliation has stopped and explicitly remove
the reviewed application resources. Remove prerequisite resources and namespace last, after checking
for retained volumes and shared dependencies. Keep the ID reserved.

Retain tables, snapshots, encryption keys and logs for the agreed retention period. Require a separate
reviewed Terraform destruction plan after recovery and retention checks. Verify that no other org's
resources appear in that plan. Test both suspension and restoration before offering offboarding.

## Migration from the current deployment

| Phase | Work | Exit criterion |
| --- | --- | --- |
| 1. Inventory | Find fixed namespaces, service DNS, SPIFFE IDs, global queries and scripts. Prototype Substrate authorization first. | Document every shared privilege and prove the proposed boundary with two identities. |
| 2. Terraform | Extract cluster and org modules. Back up state and move or import existing resources under a deployment freeze. | Plans show no unexpected replacement, deletion or IAM expansion. |
| 3. Helm | Render one org with the current names and selectors. Compare against existing Kustomize output. | Current SSO, routing, workspace and billing tests pass in Kind. |
| 4. Argo CD | Bootstrap platform and first org with manual sync and pruning disabled. Stop competing apply recipes before adoption. | Review live diffs, preserve Service identities and confirm one writer per object. |
| 5. Isolation | Implement scoped authorization, identity mapping, policy and scoped migration tooling. | Remove global gateway authority and pass the two-org test suite. |
| 6. EKS pilot | Onboard a second internal org with restricted ingress. Exercise promotion, rollback and retirement. | The first org remains available and its records and homes remain unchanged. |
| 7. Scale | Enable automated sync and self-healing for validated apps. Automate onboarding through reviewed Git changes. | Independent upgrades and recovery are repeatable without cluster-wide redeployment. |

Keep the first installation in its existing namespace during adoption if moving it would change
identities. Treat a later namespace move as a separate cutover with tested rollback. Keep existing
`just` commands for building, planning, rendering and verification. Retire direct apply paths for
Argo-owned resources. Never let an old rollout recipe overwrite all orgs.

## Verification

- In AWS-free CI, lint charts, validate schemas, render two orgs, generate Applications and check
  for duplicate identities, hostnames, shared objects, unapproved sources and cluster-scoped output.
  Test missing secrets, invalid IDs, unapproved models and missing infrastructure values.
- In Kind, reconcile two orgs with the same username and different issuers. Test admin and ordinary
  access, retries, concurrent claims, extra workspaces, all orchestrators, Bedrock denial and durable
  homes. Verify each org can operate its own resources and cannot list, route to, resume, modify,
  export or delete the other's resources, even with its gateway identity.
- Exercise a bad chart pin, Git revert, descriptor removal, orphan detection and org retirement.
  Verify that another org's workloads do not restart and its data remains accessible.
- On a live test cluster, run `just netpol` before adoption or sync equivalent policies through Argo
  after adoption. Run `scripts/netpol-probe.py`, verify Pod Identity and AWS denial boundaries, check
  WorkerPool readiness and inspect gateway logs for idle and eviction probe failures after rollout.
- Before production, record the tested Substrate authorization model, supported version combinations,
  capacity thresholds, backup recovery results and the owners of platform and org approvals.
