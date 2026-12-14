#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Sync optional GitHub App OAuth credentials from .env to Kubernetes Secret agent-system/github-app.

Both workspace-gateway and github-credential-provider mount Secret/github-app optionally at /run/github-app
(flat keys: slug, client-id, client-secret, matching Helm/Argo GitOps conventions) and also support in-app admin
configuration at /quark8s/admin/github (stored KMS-encrypted in META#github-app).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
SECRET_NAME = "github-app"
SECRET_NAMESPACE = "agent-system"


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        values[k] = v
    return values


def resolve_credentials(
    environ: dict[str, str] | None = None,
    env_file: Path | None = ENV_FILE,
) -> dict[str, str] | None:
    """Resolve {"slug", "client_id", "client_secret"} from environ/.env.

    Returns None when unset. Raises SystemExit when partially configured.
    """
    env = dict(os.environ if environ is None else environ)
    file_vals = parse_env_file(env_file) if env_file else {}

    def get(key: str) -> str:
        return (env.get(key) or file_vals.get(key) or "").strip()

    slug = get("QUARK8S_GITHUB_APP_SLUG")
    client_id = get("QUARK8S_GITHUB_APP_CLIENT_ID")
    client_secret = get("QUARK8S_GITHUB_APP_CLIENT_SECRET")

    if not any((slug, client_id, client_secret)):
        return None

    missing = [
        k
        for k, v in (
            ("QUARK8S_GITHUB_APP_CLIENT_ID", client_id),
            ("QUARK8S_GITHUB_APP_CLIENT_SECRET", client_secret),
        )
        if not v
    ]
    if missing:
        raise SystemExit(f"Incomplete GitHub App settings in .env; missing: {', '.join(missing)}")
    return {"slug": slug, "client_id": client_id, "client_secret": client_secret}


def secret_manifest(creds: dict[str, str]) -> dict:
    raw = {
        "client-id": creds["client_id"],
        "client-secret": creds["client_secret"],
    }
    if creds.get("slug"):
        raw["slug"] = creds["slug"]
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": SECRET_NAME, "namespace": SECRET_NAMESPACE},
        "type": "Opaque",
        "data": {k: base64.b64encode(v.encode()).decode() for k, v in raw.items()},
    }


def apply_secret(context: str, creds: dict[str, str]) -> None:
    ns_manifest = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": SECRET_NAMESPACE}}
    subprocess.run(
        ["kubectl", "--context", context, "apply", "-f", "-"],
        input=json.dumps(ns_manifest),
        text=True,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    subprocess.run(
        ["kubectl", "--context", context, "apply", "-f", "-"],
        input=json.dumps(secret_manifest(creds)),
        text=True,
        check=True,
        stdout=subprocess.DEVNULL,
    )


def delete_secret(context: str) -> None:
    subprocess.run(
        [
            "kubectl",
            "--context",
            context,
            "-n",
            SECRET_NAMESPACE,
            "delete",
            "secret",
            SECRET_NAME,
            "--ignore-not-found",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )


def selftest() -> int:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        ef = Path(tmp) / ".env"
        assert resolve_credentials({}, ef) is None

        ef.write_text(
            "QUARK8S_GITHUB_APP_SLUG=my-app\n"
            "QUARK8S_GITHUB_APP_CLIENT_ID=Iv23li123\n"
            "QUARK8S_GITHUB_APP_CLIENT_SECRET=sec_456\n"
        )
        got = resolve_credentials({}, ef)
        assert got == {"slug": "my-app", "client_id": "Iv23li123", "client_secret": "sec_456"}, got
        m = secret_manifest(got)
        assert m["metadata"] == {"name": "github-app", "namespace": "agent-system"}
        decoded = {k: base64.b64decode(v).decode() for k, v in m["data"].items()}
        assert decoded == {"slug": "my-app", "client-id": "Iv23li123", "client-secret": "sec_456"}, decoded

        ef.write_text("QUARK8S_GITHUB_APP_CLIENT_ID=Iv23li123\n")
        try:
            resolve_credentials({}, ef)
            raise AssertionError("expected SystemExit on partial .env")
        except SystemExit:
            pass
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    ap = sub.add_parser("apply", help="Apply Secret/github-app if configured in .env")
    ap.add_argument("--context", required=True, help="kubectl context")
    ap.add_argument(
        "--delete-if-unset",
        action="store_true",
        help="Delete Secret/github-app when QUARK8S_GITHUB_APP_* is unset in .env",
    )
    sub.add_parser("selftest", help="Run offline self-tests")
    args = p.parse_args()

    if args.cmd == "selftest":
        return selftest()

    creds = resolve_credentials()
    if creds is None:
        if args.delete_if_unset:
            delete_secret(args.context)
        return 0
    apply_secret(args.context, creds)
    print(f"synced Secret/{SECRET_NAMESPACE}/{SECRET_NAME} (client-id={creds['client_id']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
