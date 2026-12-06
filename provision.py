#!/usr/bin/env python3
"""provision.py - make a bootable Home Assistant OS card/USB for any HAOS board,
or a CONFIG-only USB for a Pi already running HAOS.

Runs on Linux (including a Pi), Windows and macOS (macOS: image-out / config-usb;
raw device writes use /dev/rdiskX).

Examples:
  python3 provision.py --list
  python3 provision.py --device /dev/sdX --yes --board rpi4-64 \
      --static-ip 192.168.86.102/24 --gw 192.168.86.1 --dns 192.168.86.216 \
      --pubkey pi4-authorized_keys
  python3 provision.py --disk 3 --yes --board rpi5-64 ...        # Windows
  python3 provision.py --config-usb /media/CONFIG --pubkey ...   # USB carrier
  python3 provision.py --board rpi4-64 --image-out /tmp/haos.img # test

The image comes from the official home-assistant/operating-system releases.
Every write requires --yes and a device/disk; the tool never guesses.
"""
import argparse
import ctypes
import hashlib
import json
import lzma
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request

IMAGE_REPO = "home-assistant/operating-system"
BOARDS = ["rpi5-64", "rpi4-64", "rpi3-64", "yellow", "green",
          "generic-x86-64", "generic-aarch64", "odroid-n2", "odroid-c4",
          "odroid-m1", "khadas-vim3"]
CACHE = os.environ.get("HUB_CACHE", r"C:\hub-cache" if os.name == "nt" else "/var/tmp/hub-cache")


def say(m):
    print(m, flush=True)


def die(m, c=1):
    print("ERROR " + m, file=sys.stderr)
    sys.exit(c)


def ps(cmd, check=True):
    p = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
                       capture_output=True, text=True)
    if check and p.returncode:
        die(f"PowerShell failed: {cmd}\n{p.stderr[-400:]}")
    return p.stdout.strip()


def is_admin():
    if os.name != "nt":
        return os.geteuid() == 0
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def list_disks():
    if os.name == "nt":
        out = ps("Get-Disk | Select-Object Number,FriendlyName,Size,BusType,"
                 "PartitionStyle,IsOffline | ConvertTo-Json -Compress")
        try:
            d = json.loads(out)
        except Exception:
            d = []
        return d if isinstance(d, list) else [d]
    out = subprocess.run(["lsblk", "-J", "-b", "-o", "NAME,SIZE,TYPE,MODEL,TRAN,RM"],
                         capture_output=True, text=True).stdout
    try:
        return json.loads(out).get("blockdevices", [])
    except Exception:
        return []


def show_disks():
    say("Disks (choose the SD/USB; never the system disk):")
    for d in list_disks():
        if os.name == "nt":
            say(f"  {d.get('Number')}: {d.get('FriendlyName')}  "
                f"{int(d.get('Size') or 0)/1e9:.1f} GB  {d.get('BusType')}  "
                f"{d.get('PartitionStyle')}")
        else:
            say(f"  {d.get('name')}  {int(d.get('size') or 0)/1e9:.1f} GB  "
                f"{d.get('tran')}  removable={d.get('rm')}  {d.get('model')}")


def gh(path):
    req = urllib.request.Request("https://api.github.com" + path,
                                 headers={"User-Agent": "hub-provision/1.0",
                                          "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def resolve(board, version=None):
    def find(tag):
        try:
            rel = gh(f"/repos/{IMAGE_REPO}/releases/tags/{tag}")
        except Exception:
            return None
        for a in rel.get("assets", []):
            if a["name"] == f"haos_{board}-{tag}.img.xz":
                return {"tag": tag, "name": a["name"], "size": a["size"],
                        "url": a["browser_download_url"]}
        return None

    if version and version != "latest":
        hit = find(version)
        if hit:
            return hit
    rels = gh(f"/repos/{IMAGE_REPO}/releases?per_page=20")
    for rel in rels:
        if rel.get("prerelease") or rel.get("draft"):
            continue
        for a in rel.get("assets", []):
            if a["name"] == f"haos_{board}-{rel['tag_name']}.img.xz":
                if version and version != "latest" and rel["tag_name"] != version:
                    say(f"HAOS {version} has no {board} image; using {rel['tag_name']}")
                return {"tag": rel["tag_name"], "name": a["name"], "size": a["size"],
                        "url": a["browser_download_url"]}
    die(f"no HAOS image for {board}. Try: {', '.join(BOARDS)}")


def download(meta):
    os.makedirs(CACHE, exist_ok=True)
    dest = os.path.join(CACHE, meta["name"])
    if os.path.isfile(dest) and os.path.getsize(dest) == meta["size"]:
        say(f"cached {dest}")
    else:
        say(f"downloading {meta['name']} ({meta['size']/1e6:.0f} MB)")
        tmp = dest + ".part"
        req = urllib.request.Request(meta["url"], headers={"User-Agent": "hub-provision/1.0"})
        with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as f:
            done = 0
            last = -1
            while True:
                b = r.read(1 << 20)
                if not b:
                    break
                f.write(b)
                done += len(b)
                pct = int(100 * done / meta["size"])
                if pct >= last + 5:
                    say(f"  {done/1e6:.0f}/{meta['size']/1e6:.0f} MB ({pct}%)")
                    last = pct
        os.replace(tmp, dest)
    h = hashlib.sha256()
    with open(dest, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    say(f"sha256 {h.hexdigest()}")
    return dest


def write_windows(disk, img):
    d = next((x for x in list_disks() if int(x.get("Number", -1)) == disk), None)
    if not d:
        die(f"no disk {disk}")
    if str(d.get("BusType")).upper() not in ("USB", "SD"):
        die(f"disk {disk} is {d.get('BusType')}, not USB/SD")
    size = int(d.get("Size") or 0)
    if size > 512e9 or size < 4e9:
        die(f"disk {disk} is {size/1e9:.0f} GB")
    if not is_admin():
        die("run as Administrator")
    ps(f"Set-Disk -Number {disk} -IsReadOnly $false")
    ps(f"Clear-Disk -Number {disk} -RemoveData -RemoveOEM -Confirm:$false", check=False)
    ps(f"Set-Disk -Number {disk} -IsOffline $true", check=False)
    say(f"writing {img} -> PhysicalDrive{disk}")
    fd = os.open(rf"\\.\PhysicalDrive{disk}", os.O_WRONLY | os.O_BINARY)
    n = 0
    try:
        with lzma.open(img, "rb") as src:
            while True:
                b = src.read(4 << 20)
                if not b:
                    break
                os.write(fd, b)
                n += len(b)
        os.fsync(fd)
    finally:
        os.close(fd)
    ps(f"Set-Disk -Number {disk} -IsOffline $false", check=False)
    ps("Update-HostStorageCache")
    say(f"wrote {n/1e9:.1f} GB")


def write_unix(dev, img):
    if not is_admin():
        die("run as root")
    dev = os.path.realpath(dev)
    if not os.path.exists(dev):
        die(f"{dev} does not exist")
    if any(l.split()[0].startswith(dev) for l in open("/proc/mounts") if l.strip()):
        die(f"{dev} is mounted; unmount it first")
    say(f"writing {img} -> {dev}")
    with lzma.open(img, "rb") as src, open(dev, "wb") as dst:
        shutil.copyfileobj(src, dst, 4 << 20)
        dst.flush()
        os.fsync(dst.fileno())
    subprocess.run(["sync"])
    subprocess.run(["partprobe", dev], check=False)
    say("written")


def find_boot_windows(disk):
    out = ps(f"Get-Partition -DiskNumber {disk} | Get-Volume | "
             f"Select-Object DriveLetter,FileSystemLabel,FileSystem | ConvertTo-Json -Compress",
             check=False)
    try:
        vols = json.loads(out)
        vols = vols if isinstance(vols, list) else [vols]
    except Exception:
        return None
    for v in vols:
        if (v.get("FileSystemLabel") or "").lower() in ("hassos-boot", "boot") and v.get("DriveLetter"):
            return v["DriveLetter"] + ":\\"
    return None


def find_boot_unix(dev):
    out = subprocess.run(["lsblk", "-J", "-o", "PATH,LABEL,FSTYPE"], capture_output=True,
                         text=True).stdout
    try:
        for d in json.loads(out).get("blockdevices", []):
            for c in d.get("children") or []:
                if c.get("path", "").startswith(os.path.realpath(dev)) and \
                        (c.get("label") or "").lower() in ("hassos-boot", "boot"):
                    return c["path"]
    except Exception:
        pass
    return None


def write_config(root, a):
    cfg = os.path.join(root, "CONFIG")
    os.makedirs(os.path.join(cfg, "network"), exist_ok=True)
    if a.pubkey:
        keys = [l.strip() for l in open(a.pubkey, encoding="utf-8") if l.strip()]
        if not keys:
            die("--pubkey file is empty")
        with open(os.path.join(cfg, "authorized_keys"), "w", newline="\n") as f:
            f.write("\n".join(keys) + "\n")
        say(f"authorized_keys: {len(keys)} key(s)")
    if a.static_ip:
        nm = ["[connection]", "id=ethernet-static", "type=ethernet", "autoconnect=true", "",
              "[ipv4]", "method=manual",
              f"address1={a.static_ip},{a.gw or ''}",
              f"dns={a.dns};" if a.dns else "", "may-fail=false", "", "[ipv6]", "method=auto", ""]
        open(os.path.join(cfg, "network", "ethernet-static.nmconnection"), "w",
             newline="\n").write("\n".join(nm))
        say(f"Ethernet static {a.static_ip}")
    if a.wifi_ssid and a.wifi_psk:
        nm = ["[connection]", "id=wifi", "type=wifi", "autoconnect=true", "",
              "[wifi]", "mode=infrastructure", f"ssid={a.wifi_ssid}", "",
              "[wifi-security]", "key-mgmt=wpa-psk", f"psk={a.wifi_psk}", "",
              "[ipv4]", "method=auto", "", "[ipv6]", "method=auto", ""]
        open(os.path.join(cfg, "network", "wifi.nmconnection"), "w",
             newline="\n").write("\n".join(nm))
        say(f"Wi-Fi {a.wifi_ssid}")
    say(f"hostname after boot: ha host update --hostname {a.hostname}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--board", default="rpi4-64", choices=BOARDS)
    ap.add_argument("--version", default="latest")
    ap.add_argument("--disk", type=int, help="Windows disk number")
    ap.add_argument("--device", help="Linux/macOS device")
    ap.add_argument("--config-usb", help="only write CONFIG to this mounted FAT drive")
    ap.add_argument("--image-out", help="decompress to a file (test)")
    ap.add_argument("--image-file", help="local .img.xz")
    ap.add_argument("--pubkey", help="authorized_keys file")
    ap.add_argument("--hostname", default="ha-standby")
    ap.add_argument("--static-ip")
    ap.add_argument("--gw")
    ap.add_argument("--dns")
    ap.add_argument("--wifi-ssid")
    ap.add_argument("--wifi-psk")
    ap.add_argument("--yes", action="store_true")
    a = ap.parse_args()

    if a.list:
        show_disks()
        return
    if a.config_usb:
        if not os.path.isdir(a.config_usb):
            die(f"{a.config_usb} is not a mounted directory")
        write_config(a.config_usb, a)
        return
    if not (a.disk is not None or a.device or a.image_out):
        die("give --list, --disk/--device, --config-usb, or --image-out")

    img = a.image_file or download(resolve(a.board, a.version))
    if a.image_out:
        with lzma.open(img, "rb") as src, open(a.image_out, "wb") as dst:
            shutil.copyfileobj(src, dst, 4 << 20)
        say(f"wrote {a.image_out}")
        return
    if not a.yes:
        die("refusing to erase a disk without --yes")
    if a.disk is not None:
        if os.name != "nt":
            die("--disk is for Windows; use --device")
        write_windows(a.disk, img)
        boot = find_boot_windows(a.disk)
    else:
        write_unix(a.device, img)
        boot = find_boot_unix(a.device)
    if not boot:
        die("boot partition not mounted; mount the 'hassos-boot' partition and run "
            "--config-usb MOUNT --pubkey FILE")
    if os.name != "nt" and str(boot).startswith("/dev/"):
        mnt = tempfile.mkdtemp(prefix="hub-boot-")
        subprocess.run(["mount", boot, mnt], check=True)
        try:
            write_config(mnt, a)
        finally:
            subprocess.run(["sync"])
            subprocess.run(["umount", mnt], check=False)
    else:
        write_config(boot, a)
    say("done: put it in the Pi, boot, then run 'hub join --ssh root@<ip>' from a node")


if __name__ == "__main__":
    main()
