#!/usr/bin/env bash
# Byte-compare the Go strm-doctor against the Python strm_doctor it replaces.
# Usage: go/strm-doctor/parity.sh DIR [DIR...]   (exit 0 only if all match)
set -u
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PY="$ROOT/venv/bin/python"; GOBIN="$ROOT/go/bin/strm-doctor"
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
fails=0
for tgt in "$@"; do
  for mode in --json ""; do
    PYTHONPATH="$ROOT" "$PY" -m strm_doctor "$tgt" $mode >"$tmp/py" 2>/dev/null; pe=$?
    "$GOBIN" "$tgt" $mode >"$tmp/go" 2>/dev/null; ge=$?
    if cmp -s "$tmp/py" "$tmp/go" && [ "$pe" = "$ge" ]; then
      echo "MATCH $tgt ${mode:-text} exit=$pe"
    else
      echo "DIFF  $tgt ${mode:-text} py=$pe go=$ge"; diff "$tmp/py" "$tmp/go" | head -10; fails=1
    fi
  done
done
exit $fails
