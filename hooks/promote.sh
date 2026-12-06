#!/bin/sh
# promote.sh - runs on the standby after it claims the VIP.
# Keep this conservative: DNS must survive even if the hub agent needs work.
set -u
VIP=${1:-}
say() { echo "[promote] $*"; }

# 1. DNS: answer on the VIP by forwarding to the surviving Pi-hole.
for svc in replica-dns; do
    if systemctl list-unit-files "$svc.service" >/dev/null 2>&1; then
        systemctl start "$svc" 2>/dev/null && say "$svc started"
    fi
done

# 2. Hub-facing services, if this host has units for them.
for svc in replica-portal replica-opencode replica-web; do
    if systemctl list-unit-files "$svc.service" >/dev/null 2>&1; then
        systemctl start "$svc" 2>/dev/null && say "$svc started"
    fi
done

say "VIP $VIP claimed; HA is NOT running here (restore the core backup on an HAOS node)"
