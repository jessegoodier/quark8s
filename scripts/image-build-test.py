#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14,<3.15"
# dependencies = [
#     "rich>=15.0.0",
# ]
# ///

"""Build the workspace images as workspace/base:<IMAGE_VERSION> and workspace/sre:<IMAGE_VERSION> and smoke-test them.

Both are targets of images/base/Containerfile: base (Claude Code, Codex and Kiro) and
sre (base + Pi and the cloud CLIs). The tag and pinned versions come from its ARGs (bump them with
scripts/image-bump-versions.py). Quark is whatever QUARK_REF points at when the image is built.

Checks, per image:
  1. Tool versions: quarkd, claude, codex, kiro-cli (plus Bob, and Pi in SRE) report exactly the pinned versions; node, uv,
     ruff, gh, just, mise, chrome (headless), VSCodium and chrome-devtools-mcp all run. kiro-cli on PATH is the Kiro
     API key wrapper in front of /usr/local/libexec/kiro-cli/kiro-cli.
     Good Branch Manager is bundled. The cloud CLIs and Pi are absent in base.
  2. /versions.txt: lists the image version, the image's installed agents at the pinned versions, and quarkd with
     its commit. It is printed as a markdown table and appended to $GITHUB_STEP_SUMMARY when that is set.
  3. Entrypoint: the container starts as uid 1000 and quarkd's hosted listener answers on :8080 (GET / is HTML with
     name="quark-hosted", GET /v1/health is 200 JSON, a cross-origin request gets 403, and the loopback-only
     /v1/internal/activity is not served there: 404). /opt/quark/COMMIT records a full SHA and QUARK_REF. The :8081 helper
     answers /activity from quarkd's idle probe (busy/waiting booleans, lastActivity/nextScheduled integers) and no
     longer has /pairing-token (404). SIGTERM leaves the container and quarkd running and shows on /eviction (eviction
     suspend), ~/.claude.json has the Chrome DevTools MCP server and Kiro is seeded. Both images seed Bob. SRE also seeds Pi.
     Telemetry: kiro-cli reports telemetry.enabled false, Bob's policy and seeded settings say telemetry off, and
     codex doctor shows /etc/codex/config.toml's update check off.
     T3: `t3 policy check` reports every managed limit, `WORKSPACE_UI=t3` starts t3 serve on loopback :8083, /activity reads T3's state
     database (its internal schema, checked on every T3 bump), and T3 has Kiro and Bob seeded as providers.
     Paperclip: `WORKSPACE_UI=paperclip` starts Paperclip on loopback :8084 with embedded PostgreSQL, answers /quark8s/ready,
     and /activity reads scheduled routine deadlines from its database.
  4. workspace-motd prints the login banner without errors (no host label: it falls back to $USER).

Builds for linux/amd64 by default (EKS; slow under emulation on arm64 Macs). --platform linux/arm64 builds the image
for local kind clusters on arm64 Macs (natively there and on arm64 CI runners). Pushing is not done here.

Examples:
  ./scripts/image-build-test.py
  ./scripts/image-build-test.py --target sre   # one image only
  ./scripts/image-build-test.py --no-build        # test already built tags
  ./scripts/image-build-test.py --platform linux/arm64 --target base
"""

import argparse
import json
import os
import platform
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from rich.console import Console

ROOT = Path(__file__).resolve().parent.parent
CONTAINERFILE = ROOT / "images/base/Containerfile"
PLATFORMS = ("linux/amd64", "linux/arm64")
PLATFORM = PLATFORMS[0]  # main() sets it from --platform
# Outside Substrate the trust bundle file does not exist; point TLS clients at the image's system roots.
CA = "/etc/ssl/certs/ca-certificates.crt"
TLS_ENV = [
    f"-e{k}={CA}"
    for k in (
        "SSL_CERT_FILE",
        "NODE_EXTRA_CA_CERTS",
        "GIT_SSL_CAINFO",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "AWS_CA_BUNDLE",
    )
]
TARGETS = ("base", "sre")
SRE_VERSIONS_SCRIPT = """
echo "pi=$(pi --version)"
echo "aws=$(aws --version)"
echo "gcloud=$(gcloud --version | head -1)"
echo "az=$(az version --query '"azure-cli"' -o tsv)"
"""
VERSIONS_SCRIPT = """
echo "bob=$(bob --version)"
echo "quarkd=$(quarkd --version)"
echo "claude=$(claude --version)"
echo "codex=$(codex --version)"
echo "kiro=$(kiro-cli --version)"
echo "node=$(node --version)"
echo "uv=$(uv --version)"
echo "ruff=$(ruff --version)"
echo "gh=$(timeout 60 gh --version | head -1)"  # hangs at times under amd64 emulation
echo "just=$(just --version)"
echo "mise=$(mise --version)"
echo "go=$(go version)"
echo "rustc=$(rustc --version)"
echo "kubectl=$(kubectl version --client | head -1)"
echo "helm=$(helm version --short)"
echo "terraform=$(terraform version | head -1)"
echo "python3=$(python3 --version)"
echo "java=$(java -version 2>&1 | head -1)"
echo "chrome=$(chrome --headless --no-sandbox --disable-dev-shm-usage --user-data-dir=/tmp/chrome-smoke --version)"
echo "chrome-devtools-mcp=$(chrome-devtools-mcp --version)"
"""

console = Console()
failures: list[str] = []


def check(ok: bool, name: str, detail: str = "") -> None:
    console.print(
        f"{'[green]PASS' if ok else '[red]FAIL'}[/] {name}" + (f"  [dim]{detail}[/]" if detail else "")
    )
    if not ok:
        failures.append(name)


def pinned() -> dict[str, str]:
    text = CONTAINERFILE.read_text()
    out = {}
    for arg in (
        "IMAGE_VERSION",
        "CLAUDE_CODE_VERSION",
        "QUARK_REF",
        "QUARK_REPO",
        "BOB_VERSION",
        "KIRO_VERSION",
        "CODEX_VERSION",
        "PI_VERSION",
        "VSCODIUM_VERSION",
        "PAPERCLIP_VERSION",
        "GOOD_BRANCH_MANAGER_VERSION",
    ):
        m = re.search(rf"^ARG {arg}=(\S+)$", text, re.MULTILINE)
        if not m:
            sys.exit(f"ARG {arg} not found in {CONTAINERFILE}")
        out[arg] = m[1]
    return out


def emulated() -> bool:
    """The image's architecture differs from this host's, so it runs under QEMU."""
    host = {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}.get(
        platform.machine().lower()
    )
    return PLATFORM != f"linux/{host}"


def docker(*args: str, capture: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], check=False, capture_output=capture, text=True)


def http(
    url: str, data: bytes | None = None, timeout: int = 10, headers: dict[str, str] | None = None
) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(
            urllib.request.Request(url, data=data, headers=headers or {}), timeout=timeout
        ) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


# The vendored npm packages patched in the image (images/base/scripts/patch-npm-package.sh), exercised the way their
# bundles use them, offline: npm packs and installs a tarball (tar.c and tar.x via pacote); VSCodium's own node runs
# tar.x (agent host), undici fetch with an Agent over a unix socket (extension host), ws and shell-quote.
VENDORED_NPM_SCRIPT = r"""
set -e
cd "$(mktemp -d)"
mkdir pkg && printf '{"name":"smoke","version":"1.0.0"}' > pkg/package.json
(cd pkg && npm pack --silent >/dev/null)
mkdir app && cd app && printf '{"name":"app","version":"1.0.0"}' > package.json
npm install --offline --no-audit --no-fund ../pkg/smoke-1.0.0.tgz >/dev/null
test -f node_modules/smoke/package.json && echo npm-ok
cd /opt/vscodium && ./node --input-type=module -e '
import fs from "fs"; import http from "http"; import os from "os"; import path from "path"; import { execSync } from "child_process";
import * as tar from "tar"; import { fetch, Agent } from "undici"; import { WebSocketServer } from "ws"; import sq from "shell-quote";
const d = fs.mkdtempSync(path.join(os.tmpdir(), "vsc-"));
fs.writeFileSync(path.join(d, "a.txt"), "hi"); execSync(`tar czf ${d}/a.tgz -C ${d} a.txt`); fs.mkdirSync(`${d}/out`);
await tar.x({ file: `${d}/a.tgz`, cwd: `${d}/out` });
if (fs.readFileSync(`${d}/out/a.txt`, "utf8") !== "hi") throw new Error("tar.x");
const sock = `${d}/s.sock`; const srv = http.createServer((q, r) => r.end("pong")).listen(sock);
await new Promise(r => srv.on("listening", r));
const body = await (await fetch("http://localhost/", { dispatcher: new Agent({ socketPath: sock }) })).text();
srv.close(); if (body !== "pong") throw new Error("undici");
new WebSocketServer({ noServer: true }).close();
if (sq.parse("a \"b c\"").length !== 2) throw new Error("shell-quote");
console.log("vscodium-ok");'
"""


def test_vendored_npm(image: str) -> None:
    r = docker(
        "run", "--rm", "--network=none", *TLS_ENV, "--entrypoint", "bash", image, "-c", VENDORED_NPM_SCRIPT
    )
    out = r.stdout.split()
    check("npm-ok" in out, "npm packs and installs with its patched tar", r.stderr.strip()[-500:])
    check(
        "vscodium-ok" in out, "VSCodium's patched tar, undici, ws, shell-quote work", r.stderr.strip()[-500:]
    )


def test_versions(image: str, v: dict[str, str], sre: bool) -> None:
    r = docker(
        "run",
        "--rm",
        f"--platform={PLATFORM}",
        *TLS_ENV,
        "--entrypoint",
        "bash",
        image,
        "-ec",
        VERSIONS_SCRIPT + (SRE_VERSIONS_SCRIPT if sre else ""),
    )
    if r.returncode != 0:
        check(False, "tool versions", r.stderr.strip()[-500:])
        return
    got = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
    for name, value in got.items():
        if value.strip():
            console.print(f"     {name}: {value}")
        elif emulated():
            # Go binaries (gh) can crash in the GC under amd64 emulation; real amd64 nodes are the authority.
            console.print(
                f"[yellow]WARN[/] {name} produced no output  [dim]emulated {PLATFORM}; verify on a native node[/]"
            )
        else:
            check(False, f"{name} runs")
    r = docker("run", "--rm", f"--platform={PLATFORM}", "--entrypoint", "cat", image, "/opt/quark/COMMIT")
    fields = r.stdout.split()
    check(
        r.returncode == 0
        and len(fields) == 3
        and re.fullmatch(r"[0-9a-f]{40}", fields[0]) is not None
        and fields[1] == v["QUARK_REF"]
        and fields[2] == v["QUARK_REPO"],
        f"Quark installed from {v['QUARK_REPO']} at {v['QUARK_REF']}",
        r.stdout.strip() or r.stderr.strip()[-300:],
    )
    check(
        v["CLAUDE_CODE_VERSION"] in got.get("claude", ""),
        f"claude is {v['CLAUDE_CODE_VERSION']}",
    )
    check(v["CODEX_VERSION"] in got.get("codex", ""), f"codex is {v['CODEX_VERSION']}")
    check(v["KIRO_VERSION"] in got.get("kiro", ""), f"kiro-cli is {v['KIRO_VERSION']}")
    r = docker(
        "run", "--rm", f"--platform={PLATFORM}", "--entrypoint", "bash", image, "-c",
        "grep -q 'kiro-cli wrapper' \"$(command -v kiro-cli)\" && test -x /usr/local/libexec/kiro-cli/kiro-cli",
    )  # fmt: skip
    check(r.returncode == 0, "kiro-cli on PATH is the API key wrapper", r.stderr.strip()[-300:])
    r = docker(
        "run", "--rm", f"--platform={PLATFORM}", "--entrypoint", "bash", image, "-c",
        "grep -q 'claude wrapper' \"$(command -v claude)\" && test -x /usr/local/libexec/claude/claude"
        " && grep -q 'codex wrapper' \"$(command -v codex)\" && test -x /usr/local/libexec/codex/codex",
    )  # fmt: skip
    check(r.returncode == 0, "claude and codex on PATH are the API key wrappers", r.stderr.strip()[-300:])
    check(v["BOB_VERSION"] in got.get("bob", ""), f"bob is {v['BOB_VERSION']}")
    if sre:
        check(v["PI_VERSION"] == got.get("pi", "").strip(), f"pi is {v['PI_VERSION']}")
    else:
        r = docker(
            "run", "--rm", f"--platform={PLATFORM}", "--entrypoint", "bash", image,
            "-c", "command -v pi aws gcloud az",
        )  # fmt: skip
        check(r.stdout.strip() == "", "base omits Pi and the cloud CLIs", r.stdout.strip())
    check(
        got.get("chrome", "").startswith("Google Chrome for Testing"),
        "chrome runs headless",
    )


# /versions.txt name -> pinned ARG. SRE also includes Pi.
BASE_TOOLS = {
    "@anthropic-ai/claude-code": "CLAUDE_CODE_VERSION",
    "@openai/codex": "CODEX_VERSION",
    "vscodium": "VSCODIUM_VERSION",
    "paperclip": "PAPERCLIP_VERSION",
    "kiro-cli": "KIRO_VERSION",
    "@ibm/bob": "BOB_VERSION",
}
SRE_TOOLS = {
    "@earendil-works/pi-coding-agent": "PI_VERSION",
}


def test_versions_file(image: str, v: dict[str, str], sre: bool) -> None:
    r = docker(
        "run",
        "--rm",
        f"--platform={PLATFORM}",
        "--entrypoint",
        "cat",
        image,
        "/versions.txt",
    )
    if r.returncode != 0:
        check(False, "/versions.txt exists", r.stderr.strip()[-300:])
        return
    rows = [line.split(" ", 1) for line in r.stdout.splitlines() if " " in line]
    got = dict(rows)
    check(
        got.get("image") == v["IMAGE_VERSION"],
        f"/versions.txt image is {v['IMAGE_VERSION']}",
    )
    for pkg, arg in (BASE_TOOLS | SRE_TOOLS if sre else BASE_TOOLS).items():
        check(
            got.get(pkg) == v[arg],
            f"/versions.txt {pkg} is {v[arg]}",
            got.get(pkg, "missing"),
        )
    if not sre:
        check(not got.keys() & SRE_TOOLS.keys(), "/versions.txt omits Pi")
    table = "| tool | version |\n| :-- | :-- |\n" + "".join(f"| `{n}` | {ver} |\n" for n, ver in rows)
    console.print(table, markup=False)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as f:
            f.write(f"### {image}\n\n{table}\n")


def test_motd(image: str) -> None:
    # Strict mode (set -u) in the banner: an unset variable kills it on every new terminal.
    r = docker(
        "run",
        "--rm",
        f"--platform={PLATFORM}",
        "--entrypoint",
        "/usr/local/bin/workspace-motd",
        image,
    )
    check(
        r.returncode == 0 and "Welcome to your quark8s workspace, dev" in r.stdout,
        "workspace-motd prints the banner",
        r.stderr.strip()[-300:],
    )


def test_telemetry_off(cid: str) -> None:
    # Each tool ignores a setting it doesn't recognise, so check what it reports, not just that the file is there.
    kiro = docker("exec", cid, "kiro-cli", "settings", "telemetry.enabled").stdout
    check(kiro.startswith("false"), "kiro-cli telemetry.enabled is false", kiro.strip())
    bob = docker(
        "exec", cid, "jq", "-rs", "[.[0].EnableTelemetry, .[1].telemetry.enabled] | @tsv",
        "/etc/bob/policy.json", "/home/dev/.bob/settings/settings.json",
    ).stdout  # fmt: skip
    check(
        bob.split() == ["false", "false"],
        "bob telemetry off in policy and seeded settings",
        bob.strip(),
    )
    # T3 prints the limits it enforces; a limit it doesn't know fails `t3 policy check` (and the build) instead.
    r = docker("exec", cid, "t3", "policy", "check", "/etc/t3code/policy.json")
    limits = {}
    if r.returncode == 0 and "{" in r.stdout:
        limits, _ = json.JSONDecoder().raw_decode(r.stdout[r.stdout.index("{") :])
    want = {
        "telemetry": False,
        "connect": False,
        "clients": ["local-browser", "remote"],
        "previewTunnel": False,
        "worktreeLayoutCommands": False,
        "webhookTasks": False,
        "browserCookieImport": False,
    }
    check(
        all(limits.get(k) == v for k, v in want.items())
        and limits.get("updates", {}).get("mode") == "off"
        and "enableProviderUpdateChecks = false (locked)" in r.stdout,
        "t3 policy enforces telemetry, Connect, pairing, preview tunnel and update limits",
        (r.stdout + r.stderr).strip()[-400:],
    )
    check(
        docker("exec", cid, "curl", "-s", "http://127.0.0.1:8083/").returncode != 0, "Quark runs without T3"
    )
    t3cfg = docker("exec", cid, "cat", "/home/dev/.t3/userdata/settings.json").stdout
    try:
        on = {k: v.get("enabled") for k, v in json.loads(t3cfg or "{}").get("providerInstances", {}).items()}
    except json.JSONDecodeError, AttributeError:
        on = {}
    check(on.get("kiro") is True and on.get("bob") is True, "T3 has Kiro and Bob enabled", t3cfg[:300])


def test_paperclip(image: str) -> None:
    r = docker("run", "-d", f"--platform={PLATFORM}", *TLS_ENV, "-e", "WORKSPACE_UI=paperclip", image)
    if r.returncode:
        check(False, "Paperclip starts", r.stderr.strip())
        return
    cid = r.stdout.strip()
    try:
        deadline = time.monotonic() + 180
        url = "http://127.0.0.1:8080"
        while time.monotonic() < deadline:
            health = docker("exec", cid, "curl", "-fsS", "-H", "Host: workspace.example", url + "/api/health")
            if (
                '"status":"ok"' in health.stdout
                and docker("exec", cid, "curl", "-fsS", url + "/quark8s/ready").returncode == 0
            ):
                break
            time.sleep(2)
        else:
            logs = docker("logs", "--tail", "20", cid)
            check(False, "Paperclip starts", (logs.stdout + logs.stderr)[-400:])
            return
        check("local_trusted" in health.stdout, "Paperclip serves the private board through workspace-web")
        check("html" in docker("exec", cid, "curl", "-fsS", url).stdout, "Paperclip includes its UI")
        check(
            docker("exec", cid, "printenv", "PAPERCLIP_TELEMETRY_DISABLED").stdout.strip() == "1",
            "Paperclip telemetry disabled",
        )
        acp_check = docker(
            "exec",
            cid,
            "node",
            "--input-type=module",
            "-e",
            'import { buildClaudeAcpConfig } from "/opt/paperclip/node_modules/@paperclipai/adapter-claude-local/dist/server/acp.js";'
            'const c = buildClaudeAcpConfig({ model: "claude-opus-5-5" }, { CLAUDE_CODE_EXECUTABLE: "/usr/local/bin/claude" });'
            'if (c.env?.CLAUDE_CODE_EXECUTABLE !== "/usr/local/bin/claude") process.exit(1);',
        )
        check(
            acp_check.returncode == 0,
            "Paperclip ACP inherits CLAUDE_CODE_EXECUTABLE",
            acp_check.stderr.strip(),
        )
        for port in (8082, 8083):
            check(
                docker("exec", cid, "curl", "-s", f"http://127.0.0.1:{port}/").returncode != 0,
                f"Paperclip runs without a listener on {port}",
            )

        # Create a real scheduled routine through the board API in this disposable container.
        # The agent never calls a model. Exercises same-origin proxying and the pinned DB schema.
        fixture = """
async function post(path, data) {
  const res = await fetch("http://127.0.0.1:8080/api/" + path, {
    method: "POST", headers: {"Content-Type":"application/json", Origin:"http://127.0.0.1:8080"},
    body: JSON.stringify(data)
  });
  if (!res.ok) throw Error(path + ": " + res.status + " " + await res.text());
  return res.json();
}
const company = await post("companies", {name:"Schedule test"});
const base = "companies/" + company.id;
const agent = await post(base + "/agents", {
  name:"Test", role:"ceo", adapterType:"process", adapterConfig:{command:"/bin/true"},
  runtimeConfig:{heartbeat:{enabled:false}}
});
const routine = await post(base + "/routines", {title:"Wake test", assigneeAgentId:agent.id});
const hour = (new Date().getUTCHours() + 2) % 24;
const result = await post("routines/" + routine.id + "/triggers", {
  kind:"schedule", cronExpression:"0 " + hour + " * * *", timezone:"UTC"
});
console.log(Date.parse(result.trigger.nextRunAt) / 1000);
"""
        r = docker("exec", cid, "node", "--input-type=module", "-e", fixture)
        act = docker("exec", cid, "curl", "-fsS", "http://127.0.0.1:8081/activity")
        try:
            state = json.loads(act.stdout)
            ok = state["busy"] is False and state["nextScheduled"] == int(r.stdout) > time.time()
        except ValueError, TypeError, KeyError:
            ok = False
        check(ok, "Paperclip routine sets the wake deadline", (r.stderr + act.stdout + act.stderr)[-400:])
    finally:
        docker("rm", "-f", cid)


def test_t3(image: str) -> None:
    r = docker("run", "-d", f"--platform={PLATFORM}", *TLS_ENV, "-e", "WORKSPACE_UI=t3", image)
    if r.returncode:
        check(False, "T3 starts", r.stderr.strip())
        return
    cid = r.stdout.strip()
    try:
        check_t3(cid)
    finally:
        docker("rm", "-f", cid)


def check_t3(cid: str) -> None:
    # t3 serve answers 503 while it migrates its database on first start.
    deadline, t3 = time.monotonic() + 60, ""
    while '"policy"' not in t3 and time.monotonic() < deadline:
        t3 = docker("exec", cid, "curl", "-fsS", "http://127.0.0.1:8080/api/auth/session").stdout
        if '"policy"' not in t3:
            time.sleep(2)
    check(
        '"policy":"loopback-browser"' in t3,
        "t3 serve answers through workspace-web as a loopback-browser server",
        t3[:300],
    )
    # The gateway's idle suspend reads T3's internal schema through /activity; a T3 bump that changes it fails here.
    # T3 has created its state database by now (it answers only after its migrations).
    act = docker("exec", cid, "curl", "-fsS", "http://127.0.0.1:8081/activity")
    try:
        got = json.loads(act.stdout)
        ok = act.returncode == 0 and {"busy", "waiting", "lastActivity", "nextScheduled"} <= got.keys()
    except json.JSONDecodeError:
        ok = False
    check(ok, "/activity on :8081 reads T3's state database", (act.stdout + act.stderr).strip()[-300:])
    check(
        docker("exec", cid, "curl", "-s", "http://127.0.0.1:8082/").returncode != 0, "T3 runs without Quark"
    )


def test_entrypoint(image: str, timeout: int, sre: bool, versions: dict[str, str]) -> None:
    r = docker(
        "run",
        "-d",
        f"--platform={PLATFORM}",
        *TLS_ENV,
        "-p127.0.0.1::8080",
        "-p127.0.0.1::8081",
        image,
    )
    if r.returncode != 0:
        check(False, "container starts", r.stderr.strip())
        return
    cid = r.stdout.strip()
    try:
        ports = {p: docker("port", cid, p).stdout.split()[0] for p in ("8080", "8081")}
        check(docker("exec", cid, "id", "-u").stdout.strip() == "1000", "runs as uid 1000")

        # quarkd may answer 503 for a few seconds while it starts, so wait for a 200.
        deadline, status, body = time.monotonic() + timeout, None, ""
        while time.monotonic() < deadline and status != 200:
            if docker("inspect", "-f", "{{.State.Running}}", cid).stdout.strip() != "true":
                break
            try:
                status, body = http(f"http://{ports['8080']}/")
            except urllib.error.URLError, ConnectionError, TimeoutError:
                pass
            if status != 200:
                time.sleep(2)
        check(
            status == 200 and 'name="quark-hosted"' in body,
            "quarkd hosted listener serves the web app on :8080",
            f"HTTP {status}",
        )
        code, body = http(f"http://{ports['8080']}/v1/health")
        try:
            ok = code == 200 and isinstance(json.loads(body), dict)
        except json.JSONDecodeError:
            ok = False
        check(ok, "GET /v1/health on :8080 is 200 JSON", f"HTTP {code} {body[:200]}")
        # quarkd refuses requests whose Origin is not allowed (a page on another site must not drive the workspace).
        code, _ = http(
            f"http://{ports['8080']}/v1/health",
            headers={"Host": "localhost:8080", "Origin": "https://evil.example"},
        )
        check(code == 403, "cross-origin request to :8080 is 403", f"HTTP {code}")
        # The idle probe is loopback-only (127.0.0.1:7380); the hosted listener must not serve it.
        code, _ = http(f"http://{ports['8080']}/v1/internal/activity")
        check(code == 404, "/v1/internal/activity is not served on :8080", f"HTTP {code}")

        # VSCodium starts alongside Quark and may need its own startup window.
        editor = f"http://{ports['8080']}/code/?folder=%2Fhome%2Fdev"
        deadline = time.monotonic() + timeout
        while True:
            code, body = http(editor)
            if code == 200 or time.monotonic() >= deadline:
                break
            time.sleep(1)
        check(code == 200 and "vscode-workbench-web-configuration" in body, "VSCodium Web serves /code/")
        code, _ = http(editor, headers={"Origin": "https://other.example"})
        check(code == 403, "VSCodium rejects cross-origin requests", f"HTTP {code}")
        r = docker(
            "exec", cid, "jq", "-r", '.publisher + "." + .name + "@" + .version',
            "/opt/vscodium/extensions/good-branch-manager/package.json",
        )  # fmt: skip
        check(
            r.returncode == 0
            and r.stdout.strip()
            == f"JesseGoodier.good-branch-manager@{versions['GOOD_BRANCH_MANAGER_VERSION']}",
            "Good Branch Manager is bundled",
            r.stdout.strip(),
        )
        args = docker("exec", cid, "ps", "-eww", "-o", "args=").stdout
        check(
            any("server-main.js" in line and "--telemetry-level off" in line for line in args.splitlines()),
            "VSCodium server telemetry is off",
        )

        # The gateway's idle suspend reads quarkd's probe through this; any probe failure must be a 5xx there.
        code, body = http(f"http://{ports['8081']}/activity")
        try:
            a = json.loads(body)
            ok = code == 200 and set(a) == {"busy", "waiting", "lastActivity", "nextScheduled"}
            ok = ok and isinstance(a["busy"], bool) and isinstance(a["waiting"], bool)
            ok = ok and all(type(a[k]) is int for k in ("lastActivity", "nextScheduled"))
        except json.JSONDecodeError, TypeError, KeyError:
            ok = False
        check(
            ok,
            "activity endpoint maps quarkd's idle probe on :8081",
            f"HTTP {code} {body[:200]}",
        )
        code, _ = http(f"http://{ports['8081']}/pairing-token", data=b"")
        check(code == 404, "no pairing endpoint on :8081", f"HTTP {code}")

        # Eviction: PID1 must survive SIGTERM (an exited actor can't be suspended) and report it to the gateway.
        code, body = http(f"http://{ports['8081']}/eviction")
        check(
            code == 200 and body.strip() == '{"sigterm": 0}',
            "eviction endpoint reports no SIGTERM yet",
            f"HTTP {code} {body[:200]}",
        )
        docker("kill", "--signal=TERM", cid)
        time.sleep(3)
        alive = docker("inspect", "-f", "{{.State.Running}}", cid).stdout.strip()
        try:
            status, _ = http(f"http://{ports['8080']}/")
            code, body = http(f"http://{ports['8081']}/eviction")
            ok = code == 200 and json.loads(body)["sigterm"] > time.time() - 600
        except (
            urllib.error.URLError,
            ConnectionError,
            TimeoutError,
            ValueError,
            KeyError,
        ):
            status, ok = None, False
        check(
            alive == "true" and status == 200 and ok,
            "SIGTERM leaves the container and quarkd running and shows on /eviction",
            f"running={alive} quarkd HTTP {status} eviction {body[:200]}",
        )

        test_telemetry_off(cid)
        # doctor doesn't show analytics/feedback; this proves /etc/codex/config.toml loads (keys: codex-rs/config types.rs).
        doc = docker("exec", cid, "codex", "doctor", "--no-color").stdout
        check(
            re.search(r"startup update check\s+false", doc) is not None,
            "codex loads /etc/codex/config.toml",
        )
        cfg = docker("exec", cid, "cat", "/home/dev/.claude.json").stdout
        check('"chrome-devtools"' in cfg, "~/.claude.json seeded with chrome-devtools MCP")
        # Only the Bedrock entitlement may point Claude Code at Bedrock; elsewhere users sign in themselves.
        env = docker("exec", cid, "env").stdout
        check(
            not re.search(r"^(CLAUDE_CODE_USE_BEDROCK|ANTHROPIC_|OPENAI_)", env, re.MULTILINE),
            "no model credentials or provider in the image",
        )
        kiro = docker(
            "exec", cid, "jq", "-r", '.["chat.defaultAgent"]', "/home/dev/.kiro/settings/cli.json"
        ).stdout.strip()
        check(kiro == "quark8s", "Kiro defaults to the quark8s agent", kiro)
        agent = docker("exec", cid, "jq", "-r", ".name", "/home/dev/.kiro/agents/quark8s.json").stdout.strip()
        check(agent == "quark8s", "Kiro agent is seeded", agent)
        bob = json.loads(docker("exec", cid, "cat", "/home/dev/.bob/settings/settings.json").stdout or "{}")
        check("licenseConsent" not in bob, "Bob license consent is left to the user")
        if not sre:
            absent = docker("exec", cid, "bash", "-ec", "test ! -e ~/.pi")
            check(absent.returncode == 0, "base leaves Pi settings unseeded")
            return
        pi = docker("exec", cid, "jq", "-c", ".", "/home/dev/.pi/agent/settings.json").stdout.strip()
        check(pi == '{"cacheWarming":"off"}', "~/.pi/agent seeded: cache warming off, no provider", pi)
    finally:
        if failures:
            logs = docker("logs", "--tail", "40", cid)
            console.print("container logs:", style="dim")
            console.print(logs.stdout + logs.stderr, markup=False)
        docker("rm", "-f", cid)


def main() -> None:
    global PLATFORM
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--no-build", action="store_true", help="skip the build, test the existing tag")
    p.add_argument("--gha-cache", action="store_true", help="reuse Buildx layers in GitHub Actions")
    p.add_argument(
        "--target",
        choices=TARGETS,
        action="append",
        help="Containerfile target to build and test (repeatable; default: all)",
    )
    p.add_argument("--timeout", type=int, default=180, help="seconds to wait for quarkd serve")
    p.add_argument(
        "--tag-suffix",
        default="",
        help="append to the local tag, workspace/<target>:<IMAGE_VERSION><suffix> (CI keeps concurrent runs apart)",
    )
    p.add_argument(
        "--platform", choices=PLATFORMS, default=PLATFORM, help="image platform (default: %(default)s)"
    )
    args = p.parse_args()
    PLATFORM = args.platform

    v = pinned()
    images = []
    targets = args.target or TARGETS
    for index, target in enumerate(targets):
        image = f"workspace/{target}:{v['IMAGE_VERSION']}{args.tag_suffix}"
        images.append(image)
        console.rule(image)
        if not args.no_build:
            cmd = [
                "buildx",
                "build",
                f"--platform={PLATFORM}",
                "--target",
                target,
                "-f",
                str(CONTAINERFILE),
                "-t",
                image,
                "--load",
            ]
            if args.gha_cache:
                scope = f"workspace-{PLATFORM.removeprefix('linux/')}"
                cache = f"type=gha,version=2,scope={scope}"
                cmd.extend(["--cache-from", f"{cache},timeout=2m"])
                # SRE inherits base. Export both stages once, after the last build.
                if index == len(targets) - 1:
                    cmd.extend(["--cache-to", f"{cache},mode=max,timeout=3m,ignore-error=true"])
            if docker(*cmd, str(CONTAINERFILE.parent), capture=False).returncode != 0:
                sys.exit(f"build of {image} failed")
        sre = target == "sre"
        test_versions(image, v, sre)
        test_versions_file(image, v, sre)
        test_vendored_npm(image)
        test_motd(image)
        test_t3(image)
        test_paperclip(image)
        test_entrypoint(image, args.timeout, sre, v)
    if failures:
        console.print(f"[bold red]{len(failures)} check(s) failed[/] for {', '.join(images)}")
        sys.exit(1)
    console.print(f"[bold green]all checks passed[/] for {', '.join(images)}")


if __name__ == "__main__":
    main()
