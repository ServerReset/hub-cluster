#!/bin/sh
# demote.sh - runs on the standby before it releases the VIP.
set -u
say() { echo "[demote] $*"; }
for svc in replica-dns replica-web replica-portal replica-opencode; do
    if systemctl list-unit-files "$svc.service" >/dev/null 2>&1; then
        systemctl stop "$svc" 2>/dev/null && say "$svc stopped"
    fi
done
say "services stopped; releasing the VIP"
