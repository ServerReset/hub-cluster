#!/bin/sh
# bootstrap-pi4.sh - finish the standby Pi 4 after its SD card has booted.
#
# Run on the PRIMARY (this hub) as root, once the Pi 4 is at 192.168.86.102 and
# its host SSH (port 22222) answers. The card was written by
# replica/pi4-sd-prep.py with CONFIG/authorized_keys and the static Ethernet IP.
#
#   sh /share/tools/replica/bootstrap-pi4.sh [192.168.86.102]
set -eu
HOST=${1:-192.168.86.102}
KEY=${2:-/data/.ssh/homelab_ed25519}
SSH="ssh -p 22222 -i $KEY -o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null"
SCP="scp -O -P 22222 -i $KEY -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null"
say() { echo "== $*"; }

say "waiting for host SSH on $HOST:22222"
i=0
until $SSH root@"$HOST" true 2>/dev/null; do
    i=$((i+1)); [ "$i" -gt 60 ] && { echo "no SSH after 5 min; check CONFIG/authorized_keys and Ethernet"; exit 1; }
    sleep 5
done

say "hostname + stop HA (standby must not run a second active HA)"
$SSH root@"$HOST" 'ha host options --hostname ha-standby || true; ha core stop || true'

say "copying the replica kit to /share/tools/replica"
tar -C /share/tools -czf - replica | $SSH root@"$HOST" \
    'mkdir -p /mnt/data/supervisor/share/tools && tar -xzf - -C /mnt/data/supervisor/share/tools'
$SSH root@"$HOST" 'mkdir -p /mnt/data/supervisor/share/replica/etc /mnt/data/supervisor/share/replica/var /mnt/data/supervisor/share/replica'

say "writing Pi 4 config, secrets and the start script"
python3 - <<'PY' > /tmp/pi4-replica.json
import json
c = json.load(open('/share/tools/replica/replica.json'))
c['self'] = 'pi4'
c.setdefault('failover', {})['hook_promote'] = 'hooks/promote-pi4.sh'
c['failover']['hook_demote'] = 'hooks/demote.sh'
c['failover']['auto'] = True
c['sync']['keep'] = 1
c['sync']['mode'] = 'tree'
c['sync']['dest'] = '/share/replica/var'
c['sync']['extract_skip'] = ['opencode-bin']
print(json.dumps(c, indent=1))
PY
$SCP /tmp/pi4-replica.json root@"$HOST":/mnt/data/supervisor/share/replica/etc/replica.json
$SCP /share/tools/replica/pi4-start.sh root@"$HOST":/mnt/data/supervisor/share/replica/start.sh
$SCP /share/tools/secrets/github.token root@"$HOST":/mnt/data/supervisor/share/replica/etc/github.token
$SCP /share/tools/secrets/offsite.passphrase root@"$HOST":/mnt/data/supervisor/share/replica/etc/offsite.passphrase
$SCP /data/.ssh/ai_pi_ed25519 root@"$HOST":/mnt/data/supervisor/share/replica/etc/id_ed25519
$SSH root@"$HOST" 'chmod 600 /mnt/data/supervisor/share/replica/etc/* /mnt/data/supervisor/share/replica/start.sh; chmod 755 /mnt/data/supervisor/share/replica/start.sh'

say "adding the community repo + installing Advanced SSH"
$SSH root@"$HOST" 'ha store add https://github.com/hassio-addons/repository >/dev/null 2>&1 || true; ha apps install a0d7b954_ssh || true'

say "writing add-on options (authorized keys + init_commands)"
KEYS=$(python3 - <<'PY'
import json
keys=[]
for p in ('/data/.ssh/homelab_ed25519.pub',):
    keys += [l.strip() for l in open(p) if l.strip()]
import subprocess
keys.append(subprocess.run(['ssh-keygen','-y','-f','/data/.ssh/ai_pi_ed25519'],capture_output=True,text=True).stdout.strip())
print(json.dumps(keys))
PY
)
python3 - "$KEYS" > /tmp/pi4-ssh-options.json <<'PY'
import json, sys
keys = json.loads(sys.argv[1])
opts = {
  "ssh": {"authorized_keys": keys, "username": "hassio", "password": "",
          "allow_agent_forwarding": False, "allow_remote_port_forwarding": False,
          "allow_tcp_forwarding": False, "sftp": False, "compatibility_mode": False},
  "zsh": True, "share_sessions": True,
  "packages": ["python3", "iputils", "rsync", "openssl"],
  "init_commands": ["/bin/sh /share/replica/start.sh"]
}
print(json.dumps(opts, indent=1))
PY
$SSH root@"$HOST" 'ha apps stop a0d7b954_ssh >/dev/null 2>&1 || true'
{ printf '{"options":'; cat /tmp/pi4-ssh-options.json; printf '}'; } > /tmp/pi4-ssh-wrapped.json
$SCP /tmp/pi4-ssh-wrapped.json root@"$HOST":/tmp/pi4-wrapped.json
$SSH root@"$HOST" 'python3 -' <<'PY'
import json, urllib.request
body = open("/tmp/pi4-wrapped.json", "rb").read()
tok = json.load(open("/mnt/data/supervisor/cli.json"))["access_token"]
req = urllib.request.Request(
    "http://172.30.32.2/addons/a0d7b954_ssh/options", data=body, method="POST",
    headers={"Authorization": "Bearer " + tok, "Content-Type": "application/json"})
try:
    with urllib.request.urlopen(req, timeout=60) as r:
        print("options:", r.read()[:200])
except Exception as e:
    print("options failed:", e)
PY
$SSH root@"$HOST" 'rm -f /tmp/pi4-wrapped.json; ha apps restart a0d7b954_ssh || true'

say "Pi 4 is bootstrapped. Verify from the primary:"
echo "  ssh -p 22 hassio@$HOST 'python3 /share/tools/replica/replica.py --config /share/replica/etc/replica.json status'"
echo "  ssh -p 22 hassio@$HOST 'sudo /share/replica/run.sh sync'"
echo "Then on the primary: python3 /share/tools/replica/replica.py status"
