#!/bin/sh
# Usage: patch-npm-package.sh <node_modules dir> <package> <version>
# Replaces a dependency vendored inside an upstream bundle (npm's own node_modules, VSCodium's) with a fixed release
# from the npm registry, for a CVE upstream has not shipped yet. The tarball is checked like every other download
# (fetch-verified.sh, sum committed in sha256sums.txt, cross-checked with the registry's integrity by
# scripts/image-checksums.py).
#
# Guards:
#   - the package must already be there (nothing is added);
#   - an installed copy that is already at or past <version> is left alone (upstream caught up: drop the patch).
# A new major can break the bundle; the image build's smoke tests (scripts/image-build-test.py) must cover what uses
# it, and scripts/image-bump-tools.py HOLDs a major only where one was shown to break (npm's tar).
set -eu
dir=$1 name=$2 version=$3
here=$(dirname "$0")
pkg="$dir/$name"

[ -f "$pkg/package.json" ] || { echo "patch-npm-package: $pkg is not installed" >&2; exit 1; }
installed=$(node -p "require('$pkg/package.json').version")

if [ "$(printf '%s\n%s\n' "$installed" "$version" | sort -V | tail -n1)" = "$installed" ]; then
  echo "patch-npm-package: $pkg is already $installed (>= $version); this patch is no longer needed"
  exit 0
fi

tmp=$(mktemp -d)
"$here/fetch-verified.sh" "https://registry.npmjs.org/$name/-/$name-$version.tgz" "$tmp/pkg.tgz"
mkdir "$tmp/new"
tar -xzf "$tmp/pkg.tgz" -C "$tmp/new" --strip-components=1 --no-same-owner
rm -rf "$pkg"
mv "$tmp/new" "$pkg"
chmod -R a+rX "$pkg"
rm -rf "$tmp"

got=$(node -p "require('$pkg/package.json').version")
[ "$got" = "$version" ] || { echo "patch-npm-package: $pkg is $got after patching, expected $version" >&2; exit 1; }
echo "patch-npm-package: $pkg $installed -> $version"
