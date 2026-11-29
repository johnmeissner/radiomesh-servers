"""Keep this site's client networks out of the NetBird tunnel.

The NetBird client sends traffic for any network it has a route for into wt0.
If one of those routes covers a network at THIS node's own site (a client VLAN
the site router routes to the node, or another site reusing the same range),
replies to local clients vanish into the tunnel and those clients can't reach
Mumble or DNS on the node's LAN IP, while everything works over NetBird.

For every range in NODE_LAN_CIDRS (by definition networks local to this node)
dns-sync keeps a policy rule, ahead of NetBird's own rules:

    ip rule add to <cidr> lookup main priority 90

so traffic to those clients follows the host's normal routing table (the LAN /
default gateway). Rules at that priority that no longer match NODE_LAN_CIDRS
are removed. LOCAL_ROUTES=off disables it; LOCAL_ROUTE_PRIORITY changes the
priority (it must stay below NetBird's, which are 105 and up).
"""
from __future__ import annotations

import ipaddress
import json
import logging
import shutil
import subprocess

log = logging.getLogger("local-routes")


def wanted(cidrs: list[str], netbird_cidr: str) -> list[str]:
    nb = ipaddress.ip_network(netbird_cidr, strict=False)
    out = []
    for c in cidrs:
        try:
            net = ipaddress.ip_network(c.strip(), strict=False)
        except ValueError:
            continue
        if net.version != 4 or net.prefixlen == 0 or net.overlaps(nb):
            log.warning("not adding a local rule for %s (default route or overlaps NetBird %s)", net, nb)
            continue
        if str(net) not in out:
            out.append(str(net))
    return out


def _ip(*args: str) -> str:
    return subprocess.run(["ip", *args], check=True, capture_output=True, text=True).stdout


def current(priority: int) -> list[str]:
    rules = json.loads(_ip("-4", "-j", "rule", "show") or "[]")
    out = []
    for r in rules:
        if r.get("priority") == priority and r.get("table") == "main" and r.get("dst"):
            dst = r["dst"]
            out.append(str(ipaddress.ip_network(f"{dst}/{r.get('dstlen', 32)}", strict=False)))
    return out


def reconcile(cidrs: list[str], netbird_cidr: str, priority: int = 90) -> tuple[list[str], list[str]]:
    """Make the rules at `priority` match the wanted CIDRs. Returns (added, removed)."""
    if not shutil.which("ip"):
        raise RuntimeError("the 'ip' command (iproute2) is missing in this container")
    want = wanted(cidrs, netbird_cidr)
    have = current(priority)
    added = [c for c in want if c not in have]
    removed = [c for c in have if c not in want]
    for c in removed:
        _ip("-4", "rule", "del", "to", c, "lookup", "main", "priority", str(priority))
        log.info("removed local rule: to %s lookup main", c)
    for c in added:
        _ip("-4", "rule", "add", "to", c, "lookup", "main", "priority", str(priority))
        log.info("local clients on %s now bypass the NetBird tunnel (ip rule, priority %d)", c, priority)
    return added, removed
