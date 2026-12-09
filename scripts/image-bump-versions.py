#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14,<3.15"
# dependencies = [
#     "rich>=15.0.0",
# ]
# ///

"""Bump the agent versions in images/base/Containerfile to the latest upstream releases and raise IMAGE_VERSION.

CLAUDE_CODE_VERSION, BOB_VERSION, CODEX_VERSION, PI_VERSION: npm `latest` dist-tags of @anthropic-ai/claude-code,
@ibm/bob, @openai/codex and @earendil-works/pi-coding-agent. KIRO_VERSION, KIRO_SHA256 and KIRO_SHA256_ARM64: the
stable channel's latest manifest (its x86_64 and aarch64 glibc zips). Quark is not pinned here: the image build
checks out QUARK_REF (a branch or tag) as it is at build time.

Every real run also raises the patch of IMAGE_VERSION (the published semver tag), even if no agent changed: ECR tags
are immutable, so each build to push needs a new one. Skipped versions are fine; minor/major bumps are done by hand.
Prints the new tag, which scripts/image-build-test.py builds. --check changes nothing.

Examples:
  ./scripts/image-bump-versions.py            # update the Containerfile
  ./scripts/image-bump-versions.py --check    # exit 1 if an update is available, change nothing
"""

import argparse
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

from rich.console import Console
from rich.table import Table

CONTAINERFILE = Path(__file__).resolve().parent.parent / "images/base/Containerfile"
console = Console()


def fetch_json(url: str) -> dict:
    headers = {"Accept": "application/json", "User-Agent": "quark8s-image-bump"}
    if url.startswith("https://api.github.com/") and (token := os.environ.get("GITHUB_TOKEN")):
        headers["Authorization"] = f"Bearer {token}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as r:
        return json.load(r)


KIRO_MANIFEST = "https://prod.download.cli.kiro.dev/stable/latest/manifest.json"
# Containerfile ARG -> release zip it pins (the Containerfile picks one by TARGETARCH).
KIRO_ZIPS = {"KIRO_SHA256": "kirocli-x86_64-linux.zip", "KIRO_SHA256_ARM64": "kirocli-aarch64-linux.zip"}


def kiro() -> dict[str, str]:
    m = fetch_json(KIRO_MANIFEST)
    out = {"KIRO_VERSION": m["version"]}
    for arg, zip_name in KIRO_ZIPS.items():
        pkg = next(
            (p for p in m["packages"] if p["download"] == f"{m['version']}/{zip_name}"),
            None,
        ) or sys.exit(f"no {zip_name} in {KIRO_MANIFEST}")
        if not re.fullmatch(r"[0-9a-f]{64}", pkg["sha256"]):
            sys.exit(f"unexpected sha256 from upstream: {pkg['sha256']!r}")
        out[arg] = pkg["sha256"]
    return out


def latest() -> dict[str, str]:
    npm = "https://registry.npmjs.org/{}/latest"
    new = {
        "CLAUDE_CODE_VERSION": fetch_json(npm.format("@anthropic-ai/claude-code"))["version"],
        "BOB_VERSION": fetch_json(npm.format("@ibm/bob"))["version"],
        "CODEX_VERSION": fetch_json(npm.format("@openai/codex"))["version"],
        "PI_VERSION": fetch_json(npm.format("@earendil-works/pi-coding-agent"))["version"],
    }
    new |= kiro()
    for k, v in new.items():  # trust boundary: these strings go into the Containerfile
        if k not in KIRO_ZIPS and not re.fullmatch(r"\d+\.\d+\.\d+", v):
            sys.exit(f"unexpected version string from upstream: {v!r}")
    return new


def next_patch(text: str) -> tuple[str, str]:
    """Current and next IMAGE_VERSION (patch + 1)."""
    m = re.search(r"^ARG IMAGE_VERSION=(\d+)\.(\d+)\.(\d+)$", text, re.MULTILINE)
    if not m:
        sys.exit(f"ARG IMAGE_VERSION=<major>.<minor>.<patch> not found in {CONTAINERFILE}")
    major, minor, patch = m.groups()
    return f"{major}.{minor}.{patch}", f"{major}.{minor}.{int(patch) + 1}"


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument(
        "--check",
        action="store_true",
        help="report only; exit 1 if an update is available",
    )
    args = p.parse_args()

    text = CONTAINERFILE.read_text()
    new = latest()
    table = Table("ARG", "current", "latest")
    changed = False
    md = "| ARG | current | latest |\n| :-- | :-- | :-- |\n"
    for arg, version in new.items():
        pattern = re.compile(rf"^ARG {arg}=(\S+)$", re.MULTILINE)
        m = pattern.search(text)
        if not m:
            sys.exit(f"ARG {arg} not found in {CONTAINERFILE}")
        changed |= m[1] != version
        md += f"| `{arg}` | {m[1]} | {'**' + version + '**' if m[1] != version else version} |\n"
        table.add_row(
            arg,
            m[1],
            f"[green]{version}[/]" if m[1] == version else f"[yellow]{version}[/]",
        )
        text = pattern.sub(f"ARG {arg}={version}", text)
    current, tag = next_patch(text)
    if args.check:
        console.print(table)
        if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(summary, "a") as f:
                f.write(f"### Agent releases (image {current})\n\n{md}\n")
        console.print(
            "update available" if changed else "up to date",
            f"(image {current}; a run would make {tag})",
        )
        sys.exit(1 if changed else 0)
    table.add_row("IMAGE_VERSION", current, f"[yellow]{tag}[/]")
    console.print(table)
    text = re.sub(r"^ARG IMAGE_VERSION=\S+$", f"ARG IMAGE_VERSION={tag}", text, flags=re.MULTILINE)
    CONTAINERFILE.write_text(text)
    console.print("updated images/base/Containerfile")
    console.print(f"image tag: [bold]{tag}[/]")


if __name__ == "__main__":
    main()
