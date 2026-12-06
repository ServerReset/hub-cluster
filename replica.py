#!/usr/bin/env python3
"""replica.py - keep a warm standby of the hub and fail over the LAN VIP.

One cluster, N nodes. One node is the primary (owns 192.168.86.100); the others
are standbys that pull a verified copy of the hub every 12 hours and can claim
the VIP if the primary stops answering.

This file is transport-neutral: it runs on a Raspberry Pi (HAOS add-on or plain
Linux) and on an x86 VM. What differs is the *hook* that starts services after
promotion (replica/hooks/promote.sh), because the agent binaries are
architecture-specific.

Commands:
  status                 peers, heartbeat, snapshots, VIP holder, DNS
  sync                   pull the newest vault + core, verify, extract, prune
  watch --once           one heartbeat decision (used by the systemd timer)
  watch --loop           same, forever
  promote [--yes]        claim the VIP and start the hook
  demote                 stop the hook and release the VIP
  pihole-check           is DNS answering on the Pi-hole and the VIP?
  enable-auto / disable-auto
  simulate               print the decision without changing anything

The runbook is docs/42-replica.md. Secrets (GitHub token, offsite passphrase,
SSH key) live in /etc/replica, mode 600, never in this repo.
"""
import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.environ.get("REPLICA_CONFIG", "/etc/replica/replica.json")
STATE_DIR = os.environ.get("REPLICA_STATE", "/var/lib/replica")
def _default_key():
    for p in ("/etc/replica/id_ed25519", "/data/.ssh/homelab_ed25519",
              os.path.expanduser("~/.ssh/id_ed25519")):
        if os.path.isfile(p):
            return p
    return "/etc/replica/id_ed25519"


KEY = os.environ.get("REPLICA_KEY") or _default_key()
TOKEN = os.environ.get("REPLICA_TOKEN_FILE", "/etc/replica/github.token")
PASSPHRASE = os.environ.get("REPLICA_PASSPHRASE_FILE", "/etc/replica/offsite.passphrase")
LOG = os.environ.get("REPLICA_LOG", "/var/log/replica.log")


def log(msg):
    line = f"{datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def die(msg, code=1):
    log("ERROR " + msg)
    sys.exit(code)


def sh(cmd, check=False, timeout=1800, env=None):
    e = dict(os.environ)
    e.update(env or {})
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=e)
    if check and p.returncode:
        die(f"{cmd[0]} failed: {(p.stderr or p.stdout)[-400:]}")
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def cfg(path=None):
    p = path or CONFIG
    if not os.path.isfile(p):
        p = os.path.join(HERE, "replica.json")
    if not os.path.isfile(p):
        die(f"no config at {path or CONFIG}")
    c = json.load(open(p))
    if c.get("self") in (None, "auto"):
        c["self"] = detect_self(c)
    return c


def local_ips():
    rc, out, _ = sh(["ip", "-j", "addr"])
    ips = set()
    try:
        for iface in json.loads(out):
            for a in iface.get("addr_info", []):
                if a.get("family") == "inet":
                    ips.add(a.get("local"))
    except Exception:
        pass
    return ips


def detect_self(c):
    ips = local_ips()
    for n in c.get("nodes", []):
        if n.get("address") in ips or n.get("tailnet") in ips:
            return n["name"]
    # fall back to the node whose address matches the primary's subnet hostname
    host = socket.gethostname().split(".")[0].lower()
    for n in c.get("nodes", []):
        if host and host in (n.get("name", "").lower(), n.get("hostname", "").lower()):
            return n["name"]
    die("cannot detect which node this is; set 'self' in replica.json")
    return None


def self_node(c):
    return next((n for n in c["nodes"] if n["name"] == c["self"]), None)


def primary_node(c):
    return next((n for n in c["nodes"] if n.get("role") == "primary"), None)


def standby_nodes(c):
    return [n for n in c["nodes"] if n.get("role") != "primary"]


# ---------------------------------------------------------------- probe ----
def tcp(host, port, timeout=3):
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def ping(host, timeout=2):
    rc, _, _ = sh(["ping", "-c", "1", "-W", str(timeout), host], timeout=timeout + 2)
    return rc == 0


def tailscale_ping(ip, timeout=4):
    if not shutil.which("tailscale"):
        return False
    rc, out, _ = sh(["tailscale", "ping", "-c", "1", "--timeout", f"{timeout}s", ip],
                    timeout=timeout + 2)
    return rc == 0 or "pong" in out.lower()


def node_alive(n, skip_lan=False):
    """Alive if any independent path answers: LAN SSH, Tailscale, or HTTPS.

    skip_lan is used while this node holds the VIP: probing the VIP would hit
    ourselves, so only Tailscale can prove the primary is back.
    """
    checks = []
    if not skip_lan and n.get("address") and n.get("port"):
        checks.append(tcp(n["address"], n["port"]))
    if not skip_lan and n.get("address"):
        checks.append(tcp(n["address"], 443))
    if n.get("tailnet"):
        checks.append(tailscale_ping(n["tailnet"]))
        checks.append(tcp(n["tailnet"], 22) if n.get("ssh") else False)
    return any(checks)


def arp_mac(ip, iface=None):
    cmd = ["ip", "neigh", "get", ip]
    if iface:
        cmd += ["dev", iface]
    rc, out, _ = sh(cmd)
    m = re.search(r"lladdr\s+([0-9a-f:]+)", out, re.I)
    if m:
        return m.group(1).lower()
    if shutil.which("arping"):
        rc, out, _ = sh(["arping", "-c", "1", "-I", iface or "eth0", ip], timeout=4)
        m = re.search(r"\[([0-9a-f:]+)\]", out, re.I)
        if m:
            return m.group(1).lower()
    return None


def vip_holder(c):
    mac = arp_mac(c["vip"], self_iface(c))
    if not mac:
        return None
    for n in c["nodes"]:
        if (n.get("mac") or "").lower() == mac:
            return n["name"]
    return mac


def self_iface(c):
    n = self_node(c) or {}
    return n.get("vip_iface") or c.get("vip_iface") or "eth0"


def vip_on_self(c):
    rc, out, _ = sh(["ip", "-o", "addr", "show"])
    return c["vip"] in out


# --------------------------------------------------------------- state -----
def state_path():
    return os.path.join(STATE_DIR, "state.json")


def load_state():
    try:
        return json.load(open(state_path()))
    except Exception:
        return {"failures": 0, "promoted": False, "last": None}


def save_state(s):
    os.makedirs(STATE_DIR, exist_ok=True)
    s["last"] = datetime.now(timezone.utc).isoformat()
    with open(state_path(), "w") as f:
        json.dump(s, f, indent=1)


def snapshots(c):
    d = c.get("sync", {}).get("dest", STATE_DIR) + "/snapshots"
    if not os.path.isdir(d):
        return []
    return sorted(os.listdir(d), reverse=True)


def newest_snapshot(c):
    s = snapshots(c)
    return os.path.join(c["sync"]["dest"], "snapshots", s[0]) if s else None


# ---------------------------------------------------------------- sync -----
SSH = ["ssh", "-i", KEY, "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
       "-o", "UserKnownHostsFile=/dev/null", "-o", "ConnectTimeout=8"]


def remote_ssh(primary, *args, timeout=60):
    cmd = SSH + ["-p", str(primary.get("port", 22)),
                 f"{primary.get('user', 'root')}@{primary['address']}"] + list(args)
    return sh(cmd, timeout=timeout)


def newest_remote(primary, pattern, min_age=180):
    """Newest archive that has stopped changing (a backup may still be writing)."""
    cmd = (f'for f in $(ls -1t {pattern} 2>/dev/null); do '
           f'age=$(( $(date +%s) - $(stat -c %Y "$f") )); '
           f'[ "$age" -gt {min_age} ] && echo "$f" && break; done')
    rc, out, _ = remote_ssh(primary, cmd)
    return out.strip() if rc == 0 and out.strip() else ""


def _cfg_rsync_sudo():
    try:
        return bool(cfg().get("sync", {}).get("rsync_sudo"))
    except SystemExit:
        return False


def rsync_from(primary, remote_path, dest):
    src = f"{primary.get('user', 'root')}@{primary['address']}:{remote_path}"
    cmd = ["rsync", "-a", "--partial", "--inplace"]
    if primary.get("rsync_sudo") or _cfg_rsync_sudo():
        cmd += ["--rsync-path=sudo rsync"]
    cmd += ["-e",
           " ".join(["ssh", "-i", KEY, "-o", "BatchMode=yes",
                     "-o", "StrictHostKeyChecking=no",
                     "-o", "UserKnownHostsFile=/dev/null",
                     "-p", str(primary.get("port", 22))]),
           src, dest]
    rc, out, err = sh(cmd, timeout=7200)
    if rc:
        die(f"rsync {remote_path} failed: {err[-400:]}")
    return dest


def github_release(repo, want_vault=False, owner=None):
    if not os.path.isfile(TOKEN):
        return None
    import urllib.request
    tok = open(TOKEN).read().strip()
    req = urllib.request.Request(
        f"https://api.github.com/repos/{owner or 'ServerReset'}/{repo}/releases?per_page=100",
        headers={"Authorization": "Bearer " + tok, "User-Agent": "replica/1.0",
                 "Accept": "application/vnd.github+json"})
    try:
        rels = json.load(urllib.request.urlopen(req, timeout=60))
    except Exception as e:
        log(f"github {repo}: {e}")
        return None
    rels = [r for r in rels if r.get("assets")]
    if want_vault:
        rels = [r for r in rels if any(a["name"].startswith("hub-") for a in r["assets"])]
    if not rels:
        return None
    rels.sort(key=lambda r: r.get("tag_name", ""), reverse=True)
    a = rels[0]["assets"][0]
    return {"tag": rels[0]["tag_name"], "id": a["id"], "name": a["name"],
            "size": a["size"], "repo": repo}


def github_download(a, dest_dir, owner=None):
    import urllib.request
    tok = open(TOKEN).read().strip()
    url = f"https://api.github.com/repos/{owner or 'ServerReset'}/{a['repo']}/releases/assets/{a['id']}"
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + tok,
                                               "Accept": "application/octet-stream",
                                               "User-Agent": "replica/1.0"})
    out = os.path.join(dest_dir, a["name"])
    with urllib.request.urlopen(req, timeout=3600) as r, open(out, "wb") as f:
        shutil.copyfileobj(r, f, 1 << 20)
    size = os.path.getsize(out)
    if size != a["size"]:
        os.remove(out)
        die(f"download {a['name']} truncated ({size} != {a['size']} bytes)")
    return out


def decrypt(src, dst):
    if not os.path.isfile(PASSPHRASE):
        die("github fallback needs /etc/replica/offsite.passphrase")
    sh(["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "200000",
        "-in", src, "-out", dst, "-pass", "file:" + PASSPHRASE], check=True)
    return dst


def verify_vault(path):
    req = ["./docs/00-START-HERE.md", "./tools/pi-backup.py",
           "./tools/recover/restore.py", "./tools/secrets/offsite.passphrase"]
    rc, out, err = sh(["tar", "-tzf", path], timeout=600)
    if rc:
        die(f"vault does not open: {err[-300:]}")
    names = set(out.splitlines())
    missing = [r for r in req if r not in names]
    if missing:
        die(f"vault missing {missing}")
    return len(names)


def verify_core(path):
    rc, out, err = sh(["tar", "-tf", path], timeout=600)
    if rc or "backup.json" not in out:
        die(f"core backup invalid: {(err or out)[-300:]}")
    return len(out.splitlines())


TREE_PATHS = ["docs", "tools", "nginx_proxy", "public",
              "ha", "ssl-family", "opencode/config", "portal"]
TREE_EXCLUDES = ["*.log", "state/", "firmware/", "pylibs/", "grab/",
                 "__pycache__/", "*.trace", "*.pyc"]

EXTRACT = ["docs", "tools", "recover", "opencode-config", "opencode-bin",
           "opencode-caddy", "opencode-start.sh", "browse", "portal",
           "nginx_proxy", "public", "secrets", "ha", "ssl-family"]


def cmd_sync(a):
    c = cfg(a.config)
    if c["self"] != primary_node(c)["name"]:
        return sync_standby(c, extract=not getattr(a, "no_extract", False))
    return sync_primary(c)


def sync_primary(c):
    log("primary: local snapshot is authoritative; nothing to pull")
    rc, out, _ = sh(["ls", "-1t", "/share/backups/hub-*.tar.gz"])
    newest = out.splitlines()[0] if out else None
    if not newest:
        die("no local vault archive")
    os.makedirs(STATE_DIR, exist_ok=True)
    json.dump({"role": "primary", "newest": newest,
               "when": datetime.now(timezone.utc).isoformat()},
              open(os.path.join(STATE_DIR, "primary.json"), "w"), indent=1)
    log(f"primary snapshot {newest}")
    return 0


def sync_tree(c, primary, snap, stage):
    """Delta sync of the live hub tree + core backup. Cheap enough for 10 Pis."""
    s = c["sync"]
    dest = s.get("dest", STATE_DIR)
    live = os.path.join(dest, "live")
    os.makedirs(live, exist_ok=True)
    user = primary.get("user", "root")
    port = primary.get("port", 22)
    sshcmd = " ".join(["ssh", "-i", KEY, "-o", "BatchMode=yes",
                       "-o", "StrictHostKeyChecking=no",
                       "-o", "UserKnownHostsFile=/dev/null", "-p", str(port)])
    for path in s.get("tree_paths", TREE_PATHS):
        src = f"{user}@{primary['address']}:/share/{path}/"
        dst = os.path.join(live, path) + "/"
        os.makedirs(dst, exist_ok=True)
        cmd = ["rsync", "-a", "--delete", "--rsync-path=sudo rsync"]
        for ex in s.get("tree_excludes", TREE_EXCLUDES):
            cmd += ["--exclude", ex]
        cmd += ["-e", sshcmd, src, dst]
        rc, out, err = sh(cmd, timeout=1800)
        if rc:
            log(f"tree {path}: failed ({err[-200:]})")
        else:
            log(f"tree {path}: ok")
    if not os.path.isfile(os.path.join(live, "docs", "00-START-HERE.md")):
        die("tree sync incomplete: docs/00-START-HERE.md missing")
    # core (monthly) - only download when the release tag changes
    core_name = None
    gh = c.get("github", {})
    try:
        meta = github_release(gh.get("core_repo", "pi-core-vault"), owner=gh.get("owner"))
    except Exception:
        meta = None
    if meta:
        marker = os.path.join(dest, "core.tag")
        old = open(marker).read().strip() if os.path.isfile(marker) else ""
        if old != meta["tag"] or not os.path.isdir(os.path.join(dest, "core")):
            enc = github_download(meta, stage, owner=gh.get("owner"))
            core = decrypt(enc, enc[:-4])
            verify_core(core)
            os.makedirs(os.path.join(dest, "core"), exist_ok=True)
            shutil.move(core, os.path.join(dest, "core", os.path.basename(core)))
            open(marker, "w").write(meta["tag"])
            core_name = os.path.basename(core)
            log(f"core: {core_name} ({meta['tag']})")
        else:
            core_name = "cached"
            log(f"core: cached ({old})")
    shutil.rmtree(stage, ignore_errors=True)
    json.dump({"when": datetime.now(timezone.utc).isoformat(), "mode": "tree",
               "core": core_name, "paths": s.get("tree_paths", TREE_PATHS)},
              open(os.path.join(snap, "snapshot.json"), "w"), indent=1)
    log(f"tree snapshot {os.path.basename(snap)}")
    return 0


def sync_standby(c, extract=True):
    s = c["sync"]
    primary = primary_node(c)
    dest = s.get("dest", STATE_DIR)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    stage = os.path.join(dest, "staging")
    snap = os.path.join(dest, "snapshots", stamp)
    os.makedirs(stage, exist_ok=True)
    os.makedirs(snap, exist_ok=True)
    log(f"sync from {primary['name']} ({primary['address']})")

    if s.get("mode", "archive") == "tree":
        return sync_tree(c, primary, snap, stage)

    vault = None
    try:
        rv = newest_remote(primary, s.get("vault_glob", "/share/backups/hub-*.tar.gz"))
        if rv:
            log(f"rsync vault {os.path.basename(rv)}")
            vault = rsync_from(primary, rv, os.path.join(stage, os.path.basename(rv)))
    except SystemExit:
        vault = None
    if not vault:
        log("primary unreachable; falling back to GitHub vault")
        gh = c.get("github", {})
        meta = github_release(gh.get("vault_repo", "homelab-vault"), want_vault=True,
                              owner=gh.get("owner"))
        if not meta:
            die("no vault from primary or GitHub")
        enc = github_download(meta, stage, owner=c.get("github", {}).get("owner"))
        vault = decrypt(enc, enc[:-4])

    core = None
    try:
        rc = newest_remote(primary, s.get("core_glob", "/backup/*.tar"))
        if rc:
            # core backups on HAOS are only visible from the add-on; prefer GitHub
            pass
    except SystemExit:
        pass
    gh = c.get("github", {})
    meta = github_release(gh.get("core_repo", "pi-core-vault"), owner=gh.get("owner"))
    if meta:
        log(f"core from GitHub {meta['name']}")
        enc = github_download(meta, stage, owner=gh.get("owner"))
        core = decrypt(enc, enc[:-4])
    if not core:
        log("no core backup found; vault only")

    try:
        nv = verify_vault(vault)
        nc = verify_core(core) if core else 0
    except SystemExit:
        shutil.rmtree(snap, ignore_errors=True)
        raise
    shutil.move(vault, os.path.join(snap, os.path.basename(vault)))
    if core:
        shutil.move(core, os.path.join(snap, os.path.basename(core)))
    shutil.rmtree(stage, ignore_errors=True)
    json.dump({"when": datetime.now(timezone.utc).isoformat(), "vault": os.path.basename(vault),
               "core": os.path.basename(core) if core else None,
               "vault_entries": nv, "core_entries": nc},
              open(os.path.join(snap, "snapshot.json"), "w"), indent=1)
    log(f"snapshot {stamp}: vault {nv} entries, core {nc} entries")

    if extract:
        live = os.path.join(dest, "live")
        shutil.rmtree(live, ignore_errors=True)
        os.makedirs(live, exist_ok=True)
        import tarfile as _tf
        with _tf.open(os.path.join(snap, os.path.basename(vault)), "r:gz") as t:
            skipped = 0
            for m in t.getmembers():
                name = m.name.lstrip("./")
                top = name.split("/")[0]
                if top not in EXTRACT or top in set(s.get("extract_skip", [])):
                    continue
                if "/.venv" in name or name.startswith("tools/pylibs"):
                    skipped += 1
                    continue
                try:
                    t.extract(m, live, filter="data")
                except TypeError:
                    t.extract(m, live)
                except Exception:
                    skipped += 1
        log(f"extracted {', '.join(EXTRACT)} to {live} ({skipped} unsafe entries skipped)")
    prune = int(s.get("keep", 3))
    for old in snapshots(c)[prune:]:
        shutil.rmtree(os.path.join(dest, "snapshots", old), ignore_errors=True)
        log(f"pruned {old}")
    return 0


# ---------------------------------------------------------------- watch ----
def cmd_watch(a):
    c = cfg(a.config)
    while True:
        decision = one_watch(c, a)
        if not a.loop:
            return 0
        time.sleep(int(c.get("failover", {}).get("check_seconds", 120)))


def one_watch(c, a):
    selfn = self_node(c)
    prim = primary_node(c)
    fo = c.get("failover", {})
    st = load_state()
    state_dir = c.get("sync", {}).get("dest", STATE_DIR)
    os.makedirs(state_dir, exist_ok=True)
    holder = vip_holder(c)
    if selfn is prim:
        alive = node_alive(selfn)
        if vip_on_self(c):
            log(f"primary: VIP {c['vip']} held by self, healthy={alive}")
        elif holder and holder != selfn["name"]:
            log(f"primary: PASSIVE - {holder} holds {c['vip']}; not starting hub")
        else:
            log("primary: VIP not configured on this host; check network")
        return "primary"
    # standby
    self_holds = vip_on_self(c) or holder == selfn["name"]
    alive = node_alive(prim, skip_lan=self_holds)
    if alive:
        st["failures"] = 0
        if st.get("promoted") or vip_on_self(c) or holder == selfn["name"]:
            if fo.get("auto"):
                demote(c, reason="primary is alive again")
            else:
                log("standby: primary alive; promotion flag set but auto is off")
        else:
            log(f"standby: primary {prim['name']} alive")
        save_state(st)
        return "primary-up"
    st["failures"] = int(st.get("failures", 0)) + 1
    threshold = int(fo.get("threshold", 5))
    log(f"standby: primary {prim['name']} DOWN ({st['failures']}/{threshold})")
    if st["failures"] >= threshold:
        lower = [n for n in standby_nodes(c)
                 if n["name"] != selfn["name"]
                 and n.get("priority", 100) < selfn.get("priority", 100)]
        live_lower = [n["name"] for n in lower if node_alive(n)]
        if live_lower and holder not in (None, selfn["name"]):
            log(f"standby: higher-priority {live_lower[0]} is alive; staying passive")
            save_state(st)
            return "wait-priority"
        if not fo.get("auto"):
            log("standby: would promote (auto is off)")
        elif holder not in (None, selfn["name"]):
            log(f"standby: {holder} already holds the VIP; not promoting")
        elif a.dry_run:
            log("standby: would claim VIP (dry run)")
        else:
            promote(c, reason="primary failed heartbeat")
    save_state(st)
    return "down"


# ------------------------------------------------------------- promote -----
def run_hook(c, name):
    hook = name if os.path.isabs(name) else os.path.join(HERE, "hooks", name)
    if os.path.isfile(hook):
        rc, out, err = sh(["sh", hook, c["vip"]], timeout=300)
        log(f"hook {name}: rc={rc} {out[-200:]} {err[-200:]}")
        return rc == 0
    return True


def promote(c, reason="manual"):
    fo = c.get("failover", {})
    holder = vip_holder(c)
    selfn = self_node(c)
    if holder and holder != selfn["name"]:
        die(f"refusing to promote: {holder} holds {c['vip']}")
    if fo.get("vip", True) and not vip_on_self(c):
        iface = self_iface(c)
        sh(["ip", "addr", "add", f"{c['vip']}/24", "dev", iface], check=True)
        if shutil.which("arping"):
            sh(["arping", "-U", "-c", "3", "-I", iface, c["vip"]], timeout=10)
        log(f"claimed {c['vip']} on {iface}")
    run_hook(c, c.get("failover", {}).get("hook_promote", "promote.sh"))
    st = load_state()
    st["promoted"] = True
    st["reason"] = reason
    save_state(st)
    log(f"PROMOTED ({reason})")
    return 0


def demote(c, reason="manual"):
    run_hook(c, c.get("failover", {}).get("hook_demote", "demote.sh"))
    if vip_on_self(c):
        iface = self_iface(c)
        sh(["ip", "addr", "del", f"{c['vip']}/24", "dev", iface], check=False)
        log(f"released {c['vip']}")
    st = load_state()
    st["promoted"] = False
    st["failures"] = 0
    save_state(st)
    log(f"DEMOTED ({reason})")
    return 0


# --------------------------------------------------------------- status ----
def cmd_status(a):
    c = cfg(a.config)
    selfn = self_node(c)
    print(f"cluster   {c.get('cluster')}")
    print(f"this node {selfn['name']} ({selfn.get('role')})  {selfn.get('address')}  tailnet {selfn.get('tailnet')}")
    print(f"vip       {c['vip']}  holder={vip_holder(c) or 'none'}  on_self={vip_on_self(c)}")
    for n in c["nodes"]:
        print(f"  {n['name']:8} {n.get('role',''):8} {n.get('address',''):16} "
              f"alive={'yes' if node_alive(n) else 'no'}")
    s = newest_snapshot(c)
    if s:
        try:
            meta = json.load(open(os.path.join(s, "snapshot.json")))
            print(f"snapshot  {os.path.basename(s)}  vault={meta.get('vault')} core={meta.get('core')}")
        except Exception:
            print(f"snapshot  {os.path.basename(s)}")
    else:
        print("snapshot  none")
    print(f"state     {load_state()}")
    # DNS
    up = c.get("dns", {}).get("upstream")
    if up:
        for name in (up, c["vip"]):
            print(f"dns       {name}: {'ok' if dns_ok(name) else 'FAIL'}")
    # Pi-hole instance
    api = c.get("pihole", {}).get("primary_api")
    if api:
        host = api.split("//")[1].split(":")[0].split("/")[0]
        up = tcp(host, 80) or tcp(host, 443) or dns_ok(host)
        print(f"pihole    {api}: {'reachable' if up else 'down'}")
    return 0


def dns_ok(server, timeout=4):
    if shutil.which("dig"):
        rc, out, _ = sh(["dig", "+short", "+time=2", "+tries=1", "@" + server, "example.com"],
                        timeout=timeout + 2)
        return rc == 0 and bool(out.strip())
    if shutil.which("nslookup"):
        rc, out, _ = sh(["nslookup", "example.com", server], timeout=timeout + 4)
        return rc == 0 and ("Address" in out or "answer" in out.lower())
    return tcp(server, 53, timeout)


def cmd_pihole_check(a):
    c = cfg(a.config)
    servers = [c.get("dns", {}).get("upstream"), c["vip"]]
    bad = 0
    for s in [x for x in servers if x]:
        ok = dns_ok(s)
        print(f"{s}: {'ok' if ok else 'FAIL'}")
        bad += 0 if ok else 1
    return 0 if not bad else 1


# ----------------------------------------------------------------- join ----
def _ssh(target, cmd, timeout=120, check=True):
    return sh(["ssh", "-i", KEY, "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
               "-o", "UserKnownHostsFile=/dev/null", "-o", "ConnectTimeout=8",
               target, cmd], timeout=timeout, check=check)


def _sudo_ssh(target, cmd, timeout=300, check=True):
    if _ssh(target, "id -u", check=False)[1].strip() == "0":
        return _ssh(target, cmd, timeout=timeout, check=check)
    return _ssh(target, "sudo -n sh -c " + __import__("shlex").quote(cmd),
                timeout=timeout, check=check)


def _scp_to(target, src, dst):
    return sh(["scp", "-q", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
               "-o", "UserKnownHostsFile=/dev/null", "-i", KEY, src, f"{target}:{dst}"],
              timeout=600)


def add_node(c, node, config_path=None):
    path = config_path or CONFIG
    cfg = json.load(open(path))
    cfg["nodes"] = [n for n in cfg["nodes"] if n["name"] != node["name"]]
    cfg["nodes"].append(node)
    json.dump(cfg, open(path, "w"), indent=1)
    return cfg


def cmd_join(a):
    c = cfg(a.config)
    if c["self"] != primary_node(c)["name"]:
        die("run 'join' on the primary node")
    target = a.ssh
    host = target.split("@")[-1]
    say = log
    say(f"join {target}")
    # must be root-capable over SSH
    uid = _ssh(target, "id -u", check=False)[1].strip()
    if uid != "0" and _sudo_ssh(target, "true", check=False)[0] != 0:
        die(f"{target}: passwordless sudo is required (or connect as root)")

    name = a.name or _ssh(target, "hostname -s").strip()
    iface = a.iface or _ssh(target, "ip -o -4 route show default | awk '{print $5}' | head -1").strip()
    addr = a.address or _ssh(target, f"ip -4 -o addr show {iface} | awk '{{print $4}}' | cut -d/ -f1").strip()
    if not addr:
        die("could not determine the target address; pass --address")
    is_ha = _sudo_ssh(target, "test -x /usr/bin/ha && echo yes", check=False)[1].strip() == "yes"
    if is_ha:
        say("target is HAOS; use replica/bootstrap-pi4.sh with the prepared card")
        return 1

    say(f"target {name} {addr} iface {iface}")
    # ship the kit (root directly, otherwise passwordless sudo)
    import shlex as _shlex
    if uid == "0":
        remote = "rm -rf /tmp/hub-replica && mkdir -p /tmp/hub-replica && tar -xzf - -C /tmp/hub-replica"
    else:
        remote = ("sudo -n rm -rf /tmp/hub-replica && sudo -n mkdir -p /tmp/hub-replica && "
                  "sudo -n tar -xzf - -C /tmp/hub-replica")
    sh(["sh", "-c", f"tar -C {os.path.dirname(HERE)} -czf - replica | "
                    f"ssh -i {KEY} -o BatchMode=yes -o StrictHostKeyChecking=no "
                    f"-o UserKnownHostsFile=/dev/null {target} {_shlex.quote(remote)}"],
       timeout=600, check=True)
    say("installing the standby agent")
    _sudo_ssh(target, f"cd /tmp/hub-replica/replica && sh install-standby.sh "
                      f"--self {name} --address {addr} --iface {iface} --primary {primary_node(c)['address']}",
              timeout=900)

    # secrets for the GitHub fallback
    _sudo_ssh(target, "mkdir -p /etc/replica")
    secret_dir = "/etc/replica"
    if not os.path.isfile(os.path.join(secret_dir, "github.token")):
        secret_dir = os.path.join(os.path.dirname(HERE), "secrets")
    tmp = tempfile.mkdtemp(prefix="replica-secrets-")
    try:
        for f in ("github.token", "offsite.passphrase"):
            src = os.path.join(secret_dir, f)
            if os.path.isfile(src):
                shutil.copy(src, os.path.join(tmp, f))
        if os.listdir(tmp):
            if uid == "0":
                remote2 = "tar -xzf - -C /etc/replica && chmod 600 /etc/replica/github.token /etc/replica/offsite.passphrase 2>/dev/null || true"
            else:
                remote2 = ("sudo -n tar -xzf - -C /etc/replica && sudo -n chmod 600 "
                           "/etc/replica/github.token /etc/replica/offsite.passphrase")
            sh(["sh", "-c", f"tar -C {tmp} -czf - . | ssh -i {KEY} -o BatchMode=yes "
                            f"-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null {target} "
                            f"{_shlex.quote(remote2)}"], timeout=300, check=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # the target's key must be allowed to pull from the primary
    pub = _sudo_ssh(target, "cat /etc/replica/id_ed25519.pub")[1].strip()
    if pub:
        ak = "/etc/ssh/authorized_keys"
        if os.path.isfile(ak) and pub not in open(ak).read():
            with open(ak, "a") as f:
                f.write(pub + "\n")
            log(f"authorized {name} on the primary")

    # register + propagate the cluster config
    prio = max([int(n.get("priority", 100)) for n in c["nodes"]] + [10]) + 10
    node = {"name": name, "role": "standby", "address": addr,
            "port": 22, "tailnet": a.tailnet or "", "mac": "", "vip_iface": iface,
            "user": "root", "priority": prio}
    c = add_node(c, node, a.config)
    log(f"registered {name} priority {prio}")

    # make the target's config the same cluster view, with auto on
    patched = json.load(open(a.config))
    patched["failover"]["auto"] = True
    patched["sync"]["keep"] = 1
    patched["sync"]["mode"] = "archive" if a.archive else "tree"
    _sudo_ssh(target, "mkdir -p /etc/replica")
    tf = tempfile.NamedTemporaryFile("w", delete=False, suffix=".json")
    json.dump(patched, tf, indent=1)
    tf.close()
    try:
        _scp_to(target, tf.name, "/tmp/replica.json")
        _sudo_ssh(target, "cp /tmp/replica.json /etc/replica/replica.json")
    finally:
        os.unlink(tf.name)

    say("first sync (this pulls the newest vault + core)")
    _sudo_ssh(target, "python3 /opt/replica/replica.py --config /etc/replica/replica.json sync",
              timeout=3600, check=False)
    say("timers:")
    _ssh(target, "systemctl is-enabled replica-sync.timer replica-watch.timer 2>/dev/null || crontab -l | grep replica")
    _ssh(target, "sudo -n python3 /opt/replica/replica.py --config /etc/replica/replica.json status | head -8",
         check=False)
    say(f"done. {name} is a standby. Mirror push follows on the next 05:50 run "
        f"or: python3 /share/tools/pi-backup.py")
    return 0


# ---------------------------------------------------------------- main -----
def main():
    ap = argparse.ArgumentParser(description="Hub standby + failover")
    ap.add_argument("--config", default=CONFIG)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("status"); p.set_defaults(fn=cmd_status)
    p = sub.add_parser("sync")
    p.add_argument("--no-extract", action="store_true")
    p.set_defaults(fn=cmd_sync)
    p = sub.add_parser("watch")
    p.add_argument("--once", action="store_true")
    p.add_argument("--loop", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_watch)
    p = sub.add_parser("promote"); p.add_argument("--yes", action="store_true")
    p.set_defaults(fn=lambda a: promote(cfg(a.config)))
    p = sub.add_parser("demote"); p.set_defaults(fn=lambda a: demote(cfg(a.config)))
    p = sub.add_parser("pihole-check"); p.set_defaults(fn=cmd_pihole_check)

    def auto(on):
        def fn(a):
            c = cfg(a.config)
            c.setdefault("failover", {})["auto"] = on
            json.dump(c, open(a.config or CONFIG, "w"), indent=1)
            print(f"failover.auto={on}")
        return fn
    p = sub.add_parser("enable-auto"); p.set_defaults(fn=auto(True))
    p = sub.add_parser("disable-auto"); p.set_defaults(fn=auto(False))

    p = sub.add_parser("simulate"); p.set_defaults(fn=lambda a: one_watch(cfg(a.config), a))
    p = sub.add_parser("join")
    p.add_argument("--ssh", required=True, help="user@host of the new Linux node")
    p.add_argument("--name")
    p.add_argument("--address")
    p.add_argument("--iface")
    p.add_argument("--tailnet", default="")
    p.add_argument("--archive", action="store_true",
                   help="keep the full vault archive instead of a delta tree")
    p.set_defaults(fn=cmd_join)
    a = ap.parse_args()
    if a.cmd != "join" and not os.path.isfile(a.config):
        a.config = os.path.join(HERE, "replica.json")
    if a.cmd == "watch" and not (a.once or a.loop):
        a.once = True
    if a.cmd == "simulate":
        a.dry_run = True
    try:
        return a.fn(a)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
