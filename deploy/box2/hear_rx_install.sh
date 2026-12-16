#!/bin/sh
# Install (not enable, not start) the dama-hear receiver and its tunnel connector on box2. Run as root on box2:
#   sh hear_rx_install.sh <app.tgz> <commit8>
# <app.tgz>: `git -c core.autocrlf=false archive <commit> hear tools/hear_heartbeat_receiver.py tools/hear_rx_credentials.py`.
# Idempotent. Writes nothing secret: credentials.json and tunnel.token are placed by separate phase-2 steps.
# Undo everything with hear_rx_rollback.sh.
set -eu
tgz=$1; sha=$2
case "$sha" in [0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]) ;; *) echo "commit8 must be 8 hex"; exit 2 ;; esac
here=$(cd "$(dirname "$0")" && pwd)
QUOTA=${HEAR_RX_QUOTA:-2G}
RUNTIME_SRC=${HEAR_RX_RUNTIME_SRC:-/opt/bma-ml/0d8c564a}     # the onnxruntime 1.30 / numpy 2.4.6 / py3.12 tree bma_ml runs
MODEL_URL=https://raw.githubusercontent.com/snakers4/silero-vad/v6.2/src/silero_vad/data/silero_vad.onnx
MODEL_SHA=1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3

# Everything this script creates is tagged, and hear_rx_rollback.sh removes only tagged things:
# users by this GECOS, the dataset by the dama:hear_rx user property, /opt/hear-rx and
# /usr/local/etc/hear_rx by a marker file.
TAG=dama-hear-rx-install
R=${HEAR_RX_ROOT:-}          # tests point this at a scratch tree; empty on box2

# Preflight, before anything is written: refuse to adopt anything of ours by name that we did not
# create, so a later rollback can never remove it.
for u in hearrx hearcf; do
	if id "$u" >/dev/null 2>&1 && [ "$(pw usershow "$u" | cut -d: -f8)" != "$TAG $u" ]; then
		echo "user $u exists and is not ours"; exit 1
	fi
done
if zfs list zroot/hear_rx >/dev/null 2>&1 && [ "$(zfs get -H -o value dama:hear_rx zroot/hear_rx)" != "$TAG" ]; then
	echo "zroot/hear_rx exists and is not ours"; exit 1
fi
for d in "$R/opt/hear-rx" "$R/usr/local/etc/hear_rx"; do
	if [ -e "$d" ] && [ "$(cat "$d/.dama-hear-rx-install" 2>/dev/null)" != "$TAG" ]; then
		echo "$d exists and is not ours"; exit 1
	fi
done

for u in hearrx hearcf; do
	id "$u" >/dev/null 2>&1 || pw useradd "$u" -c "$TAG $u" -d /nonexistent -s /usr/sbin/nologin -w no
done

if ! zfs list zroot/hear_rx >/dev/null 2>&1; then
	zfs create -o mountpoint=/var/db/hear_rx -o quota="$QUOTA" -o exec=off -o setuid=off -o devices=off \
		-o compression=lz4 -o atime=off -o com.sun:auto-snapshot=false -o dama:hear_rx="$TAG" zroot/hear_rx
fi
zfs set quota="$QUOTA" com.sun:auto-snapshot=false zroot/hear_rx
chown hearrx:hearrx /var/db/hear_rx; chmod 0700 /var/db/hear_rx

install -d -o root -g wheel -m 0755 /opt/hear-rx /opt/hear-rx/models
echo "$TAG" > /opt/hear-rx/.dama-hear-rx-install
if [ ! -d "/opt/hear-rx/app-$sha" ]; then
	install -d -o root -g wheel -m 0755 "/opt/hear-rx/app-$sha"
	tar -xzf "$tgz" -C "/opt/hear-rx/app-$sha"
	chown -R root:wheel "/opt/hear-rx/app-$sha"; chmod -R go-w "/opt/hear-rx/app-$sha"
fi
ln -sfn "app-$sha" /opt/hear-rx/app.new && mv -h /opt/hear-rx/app.new /opt/hear-rx/app

rt=/opt/hear-rx/runtime-$(basename "$RUNTIME_SRC")
if [ ! -d "$rt" ]; then
	cp -Rp "$RUNTIME_SRC" "$rt.tmp"
	sed -i '' "s|^R=.*|R=$rt/root/usr/local|" "$rt.tmp/bin/python"
	mv "$rt.tmp" "$rt"
fi
# The bma_ml tree has no _sqlite3 and the receiver cannot start without it; pinned, see the script.
sh "$here/hear_rx_sqlite3.sh" "$rt"
"$rt/bin/python" -c 'import sqlite3' || { echo "$rt cannot import sqlite3"; exit 1; }
ln -sfn "$(basename "$rt")" /opt/hear-rx/runtime.new && mv -h /opt/hear-rx/runtime.new /opt/hear-rx/runtime

m=/opt/hear-rx/models/silero_vad.onnx
if [ "$(sha256 -q "$m" 2>/dev/null)" != "$MODEL_SHA" ]; then
	fetch -q -o "$m.tmp" "$MODEL_URL"
	[ "$(sha256 -q "$m.tmp")" = "$MODEL_SHA" ] || { rm -f "$m.tmp"; echo "model sha256 mismatch"; exit 1; }
	chmod 0444 "$m.tmp"; mv "$m.tmp" "$m"
fi

install -d -o root -g hearrx -m 0750 /usr/local/etc/hear_rx
echo "$TAG" > /usr/local/etc/hear_rx/.dama-hear-rx-install
install -o root -g wheel -m 0555 "$here/hear_rx" /usr/local/etc/rc.d/hear_rx
install -o root -g wheel -m 0555 "$here/hear_rx_tunnel" /usr/local/etc/rc.d/hear_rx_tunnel
cat > /usr/local/etc/newsyslog.conf.d/hear_rx.conf <<'EOF'
/var/log/hear_rx/hear_rx.log           hearrx:hearrx 600 7 1024 * JC /var/run/hear_rx.pid 1
/var/log/hear_rx_tunnel/tunnel.log     hearcf:hearcf 600 7 1024 * JC /var/run/hear_rx_tunnel.pid 1
EOF

echo "installed app-$sha, $(basename "$rt"), model ok, quota $(zfs get -H -o value quota zroot/hear_rx);" \
	"hear_rx_enable=$(sysrc -n hear_rx_enable 2>/dev/null || echo unset)" \
	"hear_rx_tunnel_enable=$(sysrc -n hear_rx_tunnel_enable 2>/dev/null || echo unset)"
