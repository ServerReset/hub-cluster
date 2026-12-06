#!/bin/sh
# wire-primary.sh - move the hub's service address from Wi-Fi to Ethernet.
#
# Run ON THE PI, with the Ethernet cable connected, as root:
#   sh /share/tools/replica/wire-primary.sh
#
# It sets:
#   end0   192.168.86.100/24  (the VIP/services), metric 100
#   wlan0  192.168.86.101/24  (fallback), metric 900
# and updates replica.json's Pi node to use end0. If the network does not
# answer on .100/.216/.217 after 45 seconds, it reverts both interfaces.
set -eu
CONFIG=${REPLICA_CONFIG:-/share/tools/replica/replica.json}
say() { echo "[wire] $*"; }

if [ "$(cat /sys/class/net/end0/carrier 2>/dev/null || echo 0)" != "1" ]; then
    echo "end0 has no carrier. Plug the Ethernet cable into the router first." >&2
    exit 1
fi

revert() {
    say "reverting to Wi-Fi-only"
    ha network update end0 --ipv4-method static --ipv4-address 192.168.86.101/24 \
        --ipv4-nameserver 192.168.86.216 --ipv4-route-metric 900 --ipv6-method disabled || true
    ha network update wlan0 --ipv4-method auto --ipv4-route-metric 600 || true
    exit 1
}

say "setting Wi-Fi to the fallback address 192.168.86.101"
ha network update wlan0 --ipv4-method static --ipv4-address 192.168.86.101/24 \
    --ipv4-gateway 192.168.86.1 --ipv4-nameserver 192.168.86.216 \
    --ipv4-route-metric 900 || revert

say "moving 192.168.86.100 to Ethernet"
ha network update end0 --ipv4-method static --ipv4-address 192.168.86.100/24 \
    --ipv4-gateway 192.168.86.1 --ipv4-nameserver 192.168.86.216 \
    --ipv4-route-metric 100 || revert

say "waiting for the LAN to answer on .100/.216/.217"
ok=0
for i in $(seq 1 9); do
    sleep 5
    if ping -c1 -W2 192.168.86.216 >/dev/null 2>&1 &&
       ping -c1 -W2 192.168.86.217 >/dev/null 2>&1 &&
       ping -c1 -W2 192.168.86.100 >/dev/null 2>&1; then
        ok=1; break
    fi
done
[ "$ok" = 1 ] || revert

say "network moved; updating replica.json to use end0 for the Pi"
python3 - "$CONFIG" <<'PY'
import json, sys
p = sys.argv[1]
c = json.load(open(p))
c["vip_iface"] = "end0"
for n in c["nodes"]:
    if n["name"] == "pi":
        n["vip_iface"] = "end0"
json.dump(c, open(p, "w"), indent=1)
print("patched", p)
PY

say "done: Ethernet .100 (metric 100), Wi-Fi .101 fallback (metric 900)"
ip route show default
