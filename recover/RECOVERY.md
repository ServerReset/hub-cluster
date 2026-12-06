# Recover the hub — agent runbook

You are an agent asked to rebuild a Home Assistant OS (HAOS) hub from private
GitHub backups. This file is the only document you need. Work top to bottom.
Every command prints `STEP` / `[ok]` / `[fail]`; stop on `[fail]` and read the
failure branch at the end.

The machine you are on is the **recovery machine** (a laptop, another Pi, a
Proxmox VM). The dead machine is the **target**.

Repository: `ServerReset/pi-hub-backup` (private). Backups:
`ServerReset/pi-core-vault` (encrypted core) and `ServerReset/homelab-vault`
(encrypted full archive). All three are private.

## Recovery machine requirements

- **Linux or WSL2** for the full flow. macOS works for `fetch`, `provision` and
  `restore` if you write the card with Raspberry Pi Imager; `flash` needs
  `lsblk`/`blockdev` and is Linux-only.
- Python 3.8+, `openssl`, `tar`, `curl`. No pip packages.
- ~5 GB free disk (image + two backups).
- A card reader, the target SD/SSD, and the target connected to the same LAN.

---

## 0. What you need from the human (and nothing else)
Ask for these **only if they are not already in `recover/answers.env`**:

| Item | Why | Where |
|---|---|---|
| Offsite passphrase | decrypts both backup repos | password manager / `11-access.md` |
| GitHub token (read-only is enough) | download releases | password manager, or `gh auth token` |
| Target device path | the SD/SSD to overwrite (e.g. `/dev/sdX`) | `lsblk` |
| Wi-Fi SSID + PSK | only if the target uses Wi-Fi | `docs/02-network.md` (private) |
| Target board | only if restoring to different hardware | `os/manifest.json` |

Never echo the token or passphrase into a commit, a web page, a chat message or
a shell history file. Put them in `recover/answers.env` (git-ignored) or export
them in the shell.

```sh
cp recover/answers.env.example recover/answers.env
chmod 600 recover/answers.env
$EDITOR recover/answers.env
```

---

## 1. Read the backup's own facts

```sh
python3 recover/restore.py preflight
python3 recover/restore.py plan
```

`preflight` prints the platform, board, OS version and missing tools.
`plan` prints the exact sequence and the newest backup releases. If `plan` says
`platform=haos`, use **Path A**. If it says `platform=linux`, use **Path C**.

The machine-readable truth is `os/manifest.json`; the human-readable version is
`os/report.md`. `os/rebuild.md` is a generated narrative of the same steps.
`recover/machine.json` records the GitHub owner/repo names for this machine, so
the same kit works for other hosts without editing code.

---

## 2. Path A — HAOS on Raspberry Pi (the normal case)

### A1. Fetch and decrypt the backups

```sh
python3 recover/restore.py fetch --out /tmp/hub-restore
```

This downloads the newest `hub-*.tar.gz.enc` (full archive) and
`pi-core-*.tar.enc` (core), decrypts both with the offsite passphrase, and
extracts the full archive to `/tmp/hub-restore/vault/`. Expect 600–900 MB of
download. Verify it ends with `[ok] backups in /tmp/hub-restore`.

### A2. Flash HAOS

Find the target device first. **Double-check the size and model** — the next
command erases it.

```sh
lsblk -o NAME,SIZE,MODEL,LABEL,MOUNTPOINT
python3 recover/restore.py flash --device /dev/sdX --yes
```

`flash` resolves the HAOS image for the board in `os/manifest.json`
(`rpi5-64`, `rpi4-64`, `rpi3-64`, `yellow`, `green`, `generic-x86-64`, …),
downloads it from the official `home-assistant/operating-system` release,
prints its SHA-256, writes it with `xz | dd`, then calls `provision`.

If the exact OS version has no image for that board, the script automatically
falls back to the newest release that does and says so. You can be explicit:
`--board rpi4-64 --version 18.4`.

`provision` mounts the boot partition and writes:

- `CONFIG/authorized_keys` — public key for host SSH on port **22222**
  (generated as `recover-key` / `recover-key.pub` **in the current directory**
  if missing; keep `recover-key`, `restore` uses it);
- `CONFIG/network/homelab.nmconnection` — Wi-Fi from `answers.env` (skipped if
  you leave `WIFI_SSID` empty; then use Ethernet);
- optional static IP from `STATIC_IP` / `GATEWAY` / `DNS`.

To flash without a device (test the pipeline), use
`--image-out /tmp/haos.img`. To use an image you already downloaded, use
`--image-file haos_rpi5-64-18.5.img.xz`.

### A3. Boot and wait

Put the card in the target, connect power and network, then:

```sh
python3 recover/restore.py wait --timeout 1200
```

It polls `homeassistant.local:22222` and `192.168.86.100:22222` every 5 s. If it
times out, see **Failure branches** below.

### A4. Restore HA, the apps, and `/share`

```sh
python3 recover/restore.py restore --host homeassistant.local --vault /tmp/hub-restore --yes
```

What it does, in order:

1. verifies host SSH with `recover-key`;
2. uploads the core `.tar` to `/mnt/data/supervisor/backup/` and runs
   `ha backups reload` + `ha backups restore <slug> --no-progress`
   (Home Assistant, every app and their data — 5–15 minutes);
3. assembles a `share/` tree from the full archive (docs, tools, OpenCode,
   portal, nginx configs, projects, secrets) and uploads it to
   `/mnt/data/supervisor/`;
4. fixes ownership/permissions on `share/tools/secrets`;
5. restarts the SSH app so its `init_commands` start OpenCode, Caddy, the
   portal, cron and the hub helpers.

Do not interrupt step 2. `ha` may restart Home Assistant during the restore;
SSH on 22222 is the host and stays up.

### A5. Verify

```sh
python3 recover/restore.py verify --host homeassistant.local
```

Expected: `[ok] Home Assistant on :8123`, `[ok] host SSH :22222`,
`[ok] all checks passed`. Then check from the recovery machine:

```sh
curl -sk -o /dev/null -w '%{http_code}\n' https://homeassistant.local/      # 200
curl -sk -o /dev/null -w '%{http_code}\n' https://lordreset.duckdns.org/    # 200 (public box)
```

Open Home Assistant in a browser and confirm the dashboards/entities are back.
The hub's own scripts are at `/share/tools` on the target; run
`sh /share/tools/healthcheck.sh` through the SSH app if you need a full report.

---

## 3. Path B — HAOS on different hardware

The core backup is hardware-independent. Only the image and the network
keyfile change.

> **Architecture note:** the vault's agent runtime (`opencode`, `caddy`,
> `browse`) is built for the source architecture (aarch64 here). On an x86
> target, HA and the apps restore fine, but reinstall those binaries for x86
> (`opencode` release) before expecting the hub scripts to run.

- **Spare Pi 4 instead of Pi 5:** `--board rpi4-64` (HAOS 18.5 has rpi4).
- **x86 mini PC / VM:** use `--board generic-x86-64`. HAOS 18.5 only ships
  Raspberry Pi images, so the script will select the newest release that has
  `generic-x86-64` (currently 18.4) and tell you.
- **Home Assistant Green/Yellow:** `--board green` / `--board yellow`.

If the target uses Ethernet, delete/ignore `WIFI_SSID` and let DHCP assign an
address; use `--host <ip>` for the remaining commands.

---

## 4. Path C — generic Linux (non-HAOS)

`os/manifest.json` then has `platform.kind = "linux"`, with distro, package
manager and the manually-installed packages/services.

1. Install the same distro family (Debian/Ubuntu, Alpine, Fedora) on the target.
2. Fetch the vault: `python3 recover/restore.py fetch --out /tmp/hub-restore --no-core`.
3. As root on the target:

```sh
python3 recover/restore.py linux --vault /tmp/hub-restore --dry-run   # plan
python3 recover/restore.py linux --vault /tmp/hub-restore             # apply
```

This installs `platform.packages`, copies `share/` to `/share`, restores
`/data/.ssh` if present, and enables `platform.services`. Networking and
bootloader work are deliberately left visible for the human; the manifest lists
the interfaces and addresses to recreate.

---

## 5. Failure branches

| Symptom | Action |
|---|---|
| `preflight` says missing `ssh`/`scp` | install `openssh-client` |
| `fetch` 401/404 | token missing `repo` scope, or wrong account; use a read-only token with access to the three private repos |
| `fetch` decrypt fails | wrong passphrase; get it from the password manager |
| `flash` refuses: device mounted | `umount /dev/sdX*` and retry |
| `flash` refuses: root disk | you picked the disk running the recovery machine; pick the SD card |
| `wait` times out | check the CONFIG drive was written (`CONFIG/authorized_keys`), the Wi-Fi keyfile, and that the Pi booted (HDMI/serial). Try `--host <ip>` and a LAN scan |
| SSH `Permission denied` | the CONFIG file must be `authorized_keys` (no extension, LF, ASCII); re-run `provision --boot <mounted boot>` and reboot |
| Still no SSH after boot | use a screen+keyboard: at the `ha >` prompt type `login`, then `mkdir -p /root/.ssh && cat /mnt/boot/CONFIG/authorized_keys > /root/.ssh/authorized_keys && systemctl start dropbear` (or plug the CONFIG stick in and run `ha os import`) |
| `ha backups restore` fails | check free space (`df -h /mnt/data`), re-upload the core `.tar`, `ha backups reload`, retry; the backup must be a `.tar` from this repo |
| HA is up but `/share` is empty | re-run `restore` (it is idempotent); check `ls /mnt/data/supervisor/share` |
| Hub scripts do not start | restart the SSH app: `ha addons restart a0d7b954_ssh`; inspect `/share/opencode/start.log` |
| Lost the passphrase | the encrypted vaults are unreadable; the readable mirror still has docs/tools/config but not secrets |

Never "fix" a failed restore by flashing again without first reading the error:
the core backup is safe on GitHub; the target is disposable.

---

## 6. Command reference

```sh
python3 recover/restore.py preflight [--answers F] [--device /dev/sdX]
python3 recover/restore.py plan
python3 recover/restore.py fetch --out DIR [--no-core|--no-vault|--no-decrypt]
python3 recover/restore.py flash --device /dev/sdX [--board B] [--version V] [--yes]
python3 recover/restore.py flash --image-out FILE          # test only
python3 recover/restore.py provision --boot /mnt/boot [--pubkey F]
python3 recover/restore.py wait [--host H] [--timeout S]
python3 recover/restore.py restore --host H --vault DIR [--core F] [--yes]
python3 recover/restore.py verify --host H
python3 recover/restore.py linux --vault DIR [--root /] [--dry-run]
```

`--manifest` overrides `os/manifest.json` (useful when restoring a backup for a
different machine).

---

## 7. Definition of done

- `recover/restore.py verify` passes.
- HA answers on `:8123` and the portal answers on `https://lordreset.duckdns.org`.
- The SSH app is running; `/share/opencode/start.log` shows OpenCode started.
- `ha addons --raw-json` lists the same apps as `os/report.md`.
- The nightly backup runs again (`/share/tools/backup.log`), proving the loop is closed.

Report the result with: target board, HAOS version restored, core backup tag,
vault archive tag, and any check that failed.
