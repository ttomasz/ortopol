#!/usr/bin/env bash
# Build a release from this checkout and install it on a server:
#   deploy/deploy.sh eouser@<host>
# Needs uv locally, and on the server: uv, python3.14, the ortopol user and
# passwordless sudo for the SSH user (see deploy/README.md).
set -euo pipefail

host=${1:?usage: deploy/deploy.sh user@host}
cd "$(dirname "$0")/.."

version=$(uv version --short)
sha=$(git rev-parse --short HEAD 2>/dev/null || true)
if [[ -n $sha && -n $(git status --porcelain --untracked-files=no) ]]; then
    sha="$sha-dirty"
fi
release="$(date -u +%Y%m%dT%H%M%SZ)-$version${sha:+-g$sha}"

stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT

echo "==> building $release"
uv build --wheel -q -o "$stage/dist"
uv export --frozen --no-dev --no-emit-project -q -o "$stage/requirements.txt"
cp -r deploy/systemd deploy/ortopol.env deploy/install-release.sh "$stage/"
if [[ -n $sha ]]; then echo "ORTOPOL_GIT_SHA=$sha" > "$stage/release.env"; fi

remote=/tmp/ortopol-deploy-$release
echo "==> copying to $host:$remote"
tar -C "$stage" -czf - . | ssh "$host" "mkdir -m 700 '$remote' && tar -C '$remote' -xzf -"
ssh "$host" "sudo bash '$remote/install-release.sh' '$remote' '$release'; rc=\$?; rm -rf '$remote'; exit \$rc"
