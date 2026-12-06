#!/bin/sh
# promote-pi4.sh - run on the standby Pi after it claims the VIP.
# This is the only node that can bring Home Assistant back without a human:
# restore the newest core backup (HA + apps + data) and start core.
set -u
BASE=/share/replica
say() { echo "[promote-pi4] $*"; }

CORE=$(ls -1t "$BASE"/var/snapshots/*/*.tar 2>/dev/null | head -1)
if [ -z "$CORE" ]; then
    say "no core backup in $BASE/var/snapshots; starting the existing config"
else
    say "restoring $(basename "$CORE") (this takes 5-15 minutes)"
    cp "$CORE" /backup/
    ha backups reload >/dev/null 2>&1 || true
    SLUG=$(basename "$CORE" .tar)
    ha backups restore "$SLUG" --no-progress || say "restore failed; check ha backups"
fi
ha core start >/dev/null 2>&1 || true
# Pi-hole (and any other app) comes back with the core restore
ha apps start 0da538cf_pihole >/dev/null 2>&1 || true
say "HA/Pi-hole started; DNS on the VIP answers from the Pi-hole app"
