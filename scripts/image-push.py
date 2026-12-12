#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14,<3.15"
# dependencies = [
#     "rich>=15.0.0",
# ]
# ///

"""Push the tested workspace images to ECR and pin their digests in the persona templates (k8s/workspaces/).

workspace/base goes into the base, engineering and Bedrock templates. workspace/sre goes into the opt-in SRE template.
The tag is IMAGE_VERSION from images/base/Containerfile;
build and test both first (scripts/image-build-test.py). ECR repos are immutable, so an existing tag is not pushed again; its digest is
pinned, with a warning: a rebuild under an unchanged IMAGE_VERSION is NOT deployed (run scripts/image-bump-versions.py
for a new tag). When a digest changes, that template's metadata.name is bumped (templates are immutable), which
`just ws-up`, `scripts/workspace.py migrate` and workspace-gateway pick up. Each newly pinned template is recorded
with its image version in k8s/workspaces/image-versions.yaml, for the dashboard's changelog (changelog.yaml).
Deploying is `just ws-deploy` (and `just gateway-deploy`, which ships both files to the gateway).

Examples:
  ./scripts/image-push.py
"""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from rich.console import Console

ROOT = Path(__file__).resolve().parent.parent
CONTAINERFILE = ROOT / "images/base/Containerfile"
WS = ROOT / "k8s/workspaces"
TF_DIR = ROOT / "infra/terraform/envs/eks-quark8s-1"
# ECR repo (= local image name, one per Containerfile target) -> the persona templates that run it.
TEMPLATES = {
    "workspace/base": [
        "template-base.yaml",
        "template-bedrock-users.yaml",
        "template-engineering.yaml",
        "template-t3.yaml",
    ],
    "workspace/sre": ["template-sre.yaml"],
}
console = Console()


def run(*cmd: str, capture: bool = True, **kw) -> str:
    r = subprocess.run(cmd, check=False, capture_output=capture, text=True, **kw)
    if r.returncode != 0:
        sys.exit(f"{' '.join(cmd[:4])} failed: {(r.stderr or '').strip()}")
    return (r.stdout or "").strip()


def image_tag() -> str:
    m = re.search(r"^ARG IMAGE_VERSION=(\S+)$", CONTAINERFILE.read_text(), re.MULTILINE)
    if not m:
        sys.exit(f"ARG IMAGE_VERSION not found in {CONTAINERFILE}")
    return m[1]


def ecr_digest(repo: str, tag: str) -> str | None:
    r = subprocess.run(
        [
            "aws",
            "ecr",
            "describe-images",
            "--repository-name",
            repo,
            "--image-ids",
            f"imageTag={tag}",
            "--output",
            "json",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        if "ImageNotFoundException" in r.stderr:
            return None
        sys.exit(f"aws ecr describe-images failed: {r.stderr.strip()}")
    return json.loads(r.stdout)["imageDetails"][0]["imageDigest"]


def push(registry: str, repo: str, tag: str) -> None:
    local = f"{repo}:{tag}"
    if (
        subprocess.run(["docker", "image", "inspect", local], check=False, capture_output=True).returncode
        != 0
    ):
        sys.exit(f"{local} not built; run scripts/image-build-test.py first")
    # A configured credHelper (ecr-login) can't store a login ("not implemented"), and doesn't need one.
    cfg = Path(os.environ.get("DOCKER_CONFIG", Path.home() / ".docker")) / "config.json"
    if registry not in (json.loads(cfg.read_text()).get("credHelpers", {}) if cfg.exists() else {}):
        password = run("aws", "ecr", "get-login-password")
        run(
            "docker",
            "login",
            "--username",
            "AWS",
            "--password-stdin",
            registry,
            input=password,
        )
    remote = f"{registry}/{repo}:{tag}"
    run("docker", "tag", local, remote)
    run("docker", "push", remote, capture=False)


def pin(text: str, repo: str, ref: str, tag: str) -> str:
    """Point a template at ref (registry/repo@sha256:...), bumping metadata.name if the image changed.

    Any pinned image is replaced, not only one from repo, so a template can move to another repo."""
    image = re.compile(r"^(  image: )(\S+@sha256:[0-9a-f]{64})( *#.*)?$", re.MULTILINE)
    m = image.search(text)
    if not m:
        sys.exit("no <image>@sha256 line in the template")
    line = f"{m[1]}{ref}  # {repo}:{tag}"
    same_digest = m[2] == ref
    text = image.sub(lambda _: line, text)
    if same_digest:  # at most the tag comment changed; no new template version
        return text
    return re.sub(
        r"^(  name: workspace-[a-z0-9-]+-v)(\d+)$",
        lambda m: f"{m[1]}{int(m[2]) + 1}",
        text,
        count=1,
        flags=re.MULTILINE,
    )


def record_template_image(name: str, tag: str) -> None:
    """Add `name: tag` to image-versions.yaml, once (a re-pin of the same template keeps its line)."""
    f = WS / "image-versions.yaml"
    text = f.read_text()
    if re.search(rf"^{re.escape(name)}:", text, re.MULTILINE):
        return
    f.write_text(text.rstrip("\n") + f"\n{name}: {tag}\n")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument(
        "--profile",
        default="default",
        help="AWS profile (default: %(default)s). Pass an empty string to use ambient credentials in CI.",
    )
    p.add_argument("--region", default="us-east-1")
    p.add_argument(
        "--registry",
        help="ECR registry host (default: QUARK8S_ECR_REGISTRY or Terraform output ecr_registry)",
    )
    args = p.parse_args()
    os.environ |= {"AWS_REGION": args.region, "AWS_DEFAULT_REGION": args.region}
    if args.profile:
        os.environ["AWS_PROFILE"] = args.profile

    tag = image_tag()
    registry = (
        args.registry
        or os.environ.get("QUARK8S_ECR_REGISTRY")
        or run("terraform", f"-chdir={TF_DIR}", "output", "-raw", "ecr_registry")
    )
    for repo, templates in TEMPLATES.items():
        digest = ecr_digest(repo, tag)
        if digest:
            console.print(
                f"[bold yellow]WARNING[/] {repo}:{tag} already in ECR (immutable): NOT pushing the local build, "
                f"pinning the existing digest {digest[:19]}…. If you rebuilt with changes, run "
                "scripts/image-bump-versions.py for a new IMAGE_VERSION first."
            )
        else:
            push(registry, repo, tag)
            digest = ecr_digest(repo, tag) or sys.exit(f"{repo}:{tag} not in ECR after push")
        for t in templates:
            f = WS / t
            if t == "template-sre.yaml" and not f.exists():
                # Register SRE only once its image has a real digest. No persona group selects it.
                base = (WS / "template-base.yaml").read_text()
                old = re.sub(
                    r"^  name: workspace-base-v\d+$", "  name: workspace-sre-v0", base, flags=re.MULTILINE
                )
                old = (
                    "# Opt-in SRE persona. Create an extra workspace to use its cloud tools.\n"
                    + old[old.index("metadata:") :]
                )
            else:
                old = f.read_text()
            new = pin(old, repo, f"QUARK8S_ECR_REGISTRY/{repo}@{digest}", tag)
            if new == old:
                console.print(f"{t} already pins {repo}:{tag} ({digest[:19]}…)")
                continue
            f.write_text(new)
            name = re.search(r"^  name: (\S+)$", new, re.MULTILINE)[1]
            record_template_image(name, tag)
            console.print(f"[green]pinned[/] {repo}:{tag} {digest[:19]}… in {t} as template [bold]{name}[/]")
    kustomization = ROOT / "k8s/platform/workspace-gateway/kustomization.yaml"
    text = kustomization.read_text()
    sre_template = "      - ../../workspaces/template-sre.yaml"
    if sre_template not in text:
        bedrock_template = "      - ../../workspaces/template-bedrock-users.yaml"
        kustomization.write_text(text.replace(bedrock_template, f"{bedrock_template}\n{sre_template}"))
    console.print("next: just ws-deploy, then scripts/workspace.py migrate")


if __name__ == "__main__":
    main()
