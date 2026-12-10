#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14,<3.15"
# dependencies = [
#     "awscrt>=0.38.0",  # needed by botocore's 'login' credential provider (aws login profiles)
#     "boto3[crt]>=1.44.20",  # crt: needed for `aws login` (login_session) profiles
#     "rich>=15.0.0",
# ]
# ///
"""Read-only Amazon Bedrock readiness check for Claude models (e.g. Claude Code on Bedrock).

Only list/get/describe API calls are made. No quota increases, no model access requests.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from typing import Any

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from rich.console import Console
from rich.table import Table

console = Console()

ACCESS_DENIED_CODES = {
    "AccessDenied",
    "AccessDeniedException",
    "UnauthorizedOperation",
    "AuthorizationError",
}
CLAUDE_KEYWORDS = ("claude", "anthropic")


def is_claude(text: str) -> bool:
    return any(keyword in text.lower() for keyword in CLAUDE_KEYWORDS)


def run_section(title: str, iam_action: str, func: Callable[[], None]) -> None:
    """Run one report section; on AccessDenied, name the missing IAM action and continue."""
    console.rule(f"[bold]{title}")
    try:
        func()
    except ClientError as err:
        error = err.response.get("Error", {})
        code = error.get("Code", "ClientError")
        if code in ACCESS_DENIED_CODES:
            console.print(
                f"[yellow]AccessDenied[/]: missing IAM permission [bold]{iam_action}[/]. "
                "Skipping this section."
            )
        else:
            console.print(f"[red]{code}[/]: {error.get('Message', err)}")
    except BotoCoreError as err:
        console.print(f"[red]AWS SDK error[/]: {err}")
    console.print()


def list_claude_models(bedrock: Any) -> list[str]:
    resp = bedrock.list_foundation_models(byProvider="anthropic")
    summaries = sorted(resp.get("modelSummaries", []), key=lambda m: m["modelId"])

    table = Table(title="Anthropic foundation models")
    for column in ("Model ID", "Name", "Lifecycle", "Inference types", "Streaming"):
        table.add_column(column, overflow="fold")
    for model in summaries:
        table.add_row(
            model["modelId"],
            model.get("modelName", ""),
            model.get("modelLifecycle", {}).get("status", "UNKNOWN"),
            ", ".join(model.get("inferenceTypesSupported", [])) or "-",
            "yes" if model.get("responseStreamingSupported") else "no",
        )
    console.print(table)
    return [model["modelId"] for model in summaries]


def list_claude_profiles(bedrock: Any) -> None:
    profiles: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {"typeEquals": "SYSTEM_DEFINED", "maxResults": 1000}
    while True:
        resp = bedrock.list_inference_profiles(**kwargs)
        profiles.extend(resp.get("inferenceProfileSummaries", []))
        if not resp.get("nextToken"):
            break
        kwargs["nextToken"] = resp["nextToken"]

    claude = sorted(
        (p for p in profiles if is_claude(p["inferenceProfileId"])),
        key=lambda p: p["inferenceProfileId"],
    )
    table = Table(title="Claude system-defined inference profiles")
    for column in ("Profile ID", "Status", "Regions", "Routes to models"):
        table.add_column(column, overflow="fold")
    for profile in claude:
        arns = [m["modelArn"] for m in profile.get("models", [])]
        regions = sorted({arn.split(":")[3] for arn in arns if arn.count(":") >= 3} - {""})
        models = sorted({arn.split("/")[-1] for arn in arns})
        table.add_row(
            profile["inferenceProfileId"],
            profile.get("status", "UNKNOWN"),
            ", ".join(regions) or "-",
            "\n".join(models) or "-",
        )
    console.print(table)


def check_model_availability(bedrock: Any, model_ids: list[str]) -> None:
    if not hasattr(bedrock, "get_foundation_model_availability"):
        console.print(
            "Installed boto3 lacks get_foundation_model_availability. Upgrade boto3, or check "
            "the Bedrock console 'Model access' page for each model."
        )
        return

    table = Table(title="Account access per model (read-only)")
    for column in ("Model ID", "Agreement", "Authorization", "Entitlement", "Region"):
        table.add_column(column, overflow="fold")
    for model_id in model_ids:
        resp = bedrock.get_foundation_model_availability(modelId=model_id)
        agreement = resp.get("agreementAvailability", {}).get("status", "UNKNOWN")
        table.add_row(
            model_id,
            agreement,
            resp.get("authorizationStatus", "UNKNOWN"),
            resp.get("entitlementAvailability", "UNKNOWN"),
            resp.get("regionAvailability", "UNKNOWN"),
        )
    console.print(table)
    console.print(
        "[dim]Access looks enabled when Agreement is AVAILABLE and Authorization/Entitlement "
        "are AUTHORIZED/AVAILABLE. Enabling access is done in the console, not by this script.[/]"
    )


def _paginate_quotas(sq: Any, operation: str) -> dict[str, dict[str, Any]]:
    quotas: dict[str, dict[str, Any]] = {}
    for page in sq.get_paginator(operation).paginate(ServiceCode="bedrock"):
        for quota in page.get("Quotas", []):
            quotas[quota["QuotaCode"]] = quota
    return quotas


def check_quotas(sq: Any) -> None:
    applied = _paginate_quotas(sq, "list_service_quotas")
    defaults = _paginate_quotas(sq, "list_aws_default_service_quotas")

    rows = []
    for code, quota in applied.items():
        name = quota["QuotaName"]
        lowered = name.lower()
        if not is_claude(name) or "per minute" not in lowered:
            continue
        default = defaults.get(code, {}).get("Value")
        value = quota.get("Value")
        rows.append((name, value, default, quota.get("Adjustable", False), code))

    table = Table(title="Claude/Anthropic Bedrock quotas (tokens & requests per minute)")
    for column in ("Quota", "Applied", "Default", "Adjustable", "Code"):
        table.add_column(column, overflow="fold")
    for name, value, default, adjustable, code in sorted(rows):
        changed = value is not None and default is not None and value != default
        applied_text = f"[bold green]{value:,.0f}[/]" if changed else f"{value:,.0f}"
        table.add_row(
            name,
            applied_text,
            f"{default:,.0f}" if default is not None else "-",
            "yes" if adjustable else "no",
            code,
        )
    if not rows:
        console.print("No Claude/Anthropic per-minute quotas found for service 'bedrock'.")
    else:
        console.print(table)
        console.print("[dim]Green Applied value = differs from default.[/]")


def check_vpc_endpoint(ec2: Any, region: str) -> None:
    service_name = f"com.amazonaws.{region}.bedrock-runtime"
    try:
        resp = ec2.describe_vpc_endpoint_services(ServiceNames=[service_name])
    except ClientError as err:
        if err.response.get("Error", {}).get("Code") == "InvalidServiceName":
            console.print(f"Interface endpoint [bold]{service_name}[/] is NOT available in {region}.")
            return
        raise

    details = resp.get("ServiceDetails", [])
    if not details:
        console.print(f"Interface endpoint [bold]{service_name}[/] is NOT available in {region}.")
        return
    table = Table(title="VPC endpoint service")
    for column in ("Service name", "Type", "Availability zones", "Private DNS"):
        table.add_column(column, overflow="fold")
    for detail in details:
        table.add_row(
            detail["ServiceName"],
            ", ".join(t["ServiceType"] for t in detail.get("ServiceType", [])),
            ", ".join(detail.get("AvailabilityZones", [])),
            "supported" if detail.get("PrivateDnsName") or detail.get("PrivateDnsNames") else "no",
        )
    console.print(table)


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only Bedrock readiness check for Claude.")
    parser.add_argument("--profile", default="default", help="AWS profile (default: default)")
    parser.add_argument("--region", default="us-east-1", help="AWS region (default: us-east-1)")
    args = parser.parse_args()

    try:
        session = boto3.Session(profile_name=args.profile, region_name=args.region)
        identity = session.client("sts").get_caller_identity()
    except BotoCoreError as err:
        console.print(f"[red]Cannot authenticate with profile '{args.profile}'[/]: {err}")
        return 1
    except ClientError as err:
        console.print(f"[red]STS call failed[/]: {err}")
        return 1

    console.print(
        f"Account [bold]{identity['Account']}[/] ({identity['Arn']}) "
        f"profile [bold]{args.profile}[/] region [bold]{args.region}[/]\n"
    )

    bedrock = session.client("bedrock")
    model_ids: list[str] = []

    def models_section() -> None:
        model_ids.extend(list_claude_models(bedrock))

    run_section("1. Claude foundation models", "bedrock:ListFoundationModels", models_section)
    run_section(
        "2. Claude inference profiles",
        "bedrock:ListInferenceProfiles",
        lambda: list_claude_profiles(bedrock),
    )
    run_section(
        "3. Account access per model",
        "bedrock:GetFoundationModelAvailability",
        lambda: check_model_availability(bedrock, model_ids),
    )
    run_section(
        "4. Bedrock service quotas",
        "servicequotas:ListServiceQuotas and servicequotas:ListAWSDefaultServiceQuotas",
        lambda: check_quotas(session.client("service-quotas")),
    )
    run_section(
        "5. Interface VPC endpoint for bedrock-runtime",
        "ec2:DescribeVpcEndpointServices",
        lambda: check_vpc_endpoint(session.client("ec2"), args.region),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
