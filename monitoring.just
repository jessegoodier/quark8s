# kube-prometheus-stack (k8s/platform/monitoring/values.yaml). Imported by the root justfile, which pins
# AWS_PROFILE/AWS_REGION. Prometheus keeps 90 days on a gp3 PVC; `just sleep` deletes it with the namespace.

kps_chart_version := "93.6.0"

# Install/upgrade Prometheus, Grafana, kube-state-metrics and node-exporter in namespace monitoring.
monitoring: _prometheus-volume
    helm repo add prometheus-community https://prometheus-community.github.io/helm-charts >/dev/null 2>&1 || true
    helm repo update prometheus-community >/dev/null
    helm --kube-context {{cluster}} upgrade --install kube-prometheus-stack prometheus-community/kube-prometheus-stack \
        --version {{kps_chart_version}} -n monitoring --create-namespace -f k8s/platform/monitoring/values.yaml --wait --timeout 10m
    kubectl --context {{cluster}} apply -f k8s/platform/monitoring/podmonitors.yaml

# Grow Prometheus's existing volume to the size in values.yaml: nothing else does (the operator only sizes new ones), and
# retentionSize assumes it. Runs before the upgrade, which it stops if the volume doesn't grow. Never shrinks one.
_prometheus-volume:
    #!/usr/bin/env bash
    set -euo pipefail
    kc="kubectl --context {{cluster}}"
    $kc apply -f k8s/platform/monitoring/storageclass.yaml # gp3, with allowVolumeExpansion
    want=$(yq '.prometheus.prometheusSpec.storageSpec.volumeClaimTemplate.spec.resources.requests.storage' k8s/platform/monitoring/values.yaml)
    pvcs=$($kc -n monitoring get pvc -l operator.prometheus.io/name=kube-prometheus-stack-prometheus \
        -o jsonpath='{range .items[?(@.status.phase=="Bound")]}{.metadata.name} {.spec.resources.requests.storage}{"\n"}{end}')
    while read -r name size; do
        [ -n "$name" ] || continue
        [[ $want =~ ^[0-9]+Gi$ && $size =~ ^[0-9]+Gi$ ]] || { echo "$name: can't compare $size with $want" >&2; exit 1; }
        if (( ${size%Gi} < ${want%Gi} )); then
            echo "growing $name from $size to $want"
            $kc -n monitoring patch pvc "$name" --type merge -p "{\"spec\":{\"resources\":{\"requests\":{\"storage\":\"$want\"}}}}"
            size=$want
        fi
        # Also waits for a growth an earlier run started. EBS takes a minute or two, with Prometheus running.
        $kc -n monitoring wait "pvc/$name" --for=jsonpath='{.status.capacity.storage}'="$size" --timeout=10m
    done <<<"$pvcs"

# Forward Grafana to localhost:3000 and print the admin password. Ctrl-C stops it.
grafana port="3000":
    @kubectl --context {{cluster}} -n monitoring get secret kube-prometheus-stack-grafana -o jsonpath='{.data.admin-password}' | base64 -d | xargs printf 'admin / %s\n'
    kubectl --context {{cluster}} -n monitoring port-forward svc/kube-prometheus-stack-grafana {{port}}:80
