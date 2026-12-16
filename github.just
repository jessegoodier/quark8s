# github-credential-provider (services/github-credential-provider, k8s/platform/github-credential-provider) and the
# GitHub onboarding in workspace-gateway. Imported by the root justfile, which pins AWS_PROFILE/AWS_REGION. Same
# build/push pattern as finops.just. Infra: infra/terraform/envs/eks-quark8s-1/github.tf. Docs: docs/github-app.md.

github_src := "services/github-credential-provider"
github_repo := "platform/github-credential-provider"
# Content-addressed tag: ECR repos are IMMUTABLE, and this changes whenever any source file does (committed or not).
github_tag := `find services/github-credential-provider -type f ! -name '*_test.go' | LC_ALL=C sort | xargs shasum -a 256 | shasum -a 256 | cut -c1-12`

# Unit tests (race detector) and vet for the provider and the gateway's GitHub onboarding.
github-test: gateway-test
    cd {{github_src}} && go vet ./... && go test -race -count=1 ./...

# Build the linux/amd64 image locally as github-credential-provider:<tag>.
github-provider-build:
    docker buildx build --platform linux/amd64 -f {{github_src}}/Containerfile -t github-credential-provider:{{github_tag}} --load {{github_src}}

# Build and push to ECR; skipped if the tag already exists (immutable repo).
github-provider-push: _aws-login
    #!/usr/bin/env bash
    set -euo pipefail
    registry=$(terraform -chdir={{tf_dir}} output -raw ecr_registry)
    if aws ecr describe-images --repository-name {{github_repo}} --image-ids imageTag={{github_tag}} >/dev/null 2>&1; then
        echo "{{github_repo}}:{{github_tag}} already in ECR"; exit 0
    fi
    if ! jq -e --arg r "$registry" '.credHelpers[$r]' "${DOCKER_CONFIG:-$HOME/.docker}/config.json" >/dev/null 2>&1; then
        aws ecr get-login-password | docker login --username AWS --password-stdin "$registry"
    fi
    docker buildx build --platform linux/amd64 -f {{github_src}}/Containerfile -t "$registry/{{github_repo}}:{{github_tag}}" --push {{github_src}}

# Push (if needed), then apply with the image and Terraform names filled in. Needs github.tf applied.
github-provider-deploy: github-test github-provider-push
    #!/usr/bin/env bash
    set -euo pipefail
    image="$(terraform -chdir={{tf_dir}} output -raw ecr_registry)/{{github_repo}}:{{github_tag}}"
    kubectl --context {{cluster}} apply -f k8s/platform/bedrock-finops-proxy/namespace.yaml # agent-system + ate.dev/api-access
    kubectl kustomize k8s/platform/github-credential-provider | sed \
        -e "s|GITHUB_PROVIDER_IMAGE|$image|" \
        -e "s|GITHUB_USERS_TABLE|$(terraform -chdir={{tf_dir}} output -json finops_tables | jq -r .users)|" \
        -e "s|GITHUB_TOKEN_KMS_KEY|$(terraform -chdir={{tf_dir}} output -raw github_token_kms_key_arn)|" \
        | kubectl --context {{cluster}} apply -f -
    kubectl --context {{cluster}} -n agent-system rollout status deployment/github-credential-provider --timeout 5m

# Substrate's --credential-provider (just substrate-install) and the workspace (just ws-up) are separate steps.

# Sync optional .env GitHub App credentials (QUARK8S_GITHUB_APP_*) to Secret/agent-system/github-app (no-op if unset).
github-app-secret:
    scripts/github_app_secret.py apply --context {{cluster}}

# Everything GitHub, in order: optional secret sync, provider, gateway (onboarding), egress lockdown rule.
github-deploy: github-app-secret github-provider-deploy gateway-deploy egress-netpol

# Show a user's GitHub connection state (never the tokens): just github-status jane-doe
github-status user: _aws-login
    aws dynamodb get-item --table-name "$(terraform -chdir={{tf_dir}} output -json finops_tables | jq -r .users)" \
        --key '{"pk":{"S":"USER#{{user}}"}}' --consistent-read \
        --projection-expression 'github_login, github_status, github_ver, github_access_exp, github_refresh_exp, github_updated' \
        --output json | jq '.Item // "not connected" | with_entries(.value |= (.S // .N))'
