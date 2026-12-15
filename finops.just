# bedrock-finops-proxy (services/bedrock-finops-proxy, k8s/platform/bedrock-finops-proxy). Imported by the root
# justfile, which pins AWS_PROFILE/AWS_REGION. Table/bucket names come from `terraform output` (finops.tf).

finops_src := "services/bedrock-finops-proxy"
finops_repo := "platform/bedrock-finops-proxy"
# Content-addressed tag: ECR repos are IMMUTABLE, and this changes whenever any source file does (committed or not).
finops_tag := `find services/bedrock-finops-proxy -type f ! -name '*_test.go' | LC_ALL=C sort | xargs shasum -a 256 | shasum -a 256 | cut -c1-12`

# Unit tests (with the race detector) and vet.
finops-test:
    cd {{finops_src}} && go vet ./... && go test -race -count=1 ./...

# Build the linux/amd64 image locally as bedrock-finops-proxy:<tag>.
finops-build:
    docker buildx build --platform linux/amd64 -f {{finops_src}}/Containerfile -t bedrock-finops-proxy:{{finops_tag}} --load {{finops_src}}

# Build and push to ECR; skipped if the tag already exists (immutable repo).
finops-push: _aws-login
    #!/usr/bin/env bash
    set -euo pipefail
    registry=$(terraform -chdir={{tf_dir}} output -raw ecr_registry)
    if aws ecr describe-images --repository-name {{finops_repo}} --image-ids imageTag={{finops_tag}} >/dev/null 2>&1; then
        echo "{{finops_repo}}:{{finops_tag}} already in ECR"; exit 0
    fi
    # A configured credHelper (e.g. ecr-login) can't store a login ("not implemented"), and doesn't need one.
    if ! jq -e --arg r "$registry" '.credHelpers[$r]' "${DOCKER_CONFIG:-$HOME/.docker}/config.json" >/dev/null 2>&1; then
        aws ecr get-login-password | docker login --username AWS --password-stdin "$registry"
    fi
    docker buildx build --platform linux/amd64 -f {{finops_src}}/Containerfile -t "$registry/{{finops_repo}}:{{finops_tag}}" --push {{finops_src}}

# Push (if needed), then apply the manifests with the image and Terraform names filled in.
finops-deploy: finops-test finops-push
    #!/usr/bin/env bash
    set -euo pipefail
    # A separate assignment, so a missing output (state applied before enable_bedrock existed) fails instead of skipping.
    enable_bedrock=$(terraform -chdir={{tf_dir}} output -raw enable_bedrock)
    if [ "$enable_bedrock" != "true" ]; then
        echo "enable_bedrock is false; skipping bedrock-finops-proxy deploy" >&2
        exit 0
    fi
    tf() { terraform -chdir={{tf_dir}} output -json "$1"; }
    image="$(terraform -chdir={{tf_dir}} output -raw ecr_registry)/{{finops_repo}}:{{finops_tag}}"
    kubectl kustomize k8s/platform/bedrock-finops-proxy | sed \
        -e "s|FINOPS_PROXY_IMAGE|$image|" \
        -e "s|FINOPS_USERS_TABLE|$(tf finops_tables | jq -r .users)|" \
        -e "s|FINOPS_LEDGER_TABLE|$(tf finops_tables | jq -r .ledger)|" \
        -e "s|FINOPS_REALTIME_TABLE|$(tf finops_tables | jq -r .realtime)|" \
        -e "s|FINOPS_PROMPT_LOG_BUCKET|$(terraform -chdir={{tf_dir}} output -raw finops_prompt_log_bucket)|" \
        -e "s|FINOPS_MODEL_PROFILES|'$(tf bedrock_model_profiles | jq -c .)'|" \
        -e "s|FINOPS_INVOKER_ROLE_ARN|$(terraform -chdir={{tf_dir}} output -raw bedrock_invoker_role_arn)|" \
        | kubectl --context {{cluster}} apply -f -
    kubectl --context {{cluster}} -n agent-system rollout status deployment/bedrock-finops-proxy --timeout 5m
