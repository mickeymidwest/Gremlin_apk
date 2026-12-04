#!/usr/bin/env bash
# Build the Go tools as static-ish release binaries into go/bin/ and install
# them to ~/.local/bin. Usage: go/install.sh [--no-install]
set -euo pipefail
cd "$(dirname "$0")"
GO="${GO:-$(command -v go || echo "$HOME/go/bin/go")}"
mkdir -p bin
for tool in strm-doctor magic-ctl magic-gateway; do
    (cd "$tool" && CGO_ENABLED=0 "$GO" build -trimpath -ldflags="-s -w" -o "../bin/$tool" .)
    echo "built go/bin/$tool"
done
if [ "${1:-}" != "--no-install" ]; then
    mkdir -p "$HOME/.local/bin"
    for tool in strm-doctor magic-ctl magic-gateway; do
        install -m 0755 "bin/$tool" "$HOME/.local/bin/$tool"
        echo "installed ~/.local/bin/$tool"
    done
fi
