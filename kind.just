# quark8s on a local kind cluster (scripts/kind.py, k8s/kind/), with dev-sso standing in for SSO. Imported by the root
# justfile. Linux uses local Docker. macOS uses its own Colima VM (profile quark8s-kind). Builds workspace
# images locally by default. No AWS. Settings come from .env, which `just install` writes (.env-template lists them).

# Ask for quark8s's settings, save them in .env, and offer to start it. Safe to re-run: it offers what you chose before.
# `just install --defaults` saves the defaults without asking.
[doc("Set quark8s up on this machine: asks for settings, saves them in .env, offers to start it.")]
install *args:
    scripts/install.py {{args}}

# Size, instead of .env's QUARK8S_CPU and QUARK8S_MEMORY, for one run. Example: just kind_cpu=8 kind_memory=12 kind-up
kind_cpu := ""
kind_memory := ""
kind_size := (if kind_cpu != "" { "--cpu " + kind_cpu } else { "" }) + (if kind_memory != "" { " --memory " + kind_memory } else { "" })

# Create kind cluster `quark8s`, install Substrate and quark8s. Safe to re-run. Signs you in as .env's QUARK8S_EMAIL
# unless given. Example: just kind-up jane@example.com quark8s_users
[doc("Create or update the local cluster and quark8s on it.")]
kind-up email="" groups="":
    scripts/kind.py {{kind_size}} up {{ if email != "" { "--email " + quote(email) } else { "" } }} {{ if groups != "" { "--groups " + quote(groups) } else { "" } }}
    echo "kind may be slow to start and load items, please be patient"

# kind-up plus the optional add-ons: Prometheus and Grafana usage dashboards for /quark8s/admin/resources and
# `just kind-grafana` (kind-monitoring, needs helm), then starts `kind-open` in the foreground until Ctrl-C (skipped
# if something is already listening on QUARK8S_PORT). GitHub turns on by itself in kind-up once `just kind-github-app`
# has run. Safe to re-run. Example: just kind-up-all jane@example.com
[doc("kind-up plus Prometheus/Grafana usage dashboards, then serve quark8s (kind-open) until Ctrl-C.")]
kind-up-all email="" groups="": (kind-up email groups) kind-monitoring
    #!/usr/bin/env bash
    set -euo pipefail
    port="${QUARK8S_PORT:-8080}"
    if (echo >/dev/tcp/127.0.0.1/"$port") 2>/dev/null; then
        echo "port $port is already listening (existing kind-open?); skipping kind-open"
    else
        exec just kind-open
    fi

# Substrate only (no quark8s, no AWS).
kind-up-substrate:
    scripts/kind.py {{kind_size}} up --substrate-only

# Serve quark8s at http://localhost:<QUARK8S_PORT, or 8080> (local proxy to dev-sso) until Ctrl-C. QUARK8S_LISTEN=all (.env)
# listens on every address.
[doc("Serve quark8s with a startup screen across cluster restarts, until Ctrl-C.")]
kind-open:
    scripts/kind.py open

# Serve SSH to workspaces on port 2222 until Ctrl-C, on the address QUARK8S_SSH (.env) calls for: public is every address,
# vpn is QUARK8S_SSH_HOST's, tailscale is this machine's tailnet one. Set it, then run kind-up, first.
[doc("Serve SSH to workspaces on port 2222, until Ctrl-C.")]
kind-ssh:
    scripts/kind.py ssh

# Sign every browser in as someone else. Groups are comma-separated; none is a plain user. Until the next kind-up.
# Example: just kind-as jane@example.com quark8s_users
[doc("Sign every browser in as someone else, until the next kind-up.")]
kind-as email groups="":
    scripts/kind.py as {{ quote(email) }} {{ quote(groups) }}

# After an image change and `just kind-up`: move existing workspaces to the new image. Their files are kept; anything
# running in them stops.
[doc("Move existing workspaces to the current image (files kept, running processes stop).")]
kind-migrate:
    scripts/kind.py migrate

# Counter actor through the router: increment, sync suspend to rustfs, resume, check its memory survived.
kind-demo:
    scripts/kind.py demo

# Prometheus + Grafana usage dashboards for /quark8s/admin/resources and `just kind-grafana`: kube-prometheus-stack
# sized for kind, about 850 MiB. Needs helm. History starts when this first runs and lasts until the cluster is
# deleted. Undo: helm --kube-context kind-quark8s -n monitoring uninstall kube-prometheus-stack
[doc("Install Prometheus and Grafana usage dashboards on the local cluster.")]
kind-monitoring:
    helm upgrade --install kube-prometheus-stack kube-prometheus-stack --repo https://prometheus-community.github.io/helm-charts \
        --kube-context kind-quark8s --version {{kps_chart_version}} -n monitoring --create-namespace \
        -f k8s/platform/monitoring/values.yaml -f k8s/kind/monitoring/values.yaml --wait --timeout 10m
    kubectl --context kind-quark8s apply -f k8s/platform/monitoring/podmonitors.yaml -f k8s/kind/monitoring/networkpolicy.yaml

# Forward Grafana usage dashboards on kind to localhost:3000 and print the admin password. Ctrl-C stops it.
[doc("Forward Grafana usage dashboards on kind to localhost:3000.")]
kind-grafana port="3000":
    @kubectl --context kind-quark8s -n monitoring get secret kube-prometheus-stack-grafana -o jsonpath='{.data.admin-password}' | base64 -d | xargs printf 'admin / %s\n'
    kubectl --context kind-quark8s -n monitoring port-forward svc/kube-prometheus-stack-grafana {{port}}:80

kind_github_app_file := env("XDG_CONFIG_HOME", home_directory() / ".config") / "quark8s/github-app.json"

kind_local_url := "http://localhost:" + (if env("QUARK8S_PORT", "") == "" { "8080" } else { env("QUARK8S_PORT") })

# Register your own GitHub App, installable on any account or org (docs/github-app.md), then run `just kind-up` to turn
# GitHub on. Defaults come from .env.
#   name      the app's name, unique on GitHub
#   url       another address you open quark8s at, besides localhost
#   redirect  when your browser is on another machine: an HTTPS address that reaches localhost:8765 on this one.
#             Not needed on Tailscale: when url is a *.ts.net one, the page is served on the tailnet too while it waits
#   org       organization that owns the app (empty: your own account)
# Example: just kind-github-app my-quark8s https://host.tailnet.ts.net:8443
[doc("Register a GitHub App that any account or org can install: [name], [url], [redirect], [org].")]
kind-github-app name=env("QUARK8S_GITHUB_APP", "") url=env("QUARK8S_URL", "") redirect="" org=env("QUARK8S_GITHUB_ORG", ""):
    #!/usr/bin/env bash
    set -euo pipefail
    name={{ quote(name) }} url={{ quote(url) }} redirect={{ quote(redirect) }} org={{ quote(org) }}
    [ -n "$name" ] || { echo "name the app: just kind-github-app my-quark8s (or set it with: just install)" >&2; exit 1; }
    # A public app's homepage is shown to everyone, so it is this repo, not an address of yours.
    # A missing origin exits 2; under pipefail that would abort before the homepage fallback below.
    remote=$(git remote get-url origin 2>/dev/null || true)
    home=$(printf '%s\n' "$remote" | sed -nE 's#^(https://|ssh://git@|git@)github\.com[:/](.+)$#https://github.com/\2#p' | sed 's#\.git$##')
    [ -n "$home" ] || echo "no GitHub origin remote; the app homepage will be https://github.com" >&2
    tailscale=""
    if [ -z "$redirect" ] && [[ "$url" =~ ^https://[^/:]+\.ts\.net(:[0-9]+)?$ ]]; then tailscale=--tailscale; fi
    scripts/github_app_setup.py create --name "$name" --secret-file {{ quote(kind_github_app_file) }} \
        --public-url ${url:+"$url"} {{ quote(kind_local_url) }} --homepage "${home:-https://github.com}" \
        --setup-url "${url:-{{ kind_local_url }}}/quark8s/settings" \
        ${redirect:+--redirect-base "$redirect"} ${tailscale:+"$tailscale"} ${org:+--org "$org"}

# Delete the cluster (macOS: and stop the VM). `just kind-down all` also deletes the registry and cached images (macOS: the VM).
kind-down scope="":
    scripts/kind.py down {{ if scope == "all" { "--all" } else if scope == "" { "" } else { error("scope must be empty or all") } }}
