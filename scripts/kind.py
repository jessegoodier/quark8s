#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14,<3.15"
# dependencies = [
#     "boto3[crt]>=1.44.20",  # crt: needed for `aws login` (login_session) profiles
#     "awscrt>=0.38.0",
#     "pyyaml>=6.0.4",
#     "rich>=15.0.0",
# ]
# ///

"""quark8s on a local kind cluster, without EKS or SSO (`just kind-up` / `just kind-down`).

Linux: the cluster runs in the local Docker. A kind node sees the whole host, so the kubelet reserves everything above
--cpu / --memory (by default all but 2 CPUs, and half the memory, are for pods).
macOS: everything runs in its own Colima VM (profile `quark8s-kind`, --cpu / --memory is its size, 8 CPU / 16 GiB by
default), so the default Colima VM and the containers in it are left alone.
Docker calls go to that Docker through DOCKER_HOST; the current Docker context and kubectl context are restored after
the steps that change them (`colima start`, `kind create cluster`).

up      1. macOS: starts the Colima profile if it isn't running.
        2. Builds a cached checkout of Substrate at the commit install_substrate.py pins (~/.cache/quark8s/).
        3. Creates the kind cluster `quark8s` (context kind-quark8s) and the local registry `kind-registry`
           (localhost:5001) with upstream's hack/create-kind-cluster.sh, unless the cluster exists. Linux: sizes it.
        4. Installs Substrate with `ate-setup --kind deploy ate-system`, from the released multi-arch images on ghcr.io
           (no source build). The kind profile bundles Postgres and rustfs (S3 for snapshots) and uses gVisor without
           KVM. The router allowlist and the egress credential provider match eks-quark8s-1 (install_substrate.py), so the
           quark8s services get the same identities and URIs. Re-running is safe (ate-setup is idempotent).
        5. Deploys quark8s (k8s/kind/base, or k8s/kind/github when there is a GitHub App):
           * workspace-gateway (and github-credential-provider), built from this checkout for Docker's architecture
             and pushed to the local registry;
           * moto for DynamoDB, KMS and Secrets Manager, seeded with the gateway's tables and key, and the GitHub
             App's OAuth client (~/.config/quark8s/github-app.json, from `just kind-github-app`);
           * dev-sso, which stands in for oauth2-proxy and signs every request in as one fixed identity
             (--email, --groups; kept across re-runs);
           * the WorkerPool, and every persona in k8s/workspaces (docs/personas.md), on
             workspace images built from this checkout, or copied from QUARK8S_IMAGES when configured.
             QUARK8S_PERSONAS says which group gets which.
        No AWS. Without a GitHub App, GitHub is off.
as      Switches dev-sso to another identity (email, groups) for every browser.
open    Serves http://localhost:8080 while reconnecting to dev-sso until Ctrl-C. QUARK8S_LISTEN=all listens on every address.
migrate Moves existing workspaces to the image the last `up` deployed. Files are kept; running processes end.
demo    The Substrate gate: upstream's counter demo increments an actor, sync-suspends it to rustfs, resumes it and
        checks its memory survived.
down    Deletes the kind cluster and stops the Colima VM. --all also deletes the local registry (macOS: the whole VM),
        with every cached image.

Settings come from .env (`just install` writes it; .env-template lists them).

Needs docker, go, kubectl and curl, and on macOS colima.
"""

import argparse
import contextlib
import copy
import hashlib
import importlib.util
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zlib
from collections.abc import Iterator
from pathlib import Path

import boto3
import yaml
from botocore.exceptions import BotoCoreError, ClientError
from rich.console import Console

console = Console()

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("install_substrate", ROOT / "scripts/install_substrate.py")
_pilot = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_pilot)
UPSTREAM, COMMIT, RELEASE = _pilot.UPSTREAM, _pilot.COMMIT, _pilot.RELEASE  # k8s/substrate/release.json
INGRESS_SPIFFE_IDS, CREDENTIAL_PROVIDER = _pilot.INGRESS_SPIFFE_IDS, _pilot.CREDENTIAL_PROVIDER

CLUSTER = "quark8s"
CONTEXT = f"kind-{CLUSTER}"
CACHE = Path.home() / ".cache/quark8s"
SRC = CACHE / f"substrate-{COMMIT[:7]}"
ATE = CACHE / f"kubectl-ate-{COMMIT[:7]}"  # same binary scripts/workspace.py builds
IMAGE_REPO = "ghcr.io/agent-substrate/substrate"  # released multi-arch (amd64 + arm64) images
IMAGE_TAG = (
    RELEASE.version
)  # the release COMMIT is tagged as; install_substrate() checks the digests it resolves to
DEMO_ATESPACE, DEMO_ACTOR, DEMO_PORT = "ate-demo-counter", "kind-gate", 8000

AWS_REGION = "us-east-1"  # moto's
LINUX = sys.platform == "linux"  # local Docker; otherwise Colima
MIN_MEMORY_GIB = 12  # the worker's 9 GiB (k8s/kind/base/workerpool.yaml) plus Substrate and quark8s


def linux_size(cpus: int, memory_gib: float) -> tuple[int, int]:
    """Default size on Linux: leave the host 2 CPUs and half its memory."""
    return max(4, cpus - 2), max(MIN_MEMORY_GIB, round(memory_gib / 2))


DEFAULT_CPU, DEFAULT_MEMORY_GIB = (
    linux_size(os.cpu_count() or 4, os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30)
    if LINUX
    else (8, 16)
)
CONTAINERFILE = ROOT / "images/base/Containerfile"
REGISTRY = "localhost:5001"  # kind-registry; atelet maps it to kind-registry:5000 inside the cluster
CRANE = "github.com/google/go-containerregistry/cmd/crane@v0.22.1"  # registry-to-registry copy (go run)
# The GitHub App `just kind-github-app` registers: its OAuth client, readable only by its owner, outside the checkout.
GITHUB_APP_FILE = (
    Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "quark8s/github-app.json"
)
MOTO_GITHUB_SECRET = (
    "agent-platform/github-app"  # what the gateway and provider read (their GITHUB_APP_SECRET_ID)
)
MOTO_PORT = 15000  # local end of the port-forward kind.py seeds moto through
OPEN_PORT = os.environ.get("QUARK8S_PORT") or "8080"  # http://localhost:<port>
# QUARK8S_LISTEN -> the addresses `kind.py open` listens on. dev-sso has no login: whoever reaches the port is signed in as
# you, usually an admin. So the default is this machine only, and with "all" the host's firewall is the only guard.
LISTEN_ADDRESSES = {
    "localhost": "localhost",
    "all": "0.0.0.0,::",  # IPv4 and IPv6
}
# moto tables (k8s/kind/base/gateway-patch.yaml), keyed like infra/terraform/envs/eks-quark8s-1/finops.tf.
TABLES = {
    "quark8s-kind-users": None,
    "quark8s-kind-requests": "sk",
    "quark8s-kind-ledger": "sk",
    "quark8s-kind-realtime": None,
}
KMS_ALIAS = "alias/quark8s-kind"
SERVICES = {  # image name -> (source dir, placeholder in the rendered manifests)
    "platform/workspace-gateway": ("services/workspace-gateway", "WORKSPACE_GATEWAY_IMAGE"),
    "platform/github-credential-provider": ("services/github-credential-provider", "GITHUB_PROVIDER_IMAGE"),
}
DEFAULT_GROUPS = "quark8s_users,quark8s_admins"
SSH_MODES = (
    "disabled",
    "public",
    "vpn",
    "tailscale",
)  # QUARK8S_SSH, as services/workspace-gateway/ssh_policy.go
SSH_PORT = 2222  # where `kind.py ssh` listens, and the pod's port


def run(
    cmd: list[str],
    *,
    env: dict | None = None,
    cwd: Path | None = None,
    capture: bool = False,
    stdin: str | None = None,
) -> str:
    console.print(f"[dim]$ {' '.join(cmd)}[/]")
    r = subprocess.run(
        cmd,
        env=env,
        cwd=cwd,
        text=True,
        input=stdin,
        capture_output=capture or stdin is not None,
        check=False,
    )
    if r.returncode:
        detail = (r.stderr or r.stdout or "").strip()[-2000:] if capture else ""
        raise SystemExit(f"command failed ({r.returncode}): {' '.join(cmd[:3])}\n{detail}")
    return r.stdout or ""


def out(cmd: list[str], env: dict | None = None, cwd: Path | None = None) -> tuple[int, str]:
    r = subprocess.run(cmd, env=env, cwd=cwd, text=True, capture_output=True, check=False)
    return r.returncode, (r.stdout or "").strip()


def colima_status(profile: str) -> dict | None:
    code, s = out(["colima", "status", profile, "--json"])
    return json.loads(s) if code == 0 and s.startswith("{") else None


def ensure_colima(profile: str, cpu: int, memory_gib: int, disk_gib: int) -> dict:
    """Start the profile if needed; `colima start` makes its context current, so the previous one is put back."""
    st = colima_status(profile)
    if st is None:
        _, prev = out(["docker", "context", "show"])
        run(["colima", "start", profile, "--cpu", str(cpu), "--memory", str(memory_gib), "--disk", str(disk_gib),
             "--vm-type", "vz", "--mount-type", "virtiofs", "--runtime", "docker"])  # fmt: skip
        if prev:
            out(["docker", "context", "use", prev])
        st = colima_status(profile) or sys.exit(f"colima profile {profile} did not start")
    have_mem = st["memory"] / 2**30
    if st["cpu"] < cpu or have_mem < memory_gib - 0.5:
        console.print(
            f"[yellow]colima {profile} has {st['cpu']} CPU / {have_mem:.0f} GiB, less than {cpu} / {memory_gib}: "
            f"a workspace may not fit. Resize: colima stop {profile} && colima start {profile} --cpu {cpu} "
            f"--memory {memory_gib}[/]"
        )
    return st


def local_docker() -> dict:
    """Linux: the socket of the Docker the CLI uses now, in the shape docker_env reads from colima_status."""
    code, host = out(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"])
    if code or not host:
        raise SystemExit("docker is not available: start it, or check `docker context ls`")
    return {"docker_socket": os.environ.get("DOCKER_HOST") or host}


def docker_env(st: dict) -> dict:
    """Docker CLI (kind, the upstream scripts) aimed at that Docker, with an empty client config: a credHelper in
    ~/.docker/config.json (gcloud for gcr.io) makes ko fail on the public base images it pulls anonymously."""
    cfg = Path(tempfile.mkdtemp(prefix="quark8s-kind-docker-"))
    # Keep where the CLI finds its plugins (buildx: `docker build` without it is the legacy builder, which can't read
    # the services' `FROM --platform=$BUILDPLATFORM`), and nothing else.
    user_cfg = Path(os.environ.get("DOCKER_CONFIG", Path.home() / ".docker"))
    try:
        extra = json.loads((user_cfg / "config.json").read_text()).get("cliPluginsExtraDirs", [])
    except OSError, ValueError:
        extra = []
    if (user_cfg / "cli-plugins").is_dir():
        (cfg / "cli-plugins").symlink_to(user_cfg / "cli-plugins")
    (cfg / "config.json").write_text(json.dumps({"cliPluginsExtraDirs": extra} if extra else {}))
    env = {
        **os.environ,
        "DOCKER_HOST": st["docker_socket"],
        "DOCKER_CONFIG": str(cfg),
        "KIND_CLUSTER_NAME": CLUSTER,
    }
    # A GKE- or AWS-shaped developer environment must not leak into a kind install (install_substrate.py drops the same).
    for k in ("DOCKER_CONTEXT", "KO_DOCKER_REPO", "PROJECT_ID", "CLUSTER_LOCATION", "CLUSTER_NAME",
              "SNAPSHOT_TRANSFER_GSA_NAME", "ATE_INSTALL_AWS"):  # fmt: skip
        env.pop(k, None)
    return env


def ensure_checkout() -> None:
    if (SRC / ".git").is_dir() and out(["git", "-C", str(SRC), "rev-parse", "HEAD"])[1] == COMMIT:
        return
    shutil.rmtree(SRC, ignore_errors=True)
    CACHE.mkdir(parents=True, exist_ok=True)
    run(["git", "clone", "-q", UPSTREAM, str(SRC)])
    run(["git", "checkout", "-q", COMMIT], cwd=SRC)
    _pilot.substrate_release.check_checkout(SRC, RELEASE)


def ensure_kubectl_ate() -> None:
    if not ATE.exists():
        run(["go", "build", "-o", str(ATE), "./cmd/kubectl-ate"], cwd=SRC)


def kind(*args: str) -> list[str]:
    """Upstream's pinned kind (hack/kind.sh builds it with go; it finds the checkout with git, so it runs in SRC)."""
    return [str(SRC / "hack/kind.sh"), *args]


def cluster_exists(env: dict) -> bool:
    code, s = out(kind("get", "clusters"), env=env, cwd=SRC)
    if code:
        raise SystemExit(f"kind get clusters failed ({code})")
    return CLUSTER in s.split()


def create_cluster(env: dict) -> None:
    """Upstream's script: feature gates for PodCertificateRequest/ClusterTrustBundle, proxy ARP for gVisor networking,
    the kind-registry container. kind makes kind-quark8s the current kubectl context; the previous one is restored."""
    _, prev = out(["kubectl", "config", "current-context"])
    try:
        run([str(SRC / "hack/create-kind-cluster.sh")], env=env, cwd=SRC)
    finally:
        if prev and prev != CONTEXT:
            out(["kubectl", "config", "use-context", prev])


def reserved(capacity_cpu: int, capacity_kib: int, cpu: int, memory_gib: int) -> dict[str, str]:
    """kubelet systemReserved that leaves pods cpu CPUs and memory_gib GiB. Nothing to reserve on a smaller host."""
    return {
        "cpu": str(max(0, capacity_cpu - cpu)),
        "memory": f"{max(0, capacity_kib - memory_gib * 2**20)}Ki",
    }


def node_size() -> tuple[int, int] | None:
    """CPUs and KiB of memory pods can use on the running cluster, or None if there isn't one."""
    code, s = out(kc("get", "node", f"{CLUSTER}-control-plane", "-o", "json", "--request-timeout=5s"))
    if code:
        return None
    a = json.loads(s)["status"]["allocatable"]
    return int(a["cpu"]), kib(a["memory"])


def size_node(env: dict, cpu: int, memory_gib: int) -> None:
    """Linux: limits what pods can use. Upstream's create-kind-cluster.sh can reserve CPU but not memory, so the node's
    kubelet config is edited after the fact. Re-running with another size resizes the live node."""
    node, config = f"{CLUSTER}-control-plane", "/var/lib/kubelet/config.yaml"
    # What the kubelet will read when it restarts. Not the node's status, which is from when it last started: a VM with
    # dynamic memory (Hyper-V) has a different total later.
    have_cpu = int(run(["docker", "exec", node, "nproc", "--all"], env=env, capture=True))
    meminfo = run(["docker", "exec", node, "cat", "/proc/meminfo"], env=env, capture=True)
    have_kib = int(re.search(r"^MemTotal:\s+(\d+) kB$", meminfo, re.MULTILINE)[1])
    if have_cpu < cpu or have_kib < memory_gib * 2**20:
        console.print(
            f"[yellow]the host has {have_cpu} CPU / {have_kib / 2**20:.0f} GiB, less than {cpu} / {memory_gib}[/]"
        )
    target = min(cpu, have_cpu), min(memory_gib * 2**20, have_kib)
    if node_size() == target:
        return
    kubelet = yaml.safe_load(run(["docker", "exec", node, "cat", config], env=env, capture=True))
    kubelet["systemReserved"] = reserved(have_cpu, have_kib, cpu, memory_gib)
    run(["docker", "exec", "-i", node, "cp", "/dev/stdin", config], env=env, stdin=yaml.safe_dump(kubelet))
    run(["docker", "exec", node, "systemctl", "restart", "kubelet"], env=env)
    for _ in range(60):
        if node_size() == target:
            console.print(f"pods get {target[0]} CPU / {target[1] / 2**20:.0f} GiB of this host")
            return
        time.sleep(2)
    raise SystemExit(f"{node} did not take the new size in 2 min (pods get {node_size()}, want {target})")


def kib(quantity: str) -> int:
    """A Kubernetes memory quantity in KiB (the API writes 14Gi or 14680064Ki)."""
    m = re.fullmatch(r"(\d+)(Ki|Mi|Gi)", quantity)
    if not m:
        raise SystemExit(f"unexpected memory quantity {quantity!r}")
    return int(m[1]) * {"Ki": 1, "Mi": 2**10, "Gi": 2**20}[m[2]]


def ate_setup(env: dict, *args: str) -> None:
    run(["go", "run", "./cmd/ate-setup", "--kind", "--kind-cluster-name", CLUSTER, "--context", CONTEXT,
         "--no-dev-env", "--rollout-timeout", "10m", *args], env=env, cwd=SRC)  # fmt: skip


def install_substrate(env: dict) -> None:
    ate_setup(
        env,
        "--image-repo",
        IMAGE_REPO,
        "--image-tag",
        IMAGE_TAG,
        "--ingress-allowed-spiffe-ids",
        ",".join(INGRESS_SPIFFE_IDS),
        "--credential-provider",
        json.dumps(CREDENTIAL_PROVIDER, separators=(",", ":")),
        "deploy",
        "ate-system",
        "--sandbox-classes=gvisor",
    )
    if problems := _pilot.substrate_release.running_image_problems(CONTEXT, RELEASE):
        raise SystemExit("Substrate images that are not the pinned digests:\n  " + "\n  ".join(problems))


def demo(env: dict) -> None:
    """Counter actor through the router: 3 increments, sync suspend (snapshot to rustfs), resume, 4th increment."""
    ensure_kubectl_ate()
    ate_setup(env, "deploy", "demo", "counter")  # builds the demo image with ko into kind-registry
    kate = [str(ATE), "--context", CONTEXT]
    out([*kate, "delete", "actor", DEMO_ACTOR, "-a", DEMO_ATESPACE])
    run([*kate, "create", "actor", DEMO_ACTOR, "-a", DEMO_ATESPACE, "--template", "counter"], capture=True)
    proxy = subprocess.Popen(
        [*kate, "proxy", "actor", DEMO_ACTOR, "-a", DEMO_ATESPACE, f"{DEMO_PORT}:80"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    def count() -> int:
        _, body = out(["curl", "-s", "-m", "60", "-X", "POST", f"http://localhost:{DEMO_PORT}"])
        m = re.search(r"preserved memory count: (\d+)", body)
        return int(m[1]) if m else -1

    try:
        time.sleep(5)
        counts = [count() for _ in range(3)]
        if counts != [1, 2, 3]:
            raise SystemExit(f"counter: expected [1, 2, 3], got {counts}")
        t0 = time.monotonic()
        run([*kate, "suspend", "actor", DEMO_ACTOR, "-a", DEMO_ATESPACE, "--mode=sync"], capture=True)
        suspend_s = time.monotonic() - t0
        t0 = time.monotonic()
        after = count()
        resume_s = time.monotonic() - t0
        if after != 4:
            raise SystemExit(f"counter after suspend + resume: expected 4, got {after}")
        console.print(
            f"[green]gate passed[/]: counter 1-3, sync suspend {suspend_s:.1f}s, resume + request {resume_s:.1f}s, "
            "counter 4 (memory kept)"
        )
    finally:
        proxy.terminate()
        out([*kate, "delete", "actor", DEMO_ACTOR, "-a", DEMO_ATESPACE])


# ---- quark8s on the cluster ------------------------------------------------------------------------------------


def kc(*args: str) -> list[str]:
    return ["kubectl", "--context", CONTEXT, *args]


def resume_cluster(env: dict) -> None:
    """After the VM was stopped: the node and registry containers come back by their restart policy, but the node's
    proxy ARP sysctls (create-kind-cluster.sh 2.5) are per network namespace and lost. Wait for the API."""
    for c in (f"{CLUSTER}-control-plane", "kind-registry"):
        out(["docker", "start", c], env=env)
    run(
        ["docker", "exec", f"{CLUSTER}-control-plane", "sysctl", "-q", "net.ipv4.conf.all.proxy_arp=1"],
        env=env,
    )
    out(
        ["docker", "exec", f"{CLUSTER}-control-plane", "sysctl", "-q", "-e", "net.ipv6.conf.all.proxy_ndp=1"],
        env=env,
    )
    for _ in range(90):
        if out(kc("get", "--raw", "/readyz"))[0] == 0:
            break
        time.sleep(2)
    else:
        raise SystemExit(f"{CONTEXT}: API server not ready after 3 min")
    run(kc("wait", "--for=condition=Ready", "node", "--all", "--timeout=180s"), capture=True)


# Identity dev-sso signs requests in as. These values are written into nginx config, so they are checked against
# strict patterns first (fail closed): an email of DNS-ish characters, and group names of letters, digits, _ . -.
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
GROUP_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def valid_identity(email: str, groups: str) -> bool:
    return bool(EMAIL_RE.fullmatch(email)) and all(GROUP_RE.fullmatch(g) for g in groups.split(",") if g)


def identity_conf(email: str, groups: str) -> str:
    if not valid_identity(email, groups):
        raise SystemExit(
            f"refusing identity: email {email!r}, groups {groups!r} (letters, digits, _ . - only)"
        )
    user = email.split("@", 1)[0]
    # proxy_set_header replaces any value the browser sent; an empty value drops the header.
    return "".join(
        f'proxy_set_header {h} "{v}";\n'
        for h, v in (
            ("X-Forwarded-Email", email),
            ("X-Forwarded-User", user),
            ("X-Forwarded-Preferred-Username", user),
            ("X-Forwarded-Groups", ",".join(g for g in groups.split(",") if g)),
        )
    )


# QUARK8S_URL is written into nginx config too, so it gets the same treatment: https://host[:port] and nothing else.
HTTPS_URL_RE = re.compile(r"https://([a-z0-9.-]+(:[0-9]+)?)")


def https_redirect_conf(url: str) -> str:
    """nginx rules that send plain-HTTP visitors to QUARK8S_URL; nothing when it isn't set.

    The gateway's cookies are Secure. Browsers keep those over plain HTTP only for localhost, so at http://<this machine>
    the first-visit notice would come back every time it is accepted.
    """
    if not url:
        return ""
    m = HTTPS_URL_RE.fullmatch(url.lower())
    if not m:
        raise SystemExit(f"refusing QUARK8S_URL {url!r}: use https://host or https://host:port")
    return f"""\
set $https_url "{m[0]}";
# Browsers keep Secure cookies here.
if ($host ~ "^(localhost|127\\.0\\.0\\.1|\\[::1\\])$") {{ set $https_url ""; }}
# Already HTTPS: a proxy says so, or the visitor is at QUARK8S_URL itself (redirecting that would loop).
if ($http_x_forwarded_proto = "https") {{ set $https_url ""; }}
if ($http_host = "{m[1]}") {{ set $https_url ""; }}
if ($https_url) {{ return 302 $https_url$request_uri; }}
"""


def current_identity() -> tuple[str, str] | None:
    code, s = out(kc("-n", "oauth2-proxy", "get", "configmap", "dev-sso-identity", "-o", "json"))
    if code:
        return None
    conf = json.loads(s)["data"]["identity.conf"]
    email = re.search(r'X-Forwarded-Email "([^"]*)"', conf)
    groups = re.search(r'X-Forwarded-Groups "([^"]*)"', conf)
    return (email[1], groups[1]) if email and groups else None


def default_email() -> str:
    """First run without --email or QUARK8S_EMAIL: git's user.email, else ask for one."""
    email = out(["git", "config", "user.email"])[1]
    if not valid_identity(email, ""):
        raise SystemExit("who are you? Run `just install`, or pass an email: just kind-up jane@example.com")
    return email


def apply_identity(email: str, groups: str) -> None:
    cm = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "dev-sso-identity", "namespace": "oauth2-proxy"},
        "data": {
            "identity.conf": identity_conf(email, groups),
            "https-redirect.conf": https_redirect_conf(os.environ.get("QUARK8S_URL") or ""),
        },
    }
    run(kc("apply", "-f", "-"), capture=True, stdin=json.dumps(cm))
    console.print(f"dev-sso signs in as [bold]{email}[/] with groups [bold]{groups or '(none)'}[/]")


def registry_digest(repo: str, tag: str) -> str | None:
    """Digest of repo:tag in the local registry, or None if it isn't there."""
    req = urllib.request.Request(f"http://{REGISTRY}/v2/{repo}/manifests/{tag}", method="HEAD")
    req.add_header(
        "Accept",
        "application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, "
        "application/vnd.docker.distribution.manifest.v2+json, application/vnd.docker.distribution.manifest.list.v2+json",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.headers.get("Docker-Content-Digest")
    except urllib.error.HTTPError:
        return None


def source_tag(src: str) -> str:
    """Content hash for a build context (12 hex chars, Go tests excluded)."""
    h = hashlib.sha256()
    for f in sorted((ROOT / src).rglob("*")):
        if f.is_file() and not f.name.endswith("_test.go"):
            h.update(f.relative_to(ROOT).as_posix().encode() + b"\0" + f.read_bytes())
    return h.hexdigest()[:12]


def push_service(env: dict, name: str) -> str:
    """Builds the service in the VM (native architecture) and pushes it to the local registry, once per source hash."""
    src, _ = SERVICES[name]
    tag = source_tag(src)
    image = f"{REGISTRY}/{name}:{tag}"
    if not registry_digest(name, tag):
        run(["docker", "build", "-q", "-f", f"{src}/Containerfile", "-t", image, src], env=env, cwd=ROOT)
        run(["docker", "push", "-q", image], env=env)
    return image


def image_version(containerfile: str) -> str:
    m = re.search(r"^ARG IMAGE_VERSION=(\d+\.\d+\.\d+)$", containerfile, re.MULTILINE)
    if not m:
        raise SystemExit(f"ARG IMAGE_VERSION=<major>.<minor>.<patch> not found in {CONTAINERFILE}")
    return m[1]


def repo_of(remote: str) -> str | None:
    """owner/repo of a github.com remote URL."""
    m = re.fullmatch(
        r"(?:https://(?:[^/@]+@)?|ssh://git@|git@)github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?", remote
    )
    return m[1] if m else None


def github_repo() -> str | None:
    """owner/repo this checkout came from (its origin)."""
    return repo_of(out(["git", "-C", str(ROOT), "remote", "get-url", "origin"])[1])


def workspace_image(env: dict, name: str, version: str) -> str:
    """Return a digest-pinned image in the kind registry for the selected workspace target."""
    repo = f"workspace/{name}"
    source = os.environ.get("QUARK8S_IMAGES")
    if source:
        source_id = hashlib.sha256(source.encode()).hexdigest()[:12]
        tag = f"{version}-remote-{source_id}"
    else:
        tag = f"{version}-local-{source_tag('images/base')}"
    if digest := registry_digest(repo, tag):
        return f"{REGISTRY}/{repo}@{digest}"

    destination = f"{REGISTRY}/{repo}:{tag}"
    arch = run(["docker", "version", "--format", "{{.Server.Arch}}"], env=env, capture=True).strip()
    if source:
        copy_workspace_image(f"{source}/workspace-{name}:{version}", destination, arch)
    else:
        run(
            [
                "docker",
                "buildx",
                "build",
                "--platform",
                f"linux/{arch}",
                "--target",
                name,
                "--load",
                "-f",
                str(CONTAINERFILE),
                "-t",
                destination,
                str(CONTAINERFILE.parent),
            ],
            env=env,
        )
        run(["docker", "push", "-q", destination], env=env)

    digest = registry_digest(repo, tag) or sys.exit(f"{destination} missing from the local registry")
    return f"{REGISTRY}/{repo}@{digest}"


def copy_workspace_image(image: str, destination: str, arch: str) -> None:
    """Copy the native architecture using the caller's registry login, if one is required."""
    console.print(f"copying {image} into the local registry (about 2 GB, once per version)")
    try:
        run(["go", "run", CRANE, "copy", "--platform", f"linux/{arch}", image, destination])
    except SystemExit as e:
        raise SystemExit(
            f"{e}\ncould not copy {image} (crane's error is above).\n"
            "Check that the image version is published and that you can read the package. "
            "Clear QUARK8S_IMAGES to build from this checkout."
        ) from None


# ---- Personas (docs/personas.md): k8s/workspaces/template-<persona>.yaml, and who gets which.

TEMPLATES = ROOT / "k8s/workspaces"
DEFAULT_PERSONA = "base"  # workspace-gateway's, for anyone no rule matches
DEFAULT_PERSONAS = "quark8s_profile_engineering=engineering"  # QUARK8S_PERSONAS when it is empty


def personas() -> list[str]:
    found = (m[1] for f in TEMPLATES.iterdir() if (m := re.fullmatch(r"template-([a-z0-9-]+)\.yaml", f.name)))
    return sorted(set(found) | {"sre"})


def persona_rules_problem(rules: str, known: list[str]) -> str | None:
    """What is wrong with a QUARK8S_PERSONAS value (group=persona,...), or None. The gateway refuses to start on a bad
    one, so it is checked here first."""
    for rule in rules.split(","):
        group, eq, persona = rule.partition("=")
        if not eq or not GROUP_RE.fullmatch(group):
            return f"{rule!r} is not group=persona"
        if persona == "sre":
            return "the sre persona is for extra workspaces"
        if persona not in known:
            return f"there is no persona {persona!r} here, only {', '.join(known)}"
    return None


def persona_rules() -> str:
    rules = os.environ.get("QUARK8S_PERSONAS") or DEFAULT_PERSONAS
    if problem := persona_rules_problem(rules, personas()):
        raise SystemExit(f"QUARK8S_PERSONAS: {problem}")
    return rules


def image_of(template: dict) -> str | None:
    """Select the local image for a repo-owned template. Old agents pins move to base in kind."""
    m = re.fullmatch(r"\S+/workspace/([a-z-]+)@sha256:[0-9a-f]{64}", template["containers"][0]["image"])
    return ("base" if m[1] == "agents" else m[1]) if m else None


def kind_template(persona: str, template: dict, images: dict[str, str], version: str) -> dict:
    """A k8s/workspaces template as kind runs it: the local copy of its image, a size two of which fit k8s/kind's worker
    (2 CPU, 4 GiB), and a name of its own. Templates are immutable, so the name's number has the image version and a
    checksum of the template: any change to either makes a new template, which `migrate` moves workspaces to."""
    t = json.loads(json.dumps(template))
    if name := image_of(t):
        t["containers"][0]["image"] = images[name]
    t["resources"] = {"limits": {"cpuMillicores": 2000, "memoryBytes": 4 * 2**30}}
    body = json.dumps({k: v for k, v in t.items() if k != "metadata"}, sort_keys=True)
    number = f"{template_version(version)}{zlib.crc32(body.encode()) % 100_000:05d}"
    t["metadata"]["name"] = f"workspace-{persona}-v{number}"
    return t


def load_templates() -> dict[str, dict]:
    templates = {}
    for persona in personas():
        path = TEMPLATES / f"template-{persona}.yaml"
        if persona == "sre" and not path.exists():
            # The first ECR push writes the real digest. Kind substitutes its own digest below.
            text = (
                (TEMPLATES / "template-base.yaml").read_text().replace("/workspace/base@", "/workspace/sre@")
            )
        else:
            text = path.read_text()
        templates[persona] = yaml.safe_load(text)
    return templates


def local_github_app() -> dict | None:
    """The GitHub App `just kind-github-app` registered, or None."""
    if not GITHUB_APP_FILE.exists():
        return None
    app = json.loads(GITHUB_APP_FILE.read_text())
    missing = [k for k in ("client_id", "client_secret", "slug", "public_urls") if not app.get(k)]
    if missing:
        raise SystemExit(f"{GITHUB_APP_FILE} lacks {missing}: run `just kind-github-app` again")
    return app


def set_gateway_env(docs: list[dict], name: str, value: str) -> None:
    for d in docs:
        if d["kind"] == "Deployment" and d["metadata"]["name"] == "workspace-gateway":
            for e in d["spec"]["template"]["spec"]["containers"][0]["env"]:
                if e["name"] == name:
                    e["value"] = value
                    return
    raise SystemExit(f"no {name} in the workspace-gateway deployment")


def template_version(image: str) -> int:
    """0.3.12 -> 312."""
    major, minor, patch = (int(x) for x in image.split("."))
    if minor > 99 or patch > 99:
        raise SystemExit(f"image version {image}: minor and patch must be under 100")
    return major * 10_000 + minor * 100 + patch


def ssh_problem(mode: str, host: str) -> str | None:
    """What is wrong with QUARK8S_SSH and QUARK8S_SSH_HOST; None when they make sense."""
    if mode not in SSH_MODES:
        return f"QUARK8S_SSH must be one of: {', '.join(SSH_MODES)}"
    if mode in ("public", "vpn") and not host:
        return f"QUARK8S_SSH={mode} needs QUARK8S_SSH_HOST, the name or address people connect to"
    return None


def tailscale_host() -> str:
    shutil.which("tailscale") or sys.exit("QUARK8S_SSH=tailscale: tailscale not found")
    code, text = out(["tailscale", "status", "--json"])
    name = json.loads(text).get("Self", {}).get("DNSName", "").rstrip(".") if code == 0 else ""
    return name or sys.exit("QUARK8S_SSH=tailscale: Tailscale isn't running here (or set QUARK8S_SSH_HOST)")


def ssh_settings() -> tuple[str, str] | None:
    """.env's SSH mode and the host people connect to; None when SSH is disabled."""
    mode, host = os.environ.get("QUARK8S_SSH") or "disabled", os.environ.get("QUARK8S_SSH_HOST") or ""
    if problem := ssh_problem(mode, host):
        raise SystemExit(problem)
    if mode == "disabled":
        return None
    return mode, host or tailscale_host()


def ssh_bind_address(mode: str, host: str) -> str:
    """The one local address `kind.py ssh` listens on. Only public listens on all of them."""
    if mode == "public":
        return "0.0.0.0"
    if mode == "tailscale":
        shutil.which("tailscale") or sys.exit("tailscale not found")
        code, text = out(["tailscale", "ip", "-4"])
        address = text.split()[0] if code == 0 and text.split() else sys.exit("Tailscale isn't running here")
    else:
        address = socket.gethostbyname(host)
    if ipaddress.ip_address(address).is_unspecified:
        raise SystemExit(f"{host} is {address}: that would listen on every address, not just the VPN")
    return address


def ssh_manifests(image: str, mode: str, host: str) -> list[dict]:
    text = run(["kubectl", "kustomize", str(ROOT / "k8s/kind/ssh")], capture=True)
    config = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "ssh-access", "namespace": "agent-system"},
        "data": {"mode": mode, "host": host, "port": str(SSH_PORT)},
    }
    return [config, *yaml.safe_load_all(text.replace(SERVICES["platform/workspace-gateway"][1], image))]


def ensure_ssh_host_key() -> None:
    """Made once per cluster, so clients keep seeing the same one."""
    if out(kc("-n", "agent-system", "get", "secret", "ssh-gateway-host-key"))[0] == 0:
        return
    with tempfile.TemporaryDirectory() as d:
        key = Path(d) / "key"
        run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "quark8s-ssh-gateway", "-f", str(key)],
            capture=True,
        )
        meta = {"name": "ssh-gateway-host-key", "namespace": "agent-system"}
        apply(
            [
                {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": meta,
                    "stringData": {"host-key": key.read_text()},
                }
            ]
        )


def serve_ssh() -> None:
    settings = ssh_settings()
    if settings is None:
        raise SystemExit("SSH is disabled: set QUARK8S_SSH (`just install`), then `just kind-up`")
    mode, host = settings
    address = ssh_bind_address(mode, host)
    console.print(f"[green]SSH ({mode}): {host}:{SSH_PORT}, listening on {address}[/] (Ctrl-C stops)")
    try:
        while True:
            subprocess.run(
                kc("-n", "agent-system", "port-forward", f"--address={address}", "deployment/ssh-gateway",
                   f"{SSH_PORT}:2222"),
                check=False,
            )  # fmt: skip
            console.print("[dim]port-forward ended; reconnecting[/]")
            time.sleep(2)
    except KeyboardInterrupt:
        pass


def kind_manifests(
    github: bool, images: dict[str, str], templates: dict[str, dict], ssh: tuple[str, str] | None = None
) -> list[dict]:
    """Renders k8s/kind/<base|github> and fills in what kind.py owns, as gateway-deploy's sed fills in the ECR names: the
    service images, the persona templates, and the persona rules."""
    overlay = ROOT / "k8s/kind" / ("github" if github else "base")
    text = run(
        ["kubectl", "kustomize", "--load-restrictor", "LoadRestrictionsNone", str(overlay)], capture=True
    )
    for name, (_, placeholder) in SERVICES.items():
        if name in images:
            text = text.replace(placeholder, images[name])
    # Placeholders are the only all-caps values (gateway-deploy's sed fills them in on EKS): none may be left.
    left = sorted(set(re.findall(r"^\s*-?\s*(?:value|image): ([A-Z][A-Z0-9_]+)$", text, re.MULTILINE)))
    if left:
        raise SystemExit(
            f"placeholders left in the kind manifests (set them in k8s/kind/base/gateway-patch.yaml): {left}"
        )
    docs = [d for d in yaml.safe_load_all(text) if d]
    if ssh:
        docs += ssh_manifests(images["platform/workspace-gateway"], *ssh)
    manifests = next(
        d
        for d in docs
        if d["kind"] == "ConfigMap" and d["metadata"]["name"].startswith("workspace-gateway-manifests")
    )
    for persona, template in templates.items():
        manifests["data"][f"template-{persona}.yaml"] = yaml.safe_dump(template)
    set_gateway_env(docs, "PERSONA_GROUPS", persona_rules())
    return docs


def apply(docs: list[dict]) -> None:
    run(
        kc("apply", "--server-side", "--force-conflicts", "-f", "-"),
        capture=True,
        stdin=yaml.safe_dump_all(docs),
    )


@contextlib.contextmanager
def moto() -> Iterator[dict]:
    """boto3 client arguments for moto, through a port-forward (loopback, so no NetworkPolicy applies)."""
    pf = subprocess.Popen(
        kc("-n", "agent-system", "port-forward", "svc/moto", f"{MOTO_PORT}:5000"),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        kw = {
            "endpoint_url": f"http://localhost:{MOTO_PORT}",
            "region_name": AWS_REGION,
            "aws_access_key_id": "kind",
            "aws_secret_access_key": "kind",
        }
        for _ in range(30):
            try:
                boto3.client("dynamodb", **kw).list_tables()
                break
            except BotoCoreError, ClientError:
                time.sleep(1)
        else:
            raise SystemExit("moto did not answer through the port-forward")
        yield kw
    finally:
        pf.terminate()


def seed_moto(github_app: dict | None) -> None:
    """Tables, KMS key and the GitHub App secret. Idempotent: moto keeps them until its pod restarts."""
    with moto() as kw:
        ddb = boto3.client("dynamodb", **kw)
        existing = set(ddb.list_tables()["TableNames"])
        for table, sk in TABLES.items():
            if table in existing:
                continue
            keys = [("pk", "HASH")] + ([(sk, "RANGE")] if sk else [])
            ddb.create_table(
                TableName=table,
                KeySchema=[{"AttributeName": k, "KeyType": t} for k, t in keys],
                AttributeDefinitions=[{"AttributeName": k, "AttributeType": "S"} for k, _ in keys],
                BillingMode="PAY_PER_REQUEST",
            )
        kms = boto3.client("kms", **kw)
        if KMS_ALIAS not in {a["AliasName"] for a in kms.list_aliases()["Aliases"]}:
            kms.create_alias(AliasName=KMS_ALIAS, TargetKeyId=kms.create_key()["KeyMetadata"]["KeyId"])
        if github_app:
            sm = boto3.client("secretsmanager", **kw)
            body = json.dumps({k: github_app[k] for k in ("client_id", "client_secret", "slug")})
            try:
                sm.put_secret_value(SecretId=MOTO_GITHUB_SECRET, SecretString=body)
            except ClientError:
                sm.create_secret(Name=MOTO_GITHUB_SECRET, SecretString=body)


def gateway_ate_owner() -> None:
    """Same as `just gateway-ate-owner`: the gateway's ServiceAccount becomes a Substrate global owner."""
    ensure_kubectl_ate()
    kate = [str(ATE), "--context", CONTEXT]
    policy = ROOT / "k8s/platform/workspace-gateway/ate-access-policy.yaml"
    if out([*kate, "create", "access-policy", "--global", "-f", str(policy)])[0] == 0:
        return
    live = yaml.safe_load(run([*kate, "get", "access-policy", "--global", "-o", "yaml"], capture=True))
    live["bindings"] = yaml.safe_load(policy.read_text())["bindings"]
    run([*kate, "update", "access-policy", "--global", "-f", "-"], capture=True, stdin=yaml.safe_dump(live))


def workspaces() -> list[dict]:
    """Every user's workspace actors (not the counter demo)."""
    kate = [str(ATE), "--context", CONTEXT]
    actors = json.loads(run([*kate, "get", "actors", "-A", "-o", "json"], capture=True)).get("actors", [])
    return [a for a in actors if a["metadata"]["atespace"].startswith("u-")]


def deployed_templates() -> dict[str, dict]:
    """persona -> the ActorTemplate the running gateway creates its workspaces from."""
    gateway = json.loads(
        run(kc("-n", "agent-system", "get", "deployment", "workspace-gateway", "-o", "json"), capture=True)
    )
    volumes = gateway["spec"]["template"]["spec"]["volumes"]
    name = next(v["configMap"]["name"] for v in volumes if "configMap" in v)
    files = json.loads(run(kc("-n", "agent-system", "get", "configmap", name, "-o", "json"), capture=True))[
        "data"
    ]
    return {
        m[1]: yaml.safe_load(text)
        for f, text in files.items()
        if (m := re.fullmatch(r"template-([a-z0-9-]+)\.yaml", f))
    }


def persona_of(actor: dict) -> str | None:
    m = re.fullmatch(r"(?:(?:t3|paperclip)-)?workspace-([a-z0-9-]+)-v\d+", actor["actorTemplate"]["name"])
    return m[1] if m else None


def orchestrator_of(actor: dict) -> str:
    name = actor["actorTemplate"]["name"]
    if name.startswith("paperclip-"):
        return "paperclip"
    if name.startswith("t3-") or persona_of(actor) == "t3":
        return "t3"
    return "quark"


def outdated_workspaces() -> list[tuple[dict, dict, str]]:
    """(actor, the template it should be on, that template's persona) for each workspace on another template: an older
    image, an edited persona, or a persona that is gone, which becomes the default one."""
    templates = deployed_templates()
    found = []
    for a in workspaces():
        if not (old := persona_of(a)):
            continue
        persona = old if old in templates else DEFAULT_PERSONA
        template = templates[persona]
        if (ui := orchestrator_of(a)) != "quark":
            template = copy.deepcopy(template)
            template["metadata"]["name"] = ui + "-" + template["metadata"]["name"]
            template["containers"][0].setdefault("env", []).append({"name": "WORKSPACE_UI", "value": ui})
            if ui == "paperclip":
                template["containers"][0]["wakeupProbe"]["httpGet"]["path"] = "/quark8s/ready"
        if template["metadata"]["name"] != a["actorTemplate"]["name"]:
            found.append((a, template, persona))
    return found


def move_workspace(actor: dict, template: dict) -> None:
    """Suspends the workspace and points it at the template. /home/dev is kept; it boots afresh on its next use, so
    whatever was running in it ends."""
    kate = [str(ATE), "--context", CONTEXT]
    name, space, new = actor["metadata"]["name"], actor["metadata"]["atespace"], template["metadata"]["name"]
    if out([*kate, "get", "actor-template", new, "-a", space])[0]:
        with tempfile.NamedTemporaryFile("w", suffix=".yaml") as f:
            yaml.safe_dump(template | {"metadata": template["metadata"] | {"atespace": space}}, f)
            f.flush()
            run([*kate, "create", "actor-template", "-f", f.name], capture=True)
    # An open browser tab can wake it again between the two steps, and then the second one is refused.
    for _ in range(5):
        state = json.loads(run([*kate, "get", "actor", name, "-a", space, "-o", "json"], capture=True))
        state = state.get("actor", state)["status"]["state"]
        if state == "ACTOR_STATE_RUNNING":
            out([*kate, "suspend", "actor", name, "-a", space, "--mode=sync"])
        elif state == "ACTOR_STATE_CRASHED":  # back to its last snapshot
            out([*kate, "revert", "actor", name, "-a", space])
        if out([*kate, "update", "actor", name, "-a", space, "--template", new])[0] == 0:
            console.print(f"[green]{space}/{name}[/]: {actor['actorTemplate']['name']} -> {new}")
            return
        time.sleep(2)
    raise SystemExit(f"{space}/{name} would not move to {new}: close its browser tabs and try again")


def migrate() -> None:
    ensure_kubectl_ate()
    todo = outdated_workspaces()
    for actor, template, persona in todo:
        move_workspace(actor, template)
        if persona != persona_of(actor):
            record_persona(actor, persona)
    if not todo:
        console.print("every workspace is up to date")


def record_persona(actor: dict, persona: str) -> None:
    """The gateway's own note of a workspace's persona, which its pages show."""
    user, name = actor["metadata"]["atespace"].removeprefix("u-"), actor["metadata"]["name"]
    pk = (
        f"USER#{user}" if name == "workspace" else f"WS#{user}#{name}"
    )  # as services/workspace-gateway/registry.go
    with moto() as kw:
        table = boto3.resource("dynamodb", **kw).Table("quark8s-kind-users")
        if "Item" in table.get_item(Key={"pk": pk}):
            table.update_item(
                Key={"pk": pk},
                UpdateExpression="SET persona = :p, orchestrator = :ui",
                ExpressionAttributeValues={
                    ":p": persona,
                    ":ui": orchestrator_of(actor),
                },
            )


def sync_egress_policies(github: bool) -> None:
    """Workspaces keep the egress policy they were created with, so turning GitHub on or off, or editing the shared
    rules, updates each of them."""
    path = ROOT / (
        "k8s/workspaces/egress-policy.yaml" if github else "k8s/kind/base/egress-policy-passthrough.yaml"
    )
    rules = yaml.safe_load(path.read_text())["rules"]
    # Added by workspace-gateway for a user with a saved per-user API key; kept (and updated) while present.
    extra_rules = [
        (
            "ate-secret://github.quark8s.internal/kiro/api-key",
            yaml.safe_load((TEMPLATES / "egress-rules-kiro-api-key.yaml").read_text())["rules"],
        ),
        (
            "ate-secret://github.quark8s.internal/openrouter/api-key",
            yaml.safe_load((TEMPLATES / "egress-rules-openrouter.yaml").read_text())["rules"],
        ),
        (
            "ate-secret://github.quark8s.internal/anthropic/api-key",
            yaml.safe_load((TEMPLATES / "egress-rules-anthropic.yaml").read_text())["rules"],
        ),
        (
            "ate-secret://github.quark8s.internal/openai/api-key",
            yaml.safe_load((TEMPLATES / "egress-rules-openai.yaml").read_text())["rules"],
        ),
    ]
    kate = [str(ATE), "--context", CONTEXT]
    for a in workspaces():
        m = a["metadata"]
        want = list(rules)
        ref = ["egress-policy", m["name"], "-a", m["atespace"]]
        policy = yaml.safe_load(run([*kate, "get", *ref, "-o", "yaml"], capture=True))
        uris = {
            h.get("credentialUri")
            for r in policy.get("rules", [])
            for h in r.get("https", {}).get("effects", {}).get("replaceHeaders", [])
        }
        if github:
            for uri, extra in extra_rules:
                if uri in uris:
                    want += extra
        if policy["rules"] != want:
            policy["rules"] = want
            run([*kate, "update", *ref, "-f", "-"], capture=True, stdin=yaml.safe_dump(policy))


def deploy_quark8s(env: dict, email: str | None, groups: str | None) -> None:
    github_app = local_github_app()
    if github_app is None:
        console.print(
            "[yellow]no GitHub App yet: GitHub connect and git push are off (`just kind-github-app` registers one)[/]"
        )
    persona_rules()  # fail on a bad one before the slow steps
    ssh = ssh_settings()
    found, version = load_templates(), image_version(CONTAINERFILE.read_text())
    needed = {name for name in map(image_of, found.values()) if name}
    copies = {name: workspace_image(env, name, version) for name in sorted(needed)}
    templates = {p: kind_template(p, t, copies, version) for p, t in found.items()}
    names = list(SERVICES) if github_app else ["platform/workspace-gateway"]
    images = {n: push_service(env, n) for n in names}
    docs = kind_manifests(github_app is not None, images, templates, ssh)
    if github_app:
        # The addresses registered on the app as OAuth callbacks.
        set_gateway_env(docs, "PUBLIC_URL", ",".join(github_app["public_urls"]))

    # 1. Namespaces, NetworkPolicies and moto first: the gateway reads the GitHub App secret from moto at startup.
    first = [
        d for d in docs if d["kind"] in ("Namespace", "NetworkPolicy") or d["metadata"]["name"] == "moto"
    ]
    apply(first)
    run(kc("-n", "agent-system", "rollout", "status", "deployment/moto", "--timeout=180s"), capture=True)
    seed_moto(github_app)
    # 2. dev-sso's identity (kept across re-runs unless --email/--groups), then everything else.
    have = current_identity()
    email = email or (have[0] if have else default_email())
    groups = groups if groups is not None else (have[1] if have else DEFAULT_GROUPS)
    apply_identity(email, groups)
    if ssh:
        ensure_ssh_host_key()
    else:  # left from an earlier run with SSH on
        out(kc("-n", "agent-system", "delete", "--ignore-not-found", "deployment/ssh-gateway", "configmap/ssh-access",
               "networkpolicy/ssh-gateway", "serviceaccount/ssh-gateway"))  # fmt: skip
    apply(docs)
    gateway_ate_owner()
    sync_egress_policies(github_app is not None)
    for ns, dep in [("agent-system", "workspace-gateway"), ("oauth2-proxy", "dev-sso")] + (
        [("agent-system", "github-credential-provider")] if github_app else []
    ):
        run(kc("-n", ns, "rollout", "status", f"deployment/{dep}", "--timeout=300s"), capture=True)
    # A re-run with the same images doesn't restart the gateway; it must re-read a secret seeded into a new moto.
    run(kc("-n", "agent-system", "rollout", "restart", "deployment/workspace-gateway"), capture=True)
    # nginx reads the identity only at start.
    run(kc("-n", "oauth2-proxy", "rollout", "restart", "deployment/dev-sso"), capture=True)
    run(kc("-n", "oauth2-proxy", "rollout", "status", "deployment/dev-sso", "--timeout=120s"), capture=True)
    if ssh:  # it reads the mode only at start
        run(kc("-n", "agent-system", "rollout", "restart", "deployment/ssh-gateway"), capture=True)
        run(
            kc("-n", "agent-system", "rollout", "status", "deployment/ssh-gateway", "--timeout=180s"),
            capture=True,
        )
        console.print(f"SSH is {ssh[0]}: `just kind-ssh` serves it at {ssh[1]}:{SSH_PORT}")
    if not github_app:
        # A provider left from an earlier run with a GitHub App: no secret in moto any more, so it would crash-loop.
        gcp = "github-credential-provider"
        out(kc("-n", "agent-system", "delete", "--ignore-not-found", f"deployment/{gcp}", f"service/{gcp}",
               f"networkpolicy/{gcp}", f"serviceaccount/{gcp}"))  # fmt: skip
    run(
        kc("-n", "agent-system", "rollout", "status", "deployment/workspace-gateway", "--timeout=300s"),
        capture=True,
    )
    if old := outdated_workspaces():
        console.print(
            f"[yellow]{len(old)} workspace(s) still on an older image. `just kind-migrate` updates them: files are kept, "
            "but anything running in them stops.[/]"
        )


def switch_identity(email: str, groups: str) -> None:
    apply_identity(email, groups)
    run(kc("-n", "oauth2-proxy", "rollout", "restart", "deployment/dev-sso"), capture=True)
    run(kc("-n", "oauth2-proxy", "rollout", "status", "deployment/dev-sso", "--timeout=120s"), capture=True)


def listen_addresses(listen: str) -> str:
    """Browser listener addresses for QUARK8S_LISTEN. Anything unknown is refused."""
    if listen not in LISTEN_ADDRESSES:
        raise SystemExit(f"QUARK8S_LISTEN must be one of: {', '.join(LISTEN_ADDRESSES)}")
    return LISTEN_ADDRESSES[listen]


def open_browser_port(port: int) -> None:
    listen = os.environ.get("QUARK8S_LISTEN") or "localhost"
    addresses = listen_addresses(listen)
    console.print(
        f"[green]quark8s: http://localhost:{port}/quark8s/dashboard[/] (Chrome or Firefox; Ctrl-C stops)"
    )
    if listen == "all":
        console.print(
            f"[yellow]Listening on every address: anyone who can reach port {port} is signed in as you, no login.[/]"
        )
        if url := os.environ.get("QUARK8S_URL"):
            console.print(f"[dim]Other devices are sent to {url}, which must reach port {port} here.[/]")
        else:
            console.print(
                "[dim]Other devices need an HTTPS address: set QUARK8S_URL, then `just kind-up`.[/]"
            )
    # Keep the browser listener alive even when dev-sso or the cluster disappears.
    with tempfile.TemporaryDirectory() as tmp:
        binary = str(Path(tmp) / "kind-open")
        run(["go", "build", "-o", binary, "./cmd/kind-open"], cwd=ROOT / "services/workspace-gateway")
        try:
            run([binary, "--addresses", addresses, "--port", str(port), "--context", CONTEXT])
        except KeyboardInterrupt:
            pass


def selftest() -> None:
    """Pure checks (no cluster, no AWS; CI runs them): every allow/deny boundary of the dev-sso identity guard."""
    allowed = [
        ("jane.doe@example.org", "quark8s_users,quark8s_admins"),
        ("jane.doe@example.org", ""),
        ("a+b_c%d-e@sub.example.org", "quark8s_profile_engineering"),
        ("x@y.io", "a,,b"),  # empty entries are dropped, not rejected
    ]
    refused = [
        ("", "g"),
        ("no-at-sign", "g"),
        ("x@localhost", ""),  # no dot in the domain
        ('a"b@example.org', ""),  # would end the nginx string
        ("a@example.org;", ""),
        ("a b@example.org", ""),
        ("a@example.org\nproxy_set_header X 1", ""),
        ("a@example.org", "g;h"),
        ("a@example.org", "g h"),
        ("a@example.org", 'g"'),
        ("a@example.org", "g\nh"),
        ("a@example.org", "g{h}"),
    ]
    for email, groups in allowed:
        assert valid_identity(email, groups), (email, groups)
    for email, groups in refused:
        assert not valid_identity(email, groups), (email, groups)
        try:
            identity_conf(email, groups)
        except SystemExit:
            pass
        else:
            raise AssertionError(f"identity_conf accepted {email!r} {groups!r}")
    conf = identity_conf("jane.doe@example.org", "a,,b")
    assert 'X-Forwarded-Email "jane.doe@example.org"' in conf and 'X-Forwarded-User "jane.doe"' in conf
    assert 'X-Forwarded-Groups "a,b"' in conf and conf.count("proxy_set_header") == 4
    assert 'X-Forwarded-Groups ""' in identity_conf(
        "jane.doe@example.org", ""
    )  # empty: nginx drops the header

    assert image_version("ARG X=1\nARG IMAGE_VERSION=0.3.11\nARG IMAGE_VERSION\n") == "0.3.11"
    for bad in ("", "ARG IMAGE_VERSION\n", "ARG IMAGE_VERSION=latest\n"):
        try:
            image_version(bad)
        except SystemExit:
            pass
        else:
            raise AssertionError("image_version accepted " + repr(bad))

    assert (
        linux_size(16, 27.6) == (14, 14) and linux_size(2, 4) == (4, 12) and linux_size(64, 256) == (62, 128)
    )
    for remote in ("https://github.com/o/r.git", "https://github.com/o/r", "git@github.com:o/r.git",
                   "ssh://git@github.com/o/r.git", "https://x@github.com/o/r/"):  # fmt: skip
        assert repo_of(remote) == "o/r", remote
    for remote in ("", "https://gitlab.com/o/r", "https://github.com/o", "https://github.com.evil/o/r"):
        assert repo_of(remote) is None, remote
    assert [template_version(v) for v in ("0.3.9", "0.3.12", "0.4.0", "1.0.0")] == [309, 312, 400, 10000]
    try:
        template_version("0.3.100")  # would collide with 0.4.0
    except SystemExit:
        pass
    else:
        raise AssertionError("template_version accepted 0.3.100")
    for mode, host in (("disabled", ""), ("tailscale", ""), ("public", "h.example"), ("vpn", "10.0.0.1")):
        assert ssh_problem(mode, host) is None, (mode, host)
    for mode, host in (("", ""), ("on", "h"), ("Public", "h"), ("public", ""), ("vpn", "")):
        assert ssh_problem(mode, host), (mode, host)
    assert https_redirect_conf("") == ""
    redirect = https_redirect_conf("https://H.ts.net:8443")
    assert (
        'set $https_url "https://h.ts.net:8443";' in redirect and '$http_host = "h.ts.net:8443"' in redirect
    )
    assert r'"^(localhost|127\.0\.0\.1|\[::1\])$"' in redirect
    for bad_url in (
        "http://h",
        "https://",
        "https://h/x",
        'https://h"',
        "https://h;",
        "https://$host",
        "https://h\n",
    ):
        try:
            https_redirect_conf(bad_url)
        except SystemExit:
            pass
        else:
            raise AssertionError(f"https_redirect_conf accepted {bad_url!r}")

    assert listen_addresses("localhost") == "localhost"
    assert listen_addresses("all") == "0.0.0.0,::"
    for refused_listen in ("", "All", "0.0.0.0", "localhost,0.0.0.0", "10.0.0.1"):
        try:
            listen_addresses(refused_listen)
        except SystemExit:
            pass
        else:
            raise AssertionError(f"listen_addresses accepted {refused_listen!r}")

    assert ssh_bind_address("public", "h.example") == "0.0.0.0"
    assert ssh_bind_address("vpn", "10.0.0.1") == "10.0.0.1"
    try:
        ssh_bind_address("vpn", "0.0.0.0")  # every address, not just the VPN's
    except SystemExit:
        pass
    else:
        raise AssertionError("vpn would listen on every address")
    known = personas()
    assert {DEFAULT_PERSONA, "engineering"} <= set(known) and not {"t3", "bedrock-users"} & set(known)
    for rules in (DEFAULT_PERSONAS, "a=base", "a.b-c_d=base,x=engineering"):
        assert persona_rules_problem(rules, known) is None, rules
    for rules in (
        "",
        "a",
        "a=",
        "=base",
        "a=nope",
        "a=bedrock-users",
        "a=sre",
        "a=base,",
        "a b=base",
        "a=base;b=base",
        'a"=base',
    ):
        assert persona_rules_problem(rules, known), rules
    local = {
        "base": "localhost:5001/workspace/base@sha256:1",
        "sre": "localhost:5001/workspace/sre@sha256:2",
    }
    made = {p: kind_template(p, t, local, "0.3.12") for p, t in load_templates().items()}
    assert made["base"]["containers"][0]["image"] == local["base"]
    assert made["engineering"]["containers"][0]["image"] == local["base"]
    assert made["sre"]["containers"][0]["image"] == local["sre"]
    names = [t["metadata"]["name"] for t in made.values()]
    assert all(re.fullmatch(r"workspace-[a-z0-9-]+-v312\d{5}", n) for n in names), names
    for ui, prefix in (("quark", ""), ("t3", "t3-"), ("paperclip", "paperclip-")):
        actor = {"actorTemplate": {"name": prefix + "workspace-engineering-v123"}}
        assert orchestrator_of(actor) == ui and persona_of(actor) == "engineering"
    base = load_templates()["base"]
    again = [kind_template("base", base, local, v)["metadata"]["name"] for v in ("0.3.12", "0.3.13")]
    edited = kind_template("base", base | {"snapshotConfig": {}}, local, "0.3.12")["metadata"]["name"]
    assert again[0] == made["base"]["metadata"]["name"] and len({*again, edited}) == 3, (again, edited)
    other = base | {"containers": [base["containers"][0] | {"image": "example.com/mine@sha256:3"}]}
    assert kind_template("x", other, local, "0.3.12")["containers"][0]["image"] == "example.com/mine@sha256:3"
    assert reserved(16, 28949872, 14, 14) == {"cpu": "2", "memory": "14269808Ki"}
    assert reserved(8, 8 * 2**20, 14, 14) == {"cpu": "0", "memory": "0Ki"}  # smaller host: nothing to reserve
    assert kib("14Gi") == kib("14680064Ki") == 14 * 2**20
    console.print("[green]selftest passed[/]")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--profile", default="quark8s-kind", help="macOS: Colima profile (default: %(default)s)")
    size = "for pods" if LINUX else "for the VM"
    # Defaults come from .env (`just install`); argparse converts these strings like it does the options.
    saved = os.environ.get
    p.add_argument(
        "--cpu",
        type=int,
        default=saved("QUARK8S_CPU") or DEFAULT_CPU,
        help=f"CPUs {size} (default: %(default)s)",
    )
    p.add_argument(
        "--memory",
        type=int,
        default=saved("QUARK8S_MEMORY") or DEFAULT_MEMORY_GIB,
        help=f"GiB {size} (default: %(default)s)",
    )
    p.add_argument("--disk", type=int, default=100, help="macOS: GiB for the VM (default: %(default)s)")
    sub = p.add_subparsers(dest="cmd", required=True)
    up = sub.add_parser("up", help="create the cluster, install Substrate and quark8s")
    up.add_argument(
        "--email",
        default=saved("QUARK8S_EMAIL") or None,
        help="identity dev-sso signs in as (default: QUARK8S_EMAIL, else the current one, else git user.email)",
    )
    up.add_argument(
        "--groups",
        default=saved("QUARK8S_GROUPS") or None,
        help=f"comma-separated groups (default: QUARK8S_GROUPS, else the current ones, else {DEFAULT_GROUPS})",
    )
    up.add_argument("--substrate-only", action="store_true", help="skip quark8s")
    as_ = sub.add_parser("as", help="switch dev-sso to another identity")
    as_.add_argument("email")
    as_.add_argument("groups", nargs="?", default="", help="comma-separated (default: none)")
    op = sub.add_parser("open", help=f"serve http://localhost:{OPEN_PORT} across cluster restarts")
    op.add_argument("--port", type=int, default=OPEN_PORT)
    sub.add_parser("ssh", help=f"serve SSH on port {SSH_PORT} (QUARK8S_SSH says on which address)")
    sub.add_parser("migrate", help="move existing workspaces to the image the last `up` deployed")
    sub.add_parser("demo", help="counter suspend/resume gate")
    sub.add_parser("selftest", help="pure checks of the identity guard and template parsing (CI)")
    down = sub.add_parser("down", help="delete the cluster and stop the VM")
    down.add_argument(
        "--all", action="store_true", help="also delete the registry and image cache (macOS: the VM)"
    )
    a = p.parse_args()
    if a.cmd == "selftest":
        selftest()
        return 0

    # Commands run in several folders, so a relative KUBECONFIG (.env) must mean the same file in each.
    if kubeconfig := os.environ.get("KUBECONFIG"):
        os.environ["KUBECONFIG"] = os.pathsep.join(str(ROOT / f) for f in kubeconfig.split(os.pathsep) if f)
    # The justfile exports the eks-quark8s-1 AWS profile. Nothing here uses AWS, and moto's clients must not need it to exist.
    os.environ.pop("AWS_PROFILE", None)
    for tool in ("docker" if LINUX else "colima", "go", "kubectl", "curl", "git"):
        shutil.which(tool) or sys.exit(f"{tool} not found")

    if a.cmd == "down":
        st = local_docker() if LINUX else colima_status(a.profile)
        if st is not None:
            ensure_checkout()
            env = docker_env(st)
            if cluster_exists(env):
                run(kind("delete", "cluster", "--name", CLUSTER), env=env, cwd=SRC)
            if LINUX and a.all:
                out(["docker", "rm", "--force", "--volumes", "kind-registry"], env=env)
                console.print("deleted kind-registry")
            elif not LINUX:
                run(["colima", "stop", a.profile])
        if a.all and not LINUX:
            out(["colima", "delete", a.profile, "--force"])
            console.print(f"deleted colima profile {a.profile}")
        return 0

    if a.cmd == "as":
        switch_identity(a.email, a.groups)
        return 0
    if a.cmd == "migrate":
        migrate()
        return 0
    if a.cmd == "ssh":
        serve_ssh()
        return 0
    if a.cmd == "open":
        open_browser_port(a.port)
        return 0

    st = local_docker() if LINUX else ensure_colima(a.profile, a.cpu, a.memory, a.disk)
    env = docker_env(st)
    ensure_checkout()
    if a.cmd == "up":
        if cluster_exists(env):
            console.print(f"kind cluster {CLUSTER} exists; reinstalling Substrate over it")
            resume_cluster(env)
        else:
            create_cluster(env)
        if LINUX:
            size_node(env, a.cpu, a.memory)
        install_substrate(env)
        if a.substrate_only:
            console.print(f"[green]Substrate is up on {CONTEXT}[/]; `just kind-demo` checks it")
            return 0
        deploy_quark8s(env, a.email, a.groups)
        console.print(
            f"[green]quark8s is up on {CONTEXT}[/]; `just kind-open` serves it at http://localhost:{OPEN_PORT}"
        )
    elif a.cmd == "demo":
        if not cluster_exists(env):
            sys.exit(
                f"kind cluster {CLUSTER} does not exist; run `just kind-up-substrate` (or `just kind-up`) first"
            )
        demo(env)
    return 0


if __name__ == "__main__":
    sys.exit(main())
