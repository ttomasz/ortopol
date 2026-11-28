#!/usr/bin/env bash
# Install one ortopol release on the server. Run as root by deploy.sh:
#   install-release.sh <staging dir> <release id>
# The staging dir holds dist/*.whl, requirements.txt, release.env (optional),
# ortopol.env and systemd/. Steps: build a venv in a new release directory,
# install the units, point /opt/ortopol/current at the release, migrate, restart
# what was running, check /health. A failed migration or health check puts the
# previous release back.
set -euo pipefail

stage=${1:?staging dir}
release=${2:?release id}
base=/opt/ortopol
dir=$base/releases/$release
keep=5

export UV_PYTHON_DOWNLOADS=never
export UV_CACHE_DIR=/var/cache/ortopol-uv
python=/usr/bin/python3.14

log() { printf '==> %s\n' "$*"; }

[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
cd /
[[ ! -e $dir ]] || { echo "release $release already exists" >&2; exit 1; }
id ortopol >/dev/null

log "building $dir"
install -d -m 755 "$base" "$base/releases"
install -d -m 755 "$dir"
uv venv -q --python "$python" "$dir/.venv"
uv pip install -q --python "$dir/.venv/bin/python" --compile-bytecode \
    --require-hashes -r "$stage/requirements.txt"
uv pip install -q --python "$dir/.venv/bin/python" --compile-bytecode --no-deps \
    "$stage"/dist/*.whl
install -m 644 "$stage/requirements.txt" "$stage"/dist/*.whl "$dir/"
if [[ -f $stage/release.env ]]; then install -m 644 "$stage/release.env" "$dir/"; fi
chown -R root:root "$dir"
chmod -R go-w "$dir"
sudo -u ortopol "$dir/.venv/bin/ortopol" --version

log "config and units"
install -d -o root -g ortopol -m 750 /etc/ortopol
if [[ ! -e /etc/ortopol/ortopol.env ]]; then
    install -o root -g ortopol -m 640 "$stage/ortopol.env" /etc/ortopol/ortopol.env
    echo "    created /etc/ortopol/ortopol.env"
fi
install -m 644 "$stage"/systemd/* /etc/systemd/system/
systemctl daemon-reload

previous=$(readlink "$base/current" || true)
switch_to() {
    ln -sfn "$1" "$base/current.new"
    mv -T "$base/current.new" "$base/current"
}
rollback() {
    echo "!!! $1; rolling back to ${previous:-nothing}" >&2
    if [[ -n $previous ]]; then
        switch_to "$previous"
        systemctl try-restart ortopol-api.service 'ortopol-worker@*.service'
    else
        rm -f "$base/current"
    fi
    exit 1
}

log "switching current -> releases/$release (was ${previous:-none})"
switch_to "releases/$release"

log "migrating"
systemctl start ortopol-migrate.service || rollback "migration failed"
journalctl -u ortopol-migrate.service -n 20 --no-pager -o cat --since "-2min" | grep -E '^(applied|schema)' || true

log "restarting"
if [[ -z $previous ]]; then
    systemctl enable --now ortopol-api.service
else
    systemctl restart ortopol-api.service
fi
systemctl try-restart 'ortopol-worker@*.service'

log "health check"
port=$(sed -n 's/^ORTOPOL_PORT=//p' /etc/ortopol/ortopol.env)
for _ in $(seq 30); do
    if body=$(curl -fsS "http://127.0.0.1:${port:-8000}/health" 2>/dev/null); then
        echo "    $body"
        break
    fi
    sleep 1
done
[[ -n ${body:-} ]] || rollback "/health did not answer within 30 s"

log "pruning old releases (keeping $keep)"
current=$(readlink "$base/current")
ls -1d "$base"/releases/*/ | sort | head -n -"$keep" | while read -r old; do
    old=${old%/}
    [[ releases/$(basename "$old") == "$current" || releases/$(basename "$old") == "$previous" ]] && continue
    rm -rf "$old" && echo "    removed $(basename "$old")"
done

log "pruning the uv cache"
uv cache prune -q

log "deployed $release"
