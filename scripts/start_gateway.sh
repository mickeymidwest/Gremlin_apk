#!/usr/bin/env bash
# Start the Go SSE keepalive & job-replay gateway in front of magic_core.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LISTEN="${MAGIC_GATEWAY_LISTEN:-:8766}"
UPSTREAM="${MAGIC_GATEWAY_UPSTREAM:-http://127.0.0.1:8765}"
BIN="$ROOT/go/magic-gateway/magic-gateway"

if [ ! -x "$BIN" ]; then
  (cd "$ROOT/go/magic-gateway" && go build -o magic-gateway .)
fi

exec "$BIN" -listen "$LISTEN" -upstream "$UPSTREAM" "$@"
