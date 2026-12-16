#!/bin/sh
# Give the receiver's copied py3.12 runtime the _sqlite3 extension it lacks. Run as root on box2 by
# hear_rx_install.sh:  sh hear_rx_sqlite3.sh <runtime-dir>
# The bma_ml tree the runtime is copied from (python 3.12.16, onnxruntime, numpy) was assembled
# without py312-sqlite3, and the receiver imports sqlite3 at start: on 2026-12-16 hear_rx died with
# "ModuleNotFoundError: No module named '_sqlite3'" until the module was copied in by hand from the
# FreeBSD package. This is that step, pinned: the package by its sha256, the module by its own.
# The module links the host's /usr/local/lib/libsqlite3.so.0 (box2: sqlite3 3.50.2 from OPNsense).
# Idempotent: a module already in place with the pinned sha256 is kept and nothing is fetched.
set -eu
rt=$1
PKG_URL=${HEAR_RX_SQLITE3_PKG_URL:-'https://pkg.FreeBSD.org/FreeBSD:14:amd64/quarterly/All/Hashed/py312-sqlite3-3.12.16_10~2$nieymefi.pkg'}
PKG_SHA=535143077e20e6acb8c7cfc9a3ed357f2ee72b83a9ad0f186fc8bdf08536a017
SO_SHA=e0121acc697bee0a994290d478438445765bc6a2c12b5019a1dd430c6710aabe
MEMBER=/usr/local/lib/python3.12/site-packages/_sqlite3.cpython-312.so   # the package's own path
dst=$rt/root/usr/local/lib/python3.12/lib-dynload/_sqlite3.cpython-312.so

[ -d "$(dirname "$dst")" ] || { echo "no lib-dynload under $rt"; exit 1; }
if [ "$(sha256 -q "$dst" 2>/dev/null)" = "$SO_SHA" ]; then
	echo "_sqlite3 present"; exit 0
fi
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
fetch -q -o "$work/pkg" "$PKG_URL"
[ "$(sha256 -q "$work/pkg")" = "$PKG_SHA" ] || { echo "py312-sqlite3 package sha256 mismatch"; exit 1; }
tar -xOf "$work/pkg" "$MEMBER" > "$work/so"
[ "$(sha256 -q "$work/so")" = "$SO_SHA" ] || { echo "_sqlite3 module sha256 mismatch"; exit 1; }
chmod 0444 "$work/so"
mv "$work/so" "$dst.tmp" && mv "$dst.tmp" "$dst"
echo "_sqlite3 installed"
