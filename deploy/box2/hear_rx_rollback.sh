#!/bin/sh
# Remove what hear_rx_install.sh (and phase 2) put on box2, and nothing else. Run as root on box2:
#   sh hear_rx_rollback.sh
# Only tagged things go: users whose GECOS is "dama-hear-rx-install <user>", the dataset whose
# dama:hear_rx property is that tag, directories holding the install marker, rc scripts that
# PROVIDE hear_rx. Anything else of the same name is reported and kept.
# Deletes the receiver's state dataset (its SQLite ledger, any clip audio, staged uploads): nothing in
# it is kept elsewhere by design. The shared bma-ml runtime and every other service are untouched.
set -u
TAG=dama-hear-rx-install
R=${HEAR_RX_ROOT:-}          # tests point this at a scratch tree; empty on box2
DATASET=${HEAR_RX_DATASET:-zroot/hear_rx}
kept=0
keep() { echo "kept (not ours): $1"; kept=$((kept + 1)); }

service hear_rx_tunnel onestop 2>/dev/null
service hear_rx onestop 2>/dev/null
sysrc -x hear_rx_enable hear_rx_tunnel_enable 2>/dev/null

for f in "$R/usr/local/etc/rc.d/hear_rx" "$R/usr/local/etc/rc.d/hear_rx_tunnel"; do
	[ -e "$f" ] || continue
	if grep -q "^# PROVIDE: $(basename "$f")\$" "$f"; then rm -f "$f"; else keep "$f"; fi
done
f="$R/usr/local/etc/newsyslog.conf.d/hear_rx.conf"
if [ -e "$f" ]; then
	if grep -q "/var/log/hear_rx/hear_rx.log" "$f"; then rm -f "$f"; else keep "$f"; fi
fi

if zfs list "$DATASET" >/dev/null 2>&1; then
	if [ "$(zfs get -H -o value dama:hear_rx "$DATASET")" = "$TAG" ]; then
		zfs destroy -r "$DATASET"
	else
		keep "$DATASET"
	fi
fi

for d in "$R/opt/hear-rx" "$R/usr/local/etc/hear_rx"; do
	[ -e "$d" ] || continue
	if [ "$(cat "$d/.dama-hear-rx-install" 2>/dev/null)" = "$TAG" ]; then rm -rf "$d"; else keep "$d"; fi
done
# Log directories are created by the rc scripts under names only they use.
rm -rf "$R/var/log/hear_rx" "$R/var/log/hear_rx_tunnel"

for u in hearrx hearcf; do
	id "$u" >/dev/null 2>&1 || continue
	if [ "$(pw usershow "$u" | cut -d: -f8)" = "$TAG $u" ]; then pw userdel "$u"; else keep "user $u"; fi
done
echo "hear_rx rollback done; $kept item(s) kept as not ours"
