#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14,<3.15"
# dependencies = [
#     "rich>=15.0.0",
# ]
# ///

"""Bump the tool pins of the workspace images to upstream releases that are at least --min-age old (default 2d).

Covers the base, SRE and persona mise.toml files and the tool ARGs in images/base/Containerfile (TOOL_ARGS).
Agents and IMAGE_VERSION are scripts/image-bump-versions.py's job; run it after this one for a new image tag. Versions
come from `mise latest`, which needs mise on PATH (GITHUB_TOKEN raises its GitHub API rate limit). The age gate is a
supply-chain cooldown: a release that gets pulled or turns out to be compromised in its first days never lands.

--urgent names a file of paths with a fixable CRITICAL vulnerability (scripts/image-scan.py --critical-paths). Only
the pins that own one of those paths (see owns()) skip the cooldown; every other pin keeps it. A CRITICAL in a
component no pin controls (an upstream binary's vendored dependency, say) never lifts the cooldown for anything.
--min-age 0d skips the cooldown for every pin.

Each moved Containerfile pin gets its sha256 recorded in images/base/scripts/sha256sums.txt (scripts/image-checksums.py,
run at the end), which the image build checks every download against.

Every pin moves to the newest release overall, majors included. HOLD is the exception list: only pins shown to break
on a new major, each with the reason.
Pins that are not plain versions (java = "temurin-21") are left alone, and a pin is never moved backwards.

Examples:
  ./scripts/image-bump-tools.py --check          # exit 1 if a bump is available, change nothing
  ./scripts/image-bump-tools.py                  # update the mise.toml files and the Containerfile
  ./scripts/image-bump-tools.py --urgent critical-paths.txt
  ./scripts/image-bump-tools.py --min-age 0d     # no cooldown
  ./scripts/image-bump-tools.py selftest
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from rich.console import Console
from rich.table import Table

ROOT = Path(__file__).resolve().parent.parent
MISE_TOMLS = sorted((ROOT / "images").glob("*/mise.toml")) + [ROOT / "images/base/sre/mise.toml"]
CONTAINERFILE = ROOT / "images/base/Containerfile"
NO_COOLDOWN = "0d"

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
    "RUSTUP_VERSION": "rustup",
    "CRANE_VERSION": "crane",
    "KUSTOMIZE_VERSION": "kustomize",
    "SOPS_VERSION": "sops",
    "CHROME_VERSION": "chrome-for-testing",
    "CHROME_DEVTOOLS_MCP_VERSION": "npm:chrome-devtools-mcp",
    "VSCODIUM_VERSION": "github:VSCodium/vscodium",
    "GOOD_BRANCH_MANAGER_VERSION": "github:JesseGoodier/good-branch-manager-extension",
    "T3_VERSION": "github:pingdotgg/t3code",  # stable releases only: mise skips the nightly prereleases
    "PAPERCLIP_VERSION": "npm:@paperclipai/server",
    # Vendored npm packages patched in place (images/base/scripts/patch-npm-package.sh).
    "NPM_TAR_VERSION": "npm:tar",
    "VSCODIUM_TAR_VERSION": "npm:tar",
    "VSCODIUM_SHELL_QUOTE_VERSION": "npm:shell-quote",
    "VSCODIUM_UNDICI_VERSION": "npm:undici",
    "VSCODIUM_WS_VERSION": "npm:ws",
}

# Containerfile ARG -> where it installs in the image (paths as trivy reports them: no leading slash). A fixable
# CRITICAL under one of these lifts the cooldown for that ARG only. An ARG not listed here never skips the cooldown.
ARG_INSTALL_PATHS = {
    # Node's tarball unpacks into /usr/local, bundling npm (and npm's own vendored dependencies).
    "NODE_VERSION": (
        "usr/local/bin/node",
        "usr/local/lib/node_modules/npm/",
        "usr/local/lib/node_modules/corepack/",
    ),
    "UV_VERSION": ("usr/local/bin/uv", "usr/local/bin/uvx"),
    "RUFF_VERSION": ("usr/local/bin/ruff",),
    "PRE_COMMIT_VERSION": ("opt/uv-tools/pre-commit/",),
    "JUST_VERSION": ("usr/local/bin/just",),
    "YQ_VERSION": ("usr/local/bin/yq",),
    "GH_VERSION": ("usr/local/bin/gh",),
    "MISE_VERSION": ("usr/local/bin/mise",),
    "RUST_VERSION": ("opt/rustup/",),
    "RUSTUP_VERSION": ("opt/rustup/",),
    "CRANE_VERSION": ("usr/local/bin/crane",),
    "KUSTOMIZE_VERSION": ("usr/local/bin/kustomize",),
    "SOPS_VERSION": ("usr/local/bin/sops",),
    "CHROME_VERSION": ("opt/chrome/",),
    "CHROME_DEVTOOLS_MCP_VERSION": ("usr/local/lib/node_modules/chrome-devtools-mcp/",),
    # VSCodium Web ships its own node_modules (shell-quote, tar, undici, ws, ...).
    "VSCODIUM_VERSION": ("opt/vscodium/",),
    "GOOD_BRANCH_MANAGER_VERSION": ("opt/vscodium/extensions/good-branch-manager/",),
    # T3's archive bundles its Node runtime and node_modules.
    "T3_VERSION": ("opt/t3/",),
    "PAPERCLIP_VERSION": ("opt/paperclip/",),
    "NPM_TAR_VERSION": ("usr/local/lib/node_modules/npm/node_modules/tar/",),
    "VSCODIUM_TAR_VERSION": ("opt/vscodium/node_modules/tar/",),
    "VSCODIUM_SHELL_QUOTE_VERSION": ("opt/vscodium/node_modules/shell-quote/",),
    "VSCODIUM_UNDICI_VERSION": ("opt/vscodium/node_modules/undici/",),
    "VSCODIUM_WS_VERSION": ("opt/vscodium/node_modules/ws/",),
}

# Pin (mise tool or Containerfile ARG) -> how many leading version parts stay fixed. Only for a major shown to break.
HOLD = {
    # npm calls tar.c(...).on(...); tar 8's c() returns no stream, so npm pack/install fail (tested with npm 11.21.3).
    "NPM_TAR_VERSION": 1,
}

PLAIN_VERSION = re.compile(r"\d+(\.\d+)+")
console = Console()


@dataclass
class Pin:
    file: Path  # a mise.toml, or the Containerfile
    name: str  # mise tool, or Containerfile ARG
    current: str
    min_age: str = ""
    new: str = ""

    @property
    def tool(self) -> str:
        """The mise tool name its version is looked up under."""
        return TOOL_ARGS.get(self.name, self.name)

    @property
    def where(self) -> str:
        return str(self.file.relative_to(ROOT / "images"))


def mise_install_dir(tool: str) -> str:
    """mise's install directory under /opt/mise/installs: github:dolthub/dolt -> github-dolthub-dolt."""
    return tool.replace(":", "-").replace("/", "-")


def owns(pin: Pin, path: str) -> bool:
    """Whether bumping pin replaces the file at path (a path in the image, as trivy reports it).

    mise.toml tools install under /opt/mise/installs/<tool>/; Containerfile ARGs under their ARG_INSTALL_PATHS. The
    match is on whole path components, so `go` never claims `golangci-lint`'s files. Unknown pins own nothing.
    """
    path = path.lstrip("/")
    if pin.file == CONTAINERFILE:
        prefixes = ARG_INSTALL_PATHS.get(pin.name, ())
    else:
        prefixes = (f"opt/mise/installs/{mise_install_dir(pin.name)}/",)
    return any(path == p or path.startswith(p if p.endswith("/") else p + "/") for p in prefixes)


def cooldown(pin: Pin, urgent_paths: list[str], min_age: str) -> str:
    """The minimum release age for pin: none if it owns a path with a fixable CRITICAL, else min_age."""
    return NO_COOLDOWN if any(owns(pin, p) for p in urgent_paths) else min_age


CHROME_FOR_TESTING_URL = "https://googlechromelabs.github.io/chrome-for-testing/last-known-good-versions.json"
RUSTUP_RELEASE_URL = "https://static.rust-lang.org/rustup/release-stable.toml"


def fetch_text(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "quark8s-image-bump"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode()


def latest(tool: str, current: str, min_age: str, hold: int = 0) -> str | None:
    """Newest release of tool at least min_age old, keeping the first `hold` version parts; None if mise finds none."""
    if tool == "chrome-for-testing":
        # Chrome for Testing publishes only the promoted Stable channel (no release-age history).
        found = json.loads(fetch_text(CHROME_FOR_TESTING_URL))["channels"]["Stable"]["version"]
    elif tool == "rustup":
        # rustup publishes its promoted stable release in release-stable.toml (not GitHub Releases).
        found = tomllib.loads(fetch_text(RUSTUP_RELEASE_URL))["version"]
    else:
        prefix = ".".join(current.split(".")[:hold])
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
        sys.exit(f"unexpected version string for {tool}: {found!r}")
    return found


def newer(candidate: str, current: str) -> bool:
    return tuple(map(int, candidate.split("."))) > tuple(map(int, current.split(".")))


def mise_pins(path: Path) -> list[Pin]:
    """The plain-version pins in one mise.toml."""
    pins = []
    for tool, spec in tomllib.loads(path.read_text())["tools"].items():
        version = spec["version"] if isinstance(spec, dict) else spec
        if PLAIN_VERSION.fullmatch(version):
            pins.append(Pin(path, tool, version))
    return pins


def arg_pins(text: str) -> list[Pin]:
    pins = []
    for arg in TOOL_ARGS:
        values = set(re.findall(rf"^ARG {arg}=(\S+)$", text, re.MULTILINE))
        if len(values) != 1:
            sys.exit(f"expected one value for ARG {arg} in {CONTAINERFILE}, found {sorted(values) or 'none'}")
        pins.append(Pin(CONTAINERFILE, arg, values.pop()))
    return pins


def set_mise_pin(text: str, tool: str, old: str, new: str) -> str:
    key = re.escape(f'"{tool}"' if ":" in tool or "/" in tool else tool)
    # `tool = "1.2.3"` or `tool = { version = "1.2.3", ... }`
    pattern = re.compile(rf'^({key}\s*=\s*(?:\{{[^}}\n]*version\s*=\s*)?"){re.escape(old)}"', re.MULTILINE)
    text, n = pattern.subn(rf'\g<1>{new}"', text)
    if n != 1:
        sys.exit(f"could not find the pin {tool} = {old}")
    return text


def set_arg_pin(text: str, arg: str, old: str, new: str) -> str:
    return re.sub(rf"^ARG {arg}={re.escape(old)}$", f"ARG {arg}={new}", text, flags=re.MULTILINE)


def read_urgent(path: Path | None) -> list[str]:
    if path is None or not path.exists():
        return []
    return [ln.strip() for ln in path.read_text().splitlines() if ln.strip()]


def selftest() -> None:
    base = ROOT / "images/base/mise.toml"
    cases = [
        # (pin, path, owns?)
        (Pin(CONTAINERFILE, "CRANE_VERSION", "0.22.1"), "usr/local/bin/crane", True),
        (Pin(CONTAINERFILE, "CHROME_VERSION", "157.0.8103.78"), "opt/chrome/chrome-linux64/chrome", True),
        (
            Pin(CONTAINERFILE, "PAPERCLIP_VERSION", "2026.1207.0"),
            "opt/paperclip/node_modules/tar/package.json",
            True,
        ),
        (
            Pin(base, "github:dolthub/dolt", "2.8.2"),
            "opt/mise/installs/github-dolthub-dolt/2.8.2/bin/dolt",
            True,
        ),
        (Pin(base, "go", "1.27.5"), "opt/mise/installs/golangci-lint/2.16.0/golangci-lint", False),
        (
            Pin(ROOT / "images/base/sre/mise.toml", "aws-cli", "2.43.5"),
            "/opt/mise/installs/aws-cli/2.43.5/aws/dist/setuptools",
            True,
        ),
        (Pin(base, "helm", "4.3.3"), "Python", False),  # a language group, not a path: nobody owns it
        (Pin(CONTAINERFILE, "VSCODIUM_VERSION", "1"), "opt/vscodium/node_modules/tar/package.json", True),
        (
            Pin(CONTAINERFILE, "NODE_VERSION", "24"),
            "usr/local/lib/node_modules/npm/node_modules/tar/package.json",
            True,
        ),
        (Pin(CONTAINERFILE, "NODE_VERSION", "24"), "usr/local/lib/node_modules/@ibm/bob/package.json", False),
        (Pin(CONTAINERFILE, "UV_VERSION", "0.1"), "usr/local/bin/uvx", True),
        (Pin(CONTAINERFILE, "UV_VERSION", "0.1"), "usr/local/bin/uvicorn", False),
        (Pin(CONTAINERFILE, "UNLISTED_VERSION", "1"), "usr/local/bin/anything", False),
    ]
    for pin, path, want in cases:
        assert owns(pin, path) is want, f"owns({pin.name}, {path}) should be {want}"
    urgent = ["opt/vscodium/node_modules/shell-quote/package.json"]
    assert cooldown(Pin(CONTAINERFILE, "VSCODIUM_VERSION", "1"), urgent, "2d") == NO_COOLDOWN
    assert cooldown(Pin(base, "github:dolthub/dolt", "2.8.2"), urgent, "2d") == "2d", "CRITICAL elsewhere"
    assert cooldown(Pin(base, "crane", "0.22.1"), [], "2d") == "2d"
    assert set(ARG_INSTALL_PATHS) <= set(TOOL_ARGS), "ARG_INSTALL_PATHS names an ARG the script does not bump"
    pins = {p.name for f in MISE_TOMLS for p in mise_pins(f)} | set(TOOL_ARGS)
    assert set(HOLD) <= pins, "HOLD names a pin that does not exist"
    tar = Pin(CONTAINERFILE, "NPM_TAR_VERSION", "7")
    assert owns(tar, "usr/local/lib/node_modules/npm/node_modules/tar/package.json")
    assert not owns(tar, "opt/vscodium/node_modules/tar/package.json"), (
        "npm's tar and VSCodium's are separate pins"
    )
    assert {p.name for p in arg_pins(CONTAINERFILE.read_text())} == set(TOOL_ARGS)
    assert ROOT / "images/base/mise.toml" in MISE_TOMLS and len(MISE_TOMLS) > 1, (
        "base and persona mise.toml files"
    )
    print("image-bump-tools selftest ok")


def main() -> None:
    if sys.argv[1:] == ["selftest"]:
        selftest()
        return
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--check", action="store_true", help="report only; exit 1 if a bump is available")
    p.add_argument(
        "--min-age", default="2d", help="only take releases at least this old (mise duration; default 2d)"
    )
    p.add_argument(
        "--urgent",
        type=Path,
        help="file of image paths with a fixable CRITICAL; the pins that own them skip the cooldown",
    )
    args = p.parse_args()
    urgent = read_urgent(args.urgent)

    texts = {f: f.read_text() for f in [*MISE_TOMLS, CONTAINERFILE]}
    pins = [pin for f in MISE_TOMLS for pin in mise_pins(f)] + arg_pins(texts[CONTAINERFILE])
    for pin in pins:
        pin.min_age = cooldown(pin, urgent, args.min_age)
        found = latest(pin.tool, pin.current, pin.min_age, HOLD.get(pin.name, 0))
        pin.new = found if found and newer(found, pin.current) else pin.current

    changes = [pin for pin in pins if pin.new != pin.current]
    table = Table(
        "file", "pin", "current", "min age", "newest at least that old", title="Workspace image tools"
    )
    for pin in pins:
        color = "yellow" if pin.new != pin.current else "green"
        age = f"[red]{pin.min_age}[/]" if pin.min_age != args.min_age else pin.min_age
        table.add_row(pin.where, pin.name, pin.current, age, f"[{color}]{pin.new}[/]")
    console.print(table)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        md = [f"### Tool bumps (releases at least {args.min_age} old unless noted)", ""]
        md += [
            f"- `{c.name}` ({c.where}): {c.current} → **{c.new}**"
            + (f" (fixable CRITICAL: cooldown {c.min_age})" if c.min_age != args.min_age else "")
            for c in changes
        ] or ["None."]
        with open(summary, "a") as f:
            f.write("\n".join(md) + "\n\n")

    if args.check:
        console.print(f"{len(changes)} bump(s) available" if changes else "up to date")
        sys.exit(1 if changes else 0)
    for c in changes:
        if c.file == CONTAINERFILE:
            texts[c.file] = set_arg_pin(texts[c.file], c.name, c.current, c.new)
        else:
            texts[c.file] = set_mise_pin(texts[c.file], c.name, c.current, c.new)
    for f, text in texts.items():
        if text != f.read_text():
            f.write_text(text)
    console.print(f"updated {len(changes)} pin(s)" if changes else "nothing to update")
    # A moved Containerfile pin needs its committed sha256 before the build can download it (fetch-verified.sh).
    # image-checksums.py downloads each new asset, checks it against upstream's checksum file and records the sum.
    subprocess.run([str(ROOT / "scripts/image-checksums.py")], check=True)


if __name__ == "__main__":
    main()
