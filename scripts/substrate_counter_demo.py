#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14,<3.15"
# dependencies = [
#     "boto3[crt]>=1.44.20",  # crt: needed for `aws login` (login_session) profiles
#     "awscrt>=0.38.0",
#     "rich>=15.0.0",
# ]
# ///

"""Prove Substrate end to end with the upstream counter demo on eks-quark8s-1.

Applies k8s/substrate/demo/counter (WorkerPool pinned to the gVisor nodes + ActorTemplate with the
ECR images), creates an actor, increments it through `kubectl ate proxy`, suspends it synchronously,
confirms snapshot objects landed in S3, resumes it and checks the counters continued. Prints timings.

`kubectl-ate` is built from a fresh clone of the pinned upstream commit unless --kubectl-ate is given.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import boto3
import substrate_release
from rich.console import Console

console = Console()
ROOT = Path(__file__).resolve().parent.parent
DEMO = ROOT / "k8s/substrate/demo/counter"
TF_DIR = ROOT / "infra/terraform/envs/eks-quark8s-1"
COMMIT = substrate_release.load().commit  # k8s/substrate/release.json
ATESPACE = "ate-demo-counter"
ACTOR = "demo-actor"
PORT = 8000


def sh(cmd: list[str], *, check: bool = True, cwd: Path | None = None) -> str:
    r = subprocess.run(cmd, capture_output=True, text=True, check=False, cwd=cwd)
    if check and r.returncode:
        raise SystemExit(f"{' '.join(cmd)} failed: {r.stderr.strip()}")
    return (r.stdout + r.stderr).strip()


def post() -> str:
    return sh(["curl", "-s", "-m", "60", "-X", "POST", f"http://localhost:{PORT}"])


def counter(text: str) -> int:
    m = re.search(r"preserved memory count: (\d+)", text)
    if not m:
        raise SystemExit(f"unexpected counter response: {text!r}")
    return int(m.group(1))


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--profile", default="default")
    p.add_argument("--region", default="us-east-1")
    p.add_argument("--context", default="eks-quark8s-1")
    p.add_argument("--kubectl-ate", help="path to a kubectl-ate binary")
    p.add_argument("--keep", action="store_true", help="keep the actor afterwards")
    a = p.parse_args()

    outputs = json.loads(sh(["terraform", f"-chdir={TF_DIR}", "output", "-json"]))
    registry = os.environ.get("QUARK8S_ECR_REGISTRY") or outputs["ecr_registry"]["value"]
    bucket = outputs["substrate_snapshot_bucket"]["value"]

    ate = a.kubectl_ate
    if not ate:
        d = Path(tempfile.mkdtemp(prefix="substrate-demo-"))
        sh(
            [
                "git",
                "clone",
                "-q",
                "https://github.com/agent-substrate/substrate.git",
                str(d / "src"),
            ]
        )
        sh(["git", "checkout", "-q", COMMIT], cwd=d / "src")
        substrate_release.check_checkout(d / "src", substrate_release.load())
        ate = str(d / "kubectl-ate")
        console.print("building kubectl-ate")
        sh(["go", "build", "-o", ate, "./cmd/kubectl-ate"], cwd=d / "src")
    kate = [ate, "--context", a.context]
    kc = ["kubectl", "--context", a.context]

    with tempfile.TemporaryDirectory(prefix="substrate-counter-") as d:
        rendered = Path(d)
        for name in ("workerpool.yaml", "template.yaml"):
            (rendered / name).write_text((DEMO / name).read_text().replace("QUARK8S_ECR_REGISTRY", registry))
        sh([*kc, "apply", "-f", str(rendered / "workerpool.yaml")])
        sh(
            [
                *kc,
                "-n",
                ATESPACE,
                "rollout",
                "status",
                "deployment/counter",
                "--timeout=300s",
            ],
            check=False,
        )
        sh([*kate, "create", "atespace", ATESPACE], check=False)  # exists on re-runs
        sh(
            [*kate, "create", "actor-template", "-f", str(rendered / "template.yaml")],
            check=False,
        )
    console.print("waiting for the golden snapshot")
    for _ in range(60):
        if "goldenTag" in sh([*kate, "get", "actor-template", "counter", "-a", ATESPACE, "-o", "yaml"]):
            break
        time.sleep(5)
    else:
        raise SystemExit("golden snapshot never became ready")

    sh([*kate, "delete", "actor", ACTOR, "-a", ATESPACE], check=False)
    sh([*kate, "create", "actor", ACTOR, "-a", ATESPACE, "--template", "counter"])
    proxy = subprocess.Popen(
        [*kate, "proxy", "actor", ACTOR, "-a", ATESPACE],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        time.sleep(5)
        t0 = time.monotonic()
        last = 0
        for _ in range(5):
            last = counter(post())
        console.print(
            f"5 requests ok, counter={last} (first request incl. cold resume: see timing below; total {time.monotonic() - t0:.2f}s)"
        )

        s3 = boto3.Session(profile_name=a.profile, region_name=a.region).client("s3")
        before = s3.list_objects_v2(Bucket=bucket, Prefix="snapshots/").get("KeyCount", 0)
        t0 = time.monotonic()
        sh([*kate, "suspend", "actor", ACTOR, "-a", ATESPACE, "--mode=sync"])
        suspend_s = time.monotonic() - t0
        after = s3.list_objects_v2(Bucket=bucket, Prefix=f"snapshots/atespaces/{ATESPACE}/actors/").get(
            "KeyCount", 0
        )
        assert after > 0, "no snapshot objects in S3 after sync suspend"

        t0 = time.monotonic()
        resumed = counter(post())
        resume_s = time.monotonic() - t0
        assert resumed == last + 1, f"state lost: expected {last + 1}, got {resumed}"
        console.print(
            f"[green]OK[/] counter {last} -> {resumed} across suspend/resume; S3 objects before={before} actor-snapshot objects={after}; "
            f"suspend(sync)={suspend_s:.2f}s resume+first request={resume_s:.2f}s"
        )
    finally:
        proxy.terminate()
        if not a.keep:
            sh([*kate, "delete", "actor", ACTOR, "-a", ATESPACE], check=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
