#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14,<3.15"
# dependencies = [
#     "rich>=15.0.0",
# ]
# ///

"""Prove the cluster's NetworkPolicies are enforced: try every flow in PROBES and fail if any result differs.

Policies that are accepted are not necessarily enforced (vpc-cni ignores what it can't map), so this dials real TCP
connections from inside the real pods' network namespaces:

  pod:<ns>/<label-selector>  an ephemeral busybox container in the first Running pod that matches (it shares the pod's
                             network namespace, so the pod's own policies apply). Ephemeral containers can't be removed;
                             they stay in the pod spec, terminated, until the pod is next replaced. A probe pod with the
                             same labels would be adopted by the Deployment's ReplicaSet instead.
  new:<ns>                   a throwaway unlabeled pod (app=netpol-probe): what any new or mislabeled pod in that
                             namespace gets, i.e. the namespace's default posture.

Each result is "open" (connected), "refused" (reachable, nothing listening) or "blocked" (timed out: policy drop).
An "allow" expectation needs open/refused; "deny" needs blocked. New pods wait 20 s first: vpc-cni's standard mode
allows all traffic until it has programmed the pod's policies.

The expectation table below is the network policy, written as tests. Change it with the policies
(k8s/platform/network-policy/, k8s/platform/*/networkpolicy.yaml, k8s/platform/egress/), never to make a run pass.

Examples:
  ./scripts/netpol-probe.py
  ./scripts/netpol-probe.py --only workspaces      # sources whose spec contains "workspaces"
"""

import argparse
import json
import subprocess
import sys
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from rich.console import Console
from rich.table import Table

IMAGE = "public.ecr.aws/docker/library/busybox:1.37@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec"
SECURITY = {
    "runAsUser": 65534,
    "runAsGroup": 65534,
    "runAsNonRoot": True,
    "allowPrivilegeEscalation": False,
    "capabilities": {"drop": ["ALL"]},
    "seccompProfile": {"type": "RuntimeDefault"},
}
console = Console(width=None if sys.stdout.isatty() else 200)

# --- Sources ---------------------------------------------------------------------------------------------------------
WORKER = "pod:ate-workspaces/ate.dev/worker-pool=workspace"  # gVisor worker: runs untrusted agent code
GATEWAY = "pod:agent-system/app=workspace-gateway"
SSH = "pod:agent-system/app=ssh-gateway"
CREDS = "pod:agent-system/app=github-credential-provider"
BEDROCK = "pod:agent-system/app=bedrock-finops-proxy"
OAUTH2 = "pod:oauth2-proxy/app.kubernetes.io/name=oauth2-proxy"
ENVOY = "pod:envoy-gateway-system/gateway.envoyproxy.io/owning-gateway-name=edge"
ENVOY_CTL = "pod:envoy-gateway-system/control-plane=envoy-gateway"
PROMETHEUS = "pod:monitoring/app.kubernetes.io/name=prometheus"
GRAFANA = "pod:monitoring/app.kubernetes.io/name=grafana"
PODCERT = "pod:podcertificate-controller-system/app=podcertificate-controller"
NEW_AGENT = "new:agent-system"
NEW_WORKSPACES = "new:ate-workspaces"
OUTSIDER = (
    "new:default"  # a pod in a namespace with no policies: any compromised pod elsewhere in the cluster
)

# --- Targets ---------------------------------------------------------------------------------------------------------
KUBE_API = "ip:172.20.0.1:443"
DNS = "ip:172.20.0.10:53"
INTERNET = "ip:1.1.1.1:443"
INTERNET_80 = "ip:1.1.1.1:80"
IMDS = "ip:169.254.169.254:80"
POD_IDENTITY = "ip:169.254.170.23:80"
KUBELET = "node:10250"
NODE_EXPORTER = "node:9100"
GATEWAY_T = "svc:agent-system/workspace-gateway:8080"
CREDS_T = "svc:agent-system/github-credential-provider:50051"
BEDROCK_T = "svc:agent-system/bedrock-proxy:8080"
ROUTER = "svc:ate-system/atenet-router:8444"
EGRESS_GW = "svc:ate-system/atenet-egress:443"
ATE_API = "pod:ate-system/app=ate-api-server:443"
IDP = "svc:ate-system/idp:443"
OAUTH2_T = "pod:oauth2-proxy/app.kubernetes.io/name=oauth2-proxy:4180"
ENVOY_T = "pod:envoy-gateway-system/gateway.envoyproxy.io/owning-gateway-name=edge:10443"
XDS = "svc:envoy-gateway-system/envoy-gateway:18000"
PROMETHEUS_T = "svc:monitoring/kube-prometheus-stack-prometheus:9090"
GRAFANA_T = "pod:monitoring/app.kubernetes.io/name=grafana:3000"
# Prometheus scrapes pod IPs (endpoints), never ClusterIPs, and its egress rule is the VPC CIDR, so probe the pod.
KSM = "pod:monitoring/app.kubernetes.io/name=kube-state-metrics:8080"
WEBSITE = "pod:website/app=website:8080"
MOTO_TLS = "svc:agent-system/moto:5443"
MOTO_RAW = "pod:agent-system/app=moto:5000"
POSTGRES = "pod:ate-system/app=postgres:5432"
ATE_API_SOURCE = "pod:ate-system/app=ate-api-server"

# (source, target, expect, why). Every source also implicitly must not reach anything not listed as allow; the deny
# rows pick the targets an attacker on that source would want most.
PROBES: list[tuple[str, str, str, str]] = [
    # Outsider: every internal service refuses a pod that isn't its named client.
    (
        OUTSIDER,
        GATEWAY_T,
        "deny",
        "gateway trusts identity headers; only oauth2-proxy may call it",
    ),
    (OUTSIDER, CREDS_T, "deny", "GitHub tokens: only atenet-egress"),
    (OUTSIDER, BEDROCK_T, "deny", "Bedrock spend: only atenet-egress"),
    (
        OUTSIDER,
        OAUTH2_T,
        "deny",
        "oauth2-proxy: only Envoy (no SSO bypass from inside)",
    ),
    (OUTSIDER, PROMETHEUS_T, "deny", "Prometheus has no auth: only Grafana and the gateway"),
    (OUTSIDER, GRAFANA_T, "deny", "Grafana: port-forward only"),
    (OUTSIDER, KSM, "deny", "kube-state-metrics: only Prometheus"),
    (OUTSIDER, XDS, "deny", "xDS config server: only the Envoy proxies"),
    (OUTSIDER, WEBSITE, "deny", "website: only Envoy"),
    (OUTSIDER, EGRESS_GW, "deny", "egress gateway: only workers (Substrate policy)"),
    (
        OUTSIDER,
        ENVOY_T,
        "allow",
        "the public listener is open by design (internet NLB)",
    ),
    # New pods in our namespaces get nothing but DNS.
    (NEW_AGENT, DNS, "allow", "namespace baseline: DNS"),
    (NEW_AGENT, KUBE_API, "deny", "namespace baseline: default deny"),
    (NEW_AGENT, INTERNET, "deny", "namespace baseline: default deny"),
    (NEW_AGENT, GATEWAY_T, "deny", "namespace baseline: default deny"),
    (NEW_AGENT, CREDS_T, "deny", "namespace baseline: default deny"),
    (NEW_WORKSPACES, DNS, "allow", "namespace baseline: DNS"),
    (NEW_WORKSPACES, KUBE_API, "deny", "namespace baseline: default deny"),
    (NEW_WORKSPACES, INTERNET, "deny", "namespace baseline: default deny"),
    (
        NEW_WORKSPACES,
        EGRESS_GW,
        "deny",
        "only worker-pool pods may use the egress gateway",
    ),
    # Workers: actor traffic leaves through atunnel -> atenet-egress; the worker itself needs only that and the kube API.
    (WORKER, EGRESS_GW, "allow", "actor egress goes through atenet-egress"),
    (WORKER, KUBE_API, "allow", "ateworker watches ClusterTrustBundles"),
    (WORKER, DNS, "allow", "DNS"),
    (WORKER, INTERNET, "deny", "a gVisor escape must not get a direct internet path"),
    (WORKER, IMDS, "deny", "node credentials"),
    (WORKER, POD_IDENTITY, "deny", "workers have no IAM role"),
    (WORKER, ATE_API, "deny", "Substrate admits workers only through atelet"),
    (WORKER, PROMETHEUS_T, "deny", "default deny"),
    (WORKER, GATEWAY_T, "deny", "default deny"),
    (WORKER, KUBELET, "deny", "default deny"),
    # workspace-gateway: Substrate owner, internet-facing through oauth2-proxy.
    (GATEWAY, ROUTER, "allow", "CONNECT tunnels to actors"),
    (GATEWAY, ATE_API, "allow", "ate-api (provisioning)"),
    (GATEWAY, POD_IDENTITY, "allow", "AWS credentials"),
    (GATEWAY, INTERNET, "allow", "DynamoDB/SSM/Secrets Manager, GitHub OAuth, OIDC JWKS"),
    (GATEWAY, INTERNET_80, "deny", "HTTPS only"),
    (GATEWAY, KUBE_API, "deny", "the gateway uses ate-api, not the kube API"),
    (GATEWAY, IMDS, "deny", "node credentials"),
    (GATEWAY, CREDS_T, "deny", "not a client of the credential provider"),
    (GATEWAY, BEDROCK_T, "deny", "not a client of the Bedrock proxy"),
    (GATEWAY, PROMETHEUS_T, "allow", "admin resources page"),
    (GATEWAY, KSM, "deny", "Prometheus only, not what it scrapes"),
    # ssh-gateway: takes SSH connections from outside (skipped while `just ssh-deploy` has it disabled).
    (SSH, ROUTER, "allow", "CONNECT tunnels to actors"),
    (SSH, POD_IDENTITY, "allow", "AWS credentials"),
    (SSH, INTERNET, "allow", "DynamoDB"),
    (SSH, INTERNET_80, "deny", "HTTPS only"),
    (SSH, ATE_API, "deny", "it must not manage workspaces"),
    (SSH, KUBE_API, "deny", "default deny"),
    (SSH, IMDS, "deny", "node credentials"),
    (SSH, GATEWAY_T, "deny", "the gateway trusts identity headers; only oauth2-proxy may call it"),
    (SSH, CREDS_T, "deny", "not a client of the credential provider"),
    # github-credential-provider: GitHub App key and user tokens.
    (CREDS, INTERNET, "allow", "GitHub API, Secrets Manager, DynamoDB"),
    (CREDS, POD_IDENTITY, "allow", "AWS credentials"),
    (CREDS, INTERNET_80, "deny", "HTTPS only"),
    (CREDS, KUBE_API, "deny", "default deny"),
    (CREDS, IMDS, "deny", "node credentials"),
    (CREDS, ATE_API, "deny", "default deny"),
    (CREDS, GATEWAY_T, "deny", "default deny"),
    (CREDS, PROMETHEUS_T, "deny", "default deny"),
    # bedrock-finops-proxy: Bedrock IAM.
    (BEDROCK, INTERNET, "allow", "Bedrock, DynamoDB, S3"),
    (BEDROCK, POD_IDENTITY, "allow", "AWS credentials"),
    (BEDROCK, IDP, "allow", "actor JWT JWKS"),
    (BEDROCK, KUBE_API, "deny", "default deny"),
    (BEDROCK, IMDS, "deny", "node credentials"),
    (BEDROCK, ATE_API, "deny", "default deny"),
    (BEDROCK, GATEWAY_T, "deny", "default deny"),
    # oauth2-proxy: SSO in front of the gateway.
    (OAUTH2, GATEWAY_T, "allow", "its only upstream"),
    (OAUTH2, INTERNET, "allow", "OIDC provider"),
    (OAUTH2, INTERNET_80, "deny", "HTTPS only"),
    (OAUTH2, KUBE_API, "deny", "default deny"),
    (OAUTH2, IMDS, "deny", "node credentials"),
    # Envoy edge proxies: internet-facing, reach only their route backends and xDS.
    (ENVOY, OAUTH2_T, "allow", "route backend"),
    (ENVOY, WEBSITE, "allow", "route backend"),
    (ENVOY, XDS, "allow", "config from the controller"),
    (ENVOY, GATEWAY_T, "deny", "must go through oauth2-proxy"),
    (ENVOY, KUBE_API, "deny", "default deny"),
    (ENVOY, INTERNET, "deny", "no outbound internet"),
    (ENVOY_CTL, KUBE_API, "allow", "controller"),
    (ENVOY_CTL, INTERNET, "deny", "default deny"),
    (ENVOY_CTL, GATEWAY_T, "deny", "default deny"),
    # Monitoring.
    (PROMETHEUS, KSM, "allow", "scrape"),
    (PROMETHEUS, NODE_EXPORTER, "allow", "scrape"),
    (PROMETHEUS, KUBELET, "allow", "scrape"),
    (PROMETHEUS, GRAFANA_T, "allow", "scrape"),
    (PROMETHEUS, KUBE_API, "allow", "service discovery"),
    (PROMETHEUS, INTERNET, "deny", "scrapes the VPC only"),
    (GRAFANA, PROMETHEUS_T, "allow", "datasource"),
    (GRAFANA, KUBE_API, "allow", "dashboard/datasource sidecars"),
    (GRAFANA, INTERNET, "deny", "no plugin installs or update checks"),
    (GRAFANA, GATEWAY_T, "deny", "default deny"),
    # Third-party agents.
    (PODCERT, KUBE_API, "allow", "signs PodCertificateRequests"),
    (
        PODCERT,
        INTERNET,
        "deny",
        "the cluster's pod-identity CA has no business outside",
    ),
    (PODCERT, GATEWAY_T, "deny", "default deny"),
]


KUBECTL = ["kubectl"]


def kubectl(*args: str, check: bool = True) -> str:
    r = subprocess.run([*KUBECTL, *args], capture_output=True, text=True, check=False)
    if check and r.returncode:
        sys.exit(f"kubectl {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout.strip()


def first_pod(ns: str, selector: str) -> dict:
    pods = json.loads(
        kubectl(
            "get",
            "pods",
            "-n",
            ns,
            "-l",
            selector,
            "--field-selector=status.phase=Running",
            "-o",
            "json",
        )
    )
    if not pods["items"]:
        sys.exit(f"no Running pod in {ns} matches {selector}")
    return pods["items"][0]


def resolve(target: str) -> tuple[str, str]:
    kind, rest = target.split(":", 1)
    if kind == "ip":
        return tuple(rest.rsplit(":", 1))  # type: ignore[return-value]
    if kind == "node":
        nodes = json.loads(kubectl("get", "nodes", "-o", "json"))["items"]
        ip = next(a["address"] for a in nodes[0]["status"]["addresses"] if a["type"] == "InternalIP")
        return ip, rest
    ref, port = rest.rsplit(":", 1)
    ns, name = ref.split("/", 1)
    if kind == "svc":
        return kubectl("get", "svc", "-n", ns, name, "-o", "jsonpath={.spec.clusterIP}"), port
    return first_pod(ns, name)["status"]["podIP"], port


def script(dials: list[tuple[str, str]]) -> str:
    # busybox nc: exit 0 = connected; "refused" = reachable; anything else (timeout) = dropped by policy.
    lines = [
        f'o=$(nc -w 3 {ip} {port} </dev/null 2>&1 >/dev/null) && echo "{ip}:{port} open" || '
        f'{{ case "$o" in *efused*) echo "{ip}:{port} refused";; *) echo "{ip}:{port} blocked";; esac; }}'
        for ip, port in dials
    ]
    return "\n".join(lines)


def run_source(source: str, dials: list[tuple[str, str]]) -> dict[str, str]:
    kind, rest = source.split(":", 1)
    name = f"netpol-probe-{uuid.uuid4().hex[:6]}"
    if kind == "new":
        ns = rest
        overrides = {
            "spec": {
                "containers": [
                    {
                        "name": name,
                        "image": IMAGE,
                        "command": ["sleep", "600"],
                        "securityContext": SECURITY,
                    }
                ]
            }
        }
        kubectl(
            "run",
            name,
            "-n",
            ns,
            f"--image={IMAGE}",
            "--restart=Never",
            "--labels=app=netpol-probe",
            f"--overrides={json.dumps(overrides)}",
        )
        try:
            kubectl(
                "wait",
                "-n",
                ns,
                f"pod/{name}",
                "--for=condition=Ready",
                "--timeout=120s",
            )
            time.sleep(20)  # vpc-cni standard mode: allow-all until the pod's policies are programmed
            out = kubectl("exec", "-n", ns, name, "--", "sh", "-c", script(dials))
        finally:
            kubectl("delete", "pod", "-n", ns, name, "--wait=false", check=False)
    else:
        ns, selector = rest.split("/", 1)
        pod = first_pod(ns, selector)["metadata"]["name"]
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f:
            json.dump({"securityContext": SECURITY}, f)
            f.flush()
            kubectl(
                "debug",
                "-n",
                ns,
                pod,
                f"--image={IMAGE}",
                "-c",
                name,
                "--profile=restricted",
                f"--custom={f.name}",
                "--",
                "sh",
                "-c",
                script(dials),
            )
        for _ in range(60):
            statuses = json.loads(kubectl("get", "pod", "-n", ns, pod, "-o", "json"))["status"].get(
                "ephemeralContainerStatuses", []
            )
            if any(s["name"] == name and "terminated" in s["state"] for s in statuses):
                break
            time.sleep(2)
        out = kubectl("logs", "-n", ns, pod, "-c", name)
    return dict(line.rsplit(" ", 1) for line in out.splitlines() if line.strip())


MINIMAL_PROBES = [
    (GATEWAY, POD_IDENTITY, "deny", "the gateway only needs local AWS SDK credentials"),
    (GATEWAY, MOTO_TLS, "allow", "the gateway reaches the authenticated Moto listener"),
    (GATEWAY, MOTO_RAW, "deny", "the raw Moto API remains on loopback"),
    (OUTSIDER, MOTO_TLS, "deny", "only named services can reach the Moto listener"),
    (OUTSIDER, MOTO_RAW, "deny", "Moto bootstrap is local to its pod"),
    (ATE_API_SOURCE, POSTGRES, "allow", "Substrate uses the bundled certificate-authenticated database"),
    (GATEWAY, POSTGRES, "deny", "the gateway accesses workspace data through Substrate's API"),
    (OUTSIDER, POSTGRES, "deny", "bundled PostgreSQL only admits the Substrate API"),
]


def minimal_probes(github: bool, bedrock: bool, monitoring: bool):
    # The landing page stays omitted. Monitoring probes run only after `just monitoring-minimal`.
    omitted = {WEBSITE}
    if not monitoring:
        omitted.update({PROMETHEUS, PROMETHEUS_T, GRAFANA, GRAFANA_T, KSM, NODE_EXPORTER})
    additional = list(MINIMAL_PROBES)
    if github:
        additional.extend(
            [
                (CREDS, MOTO_TLS, "allow", "the credential provider reaches Moto via mTLS"),
                (CREDS, POD_IDENTITY, "deny", "the credential provider only needs local AWS SDK credentials"),
            ]
        )
    else:
        omitted.update({CREDS, CREDS_T})
    if bedrock:
        additional.append((BEDROCK, MOTO_TLS, "allow", "FinOps metering uses Moto over mTLS"))
    else:
        omitted.update({BEDROCK, BEDROCK_T})
    replaced = {row[:2] for row in additional}
    return [
        row for row in PROBES if not omitted.intersection(row[:2]) and row[:2] not in replaced
    ] + additional


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", default="", help="run only sources whose spec contains this text")
    ap.add_argument("--context", help="kubeconfig context")
    ap.add_argument("--minimal", action="store_true", help="probe the minimal AWS profile")
    ap.add_argument(
        "--with-github", action="store_true", help="include GitHub probes for the minimal profile"
    )
    ap.add_argument(
        "--with-bedrock", action="store_true", help="include Bedrock probes for the minimal profile"
    )
    ap.add_argument(
        "--with-monitoring",
        action="store_true",
        help="include Prometheus and Grafana probes for the minimal profile",
    )
    args = ap.parse_args()

    if args.context:
        KUBECTL.extend(["--context", args.context])
    probes = [
        p
        for p in (
            minimal_probes(args.with_github, args.with_bedrock, args.with_monitoring)
            if args.minimal
            else PROBES
        )
        if args.only in p[0]
    ]
    if any(p[0] == SSH for p in probes) and not kubectl(
        "get", "deployment", "-n", "agent-system", "ssh-gateway", "--ignore-not-found", "-o", "name"
    ):
        console.print("[yellow]ssh-gateway is not deployed (SSH is disabled); skipping its probes[/]")
        probes = [p for p in probes if p[0] != SSH]
    addr = {t: resolve(t) for t in {p[1] for p in probes}}
    by_source: dict[str, list[tuple[str, str]]] = {}
    for src, tgt, _, _ in probes:
        by_source.setdefault(src, []).append(addr[tgt])
    with (
        console.status(f"probing from {len(by_source)} sources..."),
        ThreadPoolExecutor(8) as ex,
    ):
        results = dict(zip(by_source, ex.map(lambda s: run_source(s, by_source[s]), by_source)))

    table = Table(title="NetworkPolicy probes")
    for col in ("source", "target", "expect", "got", "", "why"):
        table.add_column(col)
    failures = 0
    for src, tgt, expect, why in probes:
        got = results[src].get(":".join(addr[tgt]), "missing")
        ok = (got == "blocked") if expect == "deny" else got in ("open", "refused")
        failures += not ok
        table.add_row(src, tgt, expect, got, "[green]ok[/]" if ok else "[red bold]FAIL[/]", why)
    console.print(table)
    if failures:
        console.print(f"[red bold]{failures} of {len(probes)} probes did not match the policy[/]")
        sys.exit(1)
    console.print(f"[green]all {len(probes)} probes match the policy[/]")


if __name__ == "__main__":
    main()
