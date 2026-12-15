# Edge: AWS Load Balancer Controller + Envoy Gateway + the NLB-backed Gateway (k8s/platform/edge).
# Imported by the root justfile, which pins AWS_PROFILE/AWS_REGION. IAM role and ACM cert: infra/terraform/envs/eks-quark8s-1/edge.tf.

lbc_chart_version := "3.6.3"
envoy_gateway_version := "v1.10.0"

# Install/upgrade LBC and Envoy Gateway, apply the Gateway, and print the NLB hostname for the CNAME.
edge:
    #!/usr/bin/env bash
    set -euo pipefail
    out() { terraform -chdir={{tf_dir}} output -raw "$1"; }
    helm repo add eks https://aws.github.io/eks-charts >/dev/null 2>&1 || true
    helm repo update eks >/dev/null
    helm --kube-context {{cluster}} upgrade --install aws-load-balancer-controller eks/aws-load-balancer-controller \
        --version {{lbc_chart_version}} -n kube-system -f k8s/platform/edge/aws-load-balancer-controller.values.yaml \
        --set clusterName={{cluster}} --set region="$AWS_REGION" --set vpcId="$(out vpc_id)" --wait
    helm --kube-context {{cluster}} upgrade --install eg oci://docker.io/envoyproxy/gateway-helm \
        --version {{envoy_gateway_version}} -n envoy-gateway-system --create-namespace --wait
    # NLB -> Envoy TLS certificate. The NLB accepts any target certificate, so self-signed is enough; created once.
    if ! kubectl --context {{cluster}} -n envoy-gateway-system get secret edge-backend-tls >/dev/null 2>&1; then
        d=$(mktemp -d); trap 'rm -rf "$d"' EXIT
        openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=edge.envoy-gateway-system" \
            -keyout "$d/key" -out "$d/crt" 2>/dev/null
        kubectl --context {{cluster}} -n envoy-gateway-system create secret tls edge-backend-tls --cert="$d/crt" --key="$d/key"
    fi
    sed -e "s|EDGE_ACM_CERT_ARN|$(out edge_acm_certificate_arns)|" \
        -e "s|agent-platform/edge=eks-quark8s-1|agent-platform/edge={{cluster}}|" k8s/platform/edge/gateway.yaml | kubectl --context {{cluster}} apply -f -
    kubectl --context {{cluster}} -n envoy-gateway-system wait gateway/edge --for=condition=Programmed --timeout=5m
    echo "NLB for $(out platform_hostname) (Route 53 CNAME: just tf-plan && just tf-apply): $(kubectl --context {{cluster}} -n envoy-gateway-system get gateway edge -o jsonpath='{.status.addresses[0].value}')"

oauth2_proxy_chart_version := "10.7.4"

# The OIDC client lives in Secrets Manager (JSON: client-id, client-secret, cookie-secret), outside Terraform like
# agent-platform/github-app, so it survives `just sleep`. The k8s Secret oauth2-proxy/oauth2-proxy is a copy of it.
# Values only ever travel through files and stdin, never through argv or the terminal.
oauth2_proxy_sm_secret := "agent-platform/oauth2-proxy"

# Store (or rotate) the OIDC client from two files. Keeps the existing cookie-secret, so sessions stay valid.
[doc("Store or rotate the OIDC client in Secrets Manager from two files, then sync it to the cluster.")]
oauth2-proxy-secret client_id_file client_secret_file: _aws-login
    #!/usr/bin/env bash
    set -euo pipefail
    s={{oauth2_proxy_sm_secret}}
    if aws secretsmanager describe-secret --secret-id "$s" >/dev/null 2>&1; then
        cookie=$(aws secretsmanager get-secret-value --secret-id "$s" --query SecretString --output text | jq -r '."cookie-secret"')
    else
        cookie=$(openssl rand -base64 32 | tr -- '+/' '-_')
    fi
    printf '%s' "$cookie" | jq -Rs --rawfile id "{{client_id_file}}" --rawfile sec "{{client_secret_file}}" \
        '{"client-id": ($id | rtrimstr("\n")), "client-secret": ($sec | rtrimstr("\n")), "cookie-secret": .}' | just _oauth2-proxy-secret-put
    just oauth2-proxy-secret-sync

# One-off migration: copy the Secret currently in the cluster into Secrets Manager (run before the first `just sleep`).
oauth2-proxy-secret-import: _aws-login
    kubectl --context {{cluster}} -n oauth2-proxy get secret oauth2-proxy -o json \
        | jq '.data | {"client-id", "client-secret", "cookie-secret"} | map_values(@base64d)' | just _oauth2-proxy-secret-put

# Write the k8s Secret from Secrets Manager (`just oauth2-proxy` runs this first).
oauth2-proxy-secret-sync: _aws-login
    kubectl --context {{cluster}} create namespace oauth2-proxy --dry-run=client -o yaml | kubectl --context {{cluster}} apply -f -
    aws secretsmanager get-secret-value --secret-id {{oauth2_proxy_sm_secret}} --query SecretString --output text \
        | jq '{apiVersion: "v1", kind: "Secret", type: "Opaque", metadata: {name: "oauth2-proxy", namespace: "oauth2-proxy"}, stringData: .}' \
        | kubectl --context {{cluster}} apply -f -

# stdin: the secret JSON. Creates the secret on first use, otherwise adds a new version.
[private]
_oauth2-proxy-secret-put:
    #!/usr/bin/env bash
    set -euo pipefail
    s={{oauth2_proxy_sm_secret}}
    v=$(jq -ce 'select([."client-id", ."client-secret", ."cookie-secret"] | all(type == "string" and . != ""))') \
        || { echo "secret JSON is missing a value; nothing written" >&2; exit 1; }
    if aws secretsmanager describe-secret --secret-id "$s" >/dev/null 2>&1; then
        printf '%s' "$v" | aws secretsmanager put-secret-value --secret-id "$s" --secret-string file:///dev/stdin >/dev/null
    else
        printf '%s' "$v" | aws secretsmanager create-secret --name "$s" --description "oauth2-proxy OIDC client + cookie secret ({{cluster}})" \
            --tags Key=Project,Value=agent-platform Key=ManagedBy,Value=just --secret-string file:///dev/stdin >/dev/null
    fi
    echo "stored $s"

# oauth2-proxy behind the edge Gateway, upstream workspace-gateway.
oauth2-proxy: oauth2-proxy-secret-sync
    helm repo add oauth2-proxy https://oauth2-proxy.github.io/manifests >/dev/null 2>&1 || true
    helm repo update oauth2-proxy >/dev/null
    scripts/render_platform_config.py oauth2-proxy --tf-dir {{tf_dir}} \
        | helm --kube-context {{cluster}} upgrade --install oauth2-proxy oauth2-proxy/oauth2-proxy \
            --version {{oauth2_proxy_chart_version}} -n oauth2-proxy --create-namespace \
            -f - --wait
