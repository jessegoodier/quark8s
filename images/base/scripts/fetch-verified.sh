#!/bin/sh
# Usage: fetch-verified.sh <url> <checksums-url> <out-file>
# Downloads <url> to <out-file> and verifies its sha256 against the line in the
# upstream checksums file that mentions the file's basename (handles GNU, BSD and
# bare "<hash>" sidecar formats). Integrity only: both URLs come from the same
# origin, so this does not authenticate the publisher.
set -eu
url=$1 sums_url=$2 out=$3
name=$(basename "$url")
# --retry-all-errors: GitHub's release-asset CDN sometimes answers a nonstandard HTTP 618, which plain --retry
# (408/429/5xx only) gives up on. Retrying is safe: the sha256 check below rejects anything wrong.
curl -fsSL --retry 5 --retry-delay 2 --retry-all-errors -o "$out" "$url"
sums=$(curl -fsSL --retry 5 --retry-delay 2 --retry-all-errors "$sums_url")
# Lines that name the file; BSD-style files list many algorithms, so prefer the "SHA256 (" line.
cand=$(printf '%s\n' "$sums" | grep -F "$name" || true)
pick=$(printf '%s\n' "$cand" | grep -E '^SHA-?256 ' || true)
expected=$(printf '%s\n' "${pick:-$cand}" | grep -oE '[0-9a-fA-F]{64}' | head -n1 || true)
[ -n "$expected" ] || expected=$(printf '%s\n' "$sums" | grep -oE '^[0-9a-fA-F]{64}$' | head -n1 || true)
[ -n "$expected" ] || { echo "no sha256 for $name in $sums_url" >&2; exit 1; }
printf '%s  %s\n' "$expected" "$out" | sha256sum -c -
