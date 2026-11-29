#!/usr/bin/env bash
# Overnight: run the Zoids Battle v2 loop once the desktop server is idle.
# Skips immediately (exit 0, magic.service untouched) when the Settings Auto
# 4 AM Schedule is OFF/paused, a manual battle is running, or the user chatted
# in the last ZOID_ACTIVE_CHAT_GUARD_MIN (15) minutes. The idle-guard then
# defers up to 60m for any other in-flight work;
# `scripts/heavy.sh --gpu` stops magic.service + timers cleanly for VRAM and
# restores them automatically when the run finishes.
#
# One-shot:   bash deploy/zoid-nightly.sh
# Detached:   systemd-run --user --unit=magic-zoid --collect bash \
#               /home/mickey/Downloads/gremlin/deploy/zoid-nightly.sh
# Stop it early:  touch /home/mickey/Downloads/gremlin/data/zoid_stop
set -u
ROOT="${ZOID_ROOT:-/home/mickey/Downloads/gremlin}"
cd "$ROOT" || exit 1
PY="${ZOID_PYTHON:-venv/bin/python}"
export PYTHONPATH="${ZOID_PYTHONPATH:-$ROOT}${PYTHONPATH:+:$PYTHONPATH}"

MINUTES="${ZOID_MAX_WALL_MINUTES:-${ZOID_MINUTES:-45}}"
MAX_BOUTS="${ZOID_MAX_BOUTS:-8}"
MIN_IDLE_S="${ZOID_MIN_IDLE_S:-900}"
IDLE_POLL_S="${ZOID_IDLE_POLL_S:-300}"
IDLE_MAX_CHECKS="${ZOID_IDLE_MAX_CHECKS:-12}"

LOG="data/zoid/nightly-$(date +%Y%m%d).log"
mkdir -p data/zoid
exec >>"$LOG" 2>&1
echo "==================== $(date) start (bouts=${MAX_BOUTS}, wall=${MINUTES}m, min_idle=${MIN_IDLE_S}s) ===================="

TOKEN_VAL="${MAGIC_TOKEN:-}"
if [ -z "$TOKEN_VAL" ] && [ -r "data/server_token.txt" ]; then
  TOKEN_VAL="$(tr -d '\r\n' < data/server_token.txt 2>/dev/null || true)"
fi

# Pre-flight (SQLite only -- runs BEFORE systemctl/curl/heavy.sh, so a skip
# never touches magic.service): Settings' Auto 4 AM Schedule switch / app
# pause, a manual battle already running, and the active-chat guard (user
# chatted within ZOID_ACTIVE_CHAT_GUARD_MIN minutes, default 15).
# A preflight error falls through to "run" (the old idle-guard still applies).
PREFLIGHT="$("$PY" -c '
import sys
try:
    from magic_core import zoids_runner
    d, why = zoids_runner.nightly_preflight(sys.argv[1])
    print(d + " " + why)
except Exception as e:
    print("run preflight-error " + type(e).__name__)
' "$ROOT" 2>/dev/null || echo "run preflight-error")"
DECISION="${PREFLIGHT%% *}"
DETAIL="${PREFLIGHT#* }"
case "$DECISION" in
  schedule_disabled)
    echo "[zoid-nightly] skipped: schedule disabled (${DETAIL})"
    echo "==================== $(date) skipped (schedule disabled) ===================="
    exit 0 ;;
  already_running)
    echo "[zoid-nightly] skipped: ${DETAIL}"
    echo "==================== $(date) skipped (battle already running) ===================="
    exit 0 ;;
  user_active)
    echo "[zoid-nightly] skipped: user active in chat (${DETAIL})"
    echo "==================== $(date) skipped (user active in chat) ===================="
    exit 0 ;;
esac
echo "-- [preflight] ${PREFLIGHT} --"

if [ "${ZOID_DRY_RUN:-0}" = "1" ]; then
  echo "[zoid-nightly] dry-run: would start battle"
  exit 0
fi

# Pre-flight idle check before touching magic.service
if systemctl --user is-active --quiet magic.service 2>/dev/null; then
  attempt=1
  while [ "$attempt" -le "$IDLE_MAX_CHECKS" ]; do
    STATUS_JSON=""
    if [ -n "$TOKEN_VAL" ]; then
      STATUS_JSON="$(curl -fsS --max-time 5 -H "Authorization: Bearer $TOKEN_VAL" http://127.0.0.1:8765/status 2>/dev/null || true)"
    else
      STATUS_JSON="$(curl -fsS --max-time 5 http://127.0.0.1:8765/status 2>/dev/null || true)"
    fi

    if [ -z "$STATUS_JSON" ]; then
      echo "-- [idle-guard] /status unreachable or unauthenticated; proceeding safely --"
      break
    fi

    CHECK_OUT="$("$PY" -c '
import json, sys
try:
    d = json.loads(sys.stdin.read())
    idle = d.get("idle_seconds")
    busy = bool(d.get("busy", False))
    min_idle = float(sys.argv[1])
    active = busy or (idle is not None and float(idle) < min_idle)
    print(f"{1 if active else 0} {idle} {busy}")
except Exception:
    print("0 None False")
' "$MIN_IDLE_S" <<<"$STATUS_JSON" 2>/dev/null || echo "0 None False")"

    ACTIVE_FLAG="${CHECK_OUT%% *}"
    REST="${CHECK_OUT#* }"
    IDLE_VAL="${REST%% *}"
    BUSY_VAL="${REST#* }"

    if [ "$ACTIVE_FLAG" = "0" ]; then
      echo "-- [idle-guard] server idle (idle_seconds=${IDLE_VAL}, busy=${BUSY_VAL}) -- starting battle --"
      break
    fi

    if [ "$attempt" -ge "$IDLE_MAX_CHECKS" ]; then
      echo "-- [idle-guard] user still active after $((IDLE_MAX_CHECKS * IDLE_POLL_S / 60))m (idle_seconds=${IDLE_VAL}, busy=${BUSY_VAL}) -- skipping tonight --"
      echo "==================== $(date) skipped (active user) ===================="
      exit 0
    fi

    echo "-- [idle-guard] active session (idle_seconds=${IDLE_VAL}, busy=${BUSY_VAL}; need >=${MIN_IDLE_S}s), sleeping ${IDLE_POLL_S}s (${attempt}/${IDLE_MAX_CHECKS}) --"
    sleep "$IDLE_POLL_S"
    attempt=$((attempt + 1))
  done
fi

echo "-- zoid loop (coordinated via heavy.sh --gpu) --"
export MAGIC_APPROVAL_HEADLESS_DENY=1
./scripts/heavy.sh --gpu nice -n 10 ionice -c 2 -n 7 venv/bin/python zoid_loop.py --v2 --max-bouts "$MAX_BOUTS" --max-wall-minutes "$MINUTES" --rounds "${ZOID_ROUNDS:-200}"
ZOID_EXIT=$?

if [ "$ZOID_EXIT" -ne 0 ]; then
  echo "==================== $(date) FAILED (exit $ZOID_EXIT) ===================="
else
  echo "==================== $(date) done ===================="
fi
exit "$ZOID_EXIT"
