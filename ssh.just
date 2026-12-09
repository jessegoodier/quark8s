# SSH to workspaces (services/workspace-gateway/ssh_gateway.go, k8s/platform/ssh-gateway). Imported by the root justfile.
# Local cluster: QUARK8S_SSH in .env and `just kind-ssh` instead.

# How the eks-quark8s-1 SSH gateway is reached. Change it here, so it is reviewed and `just wake` keeps it.
#   disabled   no SSH
#   public     internet-facing load balancer
#   vpn        internal load balancer, only from ssh_vpn_cidr
#   tailscale  a tailnet node; needs the Tailscale Kubernetes operator in namespace tailscale
ssh_access := "disabled"
# vpn only: the addresses VPN clients come from, e.g. 10.90.0.0/16.
ssh_vpn_cidr := ""
# The name shown to users. Empty: the load balancer's or tailnet node's own.
ssh_host := ""

ssh_host_key_sm_secret := "agent-platform/ssh-host-key"

# Switching modes removes the old way in before adding the new one. Needs ssh.tf applied, and substrate-install once for
# the router allowlist.
[doc("Apply ssh_access (ssh.just): deploy the SSH gateway and its one way in, or remove it.")]
ssh-deploy: _aws-login
    #!/usr/bin/env bash
    set -euo pipefail
    kc="kubectl --context {{cluster}} -n agent-system"
    mode={{ quote(ssh_access) }} cidr={{ quote(ssh_vpn_cidr) }} host={{ quote(ssh_host) }}
    case "$mode" in
        disabled | public) ;;
        vpn) [[ "$cidr" =~ ^[0-9.]+/([89]|[12][0-9]|3[0-2])$ ]] || { echo "ssh_access=vpn needs ssh_vpn_cidr (/8 or narrower)" >&2; exit 1; } ;;
        tailscale) kubectl --context {{cluster}} get crd proxyclasses.tailscale.com >/dev/null || { echo "install the Tailscale operator first" >&2; exit 1; } ;;
        *) echo "ssh_access must be disabled, public, vpn or tailscale, not '$mode'" >&2; exit 1 ;;
    esac
    # 1. Close every way in but this one. Closing must not depend on anything below working.
    $kc delete service -l "app=ssh-gateway" --field-selector "metadata.name!=ssh-gateway-$mode" --ignore-not-found
    if [ "$mode" = disabled ]; then
        was=$($kc get configmap ssh-access --ignore-not-found -o name)
        $kc delete networkpolicy/ssh-gateway-ingress deployment/ssh-gateway configmap/ssh-access --ignore-not-found
        [ -z "$was" ] || $kc rollout restart deployment/workspace-gateway
        echo "SSH is disabled"; exit 0
    fi
    just gateway-push
    # 2. The host key: in Secrets Manager, so clients see the same one after `just sleep` and `just wake`.
    d=$(mktemp -d); trap 'rm -rf "$d"' EXIT
    if ! aws secretsmanager describe-secret --secret-id {{ssh_host_key_sm_secret}} >/dev/null 2>"$d/err"; then
        grep -q ResourceNotFoundException "$d/err" || { cat "$d/err" >&2; exit 1; }
        ssh-keygen -q -t ed25519 -N "" -C quark8s-ssh-gateway -f "$d/new"
        aws secretsmanager create-secret --name {{ssh_host_key_sm_secret}} --secret-string "file://$d/new" \
            --tags Key=Project,Value=agent-platform Key=ManagedBy,Value=just >/dev/null
    fi
    aws secretsmanager get-secret-value --secret-id {{ssh_host_key_sm_secret}} --query SecretString --output text > "$d/host-key"
    $kc create secret generic ssh-gateway-host-key --from-file=host-key="$d/host-key" --dry-run=client -o yaml | $kc apply -f -
    # 3. The way in, then the address users are told.
    sed -e "s|SSH_VPN_CIDR|$cidr|" "k8s/platform/ssh-gateway/expose-$mode.yaml" | $kc apply -f -
    if [ -z "$host" ]; then
        for _ in $(seq 60); do
            host=$($kc get service "ssh-gateway-$mode" -o jsonpath='{.status.loadBalancer.ingress[0].hostname}')
            [ -n "$host" ] && break
            sleep 5
        done
        [ -n "$host" ] || { echo "ssh-gateway-$mode got no address" >&2; exit 1; }
    fi
    $kc create configmap ssh-access --from-literal=mode="$mode" --from-literal=host="$host" --from-literal=port=22 --dry-run=client -o yaml | $kc apply -f -
    # 4. The gateway itself, and workspace-gateway, which reads the ConfigMap at start.
    image="$(terraform -chdir={{tf_dir}} output -raw ecr_registry)/{{gateway_repo}}:{{gateway_tag}}"
    kubectl kustomize k8s/platform/ssh-gateway | sed -e "s|WORKSPACE_GATEWAY_IMAGE|$image|" \
        -e "s|GATEWAY_USERS_TABLE|$(terraform -chdir={{tf_dir}} output -json finops_tables | jq -r .users)|" | $kc apply -f -
    $kc rollout restart deployment/ssh-gateway deployment/workspace-gateway
    $kc rollout status deployment/ssh-gateway --timeout 5m
    $kc rollout status deployment/workspace-gateway --timeout 5m
    echo "SSH is $mode at $host; host key $(ssh-keygen -lf <(ssh-keygen -yf "$d/host-key") | cut -d' ' -f2)"
