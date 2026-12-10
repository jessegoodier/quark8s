#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14,<3.15"
# dependencies = [
#     "boto3[crt]>=1.44.20",  # crt: needed for `aws login` (login_session) profiles
#     "awscrt>=0.38.0",
#     "rich>=15.0.0",
# ]
# ///

"""Bootstrap the Substrate RDS database from inside the EKS cluster.

Runs the vendored v1.0.0 pkg/postgressetup/setup.sql as the RDS master user in a
short-lived Job (postgres:17 client, sslmode=verify-full with the RDS CA bundle),
which creates the two NOLOGIN roles, the two LOGIN users (passwords from their
Secrets Manager secrets) and the schema. The Job then connects as both login users
to prove the passwords and TLS work. The temporary namespace is always deleted.

RDS is private, so this must run in the VPC: hence a Job rather than a laptop psql.
setup.sql is idempotent, so re-running is safe. Secret values never touch argv, the
repo or the console: they go to Kubernetes through kubectl's stdin.
"""

import argparse
import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import boto3
from rich.console import Console
from rich.panel import Panel
from rich.text import Text

console = Console()
err = Console(stderr=True)

ROOT = Path(__file__).resolve().parent.parent
SETUP_SQL = ROOT / "k8s/substrate/vendor/v1.0.0/pkg/postgressetup/setup.sql"
NAMESPACE = "ate-postgres-bootstrap"
JOB = "substrate-db-bootstrap"
IMAGE = "public.ecr.aws/docker/library/postgres:17"

# \set ... `printenv X` keeps the passwords out of argv; setup.sql reads :'var'.
RUN_SH = r"""set -eu
cat > /tmp/run.sql <<'EOF'
\set ON_ERROR_STOP 1
\set substrate_schema substrate
\set substrate_owner_role substrate_owner
\set substrate_readwrite_role substrate_readwrite
\set substrate_owner_user `printenv OWNER_USER`
\set substrate_owner_password `printenv OWNER_PW`
\set substrate_readwrite_user `printenv RW_USER`
\set substrate_readwrite_password `printenv RW_PW`
-- RDS master is rds_superuser, not a superuser: setup.sql's CREATE SCHEMA ... AUTHORIZATION
-- needs SET ROLE on the owner role, which PG16+ does not give a role's creator by default.
SELECT format('CREATE ROLE %I NOLOGIN', :'substrate_owner_role')
 WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'substrate_owner_role') \gexec
SELECT format('GRANT %I TO CURRENT_USER WITH SET TRUE', :'substrate_owner_role') \gexec
\i /conf/setup.sql
EOF
# setup.sql uses transaction-local set_config(), so it must run in one transaction.
psql -X -q --single-transaction -f /tmp/run.sql
echo "setup.sql applied; verifying logins (sslmode=verify-full)"
for u in OWNER RW; do
  eval "user=\$${u}_USER; pw=\$${u}_PW"
  PGUSER="$user" PGPASSWORD="$pw" psql -X -At -c \
    "select current_user, ssl, pg_has_role(current_user,'substrate_owner','member') as owner, pg_has_role(current_user,'substrate_readwrite','member') as rw from pg_stat_ssl where pid = pg_backend_pid()"
done
"""


def sh(cmd: list[str], *, stdin: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, input=stdin, text=True, capture_output=True, check=check)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--profile", default="default")
    p.add_argument("--region", default="us-east-1")
    p.add_argument("--context", default="eks-quark8s-1", help="kubectl context")
    p.add_argument("--tf-dir", default=str(ROOT / "infra/terraform/envs/eks-quark8s-1"))
    p.add_argument("--timeout", type=int, default=300, help="seconds")
    p.add_argument("--keep", action="store_true", help="do not delete the namespace afterwards")
    a = p.parse_args()

    tf = json.loads(
        sh(["terraform", f"-chdir={a.tf_dir}", "output", "-json"]).stdout,
    )
    tfo = {k: v["value"] for k, v in tf.items()}
    sm = boto3.Session(profile_name=a.profile, region_name=a.region).client("secretsmanager")

    def secret(arn: str) -> dict:
        return json.loads(sm.get_secret_value(SecretId=arn)["SecretString"])

    master = secret(tfo["rds_master_secret_arn"])
    owner = secret(tfo["rds_login_secret_arns"]["owner"])
    rw = secret(tfo["rds_login_secret_arns"]["readwrite"])
    ca = urllib.request.urlopen(tfo["rds_ca_bundle_url"], timeout=30).read().decode()

    kc = ["kubectl", "--context", a.context]
    meta = {"namespace": NAMESPACE, "labels": {"app": JOB, "Project": "agent-platform"}}
    objs = [
        {
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {"name": NAMESPACE, "labels": meta["labels"]},
        },
        {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": "creds", **meta},
            "stringData": {
                "PGPASSWORD": master["password"],
                "OWNER_USER": owner["username"],
                "OWNER_PW": owner["password"],
                "RW_USER": rw["username"],
                "RW_PW": rw["password"],
            },
        },
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "conf", **meta},
            "data": {
                "setup.sql": SETUP_SQL.read_text(),
                "run.sh": RUN_SH,
                "ca.pem": ca,
            },
        },
        {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {"name": JOB, **meta},
            "spec": {
                "backoffLimit": 0,
                "ttlSecondsAfterFinished": 600,
                "template": {
                    "spec": {
                        "restartPolicy": "Never",
                        "securityContext": {
                            "runAsNonRoot": True,
                            "runAsUser": 999,
                            "seccompProfile": {"type": "RuntimeDefault"},
                        },
                        "containers": [
                            {
                                "name": "psql",
                                "image": IMAGE,
                                "command": ["sh", "/conf/run.sh"],
                                "securityContext": {
                                    "allowPrivilegeEscalation": False,
                                    "capabilities": {"drop": ["ALL"]},
                                },
                                "envFrom": [{"secretRef": {"name": "creds"}}],
                                "env": [
                                    {"name": "PGHOST", "value": tfo["rds_endpoint"]},
                                    {"name": "PGPORT", "value": str(tfo["rds_port"])},
                                    {"name": "PGDATABASE", "value": tfo["rds_db_name"]},
                                    {"name": "PGUSER", "value": master["username"]},
                                    {"name": "PGSSLMODE", "value": "verify-full"},
                                    {"name": "PGSSLROOTCERT", "value": "/conf/ca.pem"},
                                ],
                                "volumeMounts": [{"name": "conf", "mountPath": "/conf"}],
                            },
                        ],
                        "volumes": [{"name": "conf", "configMap": {"name": "conf"}}],
                    },
                },
            },
        },
    ]

    ok = False
    try:
        with console.status(f"Applying bootstrap Job in namespace {NAMESPACE}"):
            sh(
                [*kc, "apply", "-f", "-"],
                stdin=json.dumps({"apiVersion": "v1", "kind": "List", "items": objs}),
            )
            deadline = time.monotonic() + a.timeout
            state = ""
            while not state and time.monotonic() < deadline:
                time.sleep(3)
                st = sh(
                    [
                        *kc,
                        "-n",
                        NAMESPACE,
                        "get",
                        f"job/{JOB}",
                        "-o",
                        "jsonpath={.status.succeeded}/{.status.failed}",
                    ],
                    check=False,
                ).stdout.strip()
                state = {"1/": "ok", "/1": "failed"}.get(st, "")
        logs = sh([*kc, "-n", NAMESPACE, "logs", f"job/{JOB}"], check=False)
        ok = state == "ok"
        console.print(
            Panel(
                Text(logs.stdout.strip() + logs.stderr.strip() or "(no logs)"),
                title="job logs",
                border_style="green" if ok else "red",
            )
        )
        if not ok:
            err.print(f"[red]Job {state or 'timed out'}[/]")
    finally:
        if a.keep:
            console.print(f"Left namespace {NAMESPACE} in place (--keep)")
        else:
            sh(
                [
                    *kc,
                    "delete",
                    "namespace",
                    NAMESPACE,
                    "--wait=false",
                    "--ignore-not-found",
                ],
                check=False,
            )
            console.print(f"Deleted namespace {NAMESPACE}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
