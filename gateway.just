# workspace-gateway (services/workspace-gateway, k8s/platform/workspace-gateway). Imported by the root justfile, which
# pins AWS_PROFILE/AWS_REGION. Same build/push pattern as finops.just.

gateway_src := "services/workspace-gateway"
gateway_repo := "platform/workspace-gateway"
# Content-addressed tag: ECR repos are IMMUTABLE, and this changes whenever any source file does (committed or not).
gateway_tag := `find services/workspace-gateway -type f ! -name '*_test.go' | LC_ALL=C sort | xargs shasum -a 256 | shasum -a 256 | cut -c1-12`

# Unit tests (with the race detector) and vet.
gateway-test:
    cd {{gateway_src}} && go vet ./... && go test -race -count=1 ./...

# Build the linux/amd64 image locally as workspace-gateway:<tag>.
gateway-build:
    docker buildx build --platform linux/amd64 -f {{gateway_src}}/Containerfile -t workspace-gateway:{{gateway_tag}} --load {{gateway_src}}

# Build and push to ECR; skipped if the tag already exists (immutable repo).
gateway-push: _aws-login
    #!/usr/bin/env bash
    set -euo pipefail
    registry=$(terraform -chdir={{tf_dir}} output -raw ecr_registry)
    if aws ecr describe-images --repository-name {{gateway_repo}} --image-ids imageTag={{gateway_tag}} >/dev/null 2>&1; then
        echo "{{gateway_repo}}:{{gateway_tag}} already in ECR"; exit 0
    fi
    # A configured credHelper (e.g. ecr-login) can't store a login ("not implemented"), and doesn't need one.
    if ! jq -e --arg r "$registry" '.credHelpers[$r]' "${DOCKER_CONFIG:-$HOME/.docker}/config.json" >/dev/null 2>&1; then
        aws ecr get-login-password | docker login --username AWS --password-stdin "$registry"
    fi
    docker buildx build --platform linux/amd64 -f {{gateway_src}}/Containerfile -t "$registry/{{gateway_repo}}:{{gateway_tag}}" --push {{gateway_src}}

# Needs the router allowlist from substrate-install and github.tf applied (Pod Identity, KMS key).

# Push (if needed), then apply the manifests with the image and Terraform names filled in.
gateway-deploy: gateway-test gateway-push _aws-login
    #!/usr/bin/env bash
    set -euo pipefail
    # oauth2-proxy's client id is the audience of the ID tokens the gateway verifies (not a secret, but not in git).
    # Read from Secrets Manager: on `just wake` this runs before `just oauth2-proxy` has made the k8s Secret.
    oidc_client_id=$(aws secretsmanager get-secret-value --secret-id {{oauth2_proxy_sm_secret}} --query SecretString --output text | jq -r '."client-id" // empty')
    [ -n "$oidc_client_id" ] || { echo "{{oauth2_proxy_sm_secret}} has no client-id: run \`just oauth2-proxy-secret-import\` first" >&2; exit 1; }
    ecr_registry=$(terraform -chdir={{tf_dir}} output -raw ecr_registry)
    workspace_registry="${QUARK8S_ECR_REGISTRY:-$ecr_registry}"
    image="$ecr_registry/{{gateway_repo}}:{{gateway_tag}}"
    kubectl --context {{cluster}} apply -f k8s/platform/bedrock-finops-proxy/namespace.yaml # ate.dev/api-access label
    kubectl kustomize --load-restrictor LoadRestrictionsNone k8s/platform/workspace-gateway | sed \
        -e "s|WORKSPACE_GATEWAY_IMAGE|$image|" \
        -e "s|QUARK8S_ECR_REGISTRY|$workspace_registry|g" \
        -e "s|GATEWAY_OIDC_CLIENT_ID|$oidc_client_id|" \
        -e "s|GATEWAY_USERS_TABLE|$(terraform -chdir={{tf_dir}} output -json finops_tables | jq -r .users)|" \
        -e "s|GATEWAY_REQUESTS_TABLE|$(terraform -chdir={{tf_dir}} output -json finops_tables | jq -r .requests)|" \
        -e "s|GATEWAY_LEDGER_TABLE|$(terraform -chdir={{tf_dir}} output -json finops_tables | jq -r .ledger)|" \
        -e "s|GATEWAY_REALTIME_TABLE|$(terraform -chdir={{tf_dir}} output -json finops_tables | jq -r .realtime)|" \
        -e "s|GATEWAY_GITHUB_TOKEN_KMS_KEY|$(terraform -chdir={{tf_dir}} output -raw github_token_kms_key_arn)|" \
        | scripts/render_platform_config.py gateway --tf-dir {{tf_dir}} \
        | kubectl --context {{cluster}} apply -f -
    kubectl --context {{cluster}} -n agent-system rollout status deployment/workspace-gateway --timeout 5m

# Shadow-mode evidence for turning on ID_TOKEN_ENFORCE (docs/id-token-enforcement.md), from the last <since> of logs:
# what enforce mode would have refused, how old forwarded tokens got, and how oauth2-proxy's session refreshes went.
gateway-id-token-report since="24h":
    #!/usr/bin/env bash
    set -euo pipefail
    gw=$(kubectl --context {{cluster}} -n agent-system logs -l app=workspace-gateway --since={{since}} --tail=-1 --max-log-requests=10)
    op=$(kubectl --context {{cluster}} -n oauth2-proxy logs -l app.kubernetes.io/name=oauth2-proxy --since={{since}} --tail=-1 --max-log-requests=10)
    # Go durations (1h2m3.5s, -4m0s) in seconds.
    secs='def secs: (if startswith("-") then -1 else 1 end) as $sign | ltrimstr("-")
      | capture("^((?<h>[0-9]+)h)?((?<m>[0-9]+)m)?((?<s>[0-9.]+)s)?$") | $sign * ((.h // "0" | tonumber) * 3600 + (.m // "0" | tonumber) * 60 + (.s // "0" | tonumber));'
    echo "== Requests enforce mode would have refused (logged once a minute per user and reason). Want: none."
    jq -Rr 'fromjson? | select(.msg == "id token check failed") | .reason' <<<"$gw" | sort | uniq -c | sort -rn
    echo "== ID token lifetimes the issuer sets (want all over 1h, twice oauth2-proxy's 30m cookie_refresh):"
    jq -Rr 'fromjson? | select(.msg == "id token ok") | .lifetime' <<<"$gw" | sort | uniq -c
    echo "== Least remaining validity seen when a token was forwarded (want well above 0):"
    jq -Rsr "$secs"' [split("\n")[] | fromjson? | select(.msg == "id token ok")] | sort_by(.remaining | secs) | .[:5][]
      | "\(.remaining) remaining, \(.age) old: \(.email)"' <<<"$gw"
    echo "== oauth2-proxy session refreshes (want refreshes, and no 'not refreshed' or fatal errors):"
    for pattern in "Refreshing session" "Session not refreshed" "Unable to refresh session" "Fatal refresh error"; do
        printf '%6s  %s\n' "$(grep -c "$pattern" <<<"$op" || true)" "$pattern"
    done

# The pinned release's kubectl-ate (k8s/substrate/release.json), shared with scripts/workspace.py; never an older cached build.
gateway_ate := env_var("HOME") + "/.cache/quark8s/kubectl-ate-" + `jq -r '.commit[:7]' k8s/substrate/release.json`

# Build the pinned release's kubectl-ate into ~/.cache/quark8s/ if missing (same commit check as scripts/workspace.py).
[private]
_gateway-ate-bin:
    #!/usr/bin/env bash
    set -euo pipefail
    bin={{ quote(gateway_ate) }}
    [ -x "$bin" ] && exit 0
    commit=$(jq -r '.commit' k8s/substrate/release.json)
    [[ "$commit" =~ ^[0-9a-f]{40}$ ]] || { echo "invalid Substrate commit in k8s/substrate/release.json" >&2; exit 1; }
    d=$(mktemp -d); trap 'rm -rf "$d"' EXIT
    echo "building kubectl-ate @ ${commit:0:7}" >&2
    git clone -q https://github.com/agent-substrate/substrate.git "$d/src"
    git -C "$d/src" checkout -q "$commit"
    head=$(git -C "$d/src" rev-parse HEAD)
    [ "$head" = "$commit" ] || { echo "HEAD $head does not match pinned $commit" >&2; exit 1; }
    mkdir -p "$(dirname "$bin")"
    (cd "$d/src" && go build -o "$bin" ./cmd/kubectl-ate)

# Make workspace-gateway a Substrate global owner (k8s/platform/workspace-gateway/ate-access-policy.yaml).
gateway-ate-owner: _gateway-ate-bin
    {{gateway_ate}} --context {{cluster}} create access-policy --global -f k8s/platform/workspace-gateway/ate-access-policy.yaml \
        || just _gateway-ate-set "$(yq -o json -I0 .bindings k8s/platform/workspace-gateway/ate-access-policy.yaml)"

# Revoke it (the global policy can't be deleted, only emptied). Self-service create and pair stop working.
gateway-ate-owner-revoke: _gateway-ate-bin
    just _gateway-ate-set '[]'

# Replace the global policy's bindings; update needs the live metadata.uid/version as preconditions.
[private]
_gateway-ate-set bindings:
    {{gateway_ate}} --context {{cluster}} get access-policy --global -o yaml | yq '.bindings = {{bindings}}' \
        | {{gateway_ate}} --context {{cluster}} update access-policy --global -f -

# Register an existing workspace for an SSO email (admin; counts toward WORKSPACE_CAP). Example: jane.doe@example.org jane u-jane
gateway-assign email user atespace actor="workspace": _aws-login
    #!/usr/bin/env bash
    set -euo pipefail
    t=$(terraform -chdir={{tf_dir}} output -json finops_tables | jq -r .users)
    now=$(date +%s)
    aws dynamodb transact-write-items --transact-items "$(jq -n --arg t "$t" --arg e "{{email}}" --arg u "{{user}}" \
        --arg a "{{atespace}}" --arg n "{{actor}}" --arg now "$now" '[
      {Put: {TableName: $t, Item: {pk: {S: ("EMAIL#" + $e)}, user: {S: $u}, created: {N: $now}},
             ConditionExpression: "attribute_not_exists(pk)"}},
      {Update: {TableName: $t, Key: {pk: {S: ("USER#" + $u)}}, ConditionExpression: "attribute_not_exists(email)",
                UpdateExpression: "SET email = :e, ws_atespace = :a, ws_actor = :n, ws_status = :r, ws_updated = :now",
                ExpressionAttributeValues: {":e": {S: $e}, ":a": {S: $a}, ":n": {S: $n}, ":r": {S: "ready"}, ":now": {N: $now}}}},
      {Update: {TableName: $t, Key: {pk: {S: "META#workspaces"}}, UpdateExpression: "ADD n :one",
                ExpressionAttributeValues: {":one": {N: "1"}}}}]')"
    echo "{{email}} -> {{atespace}}/{{actor}} (USER#{{user}})"
