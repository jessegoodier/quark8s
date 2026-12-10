#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14,<3.15"
# dependencies = [
#     "rich>=15.0.0",
# ]
# ///

"""Bump the tool pins of the workspace images to upstream releases that are at least --min-age old (default 2d).

Covers images/base/mise.toml and the tool ARGs in images/base/Containerfile (TOOL_ARGS). Agents and IMAGE_VERSION are
scripts/image-bump-versions.py's job; run it after this one for a new image tag. Versions come from `mise latest`, which
needs mise on PATH (GITHUB_TOKEN raises its GitHub API rate limit). The age gate is a supply-chain cooldown: a release
that gets pulled or turns out to be compromised in its first days never lands. --min-age 0d skips it, which
update-workspace-images does when the published image has a fixable CRITICAL vulnerability.

Each moved Containerfile pin gets its sha256 recorded in images/base/scripts/sha256sums.txt (scripts/image-checksums.py,
run at the end), which the image build checks every download against.

Tools are bumped to the newest release overall, except those in HOLD, which stay on their current major or minor.
Pins that are not plain versions (java = "temurin-21") are left alone, and a pin is never moved backwards.

Examples:
  ./scripts/image-bump-tools.py --check          # exit 1 if a bump is available, change nothing
  ./scripts/image-bump-tools.py                  # update mise.toml and the Containerfile
  ./scripts/image-bump-tools.py --min-age 0d     # no cooldown
"""

import argparse
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

from rich.console import Console
from rich.table import Table

ROOT = Path(__file__).resolve().parent.parent
MISE_TOML = ROOT / "images/base/mise.toml"
CONTAINERFILE = ROOT / "images/base/Containerfile"

# Containerfile ARG -> mise tool name to look its version up under. An ARG may appear in several stages; all move.
TOOL_ARGS = {
    "NODE_VERSION": "node",
    "UV_VERSION": "uv",
    "RUFF_VERSION": "ruff",
    "PRE_COMMIT_VERSION": "pre-commit",
    "JUST_VERSION": "just",
    "YQ_VERSION": "yq",
    "GH_VERSION": "gh",
    "MISE_VERSION": "github:jdx/mise",
    "RUST_VERSION": "rust",
    "CHROME_DEVTOOLS_MCP_VERSION": "npm:chrome-devtools-mcp",
}

# Tool -> how many leading version parts stay fixed. Node follows its LTS major; Python moves minors by hand (as in
# .github/dependabot.yml).
HOLD = {"node": 1, "python": 2}

PLAIN_VERSION = re.compile(r"\d+(\.\d+)+")
console = Console()


def latest(tool: str, current: str, min_age: str) -> str | None:
    """Newest release of tool at least min_age old, within its HOLD prefix; None if mise finds none."""
    prefix = ".".join(current.split(".")[: HOLD[tool]]) if tool in HOLD else ""
    query = f"{tool}@{prefix}" if prefix else tool
    r = subprocess.run(
        ["mise", "latest", "--minimum-release-age", min_age, query],
        check=False,
        capture_output=True,
        text=True,
        cwd=ROOT / "scripts",  # no mise.toml here, so the repo's own pins don't steer the lookup
    )
    found = r.stdout.strip()
    if r.returncode != 0 or not found:
        console.print(f"[yellow]warning[/]: mise latest {query}: {r.stderr.strip() or 'no version'}")
        return None
    # Trust boundary: this string is written into mise.toml and the Containerfile.
    if not PLAIN_VERSION.fullmatch(found):
        sys.exit(f"unexpected version string from mise for {tool}: {found!r}")
    return found


def newer(candidate: str, current: str) -> bool:
    return tuple(map(int, candidate.split("."))) > tuple(map(int, current.split(".")))


def mise_pins() -> dict[str, str]:
    """Tool -> pinned version, for the plain-version pins in mise.toml."""
    pins = {}
    for tool, spec in tomllib.loads(MISE_TOML.read_text())["tools"].items():
        version = spec["version"] if isinstance(spec, dict) else spec
        if PLAIN_VERSION.fullmatch(version):
            pins[tool] = version
    return pins


def arg_pins(text: str) -> dict[str, str]:
    pins = {}
    for arg in TOOL_ARGS:
        values = set(re.findall(rf"^ARG {arg}=(\S+)$", text, re.MULTILINE))
        if len(values) != 1:
            sys.exit(f"expected one value for ARG {arg} in {CONTAINERFILE}, found {sorted(values) or 'none'}")
        pins[arg] = values.pop()
    return pins


def set_mise_pin(text: str, tool: str, old: str, new: str) -> str:
    key = re.escape(f'"{tool}"' if ":" in tool or "/" in tool else tool)
    # `tool = "1.2.3"` or `tool = { version = "1.2.3", ... }`
    pattern = re.compile(rf'^({key}\s*=\s*(?:\{{[^}}\n]*version\s*=\s*)?"){re.escape(old)}"', re.MULTILINE)
    text, n = pattern.subn(rf'\g<1>{new}"', text)
    if n != 1:
        sys.exit(f"could not find the pin {tool} = {old} in {MISE_TOML}")
    return text


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--check", action="store_true", help="report only; exit 1 if a bump is available")
    p.add_argument(
        "--min-age", default="2d", help="only take releases at least this old (mise duration; default 2d)"
    )
    args = p.parse_args()

    mise_text, cf_text = MISE_TOML.read_text(), CONTAINERFILE.read_text()
    rows: list[tuple[str, str, str, str]] = []  # (where, name, current, new)
    for tool, current in mise_pins().items():
        found = latest(tool, current, args.min_age)
        rows.append(("mise.toml", tool, current, found if found and newer(found, current) else current))
    for arg, current in arg_pins(cf_text).items():
        found = latest(TOOL_ARGS[arg], current, args.min_age)
        rows.append(("Containerfile", arg, current, found if found and newer(found, current) else current))

    changes = [r for r in rows if r[2] != r[3]]
    table = Table("file", "pin", "current", f"newest ≥ {args.min_age} old", title="Workspace image tools")
    for where, name, current, new in rows:
        table.add_row(where, name, current, f"[yellow]{new}[/]" if new != current else f"[green]{new}[/]")
    console.print(table)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        md = [f"### Tool bumps (releases at least {args.min_age} old)", ""]
        md += [f"- `{name}` ({where}): {current} → **{new}**" for where, name, current, new in changes] or [
            "None."
        ]
        with open(summary, "a") as f:
            f.write("\n".join(md) + "\n\n")

    if args.check:
        console.print(f"{len(changes)} bump(s) available" if changes else "up to date")
        sys.exit(1 if changes else 0)
    for where, name, current, new in changes:
        if where == "mise.toml":
            mise_text = set_mise_pin(mise_text, name, current, new)
        else:
            cf_text = re.sub(
                rf"^ARG {name}={re.escape(current)}$", f"ARG {name}={new}", cf_text, flags=re.MULTILINE
            )
    MISE_TOML.write_text(mise_text)
    CONTAINERFILE.write_text(cf_text)
    console.print(f"updated {len(changes)} pin(s)" if changes else "nothing to update")
    # A moved Containerfile pin needs its committed sha256 before the build can download it (fetch-verified.sh).
    # image-checksums.py downloads each new asset, checks it against upstream's checksum file and records the sum.
    subprocess.run([str(ROOT / "scripts/image-checksums.py")], check=True)


if __name__ == "__main__":
    main()
