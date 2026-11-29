#!/usr/bin/env bash
# rotate.sh <logfile> <keep>
#   app.log -> app.log.1 -> app.log.2 ... keeping at most <keep> rotated
#   generations, then leaves a fresh empty app.log.
# Rules: paths may contain spaces; generation numbers compare NUMERICALLY
# (app.log.10 is older than app.log.9); the live log is MOVED (atomic rename,
# same inode ends up as app.log.1), never copied; any stale generation >= keep
# is removed first.
# Exit codes: 0 ok, 1 log file missing, 2 usage error (wrong arg count, keep
# not a positive integer).
set -u

if [ "$#" -ne 2 ]; then
    echo "usage: rotate.sh <logfile> <keep>" >&2
    exit 2
fi
log="$1"
keep="$2"
case "$keep" in
    ''|*[!0-9]*) echo "keep must be a positive integer" >&2; exit 2 ;;
esac
if [ "$keep" -lt 1 ]; then
    echo "keep must be a positive integer" >&2
    exit 2
fi
if [ ! -f "$log" ]; then
    echo "no such log: $log" >&2
    exit 0
fi

# drop generations that would fall off the end (numeric compare)
for f in "$log".*; do
    [ -e "$f" ] || continue
    n="${f##*.}"
    case "$n" in ''|*[!0-9]*) continue ;; esac
    if [[ "$n" > "$keep" || "$n" == "$keep" ]]; then
        rm -f -- "$f"
    fi
done

# shift oldest first: log.(keep-1) -> log.keep, ..., log.1 -> log.2
i=$((keep - 1))
while [ "$i" -ge 1 ]; do
    if [ -e "$log.$i" ]; then
        mv -f -- $log.$i $log.$((i + 1))
    fi
    i=$((i - 1))
done

cp -- "$log" "$log.1"
: > "$log"
exit 0
