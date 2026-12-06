#!/bin/sh
# pi4-start.sh - init_commands for the standby's SSH add-on.
# Keeps the replica agent running on a HAOS box where /etc and /opt are
# ephemeral: everything lives in /share/replica.
set -u
BASE=/share/replica
mkdir -p "$BASE/var" "$BASE/etc"

cat > "$BASE/run.sh" <<'EOS'
#!/bin/sh
export REPLICA_CONFIG=/share/replica/etc/replica.json
export REPLICA_STATE=/share/replica/var
export REPLICA_KEY=/share/replica/etc/id_ed25519
export REPLICA_TOKEN_FILE=/share/replica/etc/github.token
export REPLICA_PASSPHRASE_FILE=/share/replica/etc/offsite.passphrase
export REPLICA_LOG=/share/replica/replica.log
exec /usr/bin/python3 /share/tools/replica/replica.py "$@"
EOS
chmod +x "$BASE/run.sh"

# cron inside the add-on; recreated on every start, so options survive updates
( crontab -l 2>/dev/null | grep -v '/share/replica/run.sh' ; \
  echo "17 */12 * * * /share/replica/run.sh sync >> /share/replica/replica.log 2>&1" ; \
  echo "*/2 * * * * /share/replica/run.sh watch --once >> /share/replica/replica.log 2>&1" ) | crontab -
pgrep crond >/dev/null 2>&1 || crond -b 2>/dev/null || true
"$BASE/run.sh" watch --once >> "$BASE/replica.log" 2>&1 || true
