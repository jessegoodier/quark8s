# Agent Substrate (gVisor) on eks-quark8s-1, the release pinned in k8s/substrate/release.json. Imported by the root
# justfile, which pins AWS_PROFILE/AWS_REGION. Every input comes from `terraform output`; see k8s/substrate/README.md.

# One-off: create the Substrate DB roles/schema on RDS from inside the cluster (idempotent).
substrate-db: _aws-login
    scripts/bootstrap_substrate_db.py --context {{cluster}} --profile {{AWS_PROFILE}} --region {{AWS_REGION}} --tf-dir {{tf_dir}}

# Copy the pinned release's images (ghcr -> ECR) and gVisor tarballs (-> S3), each only if it matches release.json.
substrate-mirror: _aws-login
    scripts/mirror_substrate.py images --apply --profile {{AWS_PROFILE}} --region {{AWS_REGION}}
    scripts/mirror_substrate.py gvisor --apply --profile {{AWS_PROFILE}} --region {{AWS_REGION}} --assets-bucket "$(terraform -chdir={{tf_dir}} output -raw substrate_assets_bucket)"

# Install/upgrade Substrate: fresh clone @ the pinned commit + AWS patch + overlay, ate-setup deploy, S3 gVisor
# SandboxConfig, then a check that every running Substrate image is a pinned digest.
# The egress MITM CA is restored from Secrets Manager first (ate-setup keeps an existing one) and backed up after, so a
# wake keeps the CA that resumed workspaces already trust (scripts/egress_ca.py says why).
substrate-install: _aws-login
    scripts/egress_ca.py restore --context {{cluster}} --profile {{AWS_PROFILE}} --region {{AWS_REGION}}
    scripts/install_substrate.py --context {{cluster}} --profile {{AWS_PROFILE}} --region {{AWS_REGION}} --tf-dir {{tf_dir}}
    scripts/egress_ca.py backup --context {{cluster}} --profile {{AWS_PROFILE}} --region {{AWS_REGION}}

# Full reproduction from a Terraform-built cluster with mirrored images/assets.
substrate: substrate-db substrate-install

# Counter demo: create actor, hit it, sync suspend, check S3, resume, check state.
substrate-demo:
    scripts/substrate_counter_demo.py --context {{cluster}} --profile {{AWS_PROFILE}} --region {{AWS_REGION}}

# ---- Workspace actor lifecycle and fleet operations (k8s/workspaces/) ----

# workspace-gateway's users table: workspace.py marks a workspace `updating` there while it moves it to a new template.
ws_users_table := "$(terraform -chdir=" + tf_dir + " output -json finops_tables | jq -r .users)"

# Apply WorkerPool, create atespace u-jesse + template + actor + egress policy, resume (cold boot).
ws-up: _aws-login
    scripts/workspace.py up --context {{cluster}} --users-table "{{ws_users_table}}"

# Forward localhost:18080 to the actor's Quark web app and print the local URL. Ctrl-C stops the proxy.
ws-open port="18080":
    scripts/workspace.py open --context {{cluster}} --port {{port}}

# Sync suspend (snapshot in S3 when it returns). Any request through ws-open resumes it.
ws-suspend:
    scripts/workspace.py suspend --context {{cluster}}

# Resume explicitly (ws-open also resumes on the first connection).
ws-resume:
    scripts/workspace.py resume --context {{cluster}}

# During the switch u-jesse's users get the gateway's "updating" page (a browser reconnect would resume the actor);
# everyone else is unaffected. The gateway redeploy ships the new template for new workspaces. Existing
# gateway-created workspaces stay on their template (`ws-migrate`). Run `just images-bump` first to pick up new
# Claude Code / quark releases.
# Roll out the base image: build + test, push to ECR + pin, move u-jesse to the new template, redeploy the gateway.
ws-deploy: images-base-test images-base-push _aws-login
    scripts/workspace.py up --context {{cluster}} --users-table "{{ws_users_table}}"
    just gateway-deploy

# For images already pushed and pinned (`just images-base-push`), so this skips ws-deploy's local rebuild.
# Roll out pinned images: move u-jesse, deploy the gateway's new templates, migrate everyone.
ws-rollout: ws-up gateway-deploy ws-migrate

# Move every workspace actor to the current template; each shows the gateway's "updating" page until it is moved.
ws-migrate: _aws-login
    scripts/workspace.py migrate --context {{cluster}} --users-table "{{ws_users_table}}"

# Delete the actor INCLUDING /home/dev, its template, atespace and WorkerPool (asks first).
ws-down:
    scripts/workspace.py down --context {{cluster}}

# Egress lockdown on atenet-egress (deny private/link-local/cluster ranges). Apply before any workspace exists.
egress-netpol:
    kubectl --context {{cluster}} apply -f k8s/platform/egress/networkpolicy.yaml

# Every NetworkPolicy: each service's own allow rules first, then the default-deny baseline and third-party rules
# (k8s/platform/network-policy). Needs every namespace to exist (run after the deploys). Verify: scripts/netpol-probe.py
netpol: egress-netpol
    for s in bedrock-finops-proxy github-credential-provider workspace-gateway ssh-gateway; do \
        kubectl --context {{cluster}} -n agent-system apply -f k8s/platform/$s/networkpolicy.yaml; done
    kubectl --context {{cluster}} apply -k k8s/platform/network-policy
