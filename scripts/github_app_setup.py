#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14,<3.15"
# dependencies = [
#     "boto3[crt]>=1.44.20",  # crt: needed for `aws login` (login_session) profiles
#     "pyjwt[crypto]>=2.15.1",
#     "rich>=15.0.0",
# ]
# ///

"""Register and verify the GitHub App used by the coding-agent platform (docs/github-app.md).

The app is public: anyone can install it on their own account or any organization they own, which is how quark8s
reaches repositories in more than one place. Installing it gives nobody access to quark8s, and gives quark8s's users
only what they can already reach themselves.

Uses the GitHub App Manifest flow:
https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-from-a-manifest

Secrets (private key and client secret) go straight into AWS Secrets Manager. They are
never printed and never written to disk. --secret-file (a local kind cluster, no AWS)
instead writes a file only its owner can read, with the OAuth client alone: the private
key is discarded, since kind does not need it.
"""

import argparse
import contextlib
import html
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import boto3
import jwt
from botocore.exceptions import ClientError
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

console = Console()
err_console = Console(stderr=True)

GITHUB = "https://github.com"
API = "https://api.github.com"
API_VERSION = "2022-11-28"
DEFAULT_NAME = "quark8s"
DEFAULT_SECRET = "agent-platform/github-app"
DEFAULT_PORT = 8765

# Least privilege for agents that clone, push branches, open PRs and read CI.
# Justification for each lives in docs/github-app.md. No org-level permissions.
PERMISSIONS = {
    "metadata": "read",
    "contents": "write",
    "pull_requests": "write",
    "issues": "write",
    "workflows": "write",
    "checks": "read",
    "actions": "read",
    "statuses": "read",
}


# ---------------------------------------------------------------- pure functions
def allowed_public_url(url: str) -> bool:
    """A public URL becomes an OAuth callback, so it must be HTTPS. The one exception is the local kind cluster
    (scripts/kind.py), which the browser reaches as http://localhost:<port> through a port-forward; GitHub allows
    plain-HTTP callbacks only for localhost."""
    u = urllib.parse.urlsplit(url)
    if u.scheme == "https" and u.hostname:
        return True
    return u.scheme == "http" and u.hostname == "localhost" and u.path in ("", "/")


def build_manifest(
    name: str,
    public_url: str | list[str],
    setup_url: str | None = None,
    redirect_base: str = f"http://localhost:{DEFAULT_PORT}",
    homepage: str | None = None,
    public: bool = True,
) -> dict:
    """Build the GitHub App manifest. `redirect_url` is the local callback of `create`.

    One app serves every environment: each public URL gets an OAuth callback; the first is the
    homepage unless `homepage` is given (a public app's homepage is shown to everyone).
    public=False limits installing it to the account that owns it.
    """
    urls = [public_url] if isinstance(public_url, str) else list(public_url)
    urls = [u.rstrip("/") for u in urls]
    if not urls or not all(allowed_public_url(u) for u in urls):
        raise ValueError("--public-url must start with https:// (or be http://localhost:<port>)")
    if not allowed_public_url(redirect_base):
        raise ValueError("--redirect-base must start with https:// (or be http://localhost:<port>)")
    if not 0 < len(name) <= 34:
        raise ValueError("GitHub App names must be 1-34 characters")
    manifest = {
        "name": name,
        "url": homepage or urls[0],  # required by GitHub
        "redirect_url": f"{redirect_base.rstrip('/')}/callback",
        "callback_urls": [f"{u}/github/callback" for u in urls],
        "public": public,
        "request_oauth_on_install": False,
        "setup_on_update": False,
        "default_permissions": dict(PERMISSIONS),
    }
    if setup_url:
        manifest["setup_url"] = setup_url
    return manifest


def apps_page(org: str | None) -> str:
    """Settings page of the apps an organization owns, or (no org) the ones your own account owns."""
    return (
        f"{GITHUB}/organizations/{urllib.parse.quote(org)}/settings/apps"
        if org
        else f"{GITHUB}/settings/apps"
    )


def form_page(manifest: dict, state: str, org: str | None = None) -> str:
    """HTML page that auto-POSTs the manifest to GitHub's registration URL."""
    action = f"{apps_page(org)}/new?state={urllib.parse.quote(state)}"
    value = html.escape(json.dumps(manifest), quote=True)
    return (
        "<!doctype html><meta charset=utf-8><title>Create GitHub App</title>"
        f'<form id=f method=post action="{html.escape(action, quote=True)}">'
        f'<input type=hidden name=manifest value="{value}">'
        "<noscript><button>Continue to GitHub</button></noscript></form>"
        "<p>Redirecting to GitHub...</p><script>document.getElementById('f').submit()</script>"
    )


def base_for_host(bases: list[str], host: str) -> str:
    """Which of our own addresses the browser is at, so GitHub sends it back there. The Host header only chooses among
    `bases`: an unknown host gets the first one, and an address is never built from the request."""
    return next((b for b in bases if urllib.parse.urlsplit(b).netloc == host.lower()), bases[0])


def mint_app_jwt(private_key_pem: str, iss: str, now: int | None = None) -> str:
    """RS256 app JWT. iat backdated 60s for clock drift; exp 10 min max per GitHub."""
    now = int(time.time()) if now is None else now
    return jwt.encode(
        {"iat": now - 60, "exp": now + 540, "iss": str(iss)},
        private_key_pem,
        algorithm="RS256",
    )


# ------------------------------------------------------------------ GitHub / AWS
def gh_request(method: str, path: str, token: str | None = None, body: dict | None = None) -> dict | list:
    data = json.dumps(body).encode() if body else (b"" if method in ("POST", "PATCH") else None)
    req = urllib.request.Request(
        API + path,
        method=method,
        data=data,
        headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "agent-platform-setup",
            **({"Content-Type": "application/json"} if body else {}),
            **({"Authorization": f"Bearer {token}"} if token else {}),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        # Body of GitHub errors is a short message, never credentials.
        raise RuntimeError(f"GitHub {method} {path} -> {exc.code}: {exc.read()[:300]!r}") from exc


def paginate(path: str, token: str, key: str | None = None) -> list:
    out, page = [], 1
    sep = "&" if "?" in path else "?"
    while True:
        data = gh_request("GET", f"{path}{sep}per_page=100&page={page}", token)
        items = data[key] if key else data
        out += items
        if len(items) < 100:
            return out
        page += 1


def secrets_client(args):
    return boto3.Session(profile_name=args.profile, region_name=args.region).client("secretsmanager")


def load_secret(args) -> dict:
    return json.loads(secrets_client(args).get_secret_value(SecretId=args.secret_name)["SecretString"])


# ---------------------------------------------------------------------- commands
def redirect_base(args) -> str:
    return (args.redirect_base or f"http://localhost:{args.port}").rstrip("/")


@contextlib.contextmanager
def tailscale_serve(port: int) -> Iterator[str | None]:
    """Serves 127.0.0.1:<port> to this machine's tailnet (never the internet) until the block ends, and yields its
    address. None, with a warning, when Tailscale can't: localhost still works then."""
    with tempfile.TemporaryFile("w+") as log:
        try:
            status = subprocess.run(
                ["tailscale", "status", "--json"], capture_output=True, text=True, timeout=10, check=True
            )
            name = json.loads(status.stdout)["Self"]["DNSName"].rstrip(".").lower()
            # Without --bg, Tailscale forgets this when the process ends.
            proc = subprocess.Popen(
                ["tailscale", "serve", f"--https={port}", f"http://127.0.0.1:{port}"],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
            err_console.print(
                f"[yellow]Not serving on Tailscale ({type(exc).__name__}): is it running?[/yellow]"
            )
            yield None
            return

        def said() -> str:
            log.seek(0)
            return log.read()

        try:
            deadline = time.monotonic() + 10
            while "Available within your tailnet" not in said():
                if proc.poll() is not None or time.monotonic() > deadline:
                    err_console.print("[yellow]Not serving on Tailscale:[/yellow]")
                    err_console.print(said().strip(), markup=False)
                    yield None
                    return
                time.sleep(0.1)
            yield f"https://{name}:{port}"
        finally:
            proc.terminate()
            proc.wait()


def manifest_from(args, base: str | None = None) -> dict:
    return build_manifest(
        args.name,
        args.public_url,
        args.setup_url,
        base or redirect_base(args),
        args.homepage,
        args.public,
    )


def cmd_manifest(args) -> int:
    console.print_json(data=manifest_from(args))
    return 0


def secret_exists(args) -> bool:
    if args.secret_file:
        return args.secret_file.exists()
    try:
        secrets_client(args).describe_secret(SecretId=args.secret_name)
        return True
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        return False


def write_secret_file(path: Path, payload: dict) -> None:
    """Owner-only from the moment it exists, and replaced in one step."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".new")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(payload, f)
    tmp.replace(path)


def cmd_create(args) -> int:
    bases = [redirect_base(args)]  # the addresses this page is at; Tailscale's is added below
    manifest_from(args)  # fail early on a bad argument
    state = secrets.token_urlsafe(32)
    where = str(args.secret_file) if args.secret_file else f"Secrets Manager secret {args.secret_name}"
    # Fail early (before the human does anything in the browser) if the secret exists.
    exists = secret_exists(args)
    if exists and not args.force:
        err_console.print(
            f"[red]{where} already exists.[/red] Use --force to replace it (in Secrets Manager the old app "
            "credentials stay recoverable as a previous version)."
        )
        return 1

    result: dict = {}
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, ctype: str = "text/html") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            url = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(url.query)
            if url.path == "/":
                base = base_for_host(bases, self.headers.get("Host", ""))
                self._send(200, form_page(manifest_from(args, base), state, args.org).encode())
            elif url.path == "/callback":
                if q.get("state", [""])[0] != state or not q.get("code"):
                    self._send(400, b"Bad state or missing code.")
                    return
                result["code"] = q["code"][0]
                self._send(200, b"GitHub App created. You can close this tab.")
                done.set()
            else:
                self._send(404, b"Not found")

        def log_message(self, *a) -> None:  # silence request logging (URLs carry the code)
            pass

    server = HTTPServer(("127.0.0.1", args.port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    owner = f"An owner of [bold]{args.org}[/bold]" if args.org else "You"
    with tailscale_serve(args.port) if args.tailscale else contextlib.nullcontext() as tailnet:
        if tailnet:
            bases.append(tailnet)
        # One address a line, so they can be clicked or copied.
        starts = "\n".join(f"  [cyan]{b}/[/cyan]" for b in bases)
        console.print(
            Panel(
                f"Open {'either of these' if tailnet else 'this'} in your browser:\n{starts}\n\n"
                f"It posts the manifest to [cyan]{apps_page(args.org)}/new[/cyan]\n"
                f"{owner} must click 'Create GitHub App'.\n"
                f"Waiting up to {args.timeout}s for the redirect...",
                title="GitHub App manifest flow",
            )
        )
        # With --redirect-base the browser is on another machine, so there is none to open here.
        if not args.redirect_base:
            webbrowser.open(f"{bases[0]}/")
        got = done.wait(args.timeout)
        server.shutdown()
    if not got:
        err_console.print("[red]Timed out waiting for the GitHub redirect.[/red]")
        return 1

    conv = gh_request("POST", f"/app-manifests/{result['code']}/conversions")
    payload = {
        "app_id": conv["id"],
        "slug": conv["slug"],
        "name": conv["name"],
        "html_url": conv["html_url"],
        "org": args.org,
        "client_id": conv["client_id"],
        "client_secret": conv["client_secret"],
        "private_key_pem": conv["pem"],
    }
    body = json.dumps(payload)
    if args.secret_file:
        keep = ("app_id", "slug", "name", "html_url", "client_id", "client_secret")
        write_secret_file(
            args.secret_file, {k: payload[k] for k in keep} | {"public_urls": list(args.public_url)}
        )
    elif exists:
        secrets_client(args).put_secret_value(SecretId=args.secret_name, SecretString=body)
    else:
        secrets_client(args).create_secret(
            Name=args.secret_name,
            SecretString=body,
            Description=f"GitHub App credentials for {payload['name']}",
        )
    console.print(
        f"[green]✔ Created app[/green] [bold]{payload['slug']}[/bold] (id {payload['app_id']}); "
        f"credentials stored in [cyan]{where}[/cyan]."
    )
    console.print(f"Next: install it on any account or org: [cyan]{install_url(payload['slug'])}[/cyan]")
    if not args.secret_file:
        console.print("Then verify with: ./scripts/github_app_setup.py check")
    return 0


def install_url(slug: str) -> str:
    return f"{GITHUB}/apps/{slug}/installations/new"


def cmd_install_url(args) -> int:
    slug = args.slug or load_secret(args)["slug"]
    console.print(install_url(slug))
    console.print(
        "[dim]Choose an account or organization and select repositories "
        "(an org owner must approve if you are not one).[/dim]"
    )
    return 0


def cmd_check(args) -> int:
    s = load_secret(args)
    token = mint_app_jwt(s["private_key_pem"], s["client_id"])
    app = gh_request("GET", "/app", token)
    table = Table(title="GitHub App")
    table.add_column("Field")
    table.add_column("Value")
    for k, v in [
        ("name", app["name"]),
        ("slug", app.get("slug")),
        ("id", app["id"]),
        ("client_id", app.get("client_id")),
        ("owner", app["owner"].get("login")),
        ("public", "yes" if app.get("public") else "no"),
        ("installations", app.get("installations_count")),
        ("permissions", ", ".join(f"{k}:{v}" for k, v in app["permissions"].items())),
        ("events", ", ".join(app["events"]) or "(none)"),
    ]:
        table.add_row(k, str(v))
    console.print(table)

    installs = paginate("/app/installations", token)
    if not installs:
        console.print("[yellow]✘ Not installed anywhere.[/yellow] Run: install-url")
        return 2
    for inst in installs:
        state = "[red]SUSPENDED[/red]" if inst.get("suspended_at") else "active"
        console.print(
            f"[green]✔ Installed on {inst['account'].get('login')}[/green] (installation {inst['id']}, {state}, "
            f"{inst['repository_selection']} repositories)"
        )
    return 0


def cmd_selftest(args) -> int:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    m = build_manifest(DEFAULT_NAME, "https://agents.example.invalid/", "https://x.invalid/setup")
    assert m["public"] is True and m["request_oauth_on_install"] is False
    assert "hook_attributes" not in m and "default_events" not in m
    assert m["callback_urls"] == ["https://agents.example.invalid/github/callback"]
    assert m["redirect_url"] == f"http://localhost:{DEFAULT_PORT}/callback"
    assert m["setup_url"] == "https://x.invalid/setup"
    assert set(m["default_permissions"]) == set(PERMISSIONS)
    assert all(v in ("read", "write") for v in m["default_permissions"].values())
    assert "setup_url" not in build_manifest("n", "https://a.invalid")
    assert build_manifest("n", "https://a.invalid", public=False)["public"] is False
    urls = ["https://a.invalid:8443", "http://localhost:8080"]
    both = build_manifest("n", urls, redirect_base="https://a.invalid:8765/")
    assert both["url"] == urls[0] and both["callback_urls"] == [f"{u}/github/callback" for u in urls]
    assert both["redirect_url"] == "https://a.invalid:8765/callback"
    assert build_manifest("n", urls, homepage="https://h.invalid")["url"] == "https://h.invalid"
    dev = build_manifest("n", "http://localhost:8080")
    assert dev["callback_urls"] == ["http://localhost:8080/github/callback"]
    assert "hook_attributes" not in dev and "default_events" not in dev
    for bad in (
        lambda: build_manifest("n", "http://a.invalid"),
        lambda: build_manifest("n", "http://localhost.evil.invalid"),
        lambda: build_manifest("n", "http://localhost:8080/x"),
        lambda: build_manifest("n", "ftp://localhost"),
        lambda: build_manifest("x" * 35, "https://a"),
        lambda: build_manifest("n", "https://a.invalid", redirect_base="http://a.invalid"),
    ):
        try:
            bad()
        except ValueError:
            pass
        else:
            raise AssertionError("expected ValueError")

    bases = ["http://localhost:8765", "https://h.ts.net:8765"]
    for host, want in (
        ("localhost:8765", bases[0]),
        ("h.ts.net:8765", bases[1]),
        ("H.ts.net:8765", bases[1]),
        ("evil.invalid:8765", bases[0]),
        ("h.ts.net", bases[0]),
        ("", bases[0]),
    ):
        assert base_for_host(bases, host) == want, host

    page = form_page({"name": 'a"b<c'}, "st&te")
    assert "&quot;" in page and "<c" not in page.split("value=")[1].split(">")[0]
    assert 'action="https://github.com/settings/apps/new?state=st%26te"' in page
    assert 'action="https://github.com/organizations/acme/settings/apps/new?state=s"' in form_page(
        {}, "s", "acme"
    )

    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "new" / "app.json"
        for v in ("first", "second"):
            write_secret_file(f, {"client_secret": v})
            assert json.loads(f.read_text()) == {"client_secret": v}
            assert f.stat().st_mode & 0o777 == 0o600 and [x.name for x in f.parent.iterdir()] == ["app.json"]

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ).decode()
    now = int(time.time())
    tok = mint_app_jwt(pem, "Iv1.abc", now)
    claims = jwt.decode(tok, key.public_key(), algorithms=["RS256"], options={"verify_iat": False})
    assert claims == {"iat": now - 60, "exp": now + 540, "iss": "Iv1.abc"}
    assert claims["exp"] - now <= 600
    console.print("[green]✔ selftest passed[/green]")
    return 0


# -------------------------------------------------------------------------- CLI
def parse_args() -> argparse.Namespace:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--org", help="Organization that owns the app (none: your own account).")
    common.add_argument("--profile", default="default", help="AWS profile.")
    common.add_argument("--region", default="us-east-1", help="AWS region.")
    common.add_argument("--secret-name", default=DEFAULT_SECRET, help="Secrets Manager secret.")

    manifest_args = argparse.ArgumentParser(add_help=False)
    manifest_args.add_argument(
        "--public-url",
        nargs="+",
        required=True,
        help="Address(es) users open quark8s at; GitHub may send them back to each.",
    )
    manifest_args.add_argument("--name", default=DEFAULT_NAME, help="GitHub App name (max 34 chars).")
    manifest_args.add_argument("--setup-url", help="Optional post-installation redirect URL.")
    manifest_args.add_argument("--port", type=int, default=DEFAULT_PORT, help="Local callback port.")
    manifest_args.add_argument(
        "--redirect-base",
        help="HTTPS address that reaches --port on this machine, when your browser is on another one "
        "(none: http://localhost:<port>).",
    )
    manifest_args.add_argument(
        "--homepage", help="Website on the app's public page (none: the first --public-url)."
    )
    manifest_args.add_argument(
        "--private",
        dest="public",
        action="store_false",
        help="Only the owning account can install it (default: anyone, on any account or org).",
    )

    p = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    fmt = argparse.ArgumentDefaultsHelpFormatter

    s = sub.add_parser(
        "manifest",
        parents=[manifest_args],
        formatter_class=fmt,
        help="Print the manifest JSON (no network).",
    )
    s.set_defaults(fn=cmd_manifest)
    s = sub.add_parser(
        "create",
        parents=[common, manifest_args],
        formatter_class=fmt,
        help="Run the manifest flow in a browser and store credentials in Secrets Manager.",
    )
    s.add_argument("--timeout", type=int, default=900, help="Seconds to wait for the redirect.")
    s.add_argument(
        "--tailscale",
        action="store_true",
        help="Also serve the page on this machine's tailnet address while waiting.",
    )
    s.add_argument("--force", action="store_true", help="Write a new version if the secret exists.")
    s.add_argument(
        "--secret-file", type=Path, help="Write the OAuth client to this file instead of Secrets Manager."
    )
    s.set_defaults(fn=cmd_create)
    s = sub.add_parser(
        "check",
        parents=[common],
        formatter_class=fmt,
        help="Verify credentials and report installation status (no secrets printed).",
    )
    s.set_defaults(fn=cmd_check)
    s = sub.add_parser(
        "install-url",
        parents=[common],
        formatter_class=fmt,
        help="Print the installation URL.",
    )
    s.add_argument("--slug", help="App slug (default: read from the secret).")
    s.set_defaults(fn=cmd_install_url)
    s = sub.add_parser("selftest", help="Run offline assertions on the pure functions.")
    s.set_defaults(fn=cmd_selftest)
    return p.parse_args()


def main() -> int:
    args = parse_args()
    try:
        return args.fn(args)
    except KeyboardInterrupt:
        err_console.print("\n[yellow]Aborted.[/yellow]")
        return 130
    except Exception as exc:  # noqa: BLE001 - top-level handler; messages carry no secrets
        err_console.print(f"[bold red]Error:[/bold red] {type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
