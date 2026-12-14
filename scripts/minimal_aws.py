#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14,<3.15"
# dependencies = ["boto3[crt]>=1.44.20", "awscrt>=0.38.0", "pyyaml>=6.0.4", "rich>=15.0.0"]
# ///

"""Publish and deploy the disposable minimal AWS profile."""

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

import boto3
import yaml
from botocore.exceptions import BotoCoreError, ClientError
from egress_ca import cluster_ca, create_in_cluster
from egress_ca import valid as valid_egress_ca
from kind import ATE, ROOT, ensure_checkout, ensure_kubectl_ate, github_repo, image_version, source_tag

CONTEXT = "eks-quark8s-min-1"
TF = ROOT / "infra/terraform/envs/eks-quark8s-min-1"
K8S = ROOT / "k8s"
MINIMAL = K8S / "minimal"
PLATFORM = K8S / "platform"
HA_PROXY = "haproxy:3.2-alpine@sha256:2fc188d946d2feffa623c95713f5c3ef38063fa234a06244781f0719f8a1b01f"
MOTO_HOST = "moto.agent-system.svc"
MOTO_CLIENTS = ("workspace-gateway", "github-credential-provider", "bedrock-finops-proxy")
KMS_ALIAS = "alias/quark8s-minimal"
# eks-quark8s-1's VPC. Platform NetworkPolicies name it; a minimal cluster may use another CIDR.
MANAGED_VPC_CIDR = "10.42.0.0/16"
PROMETHEUS_SERVICE_URL = "http://kube-prometheus-stack-prometheus.monitoring.svc:9090"


def run(*args, data=None, capture=False):
    return subprocess.run(args, cwd=ROOT, input=data, text=True, capture_output=capture, check=True).stdout


def kubectl(*args, **kwargs):
    return run("kubectl", "--context", CONTEXT, *args, **kwargs)


def terraform_outputs():
    outputs = json.loads(run("terraform", f"-chdir={TF}", "output", "-json", capture=True))
    return {name: item["value"] for name, item in outputs.items()}


def apply(*docs):
    kubectl(
        "apply", "--server-side", "--field-manager=quark8s-minimal", "-f", "-", data=yaml.safe_dump_all(docs)
    )


def get(kind, name, namespace):
    result = kubectl("get", kind, name, "-n", namespace, "--ignore-not-found", "-o", "json", capture=True)
    return json.loads(result) if result else None


def put_secret(name, namespace, data):
    apply(
        {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": name, "namespace": namespace},
            "type": "Opaque",
            "data": {key: base64.b64encode(value).decode() for key, value in data.items()},
        }
    )


def read_docs(path):
    return [doc for doc in yaml.safe_load_all(path.read_text()) if doc]


def kustomize(path):
    return list(
        yaml.safe_load_all(
            run("kubectl", "kustomize", "--load-restrictor", "LoadRestrictionsNone", str(path), capture=True)
        )
    )


def bootstrap(path):
    if path and not Path(path).is_file():
        raise SystemExit("Pass the path to an age-encrypted bootstrap JSON file.")
    if path:
        identity = os.getenv("MINIMAL_BOOTSTRAP_IDENTITY")
        body = json.loads(
            run("age", "--decrypt", *(["-i", identity] if identity else []), path, capture=True)
        )
        oidc = body.get("oidc", {})
        if any(
            not isinstance(oidc.get(key), str) or not oidc[key]
            for key in ("client-id", "client-secret", "cookie-secret")
        ):
            raise SystemExit("Bootstrap file requires OIDC client-id, client-secret and cookie-secret.")
        github = body.get("github")
        if github and any(
            not isinstance(github.get(key), str) or not github[key]
            for key in ("client_id", "client_secret", "slug")
        ):
            raise SystemExit("Bootstrap GitHub object requires client_id, client_secret and slug.")
        put_secret("oauth2-proxy", "oauth2-proxy", {key: value.encode() for key, value in oidc.items()})
        if github:
            put_secret("minimal-github-app", "agent-system", {"app.json": json.dumps(github).encode()})
        if "egress_ca" in body:
            ca = valid_egress_ca(body["egress_ca"])
            if ca is None:
                raise SystemExit(
                    "Bootstrap egress_ca requires the base64 Secret data for pool, tls.crt and tls.key."
                )
            live_ca = cluster_ca(CONTEXT)
            if live_ca and live_ca != ca:
                raise SystemExit("The bootstrap egress CA differs from the CA already serving this cluster.")
            if not live_ca:
                create_in_cluster(CONTEXT, ca)
    if not get("secret", "oauth2-proxy", "oauth2-proxy"):
        raise SystemExit("Run just minimal-up with an age-encrypted bootstrap file to configure SSO.")
    return bool(get("secret", "minimal-github-app", "agent-system"))


def proxy_tls():
    if get("secret", "minimal-moto-tls", "agent-system"):
        return
    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp)
        ca, key = directory / "ca.pem", directory / "ca.key"
        run(
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:3072",
            "-noenc",
            "-days",
            "365",
            "-subj",
            "/CN=quark8s minimal Moto tunnel CA",
            "-keyout",
            str(key),
            "-out",
            str(ca),
            capture=True,
        )
        secrets = {"ca.pem": ca.read_bytes()}
        identities = {"server": ("serverAuth", f"DNS:{MOTO_HOST}")}
        identities.update(
            (client, ("clientAuth", f"URI:spiffe://cluster.local/ns/agent-system/sa/{client}"))
            for client in MOTO_CLIENTS
        )
        for name, (usage, san) in identities.items():
            cert, private, request, ext = [
                directory / f"{name}.{suffix}" for suffix in ("pem", "key", "csr", "ext")
            ]
            ext.write_text(f"extendedKeyUsage={usage}\nsubjectAltName={san}\n")
            run(
                "openssl",
                "req",
                "-new",
                "-newkey",
                "rsa:2048",
                "-noenc",
                "-subj",
                f"/CN={name}",
                "-keyout",
                str(private),
                "-out",
                str(request),
                capture=True,
            )
            run(
                "openssl",
                "x509",
                "-req",
                "-in",
                str(request),
                "-CA",
                str(ca),
                "-CAkey",
                str(key),
                "-CAcreateserial",
                "-days",
                "365",
                "-extfile",
                str(ext),
                "-out",
                str(cert),
                capture=True,
            )
            secrets[f"{name}.pem"] = cert.read_bytes() + private.read_bytes()
        put_secret("minimal-moto-tls", "agent-system", secrets)


def add_moto_proxy(pod, mode):
    identity = "server" if mode == "server" else pod["serviceAccountName"]
    container = {
        "name": f"moto-{mode}",
        "image": HA_PROXY,
        "args": ["-W", "-db", "-f", f"/etc/moto-proxy/{mode}.cfg"],
        "volumeMounts": [
            {"name": "moto-proxy", "mountPath": "/etc/moto-proxy", "readOnly": True},
            {"name": "moto-tls", "mountPath": "/run/moto-tls", "readOnly": True},
        ],
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
        "resources": {"requests": {"cpu": "10m", "memory": "24Mi"}, "limits": {"memory": "64Mi"}},
    }
    if mode == "server":
        container["ports"] = [{"name": "moto-tls", "containerPort": 5443}]
        container["readinessProbe"] = {"tcpSocket": {"port": "moto-tls"}}
        pod["containers"].append(container)
    else:
        container["restartPolicy"] = "Always"
        pod.setdefault("initContainers", []).append(container)
    pod.setdefault("volumes", []).extend(
        [
            {"name": "moto-proxy", "configMap": {"name": "moto-proxy"}},
            {
                "name": "moto-tls",
                "secret": {
                    "secretName": "minimal-moto-tls",
                    "items": [
                        {"key": "ca.pem", "path": "ca.pem"},
                        {"key": f"{identity}.pem", "path": "identity.pem"},
                    ],
                },
            },
        ]
    )


def moto_manifests():
    deployment, service = read_docs(K8S / "kind/base/moto.yaml")
    deployment["spec"]["strategy"] = {"type": "Recreate"}
    pod = deployment["spec"]["template"]["spec"]
    moto = pod["containers"][0]
    moto["command"] = ["moto_server", "-H", "127.0.0.1", "-p", "5000"]
    moto["readinessProbe"] = {
        "exec": {
            "command": [
                "python",
                "-c",
                "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/moto-api/', timeout=2).close()",
            ]
        },
    }
    service["spec"]["ports"] = [{"name": "tls", "port": 5443, "targetPort": "moto-tls"}]
    add_moto_proxy(pod, "server")
    return [*read_docs(MINIMAL / "moto-proxy.yaml"), deployment, service]


def tables(enabled):
    return {"users": None, "requests": "sk", **({"ledger": "sk", "realtime": None} if enabled else {})}


def seed_moto(enabled):
    # Port-forward to the emulator's loopback API for bootstrap. Workloads only get the mTLS endpoint.
    with subprocess.Popen(
        ["kubectl", "--context", CONTEXT, "-n", "agent-system", "port-forward", "deployment/moto", ":5000"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    ) as pf:
        try:
            line = pf.stdout.readline()
            match = re.search(r"Forwarding from 127\.0\.0\.1:(\d+) -> 5000", line)
            if not match:
                raise SystemExit("Failed to port-forward Moto for bootstrap.")
            args = {
                "endpoint_url": f"http://127.0.0.1:{match[1]}",
                "region_name": "us-east-1",
                "aws_access_key_id": "minimal",
                "aws_secret_access_key": "minimal",
            }
            ddb = boto3.client("dynamodb", **args)
            kms = boto3.client("kms", **args)
            for attempt in range(10):
                try:
                    existing = set(ddb.list_tables()["TableNames"])
                    key = next(
                        (
                            a["TargetKeyId"]
                            for a in kms.list_aliases()["Aliases"]
                            if a["AliasName"] == KMS_ALIAS
                        ),
                        None,
                    )
                    break
                except BotoCoreError, ClientError:
                    if attempt == 9:
                        raise
                    time.sleep(1)
            marker = get("configmap", "minimal-moto-state", "agent-system")
            if marker and (marker["data"]["key-id"] != key or not {"users", "requests"} <= existing):
                raise SystemExit(
                    "Moto lost its workspace registry or key. Keep this cluster for inspection and bootstrap a disposable environment with fresh state."
                )
            for name, sort_key in tables(enabled).items():
                if name in existing:
                    continue
                keys = [("pk", "HASH")] + ([(sort_key, "RANGE")] if sort_key else [])
                ddb.create_table(
                    TableName=name,
                    KeySchema=[{"AttributeName": key, "KeyType": kind} for key, kind in keys],
                    AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"} for key, _ in keys],
                    BillingMode="PAY_PER_REQUEST",
                )
            if not key:
                key = kms.create_key()["KeyMetadata"]["KeyId"]
                kms.create_alias(AliasName=KMS_ALIAS, TargetKeyId=key)
            if not marker:
                apply(
                    {
                        "apiVersion": "v1",
                        "kind": "ConfigMap",
                        "metadata": {"name": "minimal-moto-state", "namespace": "agent-system"},
                        "data": {"key-id": key},
                    }
                )
        finally:
            pf.terminate()


def repository(registry, namespace, name):
    if registry == "ecr":
        return f"{namespace}/{name}"
    host = {"ghcr": "ghcr.io", "dockerhub": "docker.io"}[registry]
    return f"{host}/{namespace}/{name.replace('/', '-')}"


def published_workspace_image(name, version):
    """Digest of the linux/amd64 workspace image this repo's image workflow publishes."""
    repo = github_repo()
    if not repo:
        raise SystemExit(
            "origin is not a github.com remote, so the published workspace image cannot be found."
        )
    target = name.removeprefix("workspace/")
    ref = f"ghcr.io/{repo.lower()}/workspace-{target}:{version}"
    probe = subprocess.run(
        ["crane", "digest", "--platform", "linux/amd64", ref],
        check=False,
        text=True,
        capture_output=True,
    )
    digest = probe.stdout.strip()
    if probe.returncode or not digest.startswith("sha256:"):
        detail = (probe.stderr or "").strip().splitlines()
        tail = detail[-1] if detail else "crane digest failed"
        raise SystemExit(f"{ref} is not published ({tail}).")
    image = f"{ref.rpartition(':')[0]}@{digest}"
    print(f"using published {image}")
    return image


def publish_images(registry, namespace, enabled, github, published_workspaces=False):
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", namespace):
        raise SystemExit("Invalid container registry namespace.")
    if registry == "ecr":
        # amazon-ecr-credential-helper answers pulls/pushes itself; docker login cannot store into it.
        cfg = Path(os.environ.get("DOCKER_CONFIG", Path.home() / ".docker")) / "config.json"
        helpers = json.loads(cfg.read_text()).get("credHelpers", {}) if cfg.exists() else {}
        if namespace not in helpers:
            password = run("aws", "ecr", "get-login-password", capture=True)
            run("docker", "login", "--username", "AWS", "--password-stdin", namespace, data=password)
    images = {}
    services = ["workspace-gateway"] + (["github-credential-provider"] if github else [])
    if enabled:
        services.append("bedrock-finops-proxy")
    builds = [(f"platform/{name}", f"services/{name}", [], "") for name in services]
    version = image_version((ROOT / "images/base/Containerfile").read_text())
    for target in ("base", "sre"):
        builds.append((f"workspace/{target}", "images/base", ["--target", target], f"{version}-"))
    for name, source, flags, prefix in builds:
        if published_workspaces and name.startswith("workspace/"):
            images[name] = published_workspace_image(name, version)
            continue
        repo = repository(registry, namespace, name)
        ref = f"{repo}:{prefix}{source_tag(source)}"
        probe = subprocess.run(["crane", "digest", ref], check=False, text=True, capture_output=True)
        if probe.returncode:
            run(
                "docker",
                "buildx",
                "build",
                "--platform",
                "linux/amd64",
                *flags,
                "-f",
                f"{source}/Containerfile",
                "-t",
                ref,
                "--push",
                source,
            )
        digest = run("crane", "digest", ref, capture=True).strip()
        images[name] = f"{repo}@{digest}"
    return images


def release_images(tfo, github):
    registry = tfo["image_registry"]
    namespace = tfo["ecr_registry"] if registry == "ecr" else tfo["registry_namespace"]
    # Workspace images come from this repo's public GHCR packages (ci-workspace-image-build).
    # Platform images still publish to image_registry (ECR avoids a local write:packages token).
    images = publish_images(registry, namespace, tfo["bedrock_enabled"], github, published_workspaces=True)
    with tempfile.TemporaryDirectory() as docker_config:
        for image in images.values():
            if ".dkr.ecr." in image:
                continue
            # A build operator's credentials can resolve a private image that the worker cannot pull.
            probe = subprocess.run(
                ["crane", "digest", image],
                env={**os.environ, "DOCKER_CONFIG": docker_config},
                capture_output=True,
                check=False,
            )
            if probe.returncode:
                raise SystemExit(
                    f"Anonymous pull failed for {image}. Check registry visibility and availability."
                )
    return images


def configure_app(docs, settings, image, with_github=False):
    deployment = next(doc for doc in docs if doc["kind"] == "Deployment")
    pod = deployment["spec"]["template"]["spec"]
    add_moto_proxy(pod, "client")
    app = pod["containers"][0]
    app["image"] = image
    app["env"] = [entry for entry in app["env"] if entry["name"] not in settings]
    app["env"].extend({"name": key, **config} for key, config in settings.items() if config is not None)
    if "AWS_ENDPOINT_URL" in settings:
        # Gateway/provider have only local SDK credentials in the minimal deployment.
        for doc in docs:
            if doc["kind"] == "NetworkPolicy":
                doc["spec"]["egress"] = [
                    rule
                    for rule in doc["spec"]["egress"]
                    if not any(
                        peer.get("ipBlock", {}).get("cidr") == "169.254.170.23/32" for peer in rule["to"]
                    )
                ]
    if with_github:
        app["env"].append({"name": "GITHUB_APP_SECRET_FILE", "value": "/run/minimal-github/app.json"})
        app.setdefault("volumeMounts", []).append(
            {"name": "github-app", "mountPath": "/run/minimal-github", "readOnly": True}
        )
        pod["volumes"].append({"name": "github-app", "secret": {"secretName": "minimal-github-app"}})
        # A changed OAuth secret rolls both clients in the same deployment pass.
        secret = get("secret", "minimal-github-app", "agent-system")
        annotations = deployment["spec"]["template"]["metadata"].setdefault("annotations", {})
        annotations["quark8s.dev/github-app-version"] = secret["metadata"]["resourceVersion"]


def values(**env):
    return {key: {"value": value} if value is not None else None for key, value in env.items()}


def gateway_manifests(tfo, github, images):
    docs = kustomize(PLATFORM / "workspace-gateway")
    enabled = tfo["bedrock_enabled"]
    personas = {"base": "base", "engineering": "base", "sre": "sre"}
    groups = ["quark8s_profile_engineering=engineering"]
    config = next(d for d in docs if d["kind"] == "ConfigMap")["data"]
    if not enabled:
        for key in ("bedrock-env.yaml", "egress-rules-bedrock.yaml"):
            del config[key]
    if not github:
        config["egress-policy.yaml"] = (K8S / "kind/base/egress-policy-passthrough.yaml").read_text()
        del config["egress-rules-kiro-api-key.yaml"]  # needs github-credential-provider
        del config["egress-rules-openrouter.yaml"]  # needs github-credential-provider
    for persona, target in personas.items():
        path = f"template-{persona}.yaml"
        # Full EKS registers the SRE template on its first image push. Minimal EKS pins its own images.
        template = yaml.safe_load(
            config.get(path, config["template-base.yaml"]) if persona == "sre" else config[path]
        )
        template["containers"][0]["image"] = images[f"workspace/{target}"]
        digest = hashlib.sha256(yaml.safe_dump(template).encode()).hexdigest()
        template["metadata"]["name"] = f"workspace-{persona}-v{int(digest[:12], 16)}"
        config[path] = yaml.safe_dump(template)

    # The Kustomize-generated hash predates the image and persona changes. Roll the gateway when its mounted content changes.
    deployment = next(d for d in docs if d["kind"] == "Deployment")
    annotations = deployment["spec"]["template"]["metadata"].setdefault("annotations", {})
    annotations["quark8s.dev/workspace-manifests"] = hashlib.sha256(
        yaml.safe_dump(config).encode()
    ).hexdigest()
    settings = values(
        AWS_ENDPOINT_URL="http://127.0.0.1:5000",
        AWS_ACCESS_KEY_ID="minimal",
        AWS_SECRET_ACCESS_KEY="minimal",
        PUBLIC_URL=f"https://{tfo['platform_hostname']}",
        OIDC_ISSUER_URL=tfo["oidc_issuer_url"],
        OIDC_GROUPS_CLAIM=tfo["oidc_groups_claim"],
        GITHUB_APP_SECRET_ID=None,
        GITHUB_TOKEN_KMS_KEY=KMS_ALIAS,
        USERS_TABLE="users",
        REQUESTS_TABLE="requests",
        LEDGER_TABLE="ledger" if enabled else None,
        REALTIME_TABLE="realtime" if enabled else None,
        PERSONA_GROUPS=",".join(groups),
        BEDROCK_GROUPS="quark8s_profile_bedrock_users" if enabled else None,
        PROMETHEUS_URL=PROMETHEUS_SERVICE_URL if monitoring_installed() else None,
        WORKSPACE_CAP=str(tfo["worker_desired_size"] * 19),
    )
    settings["OIDC_CLIENT_ID"] = {
        "valueFrom": {"secretKeyRef": {"name": "minimal-oidc-audience", "key": "client-id"}}
    }
    configure_app(docs, settings, images["platform/workspace-gateway"], github)
    oidc = get("secret", "oauth2-proxy", "oauth2-proxy")
    annotations["quark8s.dev/oidc-version"] = oidc["metadata"]["resourceVersion"]
    return docs


def use_vpc(doc, vpc_cidr):
    """Rewrite eks-quark8s-1's VPC CIDR so scrapes and admission webhooks match this cluster."""
    if vpc_cidr == MANAGED_VPC_CIDR:
        return doc
    rendered = yaml.safe_dump(doc)
    if MANAGED_VPC_CIDR not in rendered:
        return doc
    return yaml.safe_load(rendered.replace(MANAGED_VPC_CIDR, vpc_cidr))


def monitoring_installed():
    return bool(get("service", "kube-prometheus-stack-prometheus", "monitoring"))


def enable_gateway_prometheus():
    """Point workspace-gateway at Prometheus. Later `minimal-deploy` runs keep the URL while the Service exists."""
    if not monitoring_installed():
        raise SystemExit("Prometheus is not installed.")
    kubectl(
        "set",
        "env",
        "-n",
        "agent-system",
        "deployment/workspace-gateway",
        "-c",
        "gateway",
        f"PROMETHEUS_URL={PROMETHEUS_SERVICE_URL}",
    )
    kubectl("-n", "agent-system", "rollout", "status", "deployment/workspace-gateway", "--timeout=10m")
    print(f"workspace-gateway queries {PROMETHEUS_SERVICE_URL}")


def network_policies(tfo, github):
    # Includes website and monitoring, which stay empty until those optional pieces are installed.
    policy_docs = [use_vpc(doc, tfo["vpc_cidr"]) for doc in kustomize(PLATFORM / "network-policy")]
    egress = read_docs(PLATFORM / "egress/networkpolicy.yaml")[0]
    disabled = set()
    if not tfo["bedrock_enabled"]:
        disabled.add("bedrock-finops-proxy")
    if not github:
        disabled.add("github-credential-provider")
    egress["spec"]["egress"] = [
        rule
        for rule in egress["spec"]["egress"]
        if not any(
            peer.get("podSelector", {}).get("matchLabels", {}).get("app") in disabled for peer in rule["to"]
        )
    ]
    apply(*policy_docs, egress, *read_docs(MINIMAL / "networkpolicy.yaml"))


def owner():
    ensure_checkout()
    ensure_kubectl_ate()
    cmd = [str(ATE), "--context", CONTEXT]
    path = PLATFORM / "workspace-gateway/ate-access-policy.yaml"
    if (
        subprocess.run(
            [*cmd, "create", "access-policy", "--global", "-f", str(path)], check=False, capture_output=True
        ).returncode
        == 0
    ):
        return
    live = yaml.safe_load(run(*cmd, "get", "access-policy", "--global", "-o", "yaml", capture=True))
    live["bindings"] = yaml.safe_load(path.read_text())["bindings"]
    run(*cmd, "update", "access-policy", "--global", "-f", "-", data=yaml.safe_dump(live))


def verify_context(tfo):
    # The context dials a local tunnel (eks_tunnel.py); the cluster it must reach is the name it verifies over TLS.
    if tfo["cluster_name"] != CONTEXT or tfo["cluster_endpoint"].removeprefix("https://") != kubectl(
        "config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.tls-server-name}", capture=True
    ):
        raise SystemExit("The minimal kube context does not match the minimal Terraform cluster.")


def deploy(tfo, path, install):
    verify_context(tfo)
    for namespace in (
        "agent-system",
        "oauth2-proxy",
        "ate-workspaces",
        "envoy-gateway-system",
        "monitoring",
        "website",
    ):
        doc = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": namespace}}
        if namespace == "agent-system":
            doc["metadata"]["labels"] = {"ate.dev/api-access": "true"}
        apply(doc)
    github = bootstrap(path)
    oidc = get("secret", "oauth2-proxy", "oauth2-proxy")
    put_secret(
        "minimal-oidc-audience", "agent-system", {"client-id": base64.b64decode(oidc["data"]["client-id"])}
    )
    if install:
        if tfo["image_registry"] == "ecr":
            run("scripts/mirror_substrate.py", "images", "--apply")
        run(
            "scripts/mirror_substrate.py",
            "gvisor",
            "--apply",
            "--assets-bucket",
            tfo["substrate_assets_bucket"],
        )
        apply(*read_docs(MINIMAL / "postgres-storageclass.yaml"))
        run(
            "scripts/install_substrate.py",
            "--context",
            CONTEXT,
            "--tf-dir",
            str(TF),
            "--minimal",
            *([] if github else ["--without-github"]),
        )
    network_policies(tfo, github)
    proxy_tls()
    apply(*moto_manifests())
    kubectl("-n", "agent-system", "rollout", "status", "deployment/moto", "--timeout=5m")
    seed_moto(tfo["bedrock_enabled"])
    images = release_images(tfo, github)
    _, pool = read_docs(K8S / "workspaces/workerpool.yaml")
    pool["spec"]["replicas"] = tfo["worker_desired_size"]
    repository_name = tfo["substrate_image_repo"]
    pool["spec"]["workerImage"] = (
        f"{repository_name}/ateworker-gvisor@{pool['spec']['workerImage'].split('@')[1]}"
    )
    apply(pool)
    owner()
    services = ["workspace-gateway"]
    if github:
        docs = kustomize(PLATFORM / "github-credential-provider")
        configure_app(
            docs,
            values(
                AWS_ENDPOINT_URL="http://127.0.0.1:5000",
                AWS_ACCESS_KEY_ID="minimal",
                AWS_SECRET_ACCESS_KEY="minimal",
                USERS_TABLE="users",
                KMS_KEY_ID=KMS_ALIAS,
            ),
            images["platform/github-credential-provider"],
            True,
        )
        apply(*docs)
        services.append("github-credential-provider")
    if tfo["bedrock_enabled"]:
        docs = [d for d in kustomize(PLATFORM / "bedrock-finops-proxy") if d["kind"] != "Namespace"]
        configure_app(
            docs,
            values(
                LOCAL_DYNAMODB="true",
                USERS_TABLE="users",
                LEDGER_TABLE="ledger",
                REALTIME_TABLE="realtime",
                PROMPT_LOG_BUCKET=tfo.get("finops_prompt_log_bucket"),
                BEDROCK_INVOKER_ROLE_ARN=tfo["bedrock_invoker_role_arn"],
                MODEL_PROFILES=json.dumps(tfo["bedrock_model_profiles"]),
            ),
            images["platform/bedrock-finops-proxy"],
        )
        apply(*docs)
        services.append("bedrock-finops-proxy")
    else:
        kubectl(
            "-n",
            "agent-system",
            "delete",
            "deployment,networkpolicy,serviceaccount",
            "bedrock-finops-proxy",
            "--ignore-not-found",
        )
        kubectl("-n", "agent-system", "delete", "service", "bedrock-proxy", "--ignore-not-found")
    apply(*gateway_manifests(tfo, github, images))
    for service in services:
        kubectl("-n", "agent-system", "rollout", "status", f"deployment/{service}", "--timeout=10m")
    print(f"Minimal AWS workspace gateway ready at https://{tfo['platform_hostname']}")


def quoted(value):
    if not isinstance(value, str) or not value or '"' in value or "\n" in value:
        raise SystemExit(f"oauth2-proxy setting must be one line without quotes: {value!r}")
    return f'"{value}"'


def assign(text, key, rendered):
    """Replace one `key = ...` line in the oauth2-proxy config file."""
    updated, count = re.subn(rf"(?m)^{re.escape(key)} = .*$", f"{key} = {rendered}", text, count=1)
    if count != 1:
        raise SystemExit(f"oauth2-proxy config has no {key} setting")
    return updated


def sso_config(text, tfo):
    """Fill the chart's sample SSO settings from the minimal tfvars. The callback follows platform_hostname."""
    host = tfo["platform_hostname"]
    groups = [
        group
        for group in tfo["oidc_allowed_groups"]
        if tfo["bedrock_enabled"] or group != "quark8s_profile_bedrock_users"
    ]
    if not groups:
        raise SystemExit("oidc_allowed_groups is empty after dropping the Bedrock group.")
    text = assign(text, "oidc_issuer_url", quoted(tfo["oidc_issuer_url"]))
    text = assign(text, "redirect_url", quoted(f"https://{host}/oauth2/callback"))
    text = assign(
        text, "email_domains", "[ " + ", ".join(quoted(domain) for domain in tfo["oidc_email_domains"]) + " ]"
    )
    text = assign(text, "oidc_groups_claim", quoted(tfo["oidc_groups_claim"]))
    return assign(text, "allowed_groups", "[ " + ", ".join(quoted(group) for group in groups) + " ]")


def deploy_sso(tfo):
    verify_context(tfo)
    config = yaml.safe_load((PLATFORM / "oauth2-proxy/values.yaml").read_text())
    host = tfo["platform_hostname"]
    config["config"]["configFile"] = sso_config(config["config"]["configFile"], tfo)
    config["gatewayApi"]["hostnames"] = [host]
    run("helm", "repo", "add", "oauth2-proxy", "https://oauth2-proxy.github.io/manifests", "--force-update")
    run(
        "helm",
        "--kube-context",
        CONTEXT,
        "upgrade",
        "--install",
        "oauth2-proxy",
        "oauth2-proxy/oauth2-proxy",
        "--version",
        "10.7.4",
        "-n",
        "oauth2-proxy",
        "-f",
        "-",
        "--wait",
        data=yaml.safe_dump(config),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("sso")
    sub.add_parser("netpol")
    sub.add_parser("prometheus")
    deploy_args = sub.add_parser("deploy")
    deploy_args.add_argument("--bootstrap")
    deploy_args.add_argument("--install", action="store_true")
    publish = sub.add_parser("publish")
    publish.add_argument("registry", choices=["ghcr", "dockerhub", "ecr"])
    publish.add_argument("namespace")
    publish.add_argument("--bedrock", action="store_true")
    publish.add_argument("--github", action="store_true")
    args = parser.parse_args()
    if args.command == "publish":
        print(json.dumps(publish_images(args.registry, args.namespace, args.bedrock, args.github), indent=2))
    elif args.command == "sso":
        deploy_sso(terraform_outputs())
    elif args.command == "netpol":
        tfo = terraform_outputs()
        verify_context(tfo)
        network_policies(tfo, bool(get("secret", "minimal-github-app", "agent-system")))
    elif args.command == "prometheus":
        verify_context(terraform_outputs())
        enable_gateway_prometheus()
    else:
        deploy(terraform_outputs(), args.bootstrap, args.install)


if __name__ == "__main__":
    main()
