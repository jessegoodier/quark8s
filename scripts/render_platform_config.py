#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14,<3.15"
# dependencies = ["pyyaml>=6.0.4"]
# ///

"""Render environment-specific hostnames and OIDC config for managed EKS deploys.

Reads Terraform outputs from --tf-dir and overlays any values set in *.local.auto.tfvars
and --vars-file (or $TF_VARS) so tracked manifests under k8s/ and website/ stay generic.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OAUTH2_VALUES = ROOT / "k8s/platform/oauth2-proxy/values.yaml"
BEDROCK_GROUP_SUFFIX = "_profile_bedrock_users"
ADMIN_GROUP_SUFFIX = "_admins"
ENGINEERING_GROUP_SUFFIX = "_profile_engineering"

SUPPORTED_KEYS = {
    "platform_hostname",
    "platform_domain",
    "oidc_issuer_url",
    "oidc_email_domains",
    "oidc_groups_claim",
    "oidc_allowed_groups",
    "enable_bedrock",
}


def strip_comment(line: str) -> str:
    """Strip unquoted # or // comments from an HCL line."""
    in_quotes = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quotes:
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
            continue
        if not in_quotes and (ch == "#" or line[idx : idx + 2] == "//"):
            return line[:idx]
    return line


def parse_hcl_value(raw: str) -> str | bool | list[str] | None:
    text = raw.strip()
    if not text:
        return None
    if text == "true":
        return True
    if text == "false":
        return False
    if text.startswith('"') and text.endswith('"'):
        return json.loads(text)
    if text.startswith("[") and text.endswith("]"):
        # Allow trailing commas inside HCL string lists.
        normalized = re.sub(r",\s*\]$", "]", text)
        parsed = json.loads(normalized)
        if isinstance(parsed, list) and all(isinstance(item, str) for item in parsed):
            return parsed
    return None


def parse_tfvars(text: str) -> dict:
    """Parse string, bool, and string-list assignments for SUPPORTED_KEYS from HCL tfvars."""
    values: dict = {}
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        cleaned = strip_comment(lines[idx]).strip()
        idx += 1
        if not cleaned or "=" not in cleaned:
            continue
        key, rhs = cleaned.split("=", 1)
        key = key.strip()
        rhs = rhs.strip()
        if rhs.startswith("[") and "]" not in rhs:
            parts = [rhs]
            while idx < len(lines):
                part = strip_comment(lines[idx]).strip()
                idx += 1
                parts.append(part)
                if "]" in part:
                    break
            rhs = " ".join(parts)
        if key not in SUPPORTED_KEYS:
            continue
        parsed = parse_hcl_value(rhs)
        if parsed is not None:
            values[key] = parsed
    return values


def terraform_outputs(tf_dir: Path) -> dict:
    proc = subprocess.run(
        ["terraform", f"-chdir={tf_dir}", "output", "-json"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=True,
    )
    raw = json.loads(proc.stdout or "{}")
    return {k: v["value"] for k, v in raw.items() if k in SUPPORTED_KEYS and v.get("value") is not None}


def resolve_config(tf_dir: Path, vars_file: str | None) -> dict:
    cfg = terraform_outputs(tf_dir)
    if tf_dir.is_dir():
        for path in sorted(tf_dir.glob("*.local.auto.tfvars")):
            cfg.update(parse_tfvars(path.read_text()))
    explicit = vars_file if vars_file is not None else os.environ.get("TF_VARS", "")
    if explicit:
        path = Path(explicit)
        if not path.is_file():
            raise SystemExit(f"tfvars file not found: {path}")
        cfg.update(parse_tfvars(path.read_text()))
    return cfg


def quoted(value: str) -> str:
    if not isinstance(value, str) or not value or '"' in value or "\n" in value:
        raise SystemExit(f"oauth2-proxy setting must be one line without quotes: {value!r}")
    return f'"{value}"'


def assign(text: str, key: str, rendered: str) -> str:
    updated, count = re.subn(rf"(?m)^{re.escape(key)} = .*$", f"{key} = {rendered}", text, count=1)
    if count != 1:
        raise SystemExit(f"oauth2-proxy config has no {key} setting")
    return updated


def render_oauth2_proxy(values_doc: dict, cfg: dict) -> dict:
    doc = yaml.safe_load(yaml.safe_dump(values_doc))
    config_file = doc["config"]["configFile"]

    if host := cfg.get("platform_hostname"):
        config_file = assign(config_file, "redirect_url", quoted(f"https://{host}/oauth2/callback"))
        doc.setdefault("gatewayApi", {})["hostnames"] = [host]
    if issuer := cfg.get("oidc_issuer_url"):
        config_file = assign(config_file, "oidc_issuer_url", quoted(issuer))
    if domains := cfg.get("oidc_email_domains"):
        config_file = assign(
            config_file,
            "email_domains",
            "[ " + ", ".join(quoted(domain) for domain in domains) + " ]",
        )
    if claim := cfg.get("oidc_groups_claim"):
        config_file = assign(config_file, "oidc_groups_claim", quoted(claim))

    groups = cfg.get("oidc_allowed_groups")
    if groups is not None:
        if cfg.get("enable_bedrock") is False:
            filtered = [g for g in groups if not g.endswith(BEDROCK_GROUP_SUFFIX)]
            if filtered:
                groups = filtered
        config_file = assign(
            config_file,
            "allowed_groups",
            "[ " + ", ".join(quoted(group) for group in groups) + " ]",
        )

    doc["config"]["configFile"] = config_file
    return doc


def render_gateway(docs: list[dict], cfg: dict) -> list[dict]:
    rendered = []
    for doc in docs:
        if doc is None:
            continue
        if doc.get("kind") == "Deployment" and doc.get("metadata", {}).get("name") == "workspace-gateway":
            containers = doc["spec"]["template"]["spec"]["containers"]
            gateway = next(c for c in containers if c.get("name") == "gateway")
            overrides: dict[str, str | None] = {}
            if host := cfg.get("platform_hostname"):
                overrides["PUBLIC_URL"] = f"https://{host}"
            if issuer := cfg.get("oidc_issuer_url"):
                overrides["OIDC_ISSUER_URL"] = issuer
            if claim := cfg.get("oidc_groups_claim"):
                overrides["OIDC_GROUPS_CLAIM"] = claim
            if groups := cfg.get("oidc_allowed_groups"):
                if admin_groups := [g for g in groups if g.endswith(ADMIN_GROUP_SUFFIX)]:
                    overrides["ADMIN_GROUPS"] = ",".join(admin_groups)
                    prefix = admin_groups[0].removesuffix(ADMIN_GROUP_SUFFIX)
                    overrides["MULTI_WORKSPACE_GROUPS"] = f"{prefix}_multi_workspaces"
                if eng_groups := [g for g in groups if g.endswith(ENGINEERING_GROUP_SUFFIX)]:
                    overrides["PERSONA_GROUPS"] = ",".join(f"{g}=engineering" for g in eng_groups)
                if bedrock_groups := [g for g in groups if g.endswith(BEDROCK_GROUP_SUFFIX)]:
                    overrides["BEDROCK_GROUPS"] = ",".join(bedrock_groups)
            if cfg.get("enable_bedrock") is False:
                overrides["BEDROCK_GROUPS"] = None
                overrides["LEDGER_TABLE"] = None
                overrides["REALTIME_TABLE"] = None

            env = []
            seen = set()
            for entry in gateway.get("env", []):
                name = entry["name"]
                if name in overrides:
                    seen.add(name)
                    if overrides[name] is not None:
                        env.append({"name": name, "value": overrides[name]})
                else:
                    env.append(entry)
            for name, value in overrides.items():
                if name not in seen and value is not None:
                    env.append({"name": name, "value": value})
            gateway["env"] = env
        rendered.append(doc)
    return rendered


def render_website(docs: list[dict], cfg: dict) -> list[dict]:
    domain = cfg.get("platform_domain")
    rendered = []
    for doc in docs:
        if doc is None:
            continue
        if domain and doc.get("kind") == "HTTPRoute" and doc.get("metadata", {}).get("name") == "website":
            doc.setdefault("spec", {})["hostnames"] = [domain]
        rendered.append(doc)
    return rendered


def selftest() -> None:
    parsed = parse_tfvars(
        """
        # comment
        platform_domain   = "corp.example.org"
        platform_hostname = "ws.corp.example.org" // inline comment
        enable_bedrock    = false
        oidc_issuer_url   = "https://sso.corp.example.org/oidc/endpoint/default"
        oidc_email_domains = ["corp.example.org"]
        oidc_groups_claim  = "corpGroups"
        oidc_allowed_groups = [
          "acme_admins",
          "acme_users", # comment inside list
          "acme_profile_bedrock_users",
          "acme_profile_engineering",
        ]
        """
    )
    assert parsed["platform_domain"] == "corp.example.org"
    assert parsed["platform_hostname"] == "ws.corp.example.org"
    assert parsed["enable_bedrock"] is False
    assert parsed["oidc_email_domains"] == ["corp.example.org"]
    assert len(parsed["oidc_allowed_groups"]) == 4

    oauth2_base = yaml.safe_load(DEFAULT_OAUTH2_VALUES.read_text())
    oauth2_out = render_oauth2_proxy(oauth2_base, parsed)
    assert oauth2_out["gatewayApi"]["hostnames"] == ["ws.corp.example.org"]
    cfg_text = oauth2_out["config"]["configFile"]
    assert 'redirect_url = "https://ws.corp.example.org/oauth2/callback"' in cfg_text
    assert 'oidc_issuer_url = "https://sso.corp.example.org/oidc/endpoint/default"' in cfg_text
    assert 'email_domains = [ "corp.example.org" ]' in cfg_text
    assert 'oidc_groups_claim = "corpGroups"' in cfg_text
    assert 'allowed_groups = [ "acme_admins", "acme_users", "acme_profile_engineering" ]' in cfg_text

    oauth2_br = render_oauth2_proxy(oauth2_base, {**parsed, "enable_bedrock": True})
    assert (
        'allowed_groups = [ "acme_admins", "acme_users", "acme_profile_bedrock_users", "acme_profile_engineering" ]'
        in oauth2_br["config"]["configFile"]
    )

    gw_docs = [
        {
            "kind": "Deployment",
            "metadata": {"name": "workspace-gateway"},
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "gateway",
                                "env": [
                                    {
                                        "name": "OIDC_ISSUER_URL",
                                        "value": "https://idp.example.com/oidc/endpoint/default",
                                    },
                                    {"name": "OIDC_GROUPS_CLAIM", "value": "group_claims"},
                                    {"name": "PUBLIC_URL", "value": "https://ws.quark8s.example.com"},
                                    {
                                        "name": "PERSONA_GROUPS",
                                        "value": "quark8s_profile_engineering=engineering",
                                    },
                                    {"name": "ADMIN_GROUPS", "value": "quark8s_admins"},
                                    {"name": "MULTI_WORKSPACE_GROUPS", "value": "quark8s_multi_workspaces"},
                                    {"name": "BEDROCK_GROUPS", "value": "quark8s_profile_bedrock_users"},
                                    {"name": "LEDGER_TABLE", "value": "eks-quark8s-1-ledger"},
                                    {"name": "REALTIME_TABLE", "value": "eks-quark8s-1-realtime"},
                                ],
                            }
                        ]
                    }
                }
            },
        }
    ]
    gw_out = render_gateway(gw_docs, parsed)
    env_map = {e["name"]: e["value"] for e in gw_out[0]["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env_map["PUBLIC_URL"] == "https://ws.corp.example.org"
    assert env_map["OIDC_ISSUER_URL"] == "https://sso.corp.example.org/oidc/endpoint/default"
    assert env_map["OIDC_GROUPS_CLAIM"] == "corpGroups"
    assert env_map["ADMIN_GROUPS"] == "acme_admins"
    assert env_map["PERSONA_GROUPS"] == "acme_profile_engineering=engineering"
    assert env_map["MULTI_WORKSPACE_GROUPS"] == "acme_multi_workspaces"
    assert "BEDROCK_GROUPS" not in env_map
    assert "LEDGER_TABLE" not in env_map
    assert "REALTIME_TABLE" not in env_map

    web_docs = [
        {
            "kind": "HTTPRoute",
            "metadata": {"name": "website"},
            "spec": {"hostnames": ["quark8s.example.com"]},
        }
    ]
    web_out = render_website(web_docs, parsed)
    assert web_out[0]["spec"]["hostnames"] == ["corp.example.org"]
    print("render_platform_config selftest ok")


class BlockDumper(yaml.SafeDumper):
    pass


def _represent_str(dumper: yaml.SafeDumper, data: str):
    if "\n" in data:
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


BlockDumper.add_representer(str, _represent_str)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("oauth2-proxy", "gateway", "website"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--tf-dir", required=True)
        cmd.add_argument("--vars-file", default=None)
        if name == "oauth2-proxy":
            cmd.add_argument("--values", default=str(DEFAULT_OAUTH2_VALUES))
    sub.add_parser("selftest")

    args = parser.parse_args()
    if args.command == "selftest":
        selftest()
        return

    cfg = resolve_config(Path(args.tf_dir), args.vars_file)
    if args.command == "oauth2-proxy":
        base = yaml.safe_load(Path(args.values).read_text())
        yaml.dump(render_oauth2_proxy(base, cfg), sys.stdout, Dumper=BlockDumper, sort_keys=False, width=4096)
    elif args.command == "gateway":
        docs = list(yaml.safe_load_all(sys.stdin.read()))
        yaml.dump_all(render_gateway(docs, cfg), sys.stdout, Dumper=BlockDumper, sort_keys=False, width=4096)
    elif args.command == "website":
        docs = list(yaml.safe_load_all(sys.stdin.read()))
        yaml.dump_all(render_website(docs, cfg), sys.stdout, Dumper=BlockDumper, sort_keys=False, width=4096)


if __name__ == "__main__":
    main()
