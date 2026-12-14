#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14,<3.15"
# dependencies = [
#     "rich>=15.0.0",
#     "pyyaml>=6",
# ]
# ///

"""Run one persistent Quark workspace actor on eks-quark8s-1 (manifests in k8s/workspaces/).

  up       apply the WorkerPool, create atespace + template + actor, create/update the egress policy, resume.
           Idempotent: on an existing actor with an older template it suspends, repoints and resumes
           (cold boot; /home/dev is kept). A policy-only change applies live, without a restart.
           While it does, workspace-gateway shows the workspace's users an "updating" page (--users-table).
  open     forward localhost:<port> to the actor's Quark web app (port 8080) and print the local URL
  suspend  sync suspend (snapshot in S3 when it returns); prints the time taken
  resume   resume; prints the time taken
  down     delete the actor (and its /home/dev), template, atespace and WorkerPool
  park     sync-suspend EVERY running actor (snapshots in S3), then scale all node groups to 0.
           The EKS control plane, RDS and S3 stay (and keep billing); the site is down while parked.
  migrate  move every workspace actor (every atespace) to its persona's current template and egress policy: suspend
           running ones, revert crashed ones, repoint. They stay suspended and cold-boot on next use (/home/dev
           kept). The persona is read from the template name (workspace-<persona>-v<N>); --assign OLD=NEW moves
           actors on persona OLD to NEW instead (e.g. --assign base=engineering).
           Each one shows its users the gateway's "updating" page until it is done (--users-table).
  unpark   scale node groups back to their Terraform min_size; actors cold-restore from S3 on first use

`kubectl-ate` is built once from a fresh clone of the pinned Substrate commit into ~/.cache/quark8s/.
The up/open/suspend/resume/down subcommands operate on a single eks-quark8s-1 actor; park/unpark/migrate operate across all workspaces.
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
from typing import Self

import substrate_release
import yaml
from rich.console import Console
from rich.prompt import Confirm

console = Console()
ROOT = Path(__file__).resolve().parent.parent
WS = ROOT / "k8s/workspaces"
TF_DIR = ROOT / "infra/terraform/envs/eks-quark8s-1"
COMMIT = substrate_release.load().commit  # k8s/substrate/release.json
ATE_BIN = Path.home() / ".cache/quark8s" / f"kubectl-ate-{COMMIT[:7]}"
ATESPACE = "u-jesse"  # must match metadata.atespace in the template-<persona>.yaml files
PERSONA = "base"  # u-jesse's persona (up/down)
ACTOR = "workspace"
PERSONA_OF = re.compile(
    r"^(?:(?:t3|paperclip)-)?(?:br-)?workspace-([a-z0-9-]+)-v\d+$"
)  # template metadata.name
KIRO_CRED_URI = "ate-secret://github.quark8s.internal/kiro/api-key"
OPENROUTER_CRED_URI = "ate-secret://github.quark8s.internal/openrouter/api-key"
ANTHROPIC_CRED_URI = "ate-secret://github.quark8s.internal/anthropic/api-key"
OPENAI_CRED_URI = "ate-secret://github.quark8s.internal/openai/api-key"


def template_text(persona: str) -> str:
    return (WS / f"template-{persona}.yaml").read_text()


def template_name(text: str) -> str:
    """metadata.name of a template (bumped by scripts/image-push.py)."""
    return re.search(r"^  name: (\S+)$", text, re.MULTILINE)[1]


def workspace_configs(table: str | None) -> dict:
    """Only registry grants authorize Bedrock. Unregistered actors get no grant."""
    if not table:
        raise SystemExit("--users-table is required")
    items = Updating._aws(
        "scan",
        "--table-name",
        table,
        "--consistent-read",
        "--projection-expression",
        "ws_atespace, ws_actor, ws_status, orchestrator, bedrock, persona",
        "--filter-expression",
        "attribute_exists(ws_atespace) AND attribute_exists(ws_actor)",
    )["Items"]
    return {
        (i["ws_atespace"]["S"], i["ws_actor"]["S"]): {
            k: v.get("BOOL") if k == "bedrock" else v.get("S", "") for k, v in i.items()
        }
        for i in items
    }


def variant(persona: str, cfg: dict) -> tuple[str, str]:
    """Use the same immutable template names and settings as orchestrator.go."""
    template = yaml.safe_load(template_text(persona))
    container = template["containers"][0]
    prefix = ""
    ui = cfg.get("orchestrator") or ("t3" if cfg.get("persona") == "t3" else "quark")
    if ui not in ("quark", "t3", "paperclip"):
        raise ValueError(f"Unknown orchestrator: {ui}")
    if ui != "quark":
        prefix = ui + "-"
        container.setdefault("env", []).append({"name": "WORKSPACE_UI", "value": ui})
        if ui == "paperclip":
            container["wakeupProbe"]["httpGet"]["path"] = "/quark8s/ready"
    if cfg.get("bedrock") is True:
        prefix += "br-"
        container.setdefault("env", []).extend(yaml.safe_load((WS / "bedrock-env.yaml").read_text())["env"])
    template["metadata"]["name"] = prefix + template["metadata"]["name"]
    return yaml.safe_dump(template, sort_keys=False), template["metadata"]["name"]


def egress_manifest(
    *,
    bedrock: bool = False,
    kiro_api_key: bool = False,
    openrouter_api_key: bool = False,
    anthropic_api_key: bool = False,
    openai_api_key: bool = False,
) -> str:
    """egress-policy.yaml plus the rules of egress-rules-bedrock.yaml for granted actors (as workspace-gateway does).
    Per-user API key rules are appended only when preserved from an existing policy."""
    manifest = (WS / "egress-policy.yaml").read_text()
    extra = WS / "egress-rules-bedrock.yaml"
    if bedrock:
        manifest = manifest.rstrip("\n") + "\n" + extra.read_text().split("\nrules:\n", 1)[1]
    for enabled, name in (
        (kiro_api_key, "egress-rules-kiro-api-key.yaml"),
        (openrouter_api_key, "egress-rules-openrouter.yaml"),
        (anthropic_api_key, "egress-rules-anthropic.yaml"),
        (openai_api_key, "egress-rules-openai.yaml"),
    ):
        if enabled:
            manifest = manifest.rstrip("\n") + "\n" + (WS / name).read_text().split("\nrules:\n", 1)[1]
    return manifest


def has_cred_rule(policy: dict, uri: str) -> bool:
    """Whether an existing EgressPolicy (from `kubectl ate get egress-policy -o json`) carries a credential URI rule."""
    return any(
        h.get("credentialUri") == uri
        for r in policy.get("rules", [])
        for h in r.get("https", {}).get("effects", {}).get("replaceHeaders", [])
    )


def has_kiro_api_key_rule(policy: dict) -> bool:
    """Whether an existing EgressPolicy (from `kubectl ate get egress-policy -o json`) carries the Kiro key rule."""
    return has_cred_rule(policy, KIRO_CRED_URI)


TEMPLATE = template_name(template_text(PERSONA))
POOL_NS = "ate-workspaces"
# Longer than workspace-gateway's readyTTL (gateway.go): how long a replica may still proxy a workspace from its cache.
GATEWAY_DRAIN_S = 15


def sh(
    cmd: list[str],
    *,
    check: bool = True,
    cwd: Path | None = None,
    stdin: str | None = None,
) -> str:
    r = subprocess.run(cmd, capture_output=True, text=True, check=False, cwd=cwd, input=stdin)
    out = (r.stdout + r.stderr).strip()
    if check and r.returncode:
        raise SystemExit(f"{' '.join(cmd)} failed: {out}")
    return out


def ecr_registry() -> str:
    return os.environ.get("QUARK8S_ECR_REGISTRY") or sh(
        ["terraform", f"-chdir={TF_DIR}", "output", "-raw", "ecr_registry"]
    )


def create(cmd: list[str], what: str) -> None:
    """Run a create that may already have happened on an earlier `up`."""
    r = subprocess.run(cmd, capture_output=True, text=True, check=False)
    out = (r.stdout + r.stderr).strip()
    if r.returncode == 0:
        console.print(f"created {what}")
    elif "already exists" in out.lower():
        console.print(f"[dim]{what} already exists[/]")
    else:
        raise SystemExit(f"creating {what} failed: {out}")


def kubectl_ate() -> str:
    if not ATE_BIN.exists():
        with tempfile.TemporaryDirectory(prefix="substrate-") as d:
            src = Path(d) / "src"
            console.print(f"building kubectl-ate @ {COMMIT[:7]}")
            sh(
                [
                    "git",
                    "clone",
                    "-q",
                    "https://github.com/agent-substrate/substrate.git",
                    str(src),
                ]
            )
            sh(["git", "checkout", "-q", COMMIT], cwd=src)
            substrate_release.check_checkout(src, substrate_release.load())
            ATE_BIN.parent.mkdir(parents=True, exist_ok=True)
            sh(["go", "build", "-o", str(ATE_BIN), "./cmd/kubectl-ate"], cwd=src)
    return str(ATE_BIN)


def timed(cmd: list[str], label: str) -> float:
    t0 = time.monotonic()
    sh(cmd)
    s = time.monotonic() - t0
    console.print(f"[green]{label}[/] in {s:.1f}s")
    return s


def get_json(kate: list[str], *args: str, ns: str = ATESPACE) -> dict:
    # stdout only: kubectl-ate prints a shared-identity warning on stderr.
    r = subprocess.run(
        [*kate, "get", *args, "-a", ns, "-o", "json"],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(r.stdout)


def with_metadata(manifest: str, meta: dict) -> str:
    """The manifest plus the stored uid/version, which an update requires as preconditions."""
    return f'{manifest}\nmetadata:\n  uid: "{meta["uid"]}"\n  version: "{meta["version"]}"\n'


def apply_egress_policy(
    kate: list[str], persona: str, ns: str = ATESPACE, actor: str = ACTOR, *, bedrock: bool = False
) -> None:
    """Create the policy, or replace an existing one (applies live to new connections)."""
    args = ["egress-policy", actor, "-a", ns, "-f", "-"]
    r = subprocess.run(
        [*kate, "create", *args],
        input=egress_manifest(bedrock=bedrock),
        capture_output=True,
        text=True,
        check=False,
    )
    out = (r.stdout + r.stderr).strip()
    if r.returncode == 0:
        console.print(f"created {persona} egress policy for {ns}/{actor}")
        return
    if "already exists" not in out.lower():
        raise SystemExit(f"creating egress policy failed: {out}")
    existing = get_json(kate, "egress-policy", actor, ns=ns)
    manifest = egress_manifest(
        bedrock=bedrock,
        kiro_api_key=has_kiro_api_key_rule(existing),
        openrouter_api_key=has_cred_rule(existing, OPENROUTER_CRED_URI),
        anthropic_api_key=has_cred_rule(existing, ANTHROPIC_CRED_URI),
        openai_api_key=has_cred_rule(existing, OPENAI_CRED_URI),
    )
    sh([*kate, "update", *args], stdin=with_metadata(manifest, existing["metadata"]))
    console.print(f"updated {persona} egress policy for {ns}/{actor}")


class Updating:
    """Mark workspaces `updating` (ws_status, ws_detail the step) so workspace-gateway serves its status page instead of
    proxying: a browser reconnect would otherwise resume the actor mid-update. A workspace is an (atespace, actor): the
    main one is USER#<id>, an admin's extra one WS#<id>#<name> (same atespace, its own actor). Only ready (or still
    updating, from an earlier run that died) workspaces are marked; ones not in the registry are skipped."""

    def __init__(self, table: str | None, workspaces: list[tuple[str, str]]):
        if not table:
            raise SystemExit("--users-table is required (terraform output finops_tables .users)")
        self.table = table
        items = self._aws(
            "scan",
            "--table-name",
            table,
            "--projection-expression",
            "pk, ws_atespace, ws_actor",
            "--filter-expression",
            "attribute_exists(ws_atespace) AND attribute_exists(ws_actor)",
        )["Items"]
        keys = {(i["ws_atespace"]["S"], i["ws_actor"]["S"]): i["pk"]["S"] for i in items}
        self.users = {w: keys[w] for w in workspaces if w in keys}
        self.flagged: set[tuple[str, str]] = set()

    def __enter__(self) -> Self:
        self.flagged = {a for a in self.users if self._mark(a, "Preparing the update")}
        if self.flagged:
            console.print(
                f"gateway: {len(self.flagged)} workspace(s) show the updating page; waiting {GATEWAY_DRAIN_S}s for its cache"
            )
            # Note: a request already in the gateway's resume retry (RESUME_WAIT, 90s) can still resume a
            # suspended actor after this; the template update then fails and the run can be repeated.
            time.sleep(GATEWAY_DRAIN_S)
        return self

    def __exit__(self, *_: object) -> None:
        for a in list(self.flagged):
            try:
                self.done(a)
            except SystemExit as e:  # keep restoring the rest; the gateway serves it again after staleUpdate
                console.print(f"[yellow]{'/'.join(a)}: still marked updating: {e}[/]")

    def step(self, ws: tuple[str, str], detail: str) -> None:
        """Show detail on the updating page of a workspace this marked."""
        if ws in self.flagged:
            self._mark(ws, detail)

    def _mark(self, ws: tuple[str, str], detail: str) -> bool:
        """False when the workspace isn't ready/updating (left alone)."""
        return self._set(
            ws,
            "SET ws_status = :st, ws_updated = :now, ws_detail = :d",
            "updating",
            detail,
        )

    def done(self, ws: tuple[str, str]) -> None:
        if ws in self.flagged:
            self.flagged.discard(ws)
            self._set(
                ws,
                "SET ws_status = :st, ws_updated = :now REMOVE ws_detail",
                "ready",
            )
            console.print(f"gateway: {'/'.join(ws)} is served again")

    def _set(self, ws: tuple[str, str], expr: str, status: str, detail: str | None = None) -> bool:
        vals = {
            ":st": {"S": status},
            ":now": {"N": str(int(time.time()))},
            ":ready": {"S": "ready"},
            ":updating": {"S": "updating"},
        }
        if detail is not None:
            vals[":d"] = {"S": detail}
        try:
            self._aws(
                "update-item",
                "--table-name",
                self.table,
                "--key",
                json.dumps({"pk": {"S": self.users[ws]}}),
                "--update-expression",
                expr,
                # Never overwrite a workspace that is still being created or failed.
                "--condition-expression",
                "ws_status IN (:ready, :updating)",
                "--expression-attribute-values",
                json.dumps(vals),
            )
        except SystemExit as e:
            if "ConditionalCheckFailed" in str(e):
                return False
            raise
        return True

    @staticmethod
    def _aws(*args: str) -> dict:
        r = subprocess.run(
            ["aws", "dynamodb", *args, "--output", "json"],
            capture_output=True,
            text=True,
            check=False,
        )
        if r.returncode:
            raise SystemExit(f"aws dynamodb {args[0]} failed: {r.stderr.strip()}")
        return json.loads(r.stdout or "{}")


def up(kate: list[str], kc: list[str], a: argparse.Namespace) -> None:
    registry = ecr_registry()
    workerpool = (WS / "workerpool.yaml").read_text().replace("QUARK8S_ECR_REGISTRY", registry)
    sh([*kc, "apply", "-f", "-"], stdin=workerpool)
    sh(
        [
            *kc,
            "-n",
            POOL_NS,
            "rollout",
            "status",
            "deployment/workspace",
            "--timeout=300s",
        ]
    )
    create([*kate, "create", "atespace", ATESPACE], f"atespace {ATESPACE}")
    cfg = workspace_configs(a.users_table).get((ATESPACE, ACTOR), {})
    persona = cfg.get("persona") or PERSONA
    if persona in ("t3", "bedrock-users"):
        persona = "base"
    text, target = variant(persona, cfg)
    with tempfile.NamedTemporaryFile("w", suffix=".yaml") as f:
        f.write(text.replace("QUARK8S_ECR_REGISTRY", registry))
        f.flush()
        create([*kate, "create", "actor-template", "-f", f.name], f"template {target}")
    create(
        [*kate, "create", "actor", ACTOR, "-a", ATESPACE, "--template", target],
        f"actor {ACTOR}",
    )
    # The policy must exist before the first resume, or the actor boots with no egress at all.
    apply_egress_policy(kate, persona, bedrock=cfg.get("bedrock") is True)
    actor = get_json(kate, "actor", ACTOR)
    running = actor.get("status", {}).get("state") == "ACTOR_STATE_RUNNING"
    if actor["actorTemplate"]["name"] == target:
        if running:
            console.print(f"[dim]actor {ACTOR} already running on {target}[/]")
            return
        timed([*kate, "resume", "actor", ACTOR, "-a", ATESPACE], "resumed")
    else:
        main = (ATESPACE, ACTOR)
        with Updating(a.users_table, [main]) as upd:
            # Re-read: a request may have resumed it while the gateway drained.
            actor = get_json(kate, "actor", ACTOR)
            # Templates are immutable: repoint the suspended actor; its next resume cold-boots (/home/dev kept).
            if actor.get("status", {}).get("state") == "ACTOR_STATE_RUNNING":
                upd.step(main, "Saving a snapshot of your workspace")
                suspend(kate)
            upd.step(main, "Switching to the new image")
            sh(
                [
                    *kate,
                    "update",
                    "actor",
                    ACTOR,
                    "-a",
                    ATESPACE,
                    "--template",
                    target,
                ]
            )
            console.print(f"actor {ACTOR}: template {actor['actorTemplate']['name']} -> {target}")
            upd.step(main, "Starting your workspace")
            timed([*kate, "resume", "actor", ACTOR, "-a", ATESPACE], "resumed")
    console.print("next: [bold]just ws-open[/] (forwards localhost:18080 to your workspace)")


def open_(kate: list[str], _: list[str], a: argparse.Namespace) -> None:
    console.print(f"Quark web UI: [bold]http://localhost:{a.port}/[/]")
    console.print("[dim]Ctrl-C to stop the proxy[/]")
    try:
        subprocess.run(
            [*kate, "proxy", "actor", ACTOR, "-a", ATESPACE, f"{a.port}:8080"],
            check=False,
        )
    except KeyboardInterrupt:
        pass


def suspend(kate: list[str], *_: object) -> None:
    timed(
        [*kate, "suspend", "actor", ACTOR, "-a", ATESPACE, "--mode=sync"],
        "suspended (sync)",
    )


def resume(kate: list[str], *_: object) -> None:
    timed([*kate, "resume", "actor", ACTOR, "-a", ATESPACE], "resumed")


def down(kate: list[str], kc: list[str], a: argparse.Namespace) -> None:
    if not a.yes and not Confirm.ask(
        f"Delete actor {ATESPACE}/{ACTOR} including /home/dev, the template and the WorkerPool?"
    ):
        raise SystemExit(1)
    sh([*kate, "delete", "actor", ACTOR, "-a", ATESPACE], check=False)
    sh([*kate, "delete", "actor-template", TEMPLATE, "-a", ATESPACE], check=False)
    sh([*kate, "delete", "atespace", ATESPACE], check=False)
    sh([*kc, "delete", "-f", str(WS / "workerpool.yaml"), "--ignore-not-found"])
    console.print("[green]deleted[/]")


def actors(kate: list[str]) -> list[dict]:
    r = subprocess.run(
        [*kate, "get", "actors", "-A", "-o", "json"],
        check=False,
        capture_output=True,
        text=True,
    )
    if r.returncode:
        raise SystemExit(f"listing actors failed: {r.stderr.strip()}")
    return json.loads(r.stdout).get("actors", [])


def node_groups() -> dict[str, int]:
    """{node group name: min_size} from Terraform state (not live AWS, which park changes)."""
    st = json.loads(sh(["terraform", f"-chdir={ROOT}/infra/terraform/envs/eks-quark8s-1", "show", "-json"]))
    out: dict[str, int] = {}

    def walk(mod: dict) -> None:
        for r in mod.get("resources", []):
            if r["type"] == "aws_eks_node_group":
                out[r["values"]["node_group_name"]] = r["values"]["scaling_config"][0]["min_size"]
        for c in mod.get("child_modules", []):
            walk(c)

    walk(st["values"]["root_module"])
    if not out:
        raise SystemExit("no aws_eks_node_group in Terraform state")
    return out


def scale(cluster: str, size: dict[str, int]) -> None:
    for ng, n in size.items():
        sh(
            [
                "aws",
                "eks",
                "update-nodegroup-config",
                "--cluster-name",
                cluster,
                "--nodegroup-name",
                ng,
                "--scaling-config",
                f"minSize={n},desiredSize={n}",
            ]
        )
        console.print(f"node group {ng} -> {n}")


def park(kate: list[str], kc: list[str], a: argparse.Namespace) -> None:
    running = [x for x in actors(kate) if x["status"]["state"] == "ACTOR_STATE_RUNNING"]
    for x in running:
        m = x["metadata"]
        timed(
            [*kate, "suspend", "actor", m["name"], "-a", m["atespace"], "--mode=sync"],
            f"suspended {m['atespace']}/{m['name']}",
        )
    if still := [x for x in actors(kate) if x["status"]["state"] == "ACTOR_STATE_RUNNING"]:
        raise SystemExit(
            f"{len(still)} actor(s) still running (a browser tab may have resumed them); not parking"
        )
    if not a.yes and not Confirm.ask("Scale every node group to 0? The site is down until `unpark`."):
        raise SystemExit(1)
    # Note: an actor resumed between the check and the scale-down loses its unsnapshotted state;
    # block the edge first (`just sleep` does this) when active users are present.
    scale(a.context, dict.fromkeys(node_groups(), 0))


def migrate(kate: list[str], kc: list[str], a: argparse.Namespace) -> None:
    """Move every workspace actor (all atespaces, admins' extra workspaces too) to its persona's current template and
    egress policy; moved actors stay suspended and cold-boot on next use."""
    configs = workspace_configs(a.users_table)
    assign = dict(x.split("=", 1) for x in a.assign)

    def target(x: dict) -> tuple[str, str, str] | None:
        """(persona, template text, template name) a workspace actor belongs on; None for other actors."""
        if not (pm := PERSONA_OF.match(x["actorTemplate"]["name"])):
            return None  # not a workspace (e.g. the counter demo)
        m = x["metadata"]
        cfg = configs.get((m["atespace"], m["name"]), {})
        if cfg.get("ws_status") in ("creating", "failed"):
            return None  # do not strip grants or rewrite an in-flight create / failed retry
        old_persona = "base" if pm[1] in ("t3", "bedrock-users") else pm[1]
        persona = assign.get(pm[1], old_persona)
        if not (WS / f"template-{persona}.yaml").exists():
            raise SystemExit(f"{m['atespace']}/{m['name']}: no template-{persona}.yaml")
        return persona, *variant(persona, cfg)

    todo = []
    for x in actors(kate):
        if not (t := target(x)):
            continue
        m = x["metadata"]
        # A persona change preserves the independent Bedrock grant.
        # Note: USER#<id>.persona in DynamoDB keeps the old persona (only a failed create's retry reads it).
        apply_egress_policy(
            kate,
            t[0],
            m["atespace"],
            m["name"],
            bedrock=configs.get((m["atespace"], m["name"]), {}).get("bedrock") is True,
        )
        if x["actorTemplate"]["name"] != t[2]:
            todo.append((m["atespace"], m["name"]))
    if not todo:
        return
    # Note: every workspace shows the updating page until its own turn; for large fleets where the queue can exceed
    # staleUpdate (30 min), migrate in batches.
    registry = ecr_registry()
    with Updating(a.users_table, todo) as upd:
        for x in actors(kate):  # re-read: states may have moved while the gateway drained
            if not (t := target(x)) or x["actorTemplate"]["name"] == t[2]:
                continue
            _, text, new = t
            m, st, old = x["metadata"], x["status"]["state"], x["actorTemplate"]["name"]
            ns, name = m["atespace"], m["name"]
            ws = (ns, name)
            if st == "ACTOR_STATE_RUNNING":
                upd.step(ws, "Saving a snapshot of your workspace")
                timed(
                    [*kate, "suspend", "actor", name, "-a", ns, "--mode=sync"],
                    f"suspended {ns}/{name}",
                )
            # A crashed actor goes back to SUSPENDED at its last durable snapshot.
            elif st == "ACTOR_STATE_CRASHED":
                sh([*kate, "revert", "actor", name, "-a", ns])
                console.print(f"reverted crashed {ns}/{name}")
            elif st != "ACTOR_STATE_SUSPENDED":
                raise SystemExit(f"{ns}/{name} is {st}; rerun when it settles")
            upd.step(ws, "Switching to the new image")
            with tempfile.NamedTemporaryFile("w", suffix=".yaml") as f:
                manifest = text.replace(f"atespace: {ATESPACE}", f"atespace: {ns}", 1)
                f.write(manifest.replace("QUARK8S_ECR_REGISTRY", registry))
                f.flush()
                create([*kate, "create", "actor-template", "-f", f.name], f"{ns}/{new}")
            sh([*kate, "update", "actor", name, "-a", ns, "--template", new])
            console.print(f"[green]{ns}/{name}[/]: {old} -> {new}")
            upd.done(ws)  # suspended on the new template; the next request cold-boots it


def unpark(kate: list[str], kc: list[str], a: argparse.Namespace) -> None:
    ngs = node_groups()
    scale(a.context, ngs)
    for ng in ngs:
        sh(
            [
                "aws",
                "eks",
                "wait",
                "nodegroup-active",
                "--cluster-name",
                a.context,
                "--nodegroup-name",
                ng,
            ]
        )
    console.print("[green]node groups active[/]; pods reschedule, actors resume on first request")


def main() -> int:
    assert with_metadata("rules: []\n", {"uid": "u1", "version": "3"}).endswith(
        'metadata:\n  uid: "u1"\n  version: "3"\n'
    )
    assert "bedrock-proxy" in egress_manifest(bedrock=True)
    assert "bedrock-proxy" not in egress_manifest().split("\nrules:\n", 1)[1]
    assert KIRO_CRED_URI not in egress_manifest()
    assert KIRO_CRED_URI in egress_manifest(kiro_api_key=True)
    assert has_kiro_api_key_rule(
        {"rules": [{"https": {"effects": {"replaceHeaders": [{"credentialUri": KIRO_CRED_URI}]}}}]}
    )
    assert not has_kiro_api_key_rule({"rules": []})
    assert PERSONA_OF.match("t3-br-workspace-engineering-v3")[1] == "engineering"
    for ui in ("t3", "quark", "paperclip"):
        for grant in (True, False, None, "true"):
            text, name = variant("base", {"orchestrator": ui, "bedrock": grant})
            assert ("CLAUDE_CODE_USE_BEDROCK" in text) == (grant is True)
            assert ("WORKSPACE_UI" in text) == (ui != "quark")
            probe = yaml.safe_load(text)["containers"][0]["wakeupProbe"]["httpGet"]
            assert probe["path"] == ("/quark8s/ready" if ui == "paperclip" else "/")
            assert PERSONA_OF.match(name)[1] == "base"
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument(
        "command",
        choices=[
            "up",
            "open",
            "suspend",
            "resume",
            "down",
            "park",
            "migrate",
            "unpark",
        ],
    )
    p.add_argument("--context", default="eks-quark8s-1")
    p.add_argument(
        "--users-table",
        help="workspace-gateway's users table, for its updating page (`up` with a new template, `migrate`)",
    )
    p.add_argument("--port", type=int, default=18080, help="local port for `open`")
    p.add_argument("--yes", action="store_true", help="skip the `down`/`park` confirmation")
    p.add_argument(
        "--assign",
        action="append",
        default=[],
        type=lambda v: v if re.fullmatch(r"[a-z0-9-]+=[a-z0-9-]+", v) else p.error(v),
        metavar="OLD=NEW",
        help="`migrate`: move actors on persona OLD to NEW (repeatable)",
    )
    a = p.parse_args()
    kate = [kubectl_ate(), "--context", a.context]
    kc = ["kubectl", "--context", a.context]
    cmds = {
        "up": up,
        "open": open_,
        "suspend": suspend,
        "resume": resume,
        "down": down,
        "park": park,
        "migrate": migrate,
        "unpark": unpark,
    }
    cmds[a.command](kate, kc, a)
    return 0


if __name__ == "__main__":
    sys.exit(main())
