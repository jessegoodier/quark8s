#!/bin/bash
# Build Quark (quarkd and its web app) from a git ref and install it under a prefix:
#   <prefix>/bin/quarkd   the daemon (one binary: the API, the PTY supervisor and the CLI)
#   <prefix>/web/         the web app (app/dist), served by `quarkd serve --hosted-listen ... --web-dir <prefix>/web`
#   <prefix>/COMMIT       <sha> <ref> <repo>, the revision the ref resolved to at build time
#
# Usage: build-quark.sh <repo-url-or-checkout> <ref> [prefix]
#   repo-url-or-checkout  git URL to fetch, or an existing checkout (the image build checks one out)
#   ref                   branch, tag or commit, e.g. main. A branch is fetched as it is now; nothing pins a SHA.
#   prefix                default /opt/quark
#
# Needs git, cargo (rustup toolchain), node/npm and a C toolchain on PATH. The Containerfile's quark-build stage
# provides them; on a workstation: images/base/scripts/build-quark.sh https://github.com/<owner>/quark.git <branch> /tmp/q
# CARGO_TARGET_DIR and npm's cache are honoured, so a BuildKit cache mount keeps rebuilds incremental.
set -euo pipefail

source=${1:?usage: build-quark.sh <repo-url-or-checkout> <ref> [prefix]}
ref=${2:?usage: build-quark.sh <repo-url-or-checkout> <ref> [prefix]}
prefix=${3:-/opt/quark}

cleanup=
if [ -d "$source" ]; then
  src=$source
  repo=$(git -C "$src" remote get-url origin 2>/dev/null || echo "$source")
else
  repo=$source
  src=$(mktemp -d)
  cleanup=$src
  git -C "$src" init -q
  git -C "$src" remote add origin "$repo"
  # A branch, tag or commit. GitHub serves any reachable SHA; a branch name is the tip at fetch time.
  git -C "$src" fetch -q --depth 1 origin "$ref"
  git -C "$src" checkout -q --detach FETCH_HEAD
fi
if [ -n "$cleanup" ]; then
  trap 'rm -rf "$cleanup"' EXIT
fi

got=$(git -C "$src" rev-parse --verify HEAD)
echo "build-quark: $repo $ref at $got"

# quarkd: --locked so Cargo.lock decides every dependency version.
( cd "$src" && cargo build --release --locked -p quarkd )
target=${CARGO_TARGET_DIR:-$src/target}

# Web app: npm ci from package-lock.json; `npm run build` type-checks and bundles into app/dist.
( cd "$src/app" && npm ci --no-fund --no-audit && npm run build )

rm -rf "${prefix:?}/bin" "${prefix:?}/web"
install -d "$prefix/bin" "$prefix/web"
install -m 0755 "$target/release/quarkd" "$prefix/bin/quarkd"
cp -R "$src/app/dist/." "$prefix/web/"
[ -s "$prefix/web/index.html" ] || { echo "build-quark: web build produced no index.html" >&2; exit 1; }
printf '%s %s %s\n' "$got" "$ref" "$repo" >"$prefix/COMMIT"
"$prefix/bin/quarkd" --version
