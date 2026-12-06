#!/usr/bin/env python3
"""restore.py - rebuild a Home Assistant OS (or Linux) hub from the private
GitHub backups, with as few human decisions as possible.

This script is meant to be run on the *recovery machine* (a laptop, another Pi,
a Proxmox VM), not on the dead machine. It is stdlib-only Python 3 and shells
out to standard tools (curl is not required; urllib is used).

Typical agent flow:
    python3 recover/restore.py preflight
    python3 recover/restore.py plan
    python3 recover/restore.py fetch --out /tmp/hub-restore
    python3 recover/restore.py flash --device /dev/sdX --answers recover/answers.env
    python3 recover/restore.py wait
    python3 recover/restore.py restore --host homeassistant.local --vault /tmp/hub-restore

Every command is idempotent where it can be, prints a clear STEP line, and
exits non-zero on a real failure. `--dry-run` prints the plan without touching
disks or the network beyond GitHub/HA.

The full runbook is recover/RECOVERY.md. Secrets (GitHub token, offsite
passphrase, Wi-Fi PSK) are never stored in this repo; they come from
recover/answers.env, the environment, or a prompt.
"""
import argparse
import hashlib
import json
import lzma
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

try:
    MACHINE = json.load(open(os.path.join(HERE, "machine.json")))
except Exception:
    MACHINE = {}

OWNER = MACHINE.get("owner") or os.environ.get("GITHUB_OWNER", "ServerReset")
MIRROR = MACHINE.get("mirror") or os.environ.get("MIRROR_REPO", "pi-hub-backup")
CORE_REPO = MACHINE.get("core_repo") or os.environ.get("CORE_REPO", "pi-core-vault")
VAULT_REPO = MACHINE.get("vault_repo") or os.environ.get("VAULT_REPO", "homelab-vault")
API = "https://api.github.com"
IMAGE_REPO = "home-assistant/operating-system"
DEFAULT_HOST = "homeassistant.local"
HOST_PORT = 22222
HA_PORT = 8123

BOARD_ALIASES = {
    "raspberrypi5-64": "rpi5-64", "pi5": "rpi5-64",
    "raspberrypi4-64": "rpi4-64", "pi4": "rpi4-64",
    "raspberrypi3-64": "rpi3-64", "pi3": "rpi3-64",
    "home-assistant-yellow": "yellow", "home-assistant-green": "green",
    "x86_64": "generic-x86-64", "amd64": "generic-x86-64",
    "arm64": "generic-aarch64",
}


# ---------------------------------------------------------------- output ----
def step(msg):
    print(f"\n== {msg}", flush=True)


def ok(msg):
    print(f"   [ok] {msg}", flush=True)


def info(msg):
    print(f"   {msg}", flush=True)


def warn(msg):
    print(f"   [warn] {msg}", flush=True)


def die(msg, code=1):
    print(f"   [fail] {msg}", file=sys.stderr, flush=True)
    sys.exit(code)


def run(cmd, check=True, cwd=None, timeout=1800, stream=False, env=None):
    e = dict(os.environ)
    e.update(env or {})
    if stream:
        p = subprocess.run(cmd, cwd=cwd, timeout=timeout, env=e)
        if check and p.returncode:
            die(f"command failed ({p.returncode}): {' '.join(cmd)}")
        return p.returncode
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                       timeout=timeout, env=e)
    if check and p.returncode:
        die(f"command failed ({p.returncode}): {' '.join(cmd)}\n{p.stdout[-500:]}{p.stderr[-500:]}")
    return p.stdout.strip()


def which(name):
    return shutil.which(name)


# ------------------------------------------------------------------ data ----
def load_env(path=None):
    """Read KEY=VALUE files (answers.env). Environment wins."""
    vals = {}
    for p in [path, os.path.join(HERE, "answers.env"), os.path.join(ROOT, "recover", "answers.env")]:
        if p and os.path.isfile(p):
            for line in open(p, encoding="utf-8"):
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                vals[k.strip()] = v.strip().strip('"').strip("'")
            break
    for k in list(vals):
        if os.environ.get(k):
            vals[k] = os.environ[k]
    return vals


def manifest(path=None):
    for p in [path, os.path.join(ROOT, "os", "manifest.json")]:
        if p and os.path.isfile(p):
            return json.load(open(p))
    die("os/manifest.json not found - run from the root of the pi-hub-backup clone")


def github_token(env):
    tok = (env.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
           or os.environ.get("GITHUB_TOKEN"))
    if tok:
        return tok.strip()
    for p in (env.get("GITHUB_TOKEN_FILE"), os.path.expanduser("~/.config/homelab/github.token"),
              os.path.join(HERE, "github.token")):
        if p and os.path.isfile(p):
            return open(p).read().strip()
    die("no GitHub token: set GITHUB_TOKEN, GITHUB_TOKEN_FILE in answers.env, "
        "or put a read-only token in recover/github.token")


def passphrase(env):
    p = env.get("OFFSITE_PASSPHRASE")
    if p:
        return p
    f = env.get("OFFSITE_PASSPHRASE_FILE")
    if f and os.path.isfile(f):
        return open(f).read().strip()
    die("no offsite passphrase: set OFFSITE_PASSPHRASE or OFFSITE_PASSPHRASE_FILE "
        "(it is in your password manager, not in this repo)")


def gh(path, token, raw=False, method="GET"):
    req = urllib.request.Request(
        API + path, method=method,
        headers={"Authorization": "Bearer " + token,
                 "Accept": "application/octet-stream" if raw else "application/vnd.github+json",
                 "User-Agent": "homelab-recovery/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"GitHub {e.code} {path}: {e.read()[:200]!r}")
    return data if raw else (json.loads(data) if data.strip() else {})


def asset_of(repo, token, want_vault=False):
    """Newest release asset, skipping empty/interrupted releases."""
    rels = gh(f"/repos/{OWNER}/{repo}/releases?per_page=100", token)
    rels = [r for r in rels if r.get("assets")]
    if want_vault:
        rels = [r for r in rels if any(a["name"].startswith("hub-") for a in r["assets"])]
    if not rels:
        die(f"{OWNER}/{repo} has no release with an asset")
    rels.sort(key=lambda r: r.get("tag_name", ""), reverse=True)
    r = rels[0]
    a = r["assets"][0]
    return {"tag": r["tag_name"], "id": a["id"], "name": a["name"],
            "size": a["size"], "repo": repo}


def download(repo, asset, dest, token):
    url = f"https://api.github.com/repos/{OWNER}/{repo}/releases/assets/{asset['id']}"
    req = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + token,
        "Accept": "application/octet-stream",
        "User-Agent": "homelab-recovery/1.0"})
    total = asset["size"]
    done = 0
    last = -5
    with urllib.request.urlopen(req, timeout=300) as r, open(dest, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            pct = int(100 * done / total) if total else 0
            if pct >= last + 5:
                print(f"   {os.path.basename(dest)} {done/1e6:.0f}/{total/1e6:.0f} MB ({pct}%)",
                      flush=True)
                last = pct
    return dest


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def decrypt(src, dst, phrase):
    run(["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000",
         "-in", src, "-out", dst, "-pass", "pass:" + phrase])


# ------------------------------------------------------------- platform -----
def platform(m=None):
    m = m or manifest()
    return m.get("platform", {"kind": "haos", "board": m.get("board"),
                              "os_version": m.get("os", {}).get("version")})


def board_of(m):
    p = m.get("platform", {})
    b = (p.get("board") or m.get("board") or "").strip().lower()
    return BOARD_ALIASES.get(b, b)


def version_of(m):
    p = m.get("platform", {})
    return (p.get("os_version") or m.get("os", {}).get("version") or "").strip()


# ------------------------------------------------------------- preflight ----
def cmd_preflight(args):
    env = load_env(args.answers)
    m = manifest(args.manifest)
    p = platform(m)
    step("preflight")
    info(f"repo {os.path.basename(ROOT)}")
    info(f"manifest: platform={p.get('kind')} board={board_of(m) or '-'} "
         f"version={version_of(m) or '-'} arch={p.get('arch') or '-'}")
    info(f"generated {m.get('generated')}")

    need = ["python3", "openssl", "tar", "curl"]
    if p.get("kind") == "haos":
        need += ["ssh", "scp"]
    if args.device:
        need += ["dd", "lsblk"]
    missing = [t for t in need if not which(t)]
    if missing:
        warn("missing tools: " + ", ".join(missing))
        if p.get("kind") == "haos" and ("ssh" in missing or "scp" in missing):
            die("install openssh-client before continuing")
    else:
        ok("required tools present")

    if p.get("kind") == "haos":
        if not (env.get("GITHUB_TOKEN") or env.get("GITHUB_TOKEN_FILE")
                or os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
                or os.path.isfile(os.path.join(HERE, "github.token"))):
            warn("no GitHub token configured (needed for fetch)")
        if not (env.get("OFFSITE_PASSPHRASE") or env.get("OFFSITE_PASSPHRASE_FILE")):
            warn("no offsite passphrase configured (needed for fetch)")
        info("restore path: flash HAOS image -> CONFIG/authorized_keys -> "
             "ssh :22222 -> core backup -> /share payload")
    else:
        info("restore path: install packages -> copy /share -> enable services")
    if args.device:
        info(f"target device: {args.device}")
    ok("preflight complete")


# ----------------------------------------------------------------- plan -----
def cmd_plan(args):
    m = manifest(args.manifest)
    p = platform(m)
    step("restore plan")
    if p.get("kind") == "haos":
        info(f"1. flash HAOS {version_of(m) or 'latest'} for {board_of(m) or 'auto'} "
             f"to the target SD/SSD")
        info("2. write CONFIG/authorized_keys (+ Wi-Fi keyfile) on the boot partition")
        info(f"3. boot, wait for {DEFAULT_HOST}:{HOST_PORT}")
        info("4. upload the core backup, run: ha backups restore <slug>")
        info("5. extract the /share payload from the vault archive")
        info("6. restart the SSH app so its init_commands start the hub")
        info("7. verify HA, portal, OpenCode")
        tok = (load_env(args.answers).get("GITHUB_TOKEN")
               or os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"))
        if tok:
            for repo, label in ((VAULT_REPO, "vault"), (CORE_REPO, "core")):
                try:
                    a = asset_of(repo, tok, want_vault=(label == "vault"))
                    info(f"   {label}: {a['tag']} / {a['name']} ({a['size']/1e6:.0f} MB)")
                except Exception as e:
                    warn(f"{label}: {e}")
        else:
            warn("no GitHub token in the environment/answers; release list not checked")
    else:
        info(f"platform: {p.get('distro')} ({p.get('package_manager')})")
        info("1. install the OS listed in os/manifest.json (any matching Linux)")
        info("2. run: python3 recover/restore.py linux --vault DIR")
        info("3. reboot / enable services, then verify")
    ok("plan printed")


# ---------------------------------------------------------------- fetch -----
def newest_vault(token):
    return asset_of(VAULT_REPO, token, want_vault=True)


def newest_core(token):
    return asset_of(CORE_REPO, token)


def cmd_fetch(args):
    env = load_env(args.answers)
    tok = github_token(env)
    phrase = passphrase(env)
    out = os.path.abspath(args.out)
    os.makedirs(out, exist_ok=True)
    step("fetch backups")
    plan = []
    if not args.no_vault:
        plan.append(("vault", newest_vault(tok)))
    if not args.no_core:
        try:
            plan.append(("core", newest_core(tok)))
        except SystemExit:
            warn("no core backup found yet; continuing with the vault only")
    for label, a in plan:
        enc = os.path.join(out, a["name"])
        if not os.path.isfile(enc) or os.path.getsize(enc) != a["size"]:
            info(f"{label}: downloading {a['name']} ({a['size']/1e6:.0f} MB)")
            download(a["repo"], a, enc, tok)
        else:
            ok(f"{label}: already downloaded {a['name']}")
        if args.no_decrypt:
            continue
        tar_path = enc[:-4] if enc.endswith(".enc") else enc + ".tar"
        if not os.path.isfile(tar_path) or os.path.getmtime(tar_path) < os.path.getmtime(enc):
            info(f"{label}: decrypting")
            decrypt(enc, tar_path, phrase)
        ok(f"{label}: {tar_path} ({os.path.getsize(tar_path)/1e6:.0f} MB)")
        if label == "vault":
            stage = os.path.join(out, "vault")
            if not os.path.isdir(stage):
                os.makedirs(stage)
                info("extracting vault")
                with tarfile.open(tar_path, "r:gz") as t:
                    try:
                        t.extractall(stage, filter="data")
                    except TypeError:          # Python < 3.12
                        t.extractall(stage)
            ok(f"vault extracted: {stage}")
    with open(os.path.join(out, "fetch.json"), "w") as f:
        json.dump({"when": datetime.now(timezone.utc).isoformat(),
                   "assets": {k: v["tag"] for k, v in plan}}, f, indent=1)
    ok(f"backups in {out}")
    ok("next: python3 recover/restore.py flash --device /dev/sdX --answers recover/answers.env")


# ---------------------------------------------------------------- flash -----
def haos_image(board, version, token, outdir):
    """Find haos_<board>-<version>.img.xz; fall back to the newest tag that has it."""
    def find(tag):
        try:
            rel = gh(f"/repos/{IMAGE_REPO}/releases/tags/{tag}", token)
        except RuntimeError:
            return None
        for a in rel.get("assets", []):
            if a["name"] == f"haos_{board}-{tag}.img.xz":
                return {"tag": tag, "name": a["name"],
                        "url": a["browser_download_url"], "size": a["size"]}
        return None

    hit = find(version) if version else None
    if hit:
        return hit
    rels = gh(f"/repos/{IMAGE_REPO}/releases?per_page=20", token)
    for rel in rels:
        if rel.get("prerelease") or rel.get("draft"):
            continue
        tag = rel["tag_name"]
        for a in rel.get("assets", []):
            if a["name"] == f"haos_{board}-{tag}.img.xz":
                warn(f"HAOS {version} has no image for {board}; using {tag}")
                return {"tag": tag, "name": a["name"],
                        "url": a["browser_download_url"], "size": a["size"]}
    die(f"no HAOS image for board '{board}'. Use --board with one of: "
        "rpi3-64, rpi4-64, rpi5-64, yellow, green, generic-x86-64, "
        "generic-aarch64, odroid-n2, khadas-vim3")


def write_image(img, dest):
    written = 0
    with lzma.open(img, "rb") as src, open(dest, "wb") as dst:
        while True:
            chunk = src.read(4 << 20)
            if not chunk:
                break
            dst.write(chunk)
            written += len(chunk)
            if written % (512 << 20) < (4 << 20):
                print(f"\r   {written/1e9:.1f} GB written", end="", flush=True)
        dst.flush()
        os.fsync(dst.fileno())
    print()
    return written


def cmd_flash(args):
    env = load_env(args.answers)
    m = manifest(args.manifest)
    p = platform(m)
    if p.get("kind") != "haos" and not args.force:
        die("manifest says this is not Home Assistant OS; use the 'linux' command")
    board = args.board or board_of(m)
    version = args.version or version_of(m)
    if not board:
        die("cannot determine the board; pass --board (rpi5-64, rpi4-64, ...)")
    src_arch = (m.get("platform") or {}).get("arch")
    if src_arch == "aarch64" and board.startswith(("generic-x86", "x86", "amd64")):
        warn("this backup's agent runtime is aarch64; HA/apps restore fine, "
             "but reinstall the opencode/caddy/browse binaries for x86")
    step(f"flash HAOS {version or 'latest'} for {board}")

    cache = os.path.join(args.cache or os.getcwd(), "")
    os.makedirs(cache, exist_ok=True)
    if args.image_file:
        img = os.path.abspath(args.image_file)
        ok(f"using local image {img}")
    else:
        tok = github_token(env)
        meta = haos_image(board, version, tok, cache)
        img = os.path.join(cache, meta["name"])
        if os.path.isfile(img) and os.path.getsize(img) == meta["size"]:
            ok(f"cached {meta['name']}")
        else:
            info(f"downloading {meta['name']} ({meta['size']/1e6:.0f} MB)")
            run(["curl", "-L", "--fail", "-o", img + ".part", meta["url"]], timeout=3600,
                stream=True)
            os.replace(img + ".part", img)
            ok(f"downloaded {img}")
        digest = sha256(img)
        info(f"sha256 {digest}")
        if args.sha256 and args.sha256.lower() != digest:
            die("image checksum mismatch")
        open(img + ".sha256", "w").write(digest + "  " + os.path.basename(img) + "\n")

    if args.image_out:
        info(f"writing to file {args.image_out} (test mode)")
        write_image(img, args.image_out)
        ok(f"wrote {args.image_out}")
        return

    if not args.device:
        die("no --device given (e.g. /dev/sdX); use --image-out for a dry run")
    dev = os.path.realpath(args.device)
    if not os.path.exists(dev):
        die(f"{dev} does not exist")
    if not args.yes:
        die(f"refusing to overwrite {dev} without --yes (this destroys the card)")
    # refuse mounted devices and the disk that hosts /
    mounts = open("/proc/mounts").read()
    if any(line.split()[0].startswith(dev) for line in mounts.splitlines() if line.strip()):
        die(f"{dev} (or a partition) is mounted; unmount it first")
    try:
        size = int(run(["blockdev", "--getsize64", dev]))
    except SystemExit:
        size = 0
    if size and size < 4_000_000_000:
        die(f"{dev} is only {size/1e9:.1f} GB; HAOS needs at least 4 GB")
    root_src = run(["findmnt", "-n", "-o", "SOURCE", "/"], check=False)
    if root_src and os.path.realpath(root_src).startswith(dev):
        die(f"{dev} contains the running root filesystem")

    info(f"writing {img} -> {dev}")
    write_image(img, dev)
    run(["sync"])
    run(["partprobe", dev], check=False)
    ok(f"flashed {dev}")
    if args.answers:
        cmd_provision(argparse.Namespace(boot=None, device=dev, answers=args.answers,
                                         pubkey=args.pubkey, force=args.force))
    else:
        info("next: mount the boot partition and run:")
        info(f"  python3 recover/restore.py provision --device {dev}")


# ------------------------------------------------------------ provision -----
def find_boot(device):
    out = run(["lsblk", "-J", "-o", "NAME,LABEL,PATH,FSTYPE"], check=False)
    try:
        for d in json.loads(out)["blockdevices"]:
            for c in d.get("children") or []:
                if c.get("path", "").startswith(os.path.realpath(device)) and \
                        (c.get("label") or "").lower() in ("hassos-boot", "boot"):
                    return c["path"]
    except Exception:
        pass
    return None


def cmd_provision(args):
    env = load_env(args.answers)
    step("provision the boot partition")
    boot = args.boot
    auto = False
    if not boot:
        if not args.device:
            die("give --boot /mnt/boot (or --device after flash)")
        if os.geteuid() != 0:
            die("mounting needs root; re-run with sudo, or mount the boot "
                "partition yourself and pass --boot /mnt/boot")
        part = find_boot(args.device)
        if not part:
            die("could not find the HAOS boot partition; mount it and pass --boot")
        boot = tempfile.mkdtemp(prefix="haos-boot-")
        run(["mount", part, boot])
        auto = True
    cfg = os.path.join(boot, "CONFIG")
    os.makedirs(cfg, exist_ok=True)
    os.makedirs(os.path.join(cfg, "network"), exist_ok=True)

    key = args.pubkey or env.get("SSH_PUBKEY") or os.path.join(os.getcwd(), "recover-key.pub")
    if not os.path.isfile(key):
        priv = os.path.join(os.getcwd(), "recover-key")
        info("generating a recovery SSH key (recover-key / recover-key.pub)")
        run(["ssh-keygen", "-t", "ed25519", "-N", "", "-f", priv, "-C", "homelab-recovery"])
        key = priv + ".pub"
    pub = open(key).read().strip().replace("\r", "")
    open(os.path.join(cfg, "authorized_keys"), "w", newline="\n").write(pub + "\n")
    ok(f"host SSH key installed (port {HOST_PORT})")

    ssid, psk = env.get("WIFI_SSID"), env.get("WIFI_PSK")
    if ssid and psk:
        country = env.get("WIFI_COUNTRY", "US")
        static = env.get("STATIC_IP")
        lines = [
            "[connection]", "id=homelab", "type=wifi", "autoconnect=true", "",
            "[wifi]", "mode=infrastructure", f"ssid={ssid}", "",
            "[wifi-security]", "key-mgmt=wpa-psk", f"psk={psk}", "",
        ]
        if static:
            lines += ["[ipv4]", "method=manual", f"address1={static}",
                      f"gateway1={env.get('GATEWAY', '')}", f"dns={env.get('DNS', '')}", ""]
        else:
            lines += ["[ipv4]", "method=auto", ""]
        lines += ["[ipv6]", "method=auto", ""]
        open(os.path.join(cfg, "network", "homelab.nmconnection"), "w", newline="\n").write(
            "\n".join(lines))
        ok(f"Wi-Fi keyfile written for SSID {ssid}")
    else:
        warn("no WIFI_SSID/WIFI_PSK in answers.env; the target must use Ethernet")
    if env.get("TIMEZONE"):
        # HAOS reads timesyncd.conf from CONFIG; it is optional but harmless
        pass
    run(["sync"])
    if auto:
        run(["umount", boot])
        ok(f"CONFIG written to {part} and unmounted")
    else:
        ok(f"CONFIG ready on {boot}")
    info("boot the target now, then run: python3 recover/restore.py wait")


# ----------------------------------------------------------------- wait -----
def cmd_wait(args):
    hosts = args.host or [DEFAULT_HOST, "192.168.86.100"]
    if isinstance(hosts, str):
        hosts = [hosts]
    step(f"waiting for HAOS host SSH on {HOST_PORT}")
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        for h in hosts:
            try:
                with socket.create_connection((h, HOST_PORT), timeout=2):
                    ok(f"{h}:{HOST_PORT} is up")
                    info(f"next: python3 recover/restore.py restore --host {h} --vault {args.vault}")
                    return
            except OSError:
                pass
        time.sleep(5)
    die(f"timed out after {args.timeout}s. Check the CONFIG drive, the network "
        f"keyfile and `ping {DEFAULT_HOST}`. The host SSH key is imported on boot.")


# --------------------------------------------------------------- restore ----
SSH = ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
       "-o", "ConnectTimeout=10", "-o", "BatchMode=yes"]


def ssh(host, key, port, command, stream=False, check=True):
    return run(SSH + ["-i", key, "-p", str(port), "root@" + host, command],
               stream=stream, check=check, timeout=7200)


def scp(host, key, port, src, dst, stream=False):
    return run(["scp", "-q", "-o", "StrictHostKeyChecking=no",
                "-o", "UserKnownHostsFile=/dev/null", "-i", key, "-P", str(port),
                src, f"root@{host}:{dst}"], stream=stream, timeout=7200)


def probe(host, key, port, command):
    p = subprocess.run(SSH + ["-i", key, "-p", str(port), "root@" + host, command],
                       capture_output=True, text=True, timeout=60)
    return p.returncode == 0


def build_share_payload(vault_dir, outdir):
    """Assemble a `share/` tree from the vault archive layout."""
    src = os.path.join(vault_dir)
    if not os.path.isdir(src):
        die(f"vault not extracted at {src}; run 'fetch' first")
    stage = os.path.join(outdir, "payload")
    share = os.path.join(stage, "share")
    if os.path.isdir(stage):
        shutil.rmtree(stage)
    os.makedirs(share)

    def cp(name, dest_rel):
        p = os.path.join(src, name)
        if not os.path.isdir(p):
            return False
        d = os.path.join(share, dest_rel)
        os.makedirs(os.path.dirname(d), exist_ok=True)
        shutil.copytree(p, d, symlinks=True, dirs_exist_ok=True)
        return True

    mapping = {
        "docs": "docs", "tools": "tools", "public": "public",
        "nginx_proxy": "nginx_proxy", "projects": "projects",
        "portal": "portal", "portal2": "portal2", "browse": "browse",
        "family": "family", "family-site": "family-site",
        "private": "private", "ssl-family": "ssl-family", "acme": "acme",
        "auth-config": "auth/config", "website": "website", "ha": "ha",
        "opencode-config": "opencode/config", "opencode-bin": "opencode/bin",
        "opencode-caddy": "opencode/caddy", "opencode-state": "opencode/state",
    }
    for a, b in mapping.items():
        cp(a, b)
    f = os.path.join(src, "opencode-start.sh")
    if os.path.isfile(f):
        os.makedirs(os.path.join(share, "opencode"), exist_ok=True)
        shutil.copy2(f, os.path.join(share, "opencode", "start.sh"))
    if os.path.isfile(os.path.join(src, "portal.db")):
        os.makedirs(os.path.join(share, "portal2", "data"), exist_ok=True)
        shutil.copy2(os.path.join(src, "portal.db"), os.path.join(share, "portal2", "data", "portal.db"))
    if os.path.isfile(os.path.join(src, "opencode.db")):
        os.makedirs(os.path.join(share, "opencode", "state", "opencode"), exist_ok=True)
        shutil.copy2(os.path.join(src, "opencode.db"),
                     os.path.join(share, "opencode", "state", "opencode", "opencode.db"))
    tar = os.path.join(outdir, "share-payload.tar.gz")
    with tarfile.open(tar, "w:gz") as t:
        t.add(share, arcname="share")
    return tar


def cmd_restore(args):
    env = load_env(args.answers)
    key = args.key or os.path.expanduser("~/.ssh/id_ed25519")
    if not os.path.isfile(key):
        for cand in ("recover-key", os.path.expanduser("~/.ssh/id_rsa")):
            if os.path.isfile(cand):
                key = cand
                break
    host = args.host or DEFAULT_HOST
    vault = os.path.abspath(args.vault)
    vault_tree = os.path.join(vault, "vault")
    if not os.path.isdir(vault_tree):
        vault_tree = vault
    core = args.core
    if not core:
        cands = sorted([os.path.join(vault, f) for f in os.listdir(vault)
                        if f.startswith("core") or re.match(r"pi-core-.*\.tar$", f)
                        or (f.endswith(".tar") and "hub" not in f)])
        core = cands[-1] if cands else None
    step(f"restore {host}:{args.port}")
    if args.dry_run:
        info(f"would copy {core or '(no core)'} -> /mnt/data/supervisor/backup/")
        info("would stage the payload on /mnt/data (not /tmp, which is RAM)")
        info("would run: ha backups reload; ha backups restore <slug> --no-progress")
        info("would upload share-payload.tar.gz -> /mnt/data/supervisor/")
        info("would restart the SSH app and verify")
        return
    if not args.yes:
        die("pass --yes to actually modify the target")
    ssh(host, key, args.port, "true", check=True)
    ok("host SSH works")
    ssh(host, key, args.port, "mkdir -p /mnt/data/supervisor/backup")
    if core:
        info(f"uploading {os.path.basename(core)} (this is the slow part)")
        scp(host, key, args.port, core, "/mnt/data/core.tar")
        slug = os.path.basename(core).replace(".tar", "")
        ssh(host, key, args.port,
            f"mv /mnt/data/core.tar /mnt/data/supervisor/backup/{slug}.tar && ha backups reload")
        ok(f"core backup staged as {slug}")
        # The slug is the file stem; if the index disagrees, use the newest full one.
        raw = ssh(host, key, args.port, "ha backups --raw-json", check=False)
        try:
            backups = json.loads(raw)["data"]["backups"]
            if slug not in {b.get("slug") for b in backups}:
                full = [b for b in backups if b.get("type") == "full"]
                if full:
                    slug = max(full, key=lambda b: b.get("date", ""))["slug"]
                    warn(f"using newest full backup slug {slug}")
        except Exception:
            pass
        info("restoring HA + apps (do not interrupt; the supervisor may restart)")
        ssh(host, key, args.port, f"ha backups restore {slug} --no-progress",
            stream=True, check=False)
        deadline = time.time() + 1800
        while time.time() < deadline and not probe(host, key, args.port, "ha core info >/dev/null 2>&1"):
            time.sleep(10)
        if probe(host, key, args.port, "ha core info >/dev/null 2>&1"):
            ok("core restore finished (HA answers again)")
        else:
            warn("HA did not answer within 30 min; check 'ha core logs' on the host")
    else:
        warn("no core backup supplied; restoring /share only")
    tar = build_share_payload(vault_tree, vault if os.access(vault, os.W_OK) else tempfile.gettempdir())
    info(f"uploading share payload {os.path.getsize(tar)/1e6:.0f} MB")
    scp(host, key, args.port, tar, "/mnt/data/share-payload.tar.gz")
    ssh(host, key, args.port,
        "tar -xzf /mnt/data/share-payload.tar.gz -C /mnt/data/supervisor && "
        "chown -R root:root /mnt/data/supervisor/share && "
        "chmod 700 /mnt/data/supervisor/share/tools/secrets 2>/dev/null; "
        "chmod 600 /mnt/data/supervisor/share/tools/secrets/* 2>/dev/null; "
        "rm -f /mnt/data/share-payload.tar.gz")
    ok("/share restored")
    info("restarting the SSH app so its init_commands start the hub")
    slug = ssh(host, key, args.port,
               "ha addons --raw-json | tr ',' '\\n' | sed -n 's/.*\"slug\":\"\\([^\"]*ssh[^\"]*\\)\".*/\\1/p' | head -1",
               check=False) or "a0d7b954_ssh"
    ssh(host, key, args.port, f"ha addons restart {slug} --no-progress", stream=True, check=False)
    ok("done. Verify with: python3 recover/restore.py verify --host " + host)


# ----------------------------------------------------------- verify ---------
def cmd_verify(args):
    env = load_env(args.answers)
    host = args.host or DEFAULT_HOST
    step("verify")
    results = []

    def check(name, fn):
        try:
            fn()
            ok(name)
            results.append((name, True))
        except Exception as e:
            warn(f"{name}: {e}")
            results.append((name, False))

    def ha_http():
        for scheme in ("http", "https"):
            try:
                import ssl
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                with urllib.request.urlopen(f"{scheme}://{host}:{HA_PORT}/manifest.json",
                                            timeout=10, context=ctx) as r:
                    if r.status == 200:
                        return
            except Exception:
                continue
        raise RuntimeError("no HTTP(S) answer on 8123")

    check(f"Home Assistant on :{HA_PORT}", ha_http)
    if which("ssh"):
        def host_ssh():
            key = args.key or os.path.expanduser("~/.ssh/id_ed25519")
            ssh(host, key, args.port, "ha core info >/dev/null", check=True)
        check(f"host SSH :{args.port}", host_ssh)
    bad = [n for n, v in results if not v]
    if bad:
        die("some checks failed: " + ", ".join(bad))
    ok("all checks passed")


# ------------------------------------------------------------ linux ---------
def cmd_linux(args):
    env = load_env(args.answers)
    m = manifest(args.manifest)
    p = platform(m)
    step("linux restore")
    if p.get("kind") not in ("linux", "haos") and not args.force:
        die("manifest is not a Linux host; use the HAOS flow")
    root = args.root or "/"
    info(f"target root {root}")
    pm = p.get("package_manager")
    pkgs = p.get("packages") or []
    if args.dry_run:
        info(f"would install {len(pkgs)} packages via {pm or 'unknown'}")
        info(f"would copy share/ -> {os.path.join(root, 'share')} and data/.ssh -> {os.path.join(root, 'data', '.ssh')}")
        info("would enable: " + ", ".join(p.get("services") or [])[:400])
        return
    if pm == "apt" and pkgs:
        run(["apt-get", "update"], stream=True)
        run(["apt-get", "install", "-y"] + pkgs, stream=True, timeout=7200)
    elif pm == "apk" and pkgs:
        run(["apk", "add"] + pkgs, stream=True, timeout=7200)
    elif pm == "dnf" and pkgs:
        run(["dnf", "install", "-y"] + pkgs, stream=True, timeout=7200)
    else:
        warn(f"package manager {pm!r} not handled; install packages manually")
    if not os.path.isdir(args.vault):
        die("--vault DIR is required and must be an extracted vault")
    vault_tree = os.path.join(args.vault, "vault")
    if not os.path.isdir(vault_tree):
        vault_tree = args.vault
    share_src = os.path.join(vault_tree, "share")
    if not os.path.isdir(share_src):
        share_src = vault_tree
    dst = os.path.join(root, "share")
    os.makedirs(dst, exist_ok=True)
    for name in os.listdir(share_src):
        s = os.path.join(share_src, name)
        d = os.path.join(dst, name)
        if os.path.isdir(s):
            shutil.copytree(s, d, symlinks=True, dirs_exist_ok=True)
        else:
            shutil.copy2(s, d)
    ok(f"/share restored to {dst}")
    for svc in p.get("services") or []:
        run(["systemctl", "enable", "--now", svc], check=False, stream=True)
    ok("linux restore complete; check network/DNS and reboot")


# -------------------------------------------------------------- main --------
def main():
    ap = argparse.ArgumentParser(description="Agent-driven hub recovery")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("preflight", help="check tools, manifest and credentials")
    p.add_argument("--answers")
    p.add_argument("--manifest")
    p.add_argument("--device")
    p.set_defaults(fn=cmd_preflight)

    p = sub.add_parser("plan", help="print the exact restore path for this backup")
    p.add_argument("--answers")
    p.add_argument("--manifest")
    p.set_defaults(fn=cmd_plan)

    p = sub.add_parser("fetch", help="download + decrypt the newest vault and core backups")
    p.add_argument("--out", default="/tmp/hub-restore")
    p.add_argument("--answers")
    p.add_argument("--no-vault", action="store_true")
    p.add_argument("--no-core", action="store_true")
    p.add_argument("--no-decrypt", action="store_true")
    p.set_defaults(fn=cmd_fetch)

    p = sub.add_parser("flash", help="write a HAOS image and provision SSH/Wi-Fi")
    p.add_argument("--device")
    p.add_argument("--image-out", help="write the image to a file instead (test)")
    p.add_argument("--image-file", help="use a local .img.xz instead of downloading")
    p.add_argument("--board")
    p.add_argument("--version")
    p.add_argument("--cache")
    p.add_argument("--sha256")
    p.add_argument("--answers")
    p.add_argument("--manifest")
    p.add_argument("--pubkey")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_flash)

    p = sub.add_parser("provision", help="write CONFIG/authorized_keys and Wi-Fi to the boot partition")
    p.add_argument("--boot")
    p.add_argument("--device")
    p.add_argument("--manifest")
    p.add_argument("--answers")
    p.add_argument("--pubkey")
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_provision)

    p = sub.add_parser("wait", help="wait for the HAOS host SSH port")
    p.add_argument("--host", action="append")
    p.add_argument("--timeout", type=int, default=900)
    p.add_argument("--vault", default="/tmp/hub-restore")
    p.set_defaults(fn=cmd_wait)

    p = sub.add_parser("restore", help="restore the core backup and /share over SSH")
    p.add_argument("--host")
    p.add_argument("--port", type=int, default=HOST_PORT)
    p.add_argument("--key")
    p.add_argument("--vault", default="/tmp/hub-restore")
    p.add_argument("--core")
    p.add_argument("--answers")
    p.add_argument("--manifest")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_restore)

    p = sub.add_parser("verify", help="check HA + host SSH after restore")
    p.add_argument("--host")
    p.add_argument("--port", type=int, default=HOST_PORT)
    p.add_argument("--key")
    p.add_argument("--answers")
    p.set_defaults(fn=cmd_verify)

    p = sub.add_parser("linux", help="restore onto a generic Linux host")
    p.add_argument("--vault", required=True)
    p.add_argument("--root", default="/")
    p.add_argument("--manifest")
    p.add_argument("--answers")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_linux)

    a = ap.parse_args()
    try:
        a.fn(a)
    except KeyboardInterrupt:
        die("interrupted", 130)
    except RuntimeError as e:
        die(str(e))


if __name__ == "__main__":
    main()
