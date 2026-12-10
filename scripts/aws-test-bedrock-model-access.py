#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14,<3.15"
# dependencies = [
#     "rich>=15.0.0",
#     "boto3[crt]>=1.44.20",  # crt: needed for `aws login` (login_session) profiles
# ]
# ///

"""Find recent Anthropic, OpenAI, and DeepSeek models on Amazon Bedrock and probe access.

With no arguments, prints this help and exits. ``--model-provider`` is required
(one or more of anthropic, openai, deepseek, separated by commas or spaces).
The script lists the selected providers'
models released in the last ``--days`` (default 30) and invokes each once with
"say ok".

A model counts as recent when its foundation-model start-of-life falls in that
window. If start-of-life is still in the future, a system inference profile
created in the window counts instead, so a preview model is included. The call
uses a system inference profile when the model requires one, preferring
``--geo`` (default global) and then us.

Green means the call returned text. Red means Bedrock denied access, including
AWS Marketplace eligibility. Yellow is any other invocation error. A denied
model still exits 0; the script fails only when the catalog lookup fails.

Requires rich and boto3 with the crt extra (``aws login`` profiles need awscrt).
``uv run --script`` installs both.

Examples:
  ./scripts/aws-test-bedrock-model-access.py --model-provider openai
  ./scripts/aws-test-bedrock-model-access.py --model-provider anthropic,openai
  ./scripts/aws-test-bedrock-model-access.py --model-provider anthropic openai deepseek
  ./scripts/aws-test-bedrock-model-access.py --model-provider anthropic --days 45 --geo us
"""

import argparse
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from rich import box
from rich.console import Console, ConsoleOptions, RenderResult
from rich.markup import escape
from rich.segment import Segment
from rich.style import Style
from rich.table import Table
from rich.text import Text

PROVIDERS = {
    "anthropic": "Anthropic",
    "openai": "OpenAI",
    "deepseek": "DeepSeek",
}
ACCESS_STYLE = {
    "enabled": "bold green",
    "denied": "bold red",
    "error": "bold yellow",
}
DETAIL_LIMIT = 160
console = Console()


@dataclass(frozen=True)
class Candidate:
    provider: str
    model_name: str
    model_id: str
    released: datetime | None
    scheduled: bool
    invoke_id: str


@dataclass(frozen=True)
class Probe:
    candidate: Candidate
    status: str
    detail: str


def aware(moment: datetime | None) -> datetime | None:
    if moment is not None and moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment


def in_window(moment: datetime | None, now: datetime, days: int) -> bool:
    moment = aware(moment)
    if moment is None:
        return False
    return now - timedelta(days=days) <= moment <= now


def is_recent(start: datetime | None, profile_times: list[datetime], now: datetime, days: int) -> bool:
    """True when start-of-life is in the window, or a preview profile was created in it."""
    start = aware(start)
    if in_window(start, now, days):
        return True
    if start is None or start > now:
        return any(in_window(created, now, days) for created in profile_times)
    return False


def profiles_for_model(model_id: str, profiles: list[dict]) -> list[dict]:
    suffix = f"foundation-model/{model_id}"
    return [
        profile
        for profile in profiles
        if profile.get("status", "ACTIVE") == "ACTIVE"
        and any(model.get("modelArn", "").endswith(suffix) for model in profile.get("models", []))
    ]


def choose_invoke_id(model_id: str, inference_types: list[str], profiles: list[dict], geo: str) -> str:
    """Prefer a system profile (the requested geo, then global, then us) when the model requires one."""
    preferred = geo if geo.endswith(".") else f"{geo}."
    prefixes = [preferred]
    for prefix in ("global.", "us."):
        if prefix not in prefixes:
            prefixes.append(prefix)
    if "INFERENCE_PROFILE" in inference_types or profiles:
        for prefix in prefixes:
            for profile in profiles:
                if profile["inferenceProfileId"].startswith(prefix):
                    return profile["inferenceProfileId"]
        if profiles:
            return min(profile["inferenceProfileId"] for profile in profiles)
    return model_id


def select_candidates(
    models: list[dict],
    profiles: list[dict],
    providers: list[str],
    geo: str,
    now: datetime,
    days: int,
) -> list[Candidate]:
    wanted = {PROVIDERS[name] for name in providers}
    chosen: list[Candidate] = []
    for summary in models:
        provider = summary.get("providerName")
        if provider not in wanted:
            continue
        if "TEXT" not in summary.get("inputModalities", []):
            continue
        if summary.get("modelLifecycle", {}).get("status") not in (
            None,
            "ACTIVE",
            "LEGACY",
        ):
            continue
        matched = profiles_for_model(summary["modelId"], profiles)
        start = aware(summary.get("modelLifecycle", {}).get("startOfLifeTime"))
        created = [aware(profile.get("createdAt")) for profile in matched]
        if not is_recent(start, [moment for moment in created if moment is not None], now, days):
            continue
        released = start or (min(created) if any(created) else None)
        chosen.append(
            Candidate(
                provider=provider,
                model_name=summary.get("modelName") or summary["modelId"],
                model_id=summary["modelId"],
                released=released,
                scheduled=released is not None and released > now,
                invoke_id=choose_invoke_id(
                    summary["modelId"],
                    summary.get("inferenceTypesSupported", []),
                    matched,
                    geo,
                ),
            )
        )

    def sort_key(candidate: Candidate) -> tuple:
        released = candidate.released.timestamp() if candidate.released else 0
        return candidate.provider, -released

    chosen.sort(key=sort_key)
    return chosen


def brief(text: str, limit: int = DETAIL_LIMIT) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 3] + "..."


def outcome_from_response(response: dict) -> tuple[str, str]:
    blocks = response.get("output", {}).get("message", {}).get("content", [])
    reply = next(
        (block["text"] for block in blocks if isinstance(block, dict) and block.get("text")),
        None,
    )
    if reply is None or not reply.strip():
        return "error", "no text in the reply"
    return "enabled", brief(reply.strip(), 80)


def outcome_from_error(exc: Exception) -> tuple[str, str]:
    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {})
        code = error.get("Code", "ClientError")
        message = error.get("Message") or str(exc)
        if code == "AccessDeniedException":
            if "marketplace" in message.lower():
                return "denied", "private marketplace eligibility"
            return "denied", brief(message.split(". ")[0])
        return "error", brief(f"{code}: {message.split('. ')[0]}")
    return "error", brief(str(exc))


def probe_model(runtime, candidate: Candidate) -> Probe:
    try:
        response = runtime.converse(
            modelId=candidate.invoke_id,
            messages=[{"role": "user", "content": [{"text": "say ok"}]}],
            inferenceConfig={"maxTokens": 512},
        )
    except (BotoCoreError, ClientError) as exc:
        status, detail = outcome_from_error(exc)
        return Probe(candidate, status, detail)
    status, detail = outcome_from_response(response)
    return Probe(candidate, status, detail)


def release_text(candidate: Candidate) -> str:
    if candidate.released is None:
        return "unknown"
    label = candidate.released.astimezone(UTC).strftime("%Y-%m-%d")
    if candidate.scheduled:
        return f"{label} scheduled"
    return label


class BlueBorderTable(Table):
    """Recolor square table borders by model row, including wrapped cell lines."""

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        colors = [console.get_style("#3b6f9e"), console.get_style("#5289b8")]
        row = -1  # The header uses the first blue.
        for segment in super().__rich_console__(console, options):
            if segment.style and segment.style.meta.get("model_border"):
                yield Segment(segment.text, colors[max(row, 0) % len(colors)], segment.control)
                if segment.text.startswith("├"):
                    row += 1
            else:
                yield segment


def render(probes: list[Probe], args: argparse.Namespace, found: int) -> None:
    providers = ", ".join(args.model_provider)
    console.print(
        f"[bold]{args.region}[/bold] · {args.profile} · {providers} · "
        f"last [bold]{args.days}[/bold] days · geo [bold]{args.geo}[/bold]"
    )
    seen = {probe.candidate.provider for probe in probes}
    missing = [PROVIDERS[name] for name in args.model_provider if PROVIDERS[name] not in seen]
    if missing:
        names = ", ".join(missing)
        console.print(f"[yellow]No {names} models released in the last {args.days} days.[/yellow]")
    if not probes:
        return
    noun = "model" if found == 1 else "models"
    console.print(f"[bold]{found} {noun}[/bold]")
    table = BlueBorderTable(
        box=box.SQUARE,
        safe_box=False,
        show_lines=True,
        padding=(0, 1),
        header_style="bold #7dd3fc",
        border_style=Style(meta={"model_border": True}),
    )
    table.add_column("Model", overflow="fold")
    table.add_column("Provider")
    table.add_column("Released", no_wrap=True)
    table.add_column("Access", no_wrap=True)
    table.add_column("Response / reason", overflow="fold", max_width=48)
    counts = {"enabled": 0, "denied": 0, "error": 0}
    for probe in probes:
        counts[probe.status] += 1
        style = ACCESS_STYLE[probe.status]
        candidate = probe.candidate
        table.add_row(
            Text.assemble((candidate.model_name, "bold"), "\n", (candidate.invoke_id, "dim")),
            Text(candidate.provider, style="dim"),
            Text(release_text(candidate)),
            Text(probe.status, style=style),
            Text(probe.detail),
        )
    console.print(table)
    console.print()
    console.print(
        f"[{ACCESS_STYLE['enabled']}]{counts['enabled']} enabled[/{ACCESS_STYLE['enabled']}]  "
        f"[{ACCESS_STYLE['denied']}]{counts['denied']} denied[/{ACCESS_STYLE['denied']}]  "
        f"[{ACCESS_STYLE['error']}]{counts['error']} errors[/{ACCESS_STYLE['error']}]"
    )


def list_profiles(bedrock) -> list[dict]:
    paginator = bedrock.get_paginator("list_inference_profiles")
    profiles = []
    for page in paginator.paginate(typeEquals="SYSTEM_DEFINED"):
        profiles.extend(page.get("inferenceProfileSummaries", []))
    return profiles


def error_text(exc: Exception) -> str:
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "ClientError")
        return f"{code}: {exc}"
    return str(exc)


class ModelProvidersAction(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        providers = list(getattr(namespace, self.dest, None) or [])
        for value in values:
            for item in value.split(","):
                provider = item.strip()
                if provider not in PROVIDERS:
                    choices = ", ".join(sorted(PROVIDERS))
                    raise argparse.ArgumentError(
                        self, f"invalid provider: {provider!r} (choose from {choices})"
                    )
                if provider not in providers:
                    providers.append(provider)
        setattr(namespace, self.dest, providers)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--model-provider",
        required=True,
        nargs="+",
        action=ModelProvidersAction,
        metavar="PROVIDER",
        help="providers separated by commas or spaces: anthropic, openai, deepseek (required)",
    )
    parser.add_argument("--days", type=int, default=30, help="how far back to look (default: 30)")
    parser.add_argument(
        "--profile",
        default="default",
        help="AWS credential profile (default: default)",
    )
    parser.add_argument("--region", default="us-east-1", help="(default: us-east-1)")
    parser.add_argument(
        "--geo",
        default="global",
        help="system inference profile prefix to invoke (default: global; falls back to us)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    if argv is None:
        argv = sys.argv[1:]
    if not argv:
        parser.print_help()
        return 0
    args = parser.parse_args(argv)
    if args.days < 1:
        console.print("[bold red]--days must be at least 1[/bold red]")
        return 1

    now = datetime.now(UTC)
    try:
        session = boto3.Session(profile_name=args.profile)
        bedrock = session.client("bedrock", region_name=args.region)
        models = bedrock.list_foundation_models().get("modelSummaries", [])
        profiles = list_profiles(bedrock)
    except (BotoCoreError, ClientError) as exc:
        console.print(f"[bold red]lookup failed:[/bold red] {escape(error_text(exc))}")
        return 1

    candidates = select_candidates(models, profiles, args.model_provider, args.geo, now, args.days)
    runtime = session.client("bedrock-runtime", region_name=args.region)
    probes: list[Probe] = []
    for candidate in candidates:
        console.print(f"[dim]checking[/dim] {candidate.invoke_id}")
        probes.append(probe_model(runtime, candidate))
    render(probes, args, len(candidates))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
