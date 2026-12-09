#!/bin/sh
# Usage: arch.sh <naming>. Prints the build's TARGETARCH (BuildKit sets it: amd64 or arm64) in the naming scheme an
# upstream release uses, so each download in the Containerfile names its asset once for both architectures.
#   gnu   x86_64  | aarch64      uv, ruff, just, Kiro, rustup (Rust target triples)
#   node  x64     | arm64        Node.js, mise, quark
#   go    amd64   | arm64        yq, gh
#   cft   linux64 | linux-arm64  Chrome for Testing
# Any other architecture or naming fails the build.
set -eu
case "${TARGETARCH:-}:$1" in
  amd64:gnu) echo x86_64 ;;
  amd64:node) echo x64 ;;
  amd64:go) echo amd64 ;;
  amd64:cft) echo linux64 ;;
  arm64:gnu) echo aarch64 ;;
  arm64:node) echo arm64 ;;
  arm64:go) echo arm64 ;;
  arm64:cft) echo linux-arm64 ;;
  *) echo "arch.sh: no '$1' name for TARGETARCH='${TARGETARCH:-}'" >&2; exit 1 ;;
esac
