#!/usr/bin/env python3
"""hub - one command to provision, join, recover or inspect a hub cluster.

Works on Linux (including a Raspberry Pi), WSL and Windows for card/USB
provisioning. It is a thin, readable wrapper around the scripts in this repo:

  hub provision ...   write HAOS + CONFIG to an SD card or USB (provision.py)
  hub join ...        enroll a Linux box, from any enrolled node or a PC
  hub discover ...    find new HAOS hosts on the LAN
  hub install ...     make this Linux box a standby (install-standby.sh)
  hub status ...      cluster/failover status (replica.py)
  hub recover ...     fetch/decrypt/restore (recover/restore.py)

Examples:
  hub provision --list
  hub provision --disk 3 --yes --board rpi4-64 --pubkey keys.txt --static-ip 192.168.86.102/24 --gw 192.168.86.1 --dns 192.168.86.216
  hub join --ssh root@192.168.86.104
  hub discover --cidr 192.168.86.0/24 --join
  hub status
  hub recover fetch --out /tmp/hub-restore

No secrets are stored here. The hub's private repos are read with tokens the
operator supplies (password manager), never committed.
"""
import argparse
import concurrent.futures
import json
import os
import shutil
import socket
import subprocess
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
PRIMARY = os.environ.get("HUB_PRIMARY", "192.168.86.100")
KEY = os.environ.get("HUB_SSH_KEY") or os.path.expanduser("~/.ssh/id_ed25519")


def say(m):
    print(m, flush=True)


def die(m, c=1):
    print("ERROR " + m, file=sys.stderr)
    sys.exit(c)


def run(script, args, passthrough=True):
    p = os.path.join(HERE, script)
    if not os.path.isfile(p):
        die(f"{script} not found next to hub ({HERE})")
    cmd = [sys.executable, p] + args
    return subprocess.run(cmd).returncode


def ssh(host, cmd, key=None, port=22, check=True):
    k = key or KEY
    opts = ["-i", k, "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null", "-o", "ConnectTimeout=6"]
    p = subprocess.run(["ssh"] + opts + ["-p", str(port), host, cmd],
                       capture_output=True, text=True)
    if check and p.returncode:
        die(f"ssh {host} failed: {(p.stderr or p.stdout)[-400:]}")
    return p


def is_primary():
    try:
        c = json.load(open("/etc/replica/replica.json"))
    except Exception:
        return False
    for n in c.get("nodes", []):
        if n.get("role") == "primary" and n.get("address") in _ips():
            return True
    return False


def _ips():
    out = subprocess.run(["hostname", "-I"], capture_output=True, text=True).stdout
    return set(out.split())


def cmd_provision(args):
    return run("provision.py", args.args)


def cmd_install(args):
    return run("install-standby.sh", args.args)


def cmd_status(args):
    cfg = args.config or ("/etc/replica/replica.json"
                          if os.path.isfile("/etc/replica/replica.json")
                          else os.path.join(HERE, "replica.json"))
    if not os.path.isfile(cfg):
        die("replica.json not found; this box is not enrolled yet")
    return run("replica.py", ["--config", cfg, "status"])


def cmd_recover(args):
    p = os.path.join(HERE, "recover", "restore.py")
    if not os.path.isfile(p):
        p = os.path.join(HERE, "restore.py")
    if not os.path.isfile(p):
        die("recover/restore.py not found")
    return subprocess.run([sys.executable, p] + args.args).returncode


def cmd_join(args):
    target = args.ssh
    if is_primary():
        cfg = args.config or os.path.join(HERE, "replica.json")
        return run("replica.py", ["--config", cfg, "join", "--ssh", target] +
                   (["--name", args.name] if args.name else []) +
                   (["--address", args.address] if args.address else []) +
                   (["--iface", args.iface] if args.iface else []))
    # not the primary: ask the primary to join the target
    say(f"asking the primary {PRIMARY} to enroll {target}")
    remote = (f"sudo python3 /share/tools/replica/replica.py "
              f"--config /share/tools/replica/replica.json join --ssh {target}")
    if args.name:
        remote += f" --name {args.name}"
    if args.address:
        remote += f" --address {args.address}"
    p = ssh(f"hassio@{PRIMARY}", remote, key=args.key or KEY, port=22, check=False)
    sys.stdout.write(p.stdout)
    sys.stderr.write(p.stderr)
    if p.returncode:
        die("primary join failed; check that the primary can SSH to the target "
            "(authorize its key on the new box first)")
    return 0


def scan(cidr, ports, timeout):
    import ipaddress
    net = ipaddress.ip_network(cidr, strict=False)
    found = []

    def one(ip, port):
        try:
            with socket.create_connection((str(ip), port), timeout=timeout):
                return (str(ip), port)
        except OSError:
            return None

    jobs = [(ip, port) for ip in net.hosts() for port in ports]
    with concurrent.futures.ThreadPoolExecutor(max_workers=128) as pool:
        for r in pool.map(lambda x: one(*x), jobs):
            if r:
                found.append(r)
    return found


def cmd_discover(args):
    ports = [int(p) for p in args.ports.split(",")]
    say(f"scanning {args.cidr} ports {ports}")
    found = scan(args.cidr, ports, args.timeout)
    for ip, port in sorted(found):
        host = ip
        meta = ""
        if port == 22222:
            p = ssh(f"root@{ip}", "hostname; ha os info --raw-json 2>/dev/null | head -c 120",
                    key=args.key or KEY, port=port, check=False)
            if p.returncode == 0:
                meta = " ".join(p.stdout.split())[:120]
                host = f"root@{ip}:{port}"
        say(f"  {ip}:{port}  {meta}")
        if args.join and port == 22222 and meta:
            say(f"  joining {ip}...")
            cmd_join(argparse.Namespace(ssh=f"root@{ip}", name=args.name,
                                        address=ip, iface=args.iface,
                                        config=None, key=args.key))
    if not found:
        say("no hosts found")
    return 0


def main():
    ap = argparse.ArgumentParser(prog="hub", description="Provision / join / recover a hub cluster")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("provision", add_help=False)
    p.set_defaults(fn=cmd_provision, rest=True)

    p = sub.add_parser("install", add_help=False)
    p.set_defaults(fn=cmd_install, rest=True)

    p = sub.add_parser("join")
    p.add_argument("--ssh", required=True, help="user@host of the new Linux box")
    p.add_argument("--name"); p.add_argument("--address"); p.add_argument("--iface")
    p.add_argument("--config"); p.add_argument("--key")
    p.set_defaults(fn=cmd_join)

    p = sub.add_parser("discover")
    p.add_argument("--cidr", default="192.168.86.0/24")
    p.add_argument("--ports", default="22222")
    p.add_argument("--timeout", type=float, default=0.25)
    p.add_argument("--key"); p.add_argument("--iface"); p.add_argument("--name")
    p.add_argument("--join", action="store_true")
    p.set_defaults(fn=cmd_discover)

    p = sub.add_parser("status")
    p.add_argument("--config")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("recover", add_help=False)
    p.set_defaults(fn=cmd_recover, rest=True)

    a, rest = ap.parse_known_args()
    if getattr(a, "rest", False):
        a.args = rest
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
