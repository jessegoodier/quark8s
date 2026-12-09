#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14,<3.15"
# dependencies = [
#     "rich>=15.0.0",
# ]
# ///

"""Scan the built workspace images with trivy and report unique CVEs per image by severity, with how many are fixable.

Defaults to workspace/base:<IMAGE_VERSION> and workspace/agents:<IMAGE_VERSION> from the local Docker daemon (build them
with scripts/image-build-test.py). With --registry, trivy reads them straight from ECR instead (no local image or pull,
so CI can prune Docker first: Trivy's daemon mode exports a second full copy of each multi-GB image to disk).
The scanner prints a table and also appends it to $GITHUB_STEP_SUMMARY in CI. Findings do not fail the run.

Examples:
  ./scripts/image-scan.py
  ./scripts/image-scan.py alpine:3.10
  ./scripts/image-scan.py --registry "$(terraform -chdir=infra/terraform/envs/eks-quark8s-1 output -raw ecr_registry)"
"""

import argparse
import json
import os
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

from rich.console import Console
from rich.table import Table

ROOT = Path(__file__).resolve().parent.parent
CONTAINERFILE = ROOT / "images/base/Containerfile"
TRIVY = "aquasec/trivy:0.76.2@sha256:8f6bb947dbc528902e11f2f5be52f7b519f6a39d5d148f41166f2040499768fb"
SEVERITIES = ["CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN"]
console = Console()


def default_images() -> list[str]:
    m = re.search(r"^ARG IMAGE_VERSION=(\S+)$", CONTAINERFILE.read_text(), re.MULTILINE)
    if not m:
        sys.exit(f"ARG IMAGE_VERSION not found in {CONTAINERFILE}")
    return [f"workspace/{t}:{m[1]}" for t in ("base", "agents")]


def trivy_json(image: str, registry: str | None) -> dict:
    cache = Path.home() / ".cache/trivy"  # shared across images so the vuln DB downloads once
    cache.mkdir(parents=True, exist_ok=True)
    docker = ["docker", "run", "--rm", "-v", f"{cache}:/root/.cache/trivy"]
    trivy = [
        TRIVY,
        "image",
        "--quiet",
        "--scanners",
        "vuln",
        "--format",
        "json",
        "--timeout",
        "30m",
    ]
    env = os.environ.copy()
    if registry:
        # The ECR token goes in by env name (-e NAME), so it never shows in argv or `ps`.
        env |= {"TRIVY_USERNAME": "AWS", "TRIVY_PASSWORD": ecr_password()}
        docker += ["-e", "TRIVY_USERNAME", "-e", "TRIVY_PASSWORD"]
        trivy += ["--image-src", "remote", f"{registry}/{image}"]
    else:
        docker += ["-v", "/var/run/docker.sock:/var/run/docker.sock"]
        trivy += [image]
    r = subprocess.run([*docker, *trivy], check=False, capture_output=True, text=True, env=env)
    if r.returncode != 0:
        sys.exit(f"trivy failed on {image}: {r.stderr.strip()}")
    return json.loads(r.stdout)


def ecr_password() -> str:
    r = subprocess.run(
        ["aws", "ecr", "get-login-password"],
        check=False,
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        sys.exit(f"aws ecr get-login-password failed: {r.stderr.strip()}")
    return r.stdout.strip()


def count(report: dict) -> dict[str, tuple[int, int]]:
    """Severity -> (unique CVEs, unique CVEs with a fixed version). A CVE in several packages counts once."""
    found, fixable = defaultdict(set), defaultdict(set)
    for result in report.get("Results") or []:
        for v in result.get("Vulnerabilities") or []:
            sev = v.get("Severity", "UNKNOWN")
            found[sev].add(v["VulnerabilityID"])
            if v.get("FixedVersion"):
                fixable[sev].add(v["VulnerabilityID"])
    return {s: (len(found[s]), len(fixable[s])) for s in SEVERITIES}


def cell(n: int, fix: int) -> str:
    return f"{n} ({fix} fixable)" if n else "0"


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument(
        "images",
        nargs="*",
        help="images to scan (default: both workspace images at IMAGE_VERSION)",
    )
    p.add_argument(
        "--registry",
        help="scan <registry>/<image> remotely (ECR) instead of the local Docker daemon",
    )
    args = p.parse_args()
    images = args.images or default_images()

    table = Table(title="CVEs by image (unique IDs)")
    for col in ["Image", *[s.title() for s in SEVERITIES], "Total"]:
        table.add_column(col)
    md = [
        "### Trivy CVE scan",
        "",
        f"Unique CVE IDs per image; fixable = a fixed version exists. Scanner: `{TRIVY.split('@')[0]}`.",
        "",
        "| Image | " + " | ".join(s.title() for s in SEVERITIES) + " | Total |",
        "|---" * (len(SEVERITIES) + 2) + "|",
    ]
    for image in images:
        console.print(f"scanning [bold]{image}[/] ...")
        counts = count(trivy_json(image, args.registry))
        cells = [cell(*counts[s]) for s in SEVERITIES]
        total = cell(sum(n for n, _ in counts.values()), sum(f for _, f in counts.values()))
        table.add_row(image, *cells, total)
        md.append(f"| `{image}` | " + " | ".join(cells) + f" | {total} |")

    console.print(table)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as f:
            f.write("\n".join(md) + "\n")


if __name__ == "__main__":
    main()
