#!/bin/sh
# install.sh - fetch hub-cluster and put `hub` on PATH.
# Works piped: curl -fsSL .../install.sh | sh
set -eu
REPO=${HUB_REPO:-ServerReset/hub-cluster}
DEST=${HUB_DEST:-/opt/hub-cluster}
PREFIX=${HUB_PREFIX:-/usr/local}

say() { echo "== $*"; }

if [ -f "$(dirname "$0")/hub" ] && [ -f "$(dirname "$0")/provision.py" ]; then
    SRC=$(cd "$(dirname "$0")" && pwd)
    say "installing from $SRC"
else
    TMP=$(mktemp -d)
    trap 'rm -rf "$TMP"' EXIT
    say "downloading $REPO"
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL "https://github.com/$REPO/archive/refs/heads/main.tar.gz" | tar -xz -C "$TMP"
    elif command -v wget >/dev/null 2>&1; then
        wget -qO- "https://github.com/$REPO/archive/refs/heads/main.tar.gz" | tar -xz -C "$TMP"
    else
        echo "need curl or wget" >&2; exit 1
    fi
    SRC=$(find "$TMP" -maxdepth 1 -type d -name 'hub-cluster-*' | head -1)
    [ -n "$SRC" ] || { echo "download failed" >&2; exit 1; }
fi

mkdir -p "$DEST"
cp -a "$SRC/." "$DEST/"
chmod +x "$DEST/hub" "$DEST"/*.sh "$DEST/hooks/"*.sh 2>/dev/null || true

mkdir -p "$PREFIX/bin" 2>/dev/null || true
if [ ! -w "$PREFIX/bin" ]; then
    PREFIX="$HOME/.local"
    mkdir -p "$PREFIX/bin"
fi
ln -sf "$DEST/hub" "$PREFIX/bin/hub" 2>/dev/null || true

say "installed to $DEST"
case ":$PATH:" in *":$PREFIX/bin:"*) ;; *) echo "add $PREFIX/bin to PATH" ;; esac
echo
echo "Next:"
echo "  hub provision --list"
echo "  sudo $DEST/install-standby.sh --self NAME --address IP --primary 192.168.86.100 --iface eth0"
echo "  hub status"
