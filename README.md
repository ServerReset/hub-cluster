# hub-cluster

A small, self-hosted **hub cluster** for a home lab. One primary keeps the
truth; any number of standbys keep a verified copy, answer DNS, and can take
over the LAN address when the primary dies.

Works on **Home Assistant OS** and **plain Linux** (Debian/Ubuntu, Alpine,
Fedora). No Kubernetes, no database, no cloud control plane.

> The live data lives in private repos (`pi-hub-backup`, `homelab-vault`,
> `pi-core-vault`). This repo is the **code** you install anywhere.

## Add a device — pick any of the three

### 1. Over the network (a Linux box you can SSH to)

From an enrolled node, or from a laptop that can reach the primary:

```sh
hub join --ssh root@192.168.86.104
```

It copies the kit, installs the agent, generates a key, registers the node,
enables a 12-hour sync and a 2-minute heartbeat, and starts the first sync.
Passwordless sudo or root SSH is required.

### 2. From an SD card or USB drive on Windows/Linux

On FLUFFY (Windows) or any Linux box:

```sh
hub provision --list
hub provision --disk 3 --yes --board rpi4-64 \
    --static-ip 192.168.86.102/24 --gw 192.168.86.1 --dns 192.168.86.216 \
    --pubkey pi4-authorized_keys
```

`--device /dev/sdX` on Linux, `--disk N` on Windows. It downloads the official
HAOS image for the board, writes it, and adds `CONFIG/authorized_keys` plus a
static Ethernet keyfile. Boot the Pi and finish with `hub join --ssh root@IP`.

**USB boot:** the same command works on a USB SSD (`--device /dev/sda`); a
Pi 4/5 can boot from it. That is the "set up a USB on one Pi, plug it into
another" path.

**CONFIG-only USB:** for a Pi that already runs HAOS, write just the carrier:

```sh
hub provision --config-usb /media/CONFIG --pubkey keys.txt \
    --static-ip 192.168.86.102/24 --gw 192.168.86.1 --dns 192.168.86.216
```

Plug it into the Pi, reboot, and HAOS imports the SSH key and network. Then
`hub join` over the network.

### 3. If everything is down

On any Windows or Linux PC:

```sh
# Linux / macOS
curl -fsSL https://raw.githubusercontent.com/ServerReset/hub-cluster/main/install.sh | sh
# Windows PowerShell
irm https://raw.githubusercontent.com/ServerReset/hub-cluster/main/install.ps1 | iex
```

Then provision a card/USB (`hub provision ...`) or recover the data:

```sh
hub recover fetch --out /tmp/hub-restore   # asks for the private-repo token + passphrase
```

The public repo contains no secrets; the token and offsite passphrase come from
your password manager.

## What it does

| Piece | Behaviour |
|---|---|
| Sync | Every 12 h a standby pulls a delta tree (`docs`, `tools`, `config`, `replica`, `recover`, secrets) plus the newest HA core backup. ~173 MB live + 179 MB core; archive mode is available for full copies. |
| Heartbeat | Every 2 min a standby checks the primary over SSH, HTTPS and Tailscale. |
| Failover | After 5 misses (~10 min) the highest-priority live standby claims the VIP (`192.168.86.100`), sends gratuitous ARP, starts a DNS forwarder to the surviving Pi-hole, a TLS failover page, and the agent on `:4443`. |
| Election | Lower `priority` wins. A live higher-priority standby keeps others passive. Scales to 10+ nodes. |
| HA | **Warm restore**, not active-active: on promotion a Pi restores the newest core backup and starts HA + apps (5–15 min). Two active HA instances would fight over the same devices. |
| Pi-hole | DNS survives independently on the Pi-hole node; the forwarder keeps `.100:53` answering after takeover. Extra Pi-holes join the sync from the config. |
| Recovery | `hub recover` downloads/decrypts the private vault and core, flashes HAOS, restores HA, and lays down `/share`. |

## Install on this box as a standby

```sh
curl -fsSL https://raw.githubusercontent.com/ServerReset/hub-cluster/main/install.sh | sh
sudo /opt/hub-cluster/install-standby.sh --self mybox --address 192.168.86.105 \
     --primary 192.168.86.100 --iface eth0
```

`--iface` is the interface that should hold the VIP after failover.

## Commands

```
hub provision ...    write HAOS + CONFIG (Windows/Linux/macOS)
hub join ...         enroll a Linux box
hub discover ...     find new HAOS hosts on the LAN (--join to enroll)
hub install ...      make this box a standby
hub status           cluster, VIP holder, snapshot, DNS
hub recover ...      fetch/decrypt/flash/restore
```

## Layout

```
hub                 cross-platform CLI
hub.cmd             Windows shim
provision.py        HAOS image + CONFIG writer
replica.py          sync / heartbeat / promote / demote
install-standby.sh  Linux installer (systemd or cron)
hooks/              promote/demote service start
recover/            agent runbook + restore.py
docs/ARCHITECTURE.md
```

## Limits, said plainly

- HA failover is a restore, not a live migration.
- The VIP is IPv4 ARP takeover on one L2 network; it does not span VLANs.
- A standby with a different CPU architecture needs its own agent binaries
  (the vault runtime is arch-specific).
- Two primaries on one LAN is a misconfiguration; use `hub status` before you
  promote by hand.

MIT licensed. Built for a house, not a datacenter.
