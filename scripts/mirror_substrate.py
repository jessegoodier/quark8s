#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14,<3.15"
# dependencies = [
#     "rich>=15.0.0",
#     "boto3[crt]>=1.44.20",  # crt: needed for `aws login` (login_session) profiles
#     "awscrt>=0.38.0",
# ]
# ///

"""Mirror the pinned Agent Substrate release (k8s/substrate/release.json) into the managed AWS account.

images  ghcr.io/agent-substrate/substrate/<image>:<tag>  ->  <acct>.dkr.ecr.<region>.amazonaws.com/<prefix>/<image>:<tag>
gvisor  storage.googleapis.com gVisor release tarballs   ->  s3://<assets-bucket>/gvisor/release/<ver>/<arch>/gvisor.tar.zstd

Default is a dry run: it reads ghcr / GCS / ECR / S3 metadata and reports what it
would do, and writes nothing. Pass --apply to copy. The ECR repositories and the
S3 assets bucket are created by Terraform, not by this script.

Everything is copied only if it matches release.json (scripts/substrate-bump.py writes it): an image only when ghcr
serves the pinned index digest for the release tag, a gVisor tarball only when its sha256 is the pinned one (the
SandboxConfig's, at the pinned commit).
"""

import argparse
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import boto3
import substrate_release
from botocore.exceptions import ClientError
from rich.console import Console
from rich.table import Table

console = Console()
err = Console(stderr=True)

RELEASE = substrate_release.load()
SOURCE_REPO = substrate_release.SOURCE_REPO
REQUIRED_PLATFORMS = ("linux/amd64", "linux/arm64")
IMAGES = substrate_release.IMAGES

# Every gVisor version the pinned SandboxConfig lists, not only its default: an actor restores memory only on the
# version it was snapshotted with.
GVISOR_PINS = tuple((g.name, g.release, g.arch, g.sha256) for g in RELEASE.gvisor)
GVISOR_HTTPS = "https://storage.googleapis.com/gvisor/releases/release/{release}/{arch}/gvisor.tar.zstd"
GVISOR_KEY = "gvisor/release/{release}/{arch}/gvisor.tar.zstd"


@dataclass
class Result:
    name: str
    src_digest: str = "-"
    dst_digest: str = "-"
    status: str = ""
    ok: bool = True


def require_crane() -> None:
    if shutil.which("crane") is None:
        err.print("[bold red]crane is not installed.[/] Install it with: [bold]brew install crane[/]")
        sys.exit(2)


def run_crane(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["crane", *args], input=stdin, capture_output=True, text=True, check=False)


def make_session(profile: str, region: str) -> boto3.Session:
    # Explicit profile and region on every session: never read AWS_PROFILE / AWS_REGION.
    return boto3.Session(profile_name=profile, region_name=region)


def ecr_repo_exists(ecr, repo: str) -> bool:
    try:
        ecr.describe_repositories(repositoryNames=[repo])
        return True
    except ClientError as exc:
        if exc.response["Error"]["Code"] in (
            "RepositoryNotFoundException",
            "RepositoriesNotFoundException",
        ):
            return False
        raise


def ecr_login(session: boto3.Session, registry: str) -> None:
    ecr = session.client("ecr")
    token = ecr.get_authorization_token()["authorizationData"][0]["authorizationToken"]
    _, password = base64.b64decode(token).decode().split(":", 1)
    proc = run_crane("auth", "login", registry, "-u", "AWS", "--password-stdin", stdin=password)
    if proc.returncode != 0:
        raise RuntimeError(f"crane auth login failed: {proc.stderr.strip()}")


def source_platforms(src: str) -> set[str]:
    proc = run_crane("manifest", src)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip())
    manifest = json.loads(proc.stdout)
    entries = manifest.get("manifests", [])
    return {f"{m['platform']['os']}/{m['platform']['architecture']}" for m in entries if "platform" in m}


def crane_digest(ref: str) -> str | None:
    proc = run_crane("digest", ref)
    return proc.stdout.strip() if proc.returncode == 0 else None


def cmd_images(args: argparse.Namespace) -> int:
    require_crane()
    session = make_session(args.profile, args.region)
    sts = session.client("sts")
    account = sts.get_caller_identity()["Account"]
    registry = f"{account}.dkr.ecr.{args.region}.amazonaws.com"
    ecr = session.client("ecr")
    console.print(
        f"Account [bold]{account}[/] registry [bold]{registry}[/] mode [bold]{'APPLY' if not args.dry_run else 'dry-run'}[/]"
    )

    ecr_login(session, registry)

    results: list[Result] = []
    for image in IMAGES:
        repo = f"{args.ecr_prefix}/{image}"
        src = f"{SOURCE_REPO}/{image}:{RELEASE.version}"
        dst = f"{registry}/{repo}:{RELEASE.version}"
        res = Result(name=image)

        src_digest = crane_digest(src)
        if src_digest is None:
            res.status, res.ok = "SOURCE NOT FOUND", False
            results.append(res)
            continue
        res.src_digest = src_digest
        if src_digest != RELEASE.images[image]:
            res.status, res.ok = f"SOURCE DIGEST NOT PINNED (release.json: {RELEASE.images[image]})", False
            results.append(res)
            continue

        try:
            platforms = source_platforms(src)
        except (RuntimeError, KeyError, json.JSONDecodeError) as exc:
            res.status, res.ok = f"MANIFEST ERROR: {exc}", False
            results.append(res)
            continue
        missing = [p for p in REQUIRED_PLATFORMS if p not in platforms]
        if missing:
            res.status, res.ok = f"ARCH MISMATCH (missing {', '.join(missing)})", False
            results.append(res)
            continue

        if not ecr_repo_exists(ecr, repo):
            res.status, res.ok = "MISSING ECR REPO (create via Terraform)", False
            results.append(res)
            continue

        dst_digest = crane_digest(dst)
        res.dst_digest = dst_digest or "absent"
        if dst_digest == src_digest:
            res.status = "in sync"
        elif args.dry_run:
            res.status = "would copy"
        else:
            copy = run_crane("copy", src, dst)
            if copy.returncode != 0:
                res.status, res.ok = f"COPY FAILED: {copy.stderr.strip()}", False
                results.append(res)
                continue
            res.dst_digest = crane_digest(dst) or "absent"
            if res.dst_digest == src_digest:
                res.status = "copied, verified"
            else:
                res.status, res.ok = "DIGEST MISMATCH AFTER COPY", False
        results.append(res)

    table = Table(title=f"Substrate {RELEASE.version} -> {registry}/{args.ecr_prefix}/*")
    table.add_column("image")
    table.add_column("source digest", overflow="fold")
    table.add_column("dest digest", overflow="fold")
    table.add_column("status")
    for r in results:
        style = "green" if r.ok else "red"
        table.add_row(r.name, r.src_digest, r.dst_digest, f"[{style}]{r.status}[/{style}]")
    console.print(table)

    failed = [r for r in results if not r.ok]
    if args.dry_run:
        # Missing repos and pending copies are the expected dry-run answer; only source problems are errors.
        return 1 if any(r.status.startswith(("SOURCE", "MANIFEST", "ARCH")) for r in failed) else 0
    if failed:
        err.print(f"[bold red]{len(failed)} image(s) failed; see table.[/]")
        return 1
    return 0


def cmd_gvisor(args: argparse.Namespace) -> int:
    if not args.assets_bucket:
        err.print("[bold red]--assets-bucket is required for the gvisor step.[/]")
        return 2
    session = make_session(args.profile, args.region)
    s3 = session.client("s3")
    s3.head_bucket(Bucket=args.assets_bucket)

    table = Table(title="gVisor assets (sha256 verified before upload)")
    table.add_column("version")
    table.add_column("arch")
    table.add_column("status")
    table.add_column("s3 url", overflow="fold")
    urls: list[str] = []
    ok = True

    with tempfile.TemporaryDirectory(prefix="gvisor-") as tmp:
        for version, release, arch, pinned in GVISOR_PINS:
            key = GVISOR_KEY.format(release=release, arch=arch)
            s3_url = f"s3://{args.assets_bucket}/{key}"
            try:
                head = s3.head_object(Bucket=args.assets_bucket, Key=key)
                exists_ok = head.get("Metadata", {}).get("sha256") == pinned
            except ClientError:
                exists_ok = False

            # A mirrored object already carries the pinned sha256; skip the GCS download.
            if exists_ok:
                table.add_row(version, arch, "[green]already mirrored[/green] (sha256 ok)", s3_url)
                urls.append(s3_url)
                continue

            local = Path(tmp) / f"{version}-{arch}.tar.zstd"
            https = GVISOR_HTTPS.format(release=release, arch=arch)
            digest = hashlib.sha256()
            with (
                urllib.request.urlopen(https, timeout=300) as resp,
                local.open("wb") as fh,
            ):
                for chunk in iter(lambda: resp.read(1 << 20), b""):
                    fh.write(chunk)
                    digest.update(chunk)
            if digest.hexdigest() != pinned:
                ok = False
                table.add_row(
                    version,
                    arch,
                    f"[red]SHA256 MISMATCH[/red] got {digest.hexdigest()[:12]}",
                    s3_url,
                )
                continue

            if args.dry_run:
                status = "would upload"
            else:
                s3.upload_file(
                    str(local),
                    args.assets_bucket,
                    key,
                    ExtraArgs={"Metadata": {"sha256": pinned}},
                )
                status = "uploaded"
            table.add_row(version, arch, f"[green]{status}[/green] (sha256 ok)", s3_url)
            urls.append(s3_url)

    console.print(table)
    if urls:
        console.print("sandboxconfig url values:")
        for url in urls:
            console.print(url, soft_wrap=True, highlight=False)
    return 0 if ok else 1


def add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--profile", default="default", help="AWS profile (default: %(default)s)")
    p.add_argument("--region", default="us-east-1", help="AWS region (default: %(default)s)")
    p.add_argument(
        "--ecr-prefix",
        default="substrate",
        help="ECR repo prefix, one repo per image (default: %(default)s)",
    )
    p.add_argument("--assets-bucket", help="S3 bucket for gVisor assets (required for gvisor)")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=True,
        help="report only (default)",
    )
    mode.add_argument("--apply", dest="dry_run", action="store_false", help="actually copy / upload")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    add_common(sub.add_parser("images", help="mirror the 11 Substrate images ghcr -> ECR"))
    add_common(sub.add_parser("gvisor", help="mirror gVisor tarballs to the assets bucket"))
    return parser


def main() -> int:
    args = build_parser().parse_args()
    mode = "dry-run" if args.dry_run else "APPLY"
    console.print(f"[bold]{args.command}[/] ({mode}), profile={args.profile} region={args.region}")
    if args.command == "images":
        # Private crane config: `crane auth login` must not write to ~/.docker (its credsStore may be broken).
        with tempfile.TemporaryDirectory(prefix="crane-config-") as cfg:
            os.environ["DOCKER_CONFIG"] = cfg
            return cmd_images(args)
    return cmd_gvisor(args)


if __name__ == "__main__":
    sys.exit(main())
