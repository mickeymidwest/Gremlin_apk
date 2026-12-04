#!/usr/bin/env bash
# One-command rollback toggle between the Rust `magicd` service and legacy Python `magic_core`.
#
# Usage:
#   ./scripts/start_magic_legacy.sh            # switch magic.service to legacy Python & restart
#   ./scripts/start_magic_legacy.sh --rust     # switch magic.service back to Rust magicd & restart
#   ./scripts/start_magic_legacy.sh --fg       # run legacy Python server in the foreground
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DROPIN_DIR="$HOME/.config/systemd/user/magic.service.d"
ROLLBACK_CONF="$DROPIN_DIR/rollback.conf"

MODE="${1:---legacy}"

case "$MODE" in
  --fg|--foreground)
    cd "$ROOT"
    exec "$ROOT/deploy/magic-preflight.sh" --legacy-python
    ;;
  --rust|--magicd)
    rm -f "$ROLLBACK_CONF"
    systemctl --user daemon-reload
    systemctl --user restart magic.service
    echo "[rollback] Switched magic.service back to Rust magicd on port 8765."
    ;;
  --legacy|--python|*)
    mkdir -p "$DROPIN_DIR"
    cat >"$ROLLBACK_CONF" <<'EOF'
[Service]
Environment="MAGIC_LEGACY_PYTHON=1"
EOF
    systemctl --user daemon-reload
    systemctl --user restart magic.service
    echo "[rollback] Rolled magic.service back to legacy Python (magic_core) on port 8765."
    echo "[rollback] Run './scripts/start_magic_legacy.sh --rust' to return to Rust magicd."
    ;;
esac
