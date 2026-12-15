set dotenv-load

# Optional tfvars file outside tf_dir (e.g. `just tf_vars=temp/new-poc/terraform.tfvars up` or `TF_VARS=...`).
# When set, cluster_name/aws_profile/region in that file drive the just recipes and Terraform backend/var-file.
tf_vars := env("TF_VARS", "")
_tf_vars_abs := if tf_vars != "" { absolute_path(tf_vars) } else { "" }
export TF_VARS := _tf_vars_abs

tf_dir := "infra/terraform/envs/eks-quark8s-1"

_tfvars_read := '''
k="$1"; dir="$2"; explicit="$3"
read_file() {
  [ -f "$1" ] || return 0
  awk -F= -v k="$k" '/^[[:space:]]*($|#|\/\/)/{next}{n=$1;gsub(/^[[:space:]]+|[[:space:]]+$/,"",n);if(n==k){v=substr($0,index($0,"=")+1);if(match(v,/"[^"]*"/))o=substr(v,RSTART+1,RLENGTH-2)}}END{if(o!="")print o}' "$1"
}
{
  if [ -n "$dir" ] && [ -d "$dir" ]; then
    for f in "$dir"/*.local.auto.tfvars; do
      read_file "$f"
    done
  fi
  if [ -n "$explicit" ]; then
    read_file "$explicit"
  fi
} | tail -n1
'''

_cluster_from_vars := shell(_tfvars_read, "cluster_name", tf_dir, _tf_vars_abs)
_profile_from_vars := shell(_tfvars_read, "aws_profile", tf_dir, _tf_vars_abs)
_region_from_vars := shell(_tfvars_read, "region", tf_dir, _tf_vars_abs)

# Use the default AWS profile and region for the managed AWS recipes unless overridden by tf_vars.
export AWS_PROFILE := if _profile_from_vars != "" { _profile_from_vars } else { "default" }
export AWS_REGION := if _region_from_vars != "" { _region_from_vars } else { "us-east-1" }
export AWS_DEFAULT_REGION := AWS_REGION

cluster := if _cluster_from_vars != "" { _cluster_from_vars } else { "eks-quark8s-1" }

import? 'images/images.just'
import 'ate.just'
import 'finops.just'
import 'edge.just'
import 'gateway.just'
import 'ssh.just'
import 'github.just'
import 'monitoring.just'
import 'kind.just'
import 'minimal.just'
import 'website/website.just'

default:
    @just --list

# Logs in (browser) when run from a terminal and the pinned profile's credentials are missing or expired; fails otherwise.
[private]
_aws-login:
    #!/usr/bin/env bash
    aws sts get-caller-identity >/dev/null 2>&1 && exit 0
    echo "AWS profile {{AWS_PROFILE}} is not logged in." >&2
    [ -t 0 ] || exit 1
    aws login --profile {{AWS_PROFILE}} && aws sts get-caller-identity >/dev/null

# Resolve the state bucket from the selected account, with a local override for existing buckets.
[private]
_tf-state-bucket:
    #!/usr/bin/env bash
    set -euo pipefail
    if [[ -n "${QUARK8S_STATE_BUCKET:-}" ]]; then
        printf '%s\n' "$QUARK8S_STATE_BUCKET"
    else
        account=$(aws sts get-caller-identity --query Account --output text)
        [[ "$account" =~ ^[0-9]{12}$ ]]
        printf 'agent-platform-tfstate-%s\n' "$account"
    fi

# One-time: create the versioned, encrypted, private S3 bucket for Terraform state.
tf-bootstrap: _aws-login
    #!/usr/bin/env bash
    set -euo pipefail
    bucket=$(just _tf-state-bucket)
    aws s3api head-bucket --bucket "$bucket" 2>/dev/null || aws s3api create-bucket --bucket "$bucket"
    aws s3api put-bucket-versioning --bucket "$bucket" --versioning-configuration Status=Enabled
    aws s3api put-bucket-encryption --bucket "$bucket" --server-side-encryption-configuration '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
    aws s3api put-public-access-block --bucket "$bucket" --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
    aws s3api put-bucket-tagging --bucket "$bucket" --tagging 'TagSet=[{Key=Project,Value=agent-platform},{Key=ManagedBy,Value=just}]'

[private]
_check-tf-vars:
    #!/usr/bin/env bash
    set -euo pipefail
    [ -z "${TF_VARS:-}" ] || [ -f "$TF_VARS" ] || { echo "tf_vars file not found: $TF_VARS" >&2; exit 1; }

# Bedrock is off unless enable_bedrock = true. An environment that already runs it must opt in, or this plan would
# delete its proxy and invoker roles, Pod Identity association and budget. The prompt-log bucket's prevent_destroy
# would stop that plan too, but with an error that does not say why. `BEDROCK_REMOVE=yes just ...` removes it on purpose.
[private]
_bedrock-guard: _check-tf-vars _aws-login
    #!/usr/bin/env bash
    set -euo pipefail
    {{ if _tf_vars_abs != "" { "var_file=(-var-file='" + _tf_vars_abs + "')" } else { "var_file=()" } }}
    enabled=$(echo 'var.enable_bedrock' | terraform -chdir={{tf_dir}} console "${var_file[@]}")
    if [ "$enabled" = "true" ] || [ "${BEDROCK_REMOVE:-}" = "yes" ]; then
        exit 0
    fi
    state=$(terraform -chdir={{tf_dir}} state list)
    # Either address: state applied before enable_bedrock existed has no [0] yet (finops.tf moves it).
    if grep -Eqx 'aws_iam_role\.bedrock_invoker(\[0\])?' <<<"$state"; then
        echo "Bedrock is set up in {{cluster}}'s state, but enable_bedrock is not true." >&2
        echo "To keep it, add to your tfvars: enable_bedrock = true, and list bedrock_groups in oidc_allowed_groups." >&2
        echo "To remove it on purpose, rerun with BEDROCK_REMOVE=yes (the prompt-log bucket keeps prevent_destroy)." >&2
        exit 1
    fi

# Checks every Terraform plan or apply runs first.
[private]
_tf-preflight: _bedrock-guard _ecr-adopt

# An ECR repository that already exists is reused: the next plan imports it and leaves its images in place.
# A mutable one cannot be reused. It is not deleted unless the operator types yes at the prompt.
[private]
_ecr-adopt: _check-tf-vars _aws-login
    #!/usr/bin/env bash
    set -euo pipefail
    {{ if _tf_vars_abs != "" { "var_file=(-var-file='" + _tf_vars_abs + "')" } else { "var_file=()" } }}
    import_file={{tf_dir}}/zz_ecr_import.tf
    names=$(printf '%s\n' 'jsonencode(sort(tolist(local.ecr_repos)))' \
        | terraform -chdir={{tf_dir}} console "${var_file[@]}" | jq -r 'fromjson | .[]')
    state=$(terraform -chdir={{tf_dir}} state list)
    existing=$(aws ecr describe-repositories --output json)
    adopt=()
    for name in $names; do
        addr="aws_ecr_repository.this[\"${name}\"]"
        if grep -Fxq "$addr" <<<"$state"; then
            continue
        fi
        repo=$(jq -c --arg n "$name" '.repositories[] | select(.repositoryName == $n)' <<<"$existing")
        [ -n "$repo" ] || continue
        mutability=$(jq -r '.imageTagMutability' <<<"$repo")
        if [ "$mutability" != "IMMUTABLE" ]; then
            echo "ECR repository ${name} already exists and is ${mutability}." >&2
            echo "It stays unless you type yes. Deleting it removes its images." >&2
            if [ ! -r /dev/tty ]; then
                echo "No terminal to confirm. Left ${name} in place." >&2
                echo "To replace it: aws ecr delete-repository --repository-name ${name} --force" >&2
                exit 1
            fi
            read -r -p "Delete ${name}? Type yes: " answer </dev/tty
            if [ "$answer" != "yes" ]; then
                echo "left ${name} in place" >&2
                exit 1
            fi
            aws ecr delete-repository --repository-name "$name" --force >/dev/null
            echo "deleted ${name}"
            continue
        fi
        echo "reusing existing ECR repository ${name}"
        adopt+=("$name")
    done
    if [ ${#adopt[@]} -eq 0 ]; then
        rm -f "$import_file"
        exit 0
    fi
    {
        echo "# Generated by just _ecr-adopt. The next apply imports these repositories and does not delete them."
        echo "# Removed once they are in state. Do not edit."
        echo "import {"
        echo "  for_each = toset(["
        for name in "${adopt[@]}"; do
            printf '    "%s",\n' "$name"
        done
        echo "  ])"
        echo "  to = aws_ecr_repository.this[each.key]"
        echo "  id = each.key"
        echo "}"
    } > "$import_file"

tf-init *flags: _check-tf-vars _aws-login
    #!/usr/bin/env bash
    set -euo pipefail
    bucket=$(just _tf-state-bucket)
    terraform -chdir={{tf_dir}} init -upgrade \
        -backend-config="bucket=$bucket" \
        -backend-config="key={{cluster}}/terraform.tfstate" \
        -backend-config="region={{AWS_REGION}}" \
        -backend-config="profile={{AWS_PROFILE}}" \
        {{flags}}

# Plans keep the current awake/asleep state; only `sleep` and `wake` change it.
tf-plan: _check-tf-vars _aws-login _tf-preflight
    #!/usr/bin/env bash
    set -euo pipefail
    var_file=()
    [ -n "${TF_VARS:-}" ] && var_file=(-var-file="$TF_VARS")
    terraform -chdir={{tf_dir}} plan "${var_file[@]}" -var hibernate="$(just _hibernated)" -out=tfplan

tf-apply: _aws-login
    #!/usr/bin/env bash
    set -euo pipefail
    terraform -chdir={{tf_dir}} apply tfplan
    rm -f {{tf_dir}}/zz_ecr_import.tf

# No tf-destroy/down on purpose: data stores, KMS keys, secrets and ECR carry `prevent_destroy`, so `terraform destroy`
# fails at plan time. Use `just sleep`. Deleting the environment for good means removing those guards in a reviewed commit.

# true while asleep: the state has RDS but there is no cluster. A fresh build (no state yet) counts as awake.
# Any other error (expired credentials, throttling) fails instead of guessing, since `true` would plan a teardown.
[private]
_hibernated:
    #!/usr/bin/env bash
    set -euo pipefail
    if err=$(aws eks describe-cluster --name {{cluster}} 2>&1 >/dev/null); then echo false; exit; fi
    grep -q ResourceNotFoundException <<<"$err" || { echo "$err" >&2; exit 1; }
    if terraform -chdir={{tf_dir}} state list | grep -qx 'aws_db_instance.substrate'; then echo true; else echo false; fi

# The EKS API is private: this context opens an SSM tunnel when kubectl or helm needs one (scripts/eks_tunnel.py).
kubeconfig: _aws-login
    scripts/eks_tunnel.py kubeconfig --cluster {{cluster}} --profile {{AWS_PROFILE}} --region {{AWS_REGION}}

# Verify Substrate prerequisites: PodCertificateRequest + ClusterTrustBundle served.
verify-k8s-apis:
    kubectl --context {{cluster}} version
    kubectl --context {{cluster}} api-versions | grep -E '^certificates.k8s.io/' || true
    kubectl --context {{cluster}} api-resources --api-group=certificates.k8s.io -o wide

# Create the eks-quark8s-1 AWS infrastructure and kubeconfig (no in-cluster workloads; use `just up-all` for the full stack).
# github_owner, github_owner_id, github_repo_name, github_repo_id and dns_zone_id in
# infra/terraform/envs/eks-quark8s-1/eks-quark8s-1.local.auto.tfvars configure the image repo and Route 53 zone.
up: _aws-login tf-bootstrap tf-init tf-plan tf-apply kubeconfig verify-k8s-apis github-app-secret

# Provision eks-quark8s-1 and deploy the full platform stack: Terraform, edge + DNS CNAMEs, Substrate mirror + install,
# WorkerPool, FinOps proxy, GitHub credential provider, workspace-gateway, oauth2-proxy, website, monitoring,
# NetworkPolicies, and SSH (per ssh.just). Each Terraform apply asks first; `just up-all yes` skips those prompts.
[doc("Provision eks-quark8s-1 and deploy every platform component and NetworkPolicy. `just up-all yes` skips Terraform prompts.")]
up-all approve="": _check-tf-vars _aws-login
    #!/usr/bin/env bash
    set -euo pipefail
    approve={{ quote(approve) }}
    [ -z "$approve" ] || [ "$approve" = "yes" ] || { echo "approve must be empty or 'yes', not '$approve'" >&2; exit 1; }
    aa="{{ if approve == "yes" { "-auto-approve" } else { "" } }}"
    var_file=()
    [ -n "${TF_VARS:-}" ] && var_file=(-var-file="$TF_VARS")
    # Fail fast before provisioning EKS if out-of-band Secrets Manager secrets required by Terraform and deploys are missing.
    aws secretsmanager describe-secret --secret-id {{oauth2_proxy_sm_secret}} >/dev/null \
        || { echo "{{oauth2_proxy_sm_secret}} missing: run \`just oauth2-proxy-secret <client_id_file> <client_secret_file>\` first" >&2; exit 1; }
    just tf-bootstrap
    just tf-init
    just _tf-preflight
    terraform -chdir={{tf_dir}} apply "${var_file[@]}" -var hibernate=false $aa
    rm -f {{tf_dir}}/zz_ecr_import.tf
    just _deploy-cluster "$approve" true
    # Remind the operator if the pinned base workspace image is not in this account's ECR yet.
    digest=$(sed -nE 's|^  image: QUARK8S_ECR_REGISTRY/workspace/base@(sha256:[0-9a-f]{64}).*|\1|p' k8s/workspaces/template-base.yaml | head -n1)
    if [ -n "$digest" ] && [ -z "${QUARK8S_ECR_REGISTRY:-}" ]; then
        if ! aws ecr describe-images --repository-name workspace/base --image-ids imageDigest="$digest" >/dev/null 2>&1; then
            echo "note: workspace/base@$digest is not in ECR yet; run \`just images-base-test images-base-push gateway-deploy\` before creating workspaces" >&2
        fi
    fi
    echo "up: https://$(terraform -chdir={{tf_dir}} output -raw platform_hostname)"

# Shared by `up-all` and `wake`: deploy edge, DNS CNAMEs, Substrate, WorkerPool, platform services, NetworkPolicies and SSH.
[private]
_deploy-cluster approve="" mirror="false": _aws-login
    #!/usr/bin/env bash
    set -euo pipefail
    aa="{{ if approve == "yes" { "-auto-approve" } else { "" } }}"
    var_file=()
    [ -n "${TF_VARS:-}" ] && var_file=(-var-file="$TF_VARS")
    just kubeconfig
    just verify-k8s-apis
    just edge
    terraform -chdir={{tf_dir}} apply "${var_file[@]}" -var hibernate=false $aa # DNS: the CNAMEs need the NLB `just edge` created
    if [ {{ quote(mirror) }} = "true" ]; then
        just substrate-mirror
    fi
    just substrate egress-netpol gateway-ate-owner
    registry="${QUARK8S_ECR_REGISTRY:-$(terraform -chdir={{tf_dir}} output -raw ecr_registry)}"
    sed "s|QUARK8S_ECR_REGISTRY|$registry|g" k8s/workspaces/workerpool.yaml | kubectl --context {{cluster}} apply -f -
    # A separate assignment, so a missing output (state applied before enable_bedrock existed) stops here.
    enable_bedrock=$(terraform -chdir={{tf_dir}} output -raw enable_bedrock)
    if [ "$enable_bedrock" = "true" ]; then
        just finops-deploy
    fi
    just github-deploy oauth2-proxy website-deploy monitoring
    just netpol
    just ssh-deploy

# Hibernate: block the edge, sync-suspend every actor to S3, then destroy EKS (control plane, nodes, Pod Identity
# associations) and the NAT. Kept: RDS (running), S3, DynamoDB, KMS, Secrets Manager, ECR, ACM, IAM roles, VPC.
# Terraform shows the plan and asks before destroying anything; `prevent_destroy` stops it if a data store is in it.
[doc("Hibernate: suspend every workspace to S3, destroy EKS + NAT. Data, secrets and RDS stay.")]
[confirm("Hibernate eks-quark8s-1? The site goes down, every workspace is suspended, EKS and the NAT are destroyed. Continue?")]
sleep: _aws-login
    #!/usr/bin/env bash
    set -euo pipefail
    kc="kubectl --context {{cluster}}"
    # 0. In-cluster secrets `wake` must not regenerate. Refuse while the cluster copy is the only one.
    aws secretsmanager describe-secret --secret-id {{oauth2_proxy_sm_secret}} >/dev/null \
        || { echo "{{oauth2_proxy_sm_secret}} missing: run \`just oauth2-proxy-secret-import\` first" >&2; exit 1; }
    #    The egress MITM CA: workspaces resume from memory and keep trusting the CA they started with.
    scripts/egress_ca.py backup --context {{cluster}} --profile {{AWS_PROFILE}} --region {{AWS_REGION}}
    # 1. Edge first, so no browser can resume an actor. Deleting the Gateway makes Envoy Gateway delete its
    #    LoadBalancer Service and the AWS LB controller delete the NLB and its security groups. Terraform doesn't own
    #    the NLB, and a leftover one would block the cluster/VPC teardown, so this has to finish while the controller runs.
    lbs=$(aws resourcegroupstaggingapi get-resources --resource-type-filters elasticloadbalancing:loadbalancer \
        --tag-filters Key=agent-platform/edge,Values={{cluster}} --query 'ResourceTagMappingList[].ResourceARN' --output text)
    $kc -n envoy-gateway-system delete gateway edge --ignore-not-found --wait
    $kc -n agent-system delete service -l app=ssh-gateway --ignore-not-found --wait # its NLB too
    for _ in $(seq 60); do
        n=$($kc get svc -A -o json | jq '[.items[] | select(.spec.type == "LoadBalancer")] | length')
        [ "$n" -eq 0 ] && break
        sleep 5
    done
    [ "$n" -eq 0 ] || { echo "LoadBalancer Services still present; not hibernating" >&2; $kc get svc -A | grep LoadBalancer; exit 1; }
    [ -z "$lbs" ] || aws elbv2 wait load-balancers-deleted --load-balancer-arns $lbs
    # Prometheus' EBS volume: deleted while the CSI driver still runs, or it outlives the cluster. History is lost.
    $kc delete namespace monitoring --ignore-not-found --wait
    # 2. Snapshot every running actor to S3 (and scale nodes to 0, which only speeds up the teardown).
    scripts/workspace.py park --context {{cluster}} --yes
    # 3. Destroy the compute.
    var_file=()
    [ -n "${TF_VARS:-}" ] && var_file=(-var-file="$TF_VARS")
    just _tf-preflight
    terraform -chdir={{tf_dir}} apply "${var_file[@]}" -var hibernate=true
    rm -f {{tf_dir}}/zz_ecr_import.tf
    echo "asleep. \`just wake\` restores it."

# Rebuild the cluster and everything in it from Terraform, ECR, RDS and Secrets Manager. Actors restore from their S3
# memory snapshots on their first request, so their processes keep running; `substrate-install` restores the egress
# MITM CA they trust. Each Terraform apply shows its plan and asks first; `just wake yes` skips those prompts.
[doc("Rebuild the cluster after `just sleep`; workspaces restore from S3. `just wake yes` skips the apply prompts.")]
wake approve="": _check-tf-vars _aws-login
    #!/usr/bin/env bash
    set -euo pipefail
    approve={{ quote(approve) }}
    [ -z "$approve" ] || [ "$approve" = "yes" ] || { echo "approve must be empty or 'yes', not '$approve'" >&2; exit 1; }
    aa="{{ if approve == "yes" { "-auto-approve" } else { "" } }}"
    var_file=()
    [ -n "${TF_VARS:-}" ] && var_file=(-var-file="$TF_VARS")
    just _tf-preflight
    terraform -chdir={{tf_dir}} apply "${var_file[@]}" -var hibernate=false $aa
    rm -f {{tf_dir}}/zz_ecr_import.tf
    just _deploy-cluster "$approve" false
    echo "awake: https://$(terraform -chdir={{tf_dir}} output -raw platform_hostname)"

# Park: sync-suspend every running actor (S3 snapshots), then scale all node groups to 0. Control plane, RDS
# and S3 keep billing; the site is down. Run `nodes-up` before any tf-apply while parked.
nodes-down:
    scripts/workspace.py park --context {{cluster}}

# Unpark: node groups back to their Terraform min_size; actors cold-restore from S3 on first request.
nodes-up:
    scripts/workspace.py unpark --context {{cluster}}
