#!/usr/bin/env bash
# VRAM-aware startup launcher for Magic (`magic.service`).
#
# Default (Phase 3 Rust cutover):
#   Execs `rust/magicd/target/release/magicd` on `0.0.0.0:8765` (preserving the
#   existing Tailscale endpoint `100.122.58.85:8765` and `data/server_token.txt`
#   pairing token used by the Android app).
#
# Inference (Phase 1 native backends): magicd supervises one `llama-server` per
# local GGUF itself -- no Python `:8080` worker. Roll back to the Python worker
# without touching code:
#   MAGICD_INFERENCE=python systemctl --user restart magic.service
#   (or edit ~/.config/systemd/user/magic.service.d/native-inference.conf)
#
# Instant 1-command rollback to legacy Python `magic_core`:
#   ./deploy/magic-preflight.sh --legacy-python
#   # or: MAGIC_LEGACY_PYTHON=1 systemctl --user restart magic.service
#   # or: ./scripts/start_magic_legacy.sh

set -u
cd "$(dirname "$0")/.."   # this script lives in deploy/, repo root is one level up
ROOT="$(pwd)"

LEGACY_PYTHON="${MAGIC_LEGACY_PYTHON:-0}"
PASSTHROUGH_ARGS=()
for arg in "$@"; do
    if [ "$arg" = "--legacy-python" ]; then
        LEGACY_PYTHON=1
    else
        PASSTHROUGH_ARGS+=("$arg")
    fi
done

MIN_VRAM_MB="${MAGIC_MIN_VRAM_MB:-5500}"
STRICT="${MAGIC_STRICT_VRAM:-0}"

if ! command -v nvidia-smi >/dev/null 2>&1; then
    echo "[preflight] nvidia-smi not found -- skipping VRAM check (CPU-only or non-NVIDIA setup?)."
else
    FREE_MB="$(nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits 2>/dev/null | head -n1 | tr -d '[:space:]')"
    if [ -z "$FREE_MB" ]; then
        echo "[preflight] couldn't read free VRAM from nvidia-smi -- skipping check."
    elif [ "$FREE_MB" -lt "$MIN_VRAM_MB" ]; then
        echo "[preflight] WARNING: only ${FREE_MB}MB VRAM free, the primary model needs ~${MIN_VRAM_MB}MB. Something else may be using the GPU."
        if [ "$STRICT" = "1" ]; then
            echo "[preflight] MAGIC_STRICT_VRAM=1 -- refusing to start."
            exit 1
        fi
        echo "[preflight] continuing anyway -- set MAGIC_STRICT_VRAM=1 to hard-block instead of warning."
    else
        echo "[preflight] ${FREE_MB}MB VRAM free (need ~${MIN_VRAM_MB}MB). OK."
    fi
fi

MAGICD_BIN="$ROOT/rust/magicd/target/release/magicd"
HOST="${MAGIC_HOST:-0.0.0.0}"
PORT="${MAGIC_PORT:-8765}"

if [ "$LEGACY_PYTHON" = "1" ]; then
    echo "[preflight] --legacy-python enabled: launching Python magic_core (main.py serve ${PORT})"
    exec "$ROOT/venv/bin/python" "$ROOT/main.py" serve "$PORT" "${PASSTHROUGH_ARGS[@]}"
fi

if [ ! -x "$MAGICD_BIN" ]; then
    echo "[preflight] WARNING: $MAGICD_BIN not found; falling back to legacy Python server."
    exec "$ROOT/venv/bin/python" "$ROOT/main.py" serve "$PORT" "${PASSTHROUGH_ARGS[@]}"
fi

mkdir -p "$ROOT/data/plugins"

PRIVATE_BIN="$ROOT/local_plugins/private-plugin/target/release/magic-private-plugin"
ZERODAY_BIN="$ROOT/local_plugins/zeroday-plugin/target/release/magic-zeroday-plugin"
PLUGIN_PIDS=()
cleanup_plugins() {
    for pid in "${PLUGIN_PIDS[@]:-}"; do kill "$pid" 2>/dev/null; done
}
start_plugin() {
    local bin="$1" name="$2"
    [ -x "$bin" ] || return 0
    MAGIC_ROOT="$ROOT" "$bin" >>"$ROOT/data/plugins/$name.log" 2>&1 &
    PLUGIN_PIDS+=("$!")
    echo "[preflight] started $name plugin (pid $!)"
}
start_plugin "$PRIVATE_BIN" private
start_plugin "$ZERODAY_BIN" zeroday

echo "[preflight] launching native Rust daemon: $MAGICD_BIN on ${HOST}:${PORT} (inference: ${MAGICD_INFERENCE:-native})"
"$MAGICD_BIN" \
    --host "$HOST" \
    --port "$PORT" \
    --models-yaml "$ROOT/config/models.yaml" \
    --manage-inference \
    --inference "${MAGICD_INFERENCE:-native}" \
    "${PASSTHROUGH_ARGS[@]}" &
MAGICD_PID=$!

on_signal() {
    kill "$MAGICD_PID" 2>/dev/null
    cleanup_plugins
}
trap on_signal INT TERM

wait "$MAGICD_PID"
RC=$?
cleanup_plugins
exit "$RC"
