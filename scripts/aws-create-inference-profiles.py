#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14,<3.15"
# dependencies = [
#     "boto3[crt]>=1.44.20",  # crt: needed for `aws login` (login_session) profiles
#     "rich>=15.0.0",
# ]
# ///
"""Create Bedrock application inference profiles for named models.

Each model name is matched against system inference profiles in the target
region (a US region prefers a ``us.`` profile; ``--geo`` overrides that). If
none match, it copies the on-demand foundation model instead. A fully
qualified ID such as ``global.openai.gpt-6.1-sol`` matches exactly.

The planned profiles are printed and confirmed before anything is created.
Profiles that already exist under the same name are reported, not recreated.

Each profile is then invoked once with "say ok" (skip with ``--no-test``). The
reply is shown with what to expect, and a failure there never fails the script.
Successful creates are appended, with a timestamp, to ``scripts/models/aws-history.json``.

Every profile is tagged owner, workload and github-org (cost allocation). Region and
credentials default to this repo's us-east-1 / default, never the ambient shell values.

Example (one per model; repeat --model):
  ./scripts/aws-create-inference-profiles.py \\
    --github-org my-org --owner engineering --workload quark8s-t4 \\
    --geo global --model global.anthropic.claude-haiku-5-5 --profile default
"""

import argparse
import json
import re
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from rich.console import Console
from rich.text import Text

NAME_MAX = 64
GEO_BY_REGION_PREFIX = (
    ("us-", "us."),
    ("eu-", "eu."),
    ("ap-", "apac."),
    ("ca-", "ca."),
    ("sa-", "sa."),
)
GEO_PREFIX_RE = re.compile(r"^(?:global|us-gov|us|eu|apac|ca|sa|jp|au)\.")
VERSION_SUFFIX_RE = re.compile(r"(?:-v\d+)?(?::\d+)?$")
HISTORY_PATH = Path(__file__).resolve().parent / "models" / "aws-history.json"
console = Console()
err_console = Console(stderr=True)


@dataclass(frozen=True)
class Source:
    source_id: str
    source_kind: str
    copy_from: str


@dataclass(frozen=True)
class Plan:
    model: str
    name: str
    source: Source
    existing_arn: str | None


def short_model_name(model: str) -> str:
    """Drop a geo prefix and turn separators Bedrock rejects in names into dashes."""
    stripped = GEO_PREFIX_RE.sub("", model.strip())
    return re.sub(r"-{2,}", "-", re.sub(r"[^0-9A-Za-z-]+", "-", stripped)).strip("-")


def inference_profile_name(model: str, owner: str, workload: str) -> str:
    return f"{short_model_name(model)}-{owner}-{workload}"


def normalize(value: str) -> str:
    return value.strip().lower().replace(".", "-").replace(":", "-")


def matches_model(model: str, source_id: str) -> bool:
    if source_id == model:
        return True
    needle = normalize(model)
    for candidate in {source_id, VERSION_SUFFIX_RE.sub("", source_id)}:
        haystack = normalize(candidate)
        if haystack == needle or haystack.endswith(f"-{needle}"):
            return True
    return False


def geo_prefix(region: str) -> str | None:
    for prefix, geo in GEO_BY_REGION_PREFIX:
        if region.startswith(prefix):
            return geo
    return None


def smoke_test(runtime, plan: Plan, arn: str) -> None:
    """Send "say ok" through the profile and report the reply; never raises, so it cannot fail the script."""
    err_console.print(
        Text.assemble(
            ("test ", "dim"),
            (plan.model, "bold"),
            (": converse via ", "dim"),
            (arn, "cyan"),
        )
    )
    try:
        response = runtime.converse(
            modelId=arn,
            messages=[{"role": "user", "content": [{"text": "say ok"}]}],
            inferenceConfig={"maxTokens": 512},
        )
    except (BotoCoreError, ClientError) as exc:
        err_console.print(Text.assemble(("  FAILED: ", "bold red"), (error_text(exc), "red")))
        err_console.print(
            "  [red]the profile was created, but the model could not be invoked; check model access and IAM[/red]"
        )
        return
    blocks = response.get("output", {}).get("message", {}).get("content", [])
    # Reasoning models can lead with a reasoningContent block, so take the first block that has text.
    reply = next((block["text"] for block in blocks if "text" in block), None)
    if reply is None:
        err_console.print(
            "  [yellow]no text in the reply[/yellow] [dim](expected a short reply such as: ok)[/dim]"
        )
        return
    err_console.print(Text.assemble(("  reply: ", "dim"), (repr(reply.strip()), "bold green")))
    err_console.print("  [dim]expected: a short reply such as 'ok' (wording and case may vary)[/dim]")


def choose_match(model: str, geo: str | None, hits: list, source_id) -> dict:
    if len(hits) == 1:
        return hits[0]

    def ident(hit: dict) -> str:
        return source_id(hit)

    exact = [hit for hit in hits if ident(hit) == model or normalize(ident(hit)) == normalize(model)]
    if len(exact) == 1:
        return exact[0]

    if geo is not None:
        scoped = [hit for hit in hits if ident(hit).startswith(geo)]
        if len(scoped) == 1:
            return scoped[0]
        if scoped:
            hits = scoped

    ids = ", ".join(ident(hit) for hit in hits)
    raise ValueError(f"{model}: matched more than one Bedrock source: {ids}")


def resolve_source(model: str, geo: str | None, profiles: list, models: list) -> Source:
    profile_hits = [
        profile
        for profile in profiles
        if profile.get("status", "ACTIVE") == "ACTIVE" and matches_model(model, profile["inferenceProfileId"])
    ]
    if profile_hits:
        chosen = choose_match(model, geo, profile_hits, lambda profile: profile["inferenceProfileId"])
        return Source(
            chosen["inferenceProfileId"],
            "inference-profile",
            chosen["inferenceProfileArn"],
        )

    model_hits = [
        summary
        for summary in models
        if matches_model(model, summary["modelId"])
        and "ON_DEMAND" in summary.get("inferenceTypesSupported", [])
        and summary.get("modelLifecycle", {}).get("status", "ACTIVE") == "ACTIVE"
    ]
    if model_hits:
        chosen = choose_match(model, geo, model_hits, lambda summary: summary["modelId"])
        return Source(chosen["modelId"], "foundation-model", chosen["modelArn"])

    raise ValueError(f"{model}: no system inference profile or foundation model")


def list_profiles(bedrock, kind: str) -> list[dict]:
    paginator = bedrock.get_paginator("list_inference_profiles")
    profiles = []
    for page in paginator.paginate(typeEquals=kind):
        profiles.extend(page.get("inferenceProfileSummaries", []))
    return profiles


def creation_record(
    plan: Plan, arn: str, args: argparse.Namespace, created_at: datetime | None = None
) -> dict:
    moment = created_at or datetime.now(UTC)
    return {
        "created_at": moment.astimezone(UTC).isoformat(timespec="seconds"),
        "region": args.region,
        "aws_profile": args.profile,
        "owner": args.owner,
        "workload": args.workload,
        "github_org": args.github_org,
        "model": plan.model,
        "name": plan.name,
        "arn": arn,
        "source_kind": plan.source.source_kind,
        "source_id": plan.source.source_id,
        "copy_from": plan.source.copy_from,
    }


def append_history(entries: list[dict], path: Path = HISTORY_PATH) -> None:
    """Append creation records. A missing file starts as an empty array; a corrupt file is left alone."""
    if not entries:
        return
    history: list = []
    if path.exists():
        try:
            history = json.loads(path.read_text())
        except json.JSONDecodeError as exc:
            err_console.print(f"[yellow]history not updated;[/yellow] {path} is not valid JSON: {exc}")
            return
        if not isinstance(history, list):
            err_console.print(f"[yellow]history not updated;[/yellow] {path} must be a JSON array")
            return
    path.parent.mkdir(parents=True, exist_ok=True)
    history.extend(entries)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(history, indent=2) + "\n")
    temporary.replace(path)
    err_console.print(f"[green]recorded {len(entries)} creation(s)[/green] in {path}")


def error_text(exc: Exception) -> str:
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "ClientError")
        return f"{code}: {exc}"
    return str(exc)


def print_plan(plans: list[Plan], args: argparse.Namespace, tags: list[dict]) -> None:
    tag_text = ", ".join(f"{tag['key']}={tag['value']}" for tag in tags)
    err_console.print(Text.assemble(("Region:  ", "bold"), f"{args.region} (AWS profile {args.profile})"))
    err_console.print(Text.assemble(("Tags:    ", "bold"), tag_text))
    for plan in plans:
        err_console.print()
        err_console.print(Text.assemble(("  ", ""), (plan.model, "bold cyan")))
        err_console.print(Text.assemble(("    name:    ", "dim"), (plan.name, "bold")))
        err_console.print(f"    [dim]source: [/dim] {plan.source.source_kind} {plan.source.source_id}")
        err_console.print(Text.assemble(("    copy:    ", "dim"), (plan.source.copy_from, "green")))
        if plan.existing_arn:
            err_console.print(
                Text.assemble(
                    ("    exists:  ", "dim"),
                    (plan.existing_arn, "yellow"),
                    (" (skipped)", "yellow"),
                )
            )
    err_console.print()


def confirm(prompt: str) -> bool:
    while True:
        err_console.print(f"[bold]{prompt}[/bold] [dim](Y/n)[/dim] ", end="")
        err_console.file.flush()
        answer = sys.stdin.readline()
        if not answer:
            err_console.print()
            return False
        answer = answer.strip().lower()
        if answer in ("", "y", "yes"):
            return True
        if answer in ("n", "no"):
            return False


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--model",
        action="append",
        required=True,
        metavar="NAME",
        help="model to create, such as haiku-5-5 or global.openai.gpt-6.1-sol (repeat for more than one)",
    )
    parser.add_argument(
        "--profile",
        default="default",
        help="AWS credential profile (default: default; the shell's AWS_PROFILE is ignored)",
    )
    parser.add_argument(
        "--region",
        default="us-east-1",
        help="AWS region (default: us-east-1; the shell's AWS_REGION is ignored)",
    )
    parser.add_argument(
        "--geo",
        metavar="PREFIX",
        help="preferred system profile prefix when several match, such as us or global (default: from --region)",
    )
    parser.add_argument("--owner", default="engineering")
    parser.add_argument("--workload", default="quark8s-t4")
    parser.add_argument(
        "--github-org",
        required=True,
        help="github-org tag value",
    )
    parser.add_argument("--no-test", action="store_true", help="skip the 'say ok' invocation test")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("-y", "--yes", action="store_true", help="create without prompting")
    mode.add_argument("--dry-run", action="store_true", help="print the plan and exit")
    return parser.parse_args(argv)


def main() -> int:
    args = parse_args()
    names = {model: inference_profile_name(model, args.owner, args.workload) for model in args.model}
    too_long = [name for name in names.values() if not 1 <= len(name) <= NAME_MAX]
    if too_long:
        err_console.print(f"[bold red]inferenceProfileName must be 1-{NAME_MAX} characters:[/bold red]")
        for name in too_long:
            err_console.print(f"  {name} ({len(name)})")
        return 1
    if not (args.yes or args.dry_run or sys.stdin.isatty()):
        err_console.print(
            "[bold red]stdin is not a terminal; pass --yes to create or --dry-run to preview[/bold red]"
        )
        return 1

    geo = f"{args.geo.rstrip('.')}." if args.geo else geo_prefix(args.region)
    try:
        session = boto3.Session(profile_name=args.profile)
        bedrock = session.client("bedrock", region_name=args.region)
        profiles = list_profiles(bedrock, "SYSTEM_DEFINED")
        models = bedrock.list_foundation_models().get("modelSummaries", [])
        existing = {
            profile["inferenceProfileName"]: profile["inferenceProfileArn"]
            for profile in list_profiles(bedrock, "APPLICATION")
        }
    except (BotoCoreError, ClientError) as exc:
        err_console.print(Text.assemble(("lookup failed: ", "bold red"), error_text(exc)))
        return 1

    plans: list[Plan] = []
    lookup_failed = False
    for model in args.model:
        try:
            source = resolve_source(model, geo, profiles, models)
        except ValueError as exc:
            lookup_failed = True
            err_console.print(Text(str(exc), style="bold red"))
            continue
        plans.append(Plan(model, names[model], source, existing.get(names[model])))
    if lookup_failed:
        return 1

    tags = [
        {"key": "owner", "value": args.owner},
        {"key": "workload", "value": args.workload},
        {"key": "github-org", "value": args.github_org},
    ]
    print_plan(plans, args, tags)
    pending = [plan for plan in plans if plan.existing_arn is None]
    if args.dry_run:
        return 0
    if pending and not args.yes:
        noun = "profile" if len(pending) == 1 else "profiles"
        if not confirm(f"Create {len(pending)} inference {noun}?"):
            err_console.print("[yellow]aborted[/yellow]")
            return 1

    results: list[tuple[Plan, str]] = [(plan, plan.existing_arn) for plan in plans if plan.existing_arn]
    created: list[dict] = []
    failed = False
    for plan in pending:
        try:
            response = bedrock.create_inference_profile(
                inferenceProfileName=plan.name,
                description=plan.name,
                modelSource={"copyFrom": plan.source.copy_from},
                tags=tags,
            )
        except (BotoCoreError, ClientError) as exc:
            failed = True
            err_console.print(Text.assemble((f"{plan.name}: ", "bold red"), error_text(exc)))
            continue
        arn = response["inferenceProfileArn"]
        results.append((plan, arn))
        created.append(creation_record(plan, arn, args))
        console.print(Text.assemble((plan.name, "bold"), "\t", (arn, "green")))
    append_history(created)

    if results and not args.no_test:
        runtime = session.client("bedrock-runtime", region_name=args.region)
        for plan, arn in results:
            smoke_test(runtime, plan, arn)
    for plan, arn in results:
        console.print(Text.assemble((plan.model, "bold"), "\t", (arn, "green")))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
