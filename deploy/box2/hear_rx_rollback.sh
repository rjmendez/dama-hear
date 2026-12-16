#!/bin/sh
# Remove everything hear_rx_install.sh (and phase 2) put on box2. Run as root on box2: sh hear_rx_rollback.sh
# Deletes the receiver's state dataset (its SQLite ledger, any clip audio, staged uploads): nothing in it is
# kept elsewhere by design. The shared bma-ml runtime and every other service are untouched.
set -u
service hear_rx_tunnel onestop 2>/dev/null
service hear_rx onestop 2>/dev/null
sysrc -x hear_rx_enable hear_rx_tunnel_enable 2>/dev/null
rm -f /usr/local/etc/rc.d/hear_rx /usr/local/etc/rc.d/hear_rx_tunnel /usr/local/etc/newsyslog.conf.d/hear_rx.conf
zfs list zroot/hear_rx >/dev/null 2>&1 && zfs destroy -r zroot/hear_rx
rm -rf /opt/hear-rx /usr/local/etc/hear_rx /var/log/hear_rx /var/log/hear_rx_tunnel
for u in hearrx hearcf; do id "$u" >/dev/null 2>&1 && pw userdel "$u"; done
echo "hear_rx removed: $(ls /usr/local/etc/rc.d | grep -c hear_rx) rc scripts, dataset $(zfs list -H zroot/hear_rx 2>/dev/null | wc -l | tr -d ' ')"
