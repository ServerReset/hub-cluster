#!/bin/sh
# install-standby.sh - turn a Linux box or Raspberry Pi into a hub standby.
#
# Run as root on the standby:
#   sh install-standby.sh --self vm --address 192.168.86.217 --tailnet 100.84.9.11
#
# It installs the replica agent, a 12-hour sync timer, a 2-minute heartbeat
# timer (observe mode) and a DNS forwarder unit that starts only on promotion.
# It prints the SSH public key that must be added to the primary.
set -eu

SELF=""
ADDRESS=""
TAILNET=""
IFACE=""
DEST="/var/lib/replica"
PRIMARY="192.168.86.100"
NO_UNITS=0

while [ $# -gt 0 ]; do
    case "$1" in
        --self) SELF=$2; shift 2 ;;
        --address) ADDRESS=$2; shift 2 ;;
        --tailnet) TAILNET=$2; shift 2 ;;
        --iface) IFACE=$2; shift 2 ;;
        --primary) PRIMARY=$2; shift 2 ;;
        --dest) DEST=$2; shift 2 ;;
        --no-units) NO_UNITS=1; shift ;;
        *) echo "unknown arg $1" >&2; exit 2 ;;
    esac
done

[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
HERE=$(cd "$(dirname "$0")" && pwd)

say() { echo "== $*"; }

if command -v apt-get >/dev/null 2>&1; then
    say "installing Debian/Ubuntu packages"
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq rsync openssh-client iputils-arping dnsmasq curl >/dev/null
    # The packaged service binds all interfaces; the replica unit binds the VIP
    # only, and must stay stopped until promotion.
    systemctl disable --now dnsmasq >/dev/null 2>&1 || true
    systemctl mask dnsmasq >/dev/null 2>&1 || true
elif command -v apk >/dev/null 2>&1; then
    say "installing Alpine packages"
    apk add --no-cache rsync openssh-client iputils arping dnsmasq curl >/dev/null
elif command -v dnf >/dev/null 2>&1; then
    say "installing Fedora packages"
    dnf install -y -q rsync openssh-clients iputils dnsmasq curl >/dev/null
else
    echo "no supported package manager; install rsync, ssh, arping, dnsmasq, curl" >&2
fi

say "installing /opt/replica"
mkdir -p /opt/replica/hooks /etc/replica "$DEST"
cp -a "$HERE/replica.py" "$HERE/replica.json" /opt/replica/
cp -a "$HERE/hooks/." /opt/replica/hooks/ 2>/dev/null || true
mkdir -p /opt/replica/failover
cp -a "$HERE/failover.html" /opt/replica/failover/index.html 2>/dev/null || true
[ -f "$HERE/Caddyfile" ] && cp -a "$HERE/Caddyfile" /etc/replica/Caddyfile
chmod +x /opt/replica/hooks/*.sh 2>/dev/null || true
[ -f /etc/replica/replica.json ] || cp -a /opt/replica/replica.json /etc/replica/replica.json
chmod 700 /etc/replica

# Point this host's node entry at the real address without hand-editing JSON.
python3 - "$SELF" "$ADDRESS" "$TAILNET" "$IFACE" <<'PY'
import json, sys
self_name, addr, tailnet, iface = sys.argv[1:5]
p = "/etc/replica/replica.json"
c = json.load(open(p))
c["self"] = self_name or "auto"
for n in c["nodes"]:
    if n["name"] == self_name:
        if addr: n["address"] = addr
        if tailnet: n["tailnet"] = tailnet
        if iface: n["vip_iface"] = iface
json.dump(c, open(p, "w"), indent=1)
print("config self=", c["self"])
PY

if [ ! -f /etc/replica/id_ed25519 ]; then
    say "generating the sync SSH key"
    ssh-keygen -t ed25519 -N "" -f /etc/replica/id_ed25519 -C "replica-${SELF:-standby}" >/dev/null
fi
chmod 600 /etc/replica/id_ed25519

if [ "$NO_UNITS" = 0 ] && command -v systemctl >/dev/null 2>&1; then
    say "installing systemd timers"
    cat > /etc/systemd/system/replica-sync.service <<'EOF'
[Unit]
Description=Homelab standby sync
After=network-online.target
Wants=network-online.target
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 /opt/replica/replica.py --config /etc/replica/replica.json sync
Nice=10
IOSchedulingClass=idle
EOF
    cat > /etc/systemd/system/replica-sync.timer <<'EOF'
[Unit]
Description=Sync the hub backup every 12 hours
[Timer]
OnCalendar=*-*-* 00/12:17:00
RandomizedDelaySec=300
Persistent=true
[Install]
WantedBy=timers.target
EOF
    cat > /etc/systemd/system/replica-watch.service <<'EOF'
[Unit]
Description=Homelab failover heartbeat (one pass)
After=network-online.target
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 /opt/replica/replica.py --config /etc/replica/replica.json watch --once
EOF
    cat > /etc/systemd/system/replica-watch.timer <<'EOF'
[Unit]
Description=Homelab failover heartbeat every 2 minutes
[Timer]
OnCalendar=*:0/2
Persistent=true
[Install]
WantedBy=timers.target
EOF
    # DNS forwarder: only started by the promote hook. Binds the VIP.
    VIP=$(python3 -c 'import json;print(json.load(open("/etc/replica/replica.json"))["vip"])')
    UP=$(python3 -c 'import json;print(json.load(open("/etc/replica/replica.json"))["dns"]["upstream"])')
    cat > /etc/systemd/system/replica-dns.service <<EOF
[Unit]
Description=DNS forwarder for the failover VIP
After=network-online.target
[Service]
ExecStart=/usr/sbin/dnsmasq --keep-in-foreground --no-resolv --no-hosts --bind-interfaces --listen-address=$VIP --server=$UP --port=53
Restart=on-failure
[Install]
WantedBy=multi-user.target
EOF
    if command -v caddy >/dev/null 2>&1 && [ -f /etc/replica/Caddyfile ]; then
        cat > /etc/systemd/system/replica-web.service <<EOF
[Unit]
Description=Failover web page on the VIP
After=network-online.target
[Service]
Environment=REPLICA_VIP=$VIP
ExecStart=/usr/bin/caddy run --config /etc/replica/Caddyfile --adapter caddyfile
Restart=on-failure
[Install]
WantedBy=multi-user.target
EOF
        say "replica-web unit created (starts on promotion)"
    fi
    systemctl daemon-reload
    systemctl enable --now replica-sync.timer replica-watch.timer >/dev/null 2>&1 || true
    say "timers: $(systemctl is-enabled replica-sync.timer replica-watch.timer 2>/dev/null | tr '\n' ' ')"
elif command -v crontab >/dev/null 2>&1; then
    say "installing cron entries (no systemd)"
    ( crontab -l 2>/dev/null | grep -v 'replica.py' ; \
      echo "17 */12 * * * /usr/bin/python3 /opt/replica/replica.py --config /etc/replica/replica.json sync >> /var/log/replica.log 2>&1" ; \
      echo "*/2 * * * * /usr/bin/python3 /opt/replica/replica.py --config /etc/replica/replica.json watch --once >> /var/log/replica.log 2>&1" ) | crontab -
fi

say "standby installed"
echo
echo "Add this public key to the primary's /data/.ssh/authorized_keys:"
echo
cat /etc/replica/id_ed25519.pub
echo
echo "Then test:"
echo "  python3 /opt/replica/replica.py --config /etc/replica/replica.json status"
echo "  python3 /opt/replica/replica.py --config /etc/replica/replica.json sync"
echo "Failover is in observe mode. Enable after a test:"
echo "  python3 /opt/replica/replica.py --config /etc/replica/replica.json enable-auto"
