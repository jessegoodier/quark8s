#!/bin/sh
# Usage: fetch-verified.sh <url> <out-file>
# Downloads <url> to <out-file> and checks its sha256 against the line for that exact URL in sha256sums.txt next to
# this script (or $SHA256SUMS). The sums are committed: scripts/image-checksums.py records them when a version is bumped,
# cross-checked against the upstream checksum file where one exists, so a release asset replaced after the bump, or a
# compromised download server that also rewrites its checksum file, fails the build. A URL with no line fails too.
set -eu
url=$1 out=$2
sums=${SHA256SUMS:-$(dirname "$0")/sha256sums.txt}
# Exact match on the second field; comments and blank lines never match a URL.
expected=$(awk -v u="$url" '$2 == u { print $1; n++ } END { if (n != 1) exit 1 }' "$sums") || {
  echo "fetch-verified: no single sha256 for $url in $sums; run scripts/image-checksums.py" >&2
  exit 1
}
case $expected in
  *[!0-9a-f]* | "") echo "fetch-verified: malformed sha256 for $url" >&2; exit 1 ;;
esac
[ ${#expected} -eq 64 ] || { echo "fetch-verified: malformed sha256 for $url" >&2; exit 1; }
# --retry-all-errors: GitHub's release-asset CDN sometimes answers a nonstandard HTTP 618, which plain --retry
# (408/429/5xx only) gives up on. Retrying is safe: the sha256 check below rejects anything wrong.
curl -fsSL --retry 5 --retry-delay 2 --retry-all-errors -o "$out" "$url"
printf '%s  %s\n' "$expected" "$out" | sha256sum -c -
