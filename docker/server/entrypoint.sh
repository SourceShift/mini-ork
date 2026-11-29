#!/bin/sh
# mini-ork server entrypoint (POSIX sh).
#
# 1. Bootstrap the run store in /data on first boot (mini-ork init).
# 2. Sync the operator's mounted config into the writable volume WITHOUT
#    clobbering edits made inside the volume, unless explicitly asked to with
#    MINI_ORK_CONFIG_SYNC=overwrite.
# 3. Hand the process over to `mini-ork serve` (exec, so signals reach it).
set -eu

MINI_ORK_HOME=${MINI_ORK_HOME:-/data/.mini-ork}
export MINI_ORK_HOME

# ── 1. First-boot bootstrap ───────────────────────────────────────────────────
# `mini-ork serve` refuses to start without state.db, and init is only safe to
# run when there is no store yet.
if [ ! -f /data/.mini-ork/state.db ]; then
    echo "entrypoint: no state.db under /data/.mini-ork — running mini-ork init" >&2
    cd /data
    mini-ork init
fi

# ── 2. Config-mount sync ──────────────────────────────────────────────────────
# The secure Compose/Helm tiers mount config/ read-only at config-mount. Copy
# each file into the writable config dir only when it is new — an operator who
# edits a file inside the volume keeps that edit across restarts. The escape
# hatch MINI_ORK_CONFIG_SYNC=overwrite forces the mount to win (for upgrades
# where the shipped defaults must be re-applied).
CONFIG_MOUNT=/data/.mini-ork/config-mount
CONFIG_DIR=/data/.mini-ork/config
if [ -d "$CONFIG_MOUNT" ]; then
    mkdir -p "$CONFIG_DIR"
    for src in "$CONFIG_MOUNT"/*; do
        [ -e "$src" ] || continue
        name=${src##*/}
        dest="$CONFIG_DIR/$name"
        if [ "${MINI_ORK_CONFIG_SYNC:-}" = "overwrite" ] || [ ! -e "$dest" ]; then
            cp "$src" "$dest"
            echo "config sync: wrote $name" >&2
        else
            echo "config sync: keeping existing $name (set MINI_ORK_CONFIG_SYNC=overwrite to replace)" >&2
        fi
    done
fi

# ── 3. Serve ──────────────────────────────────────────────────────────────────
exec mini-ork serve --host 0.0.0.0 --port "${MINI_ORK_PORT:-7090}" --home /data/.mini-ork
