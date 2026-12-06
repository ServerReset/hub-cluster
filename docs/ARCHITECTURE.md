# Architecture

```
            LAN 192.168.86.0/24
   ┌──────────────────────────────────────────────┐
   │                                              │
[primary]         [standby A]        [standby B]   ...
  .100              .102               .217
  HAOS              HAOS               Linux
  HA + apps         replica + Pi-hole replica + DNS
  agent/portal      core backup        failover page
   │                   │                  │
   └──── 12 h sync ────┴──────────────────┘
          (rsync delta + core)
```

## Roles

- **primary** — owns the service address (the "VIP"), runs HA and the hub.
- **standby** — keeps a verified copy, answers DNS on promotion, can restore HA
  if it is a HAOS node.
- Every node has a numeric `priority`; lower wins.

The VIP (`192.168.86.100`) is a normal IPv4 address. Only one node holds it.
The router's port forwards and every client keep using the same address.

## Sync

Two modes, selected per node:

- `tree` (default for new nodes): rsync the live hub tree (`docs`, `tools`,
  `config`, `replica`, `recover`, `portal`, `public`, `ssl-family`, `opencode
  config`) with deltas, plus the newest core backup from the private repo.
  173 MB + 179 MB in the reference deployment. This is what makes 10 Pis
  practical.
- `archive`: keep the full encrypted vault archive(s) for a complete offline
  copy. Used by the first standby / archive keeper.

Files that must not be copied (`/.venv*`, logs, caches) are excluded. Secrets
are copied with mode 600 by root and never leave the private network except in
the encrypted vault.

## Heartbeat and election

Every 2 minutes:

1. Probe the primary on `:22` (SSH app), `:443`, and Tailscale. Any answer =
   alive.
2. If dead, increment a counter. At 5 (about 10 minutes), check the VIP:
   - if another node holds it, stay passive;
   - if a higher-priority standby is alive, stay passive (it will promote);
   - otherwise claim it: `ip addr add VIP/24`, gratuitous ARP.
3. On promotion start the hook: DNS forwarder to the surviving Pi-hole, TLS
   failover page, and (on HAOS) restore the core backup and start HA.
4. When the primary answers again, demote: stop services, remove the VIP,
   reset the counter.

The primary itself never claims the VIP from a standby; it binds its static
address at boot and the standby's next pass releases it.

## DNS

The router's first resolver is the dedicated Pi-hole node (`.216`), the second
is the VIP. A Pi-hole outage is survived by `.216`; a primary outage is
survived by the forwarder on the VIP. Pi-hole instances can join the
bidirectional sync list in `replica.json` → `pihole.extra_instances`.

## Failure modes

| Failure | Result |
|---|---|
| Primary dies | VIP + DNS + agent in ~10 min; HA in 5–15 min if a HAOS standby restores |
| Standby dies | no impact; the primary and other standbys continue |
| Primary returns | standby releases the VIP within one watch interval |
| Proxmox dies | Pi-based standbys continue; VM-based ones are lost |
| Two standbys promote | priority + VIP-holder check prevents it in normal operation; use `hub status` |
| Disk full on a standby | sync fails loudly; it keeps the last good snapshot |

## Security

- The public repo has **no secrets**. Private repos need a token.
- Standby SSH keys are dedicated; the primary authorizes the public half.
- The offsite passphrase is only in the password manager and `/etc/replica`
  (600) on enrolled nodes.
- The VIP is not a security boundary; it is availability.

## Scaling notes

- 10 standbys at tree mode: ~1.7 GB live data each, deltas per 12 h are small;
  core is 179 MB per node when it changes (monthly).
- Archive mode is ~750 MB per node per 12 h; use it only on archive keepers.
- Heartbeat is 1 TCP check per 2 min per standby; negligible.
- Priorities: primary 10, preferred Pi standbys 20/30, sacrificial VMs 90.
