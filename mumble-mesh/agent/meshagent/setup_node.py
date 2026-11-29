"""Prepare a node's .env (runs inside a container; the host needs only Docker).

    docker compose -f setup.compose.yml run --rm setup --name rn1 --first [options]
    docker compose -f setup.compose.yml run --rm setup --name rn4 --seed 100.92.10.1 [options]

(scripts/setup-node.sh and scripts/deploy.sh wrap this.) Nothing here needs
NetBird to be up: the node's NetBird IP is read from the NetBird container's
interface at runtime, and a new node fetches mesh.yaml from its seed on first
start.
"""
from __future__ import annotations

import argparse
import ipaddress
import os
import re
import secrets
import shutil
import sys

WORK = os.environ.get("WORK", "/work")

PASS_THROUGH = ("MESH_SECRET", "CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ZONE_ID", "CLOUDFLARE_API_KEY",
                "CLOUDFLARE_EMAIL", "ACME_EMAIL", "ACME_SERVER", "MUMBLE_SERVER_PASSWORD",
                "NB_SETUP_KEY", "NB_MANAGEMENT_URL", "NETBIRD_API_TOKEN", "NETBIRD_API_URL", "TZ")


def die(msg: str):
    sys.exit(f"setup: {msg}")


def parse(argv):
    p = argparse.ArgumentParser(prog="setup", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--name", required=True, help="node name, e.g. rn4")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--first", action="store_true", help="first node of a new mesh (creates the mesh secret)")
    g.add_argument("--seed", help="NetBird IP(s) of existing node(s), comma separated")
    p.add_argument("--public-ip", default="", help="public IP reachable on 64738, or 'auto' (dynamic)")
    p.add_argument("--lan-ip", default="", help="address on the site LAN")
    p.add_argument("--lan-cidrs", default="", help="client networks that should use this node")
    p.add_argument("--priority", type=int, default=100, help="lower = preferred failover target")
    p.add_argument("--netbird-ip", default="", help="fix the NetBird IP instead of detecting it")
    p.add_argument("--host-netbird", action="store_true",
                   help="NetBird is already installed on the host: don't run the NetBird container")
    p.add_argument("--no-dns", action="store_true", help="don't run Technitium here")
    p.add_argument("--no-acme", action="store_true", help="manage certs/ by hand instead of Let's Encrypt")
    p.add_argument("--force", action="store_true", help="overwrite an existing .env")
    a = p.parse_args(argv)
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", a.name):
        die("--name must be lowercase letters, digits and dashes (e.g. rn4)")
    for ip in filter(None, [a.lan_ip, a.netbird_ip, "" if a.public_ip in ("", "auto") else a.public_ip]):
        try:
            ipaddress.ip_address(ip)
        except ValueError:
            die(f"{ip!r} is not an IP address")
    for c in filter(None, a.lan_cidrs.split(",")):
        try:
            ipaddress.ip_network(c.strip(), strict=False)
        except ValueError:
            die(f"{c!r} is not a network (e.g. 192.168.1.0/24)")
    if a.seed:
        for ip in a.seed.split(","):
            try:
                ipaddress.ip_address(ip.strip())
            except ValueError:
                die(f"--seed {ip!r} must be a NetBird IP address")
    return a


def main(argv=None):
    a = parse(sys.argv[2:] if argv is None else argv)
    env_path = os.path.join(WORK, ".env")
    if os.path.exists(env_path) and not a.force:
        die(".env already exists (use --force to replace it)")

    secret = os.environ.get("MESH_SECRET", "")
    generated = False
    if not secret:
        if not a.first:
            die("MESH_SECRET must be set (the same value as on the other nodes)")
        secret, generated = secrets.token_hex(24), True
    if len(secret) < 16:
        die("MESH_SECRET must be at least 16 characters")

    profiles = [p for p, off in (("netbird", a.host_netbird), ("dns", a.no_dns), ("acme", a.no_acme)) if not off]
    if "netbird" in profiles and not os.environ.get("NB_SETUP_KEY"):
        print("warning: no NB_SETUP_KEY; the NetBird container can't join until you add one to .env",
              file=sys.stderr)
    if "acme" in profiles and not (os.environ.get("CLOUDFLARE_API_TOKEN") or os.environ.get("CLOUDFLARE_API_KEY")):
        print("warning: no Cloudflare credentials; certificates won't be issued", file=sys.stderr)

    values = {
        "NODE_NAME": a.name, "NODE_NETBIRD_IP": a.netbird_ip, "NODE_PUBLIC_IP": a.public_ip,
        "NODE_LAN_IP": a.lan_ip, "NODE_LAN_CIDRS": a.lan_cidrs.replace(" ", ""),
        "NODE_PRIORITY": str(a.priority), "MESH_SECRET": secret, "MESH_SEEDS": (a.seed or "").replace(" ", ""),
        "COMPOSE_PROFILES": ",".join(profiles),
        "MUMBLE_SUPERUSER_PASSWORD": secrets.token_hex(16), "TECHNITIUM_PASSWORD": secrets.token_hex(16),
        "ACME_EMAIL": os.environ.get("ACME_EMAIL") or "you@example.com",
        "ACME_SERVER": os.environ.get("ACME_SERVER") or "letsencrypt",
        "NB_MANAGEMENT_URL": os.environ.get("NB_MANAGEMENT_URL") or "https://api.netbird.io:443",
    }
    for k in PASS_THROUGH:
        if os.environ.get(k) and k not in values:
            values[k] = os.environ[k]

    lines, seen = [], set()
    with open(os.path.join(WORK, ".env.example")) as f:
        for line in f.read().splitlines():
            m = re.match(r"^#?\s*([A-Z_][A-Z0-9_]*)=", line)
            if m and m.group(1) in values and (not line.startswith("#") or m.group(1) in PASS_THROUGH):
                lines.append(f"{m.group(1)}={values[m.group(1)]}")
                seen.add(m.group(1))
            else:
                lines.append(line)
    for k in values:
        if k not in seen:
            lines.append(f"{k}={values[k]}")
    tmp = env_path + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, env_path)

    cfg_dir = os.path.join(WORK, "config")
    os.makedirs(cfg_dir, exist_ok=True)
    os.makedirs(os.path.join(WORK, "certs"), exist_ok=True)
    cfg = os.path.join(cfg_dir, "mesh.yaml")
    if a.first and not os.path.exists(cfg):
        legacy = os.path.join(WORK, "mesh.yaml")  # e.g. copied in by deploy.sh
        shutil.copy(legacy if os.path.exists(legacy) else os.path.join(WORK, "mesh.example.yaml"), cfg)
        print(f"config/mesh.yaml created from {'mesh.yaml' if os.path.exists(legacy) else 'mesh.example.yaml'}")
    elif not a.first and not os.path.exists(cfg):
        print(f"config/mesh.yaml will be fetched from the seed ({a.seed}) on first start")

    uid, gid = os.environ.get("HOST_UID"), os.environ.get("HOST_GID")
    if uid and gid:
        for p in (env_path, cfg_dir, os.path.join(WORK, "certs")) + ((cfg,) if os.path.exists(cfg) else ()):
            os.chown(p, int(uid), int(gid))

    print(f".env written for {a.name} (profiles: {','.join(profiles)}; passwords generated; mode 600)")
    if generated:
        print(f"\nMESH_SECRET={secret}\n^ new mesh secret: every other node needs this exact value")
    print("next: docker compose up -d --build")
