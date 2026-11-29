"""Keeps a NetBird nameserver group pointing radiomesh.me at the nodes' Technitium.

NetBird peers in the configured distribution groups then resolve radiomesh.me
(including mumble.radiomesh.me) through the mesh's own Technitium servers, over
NetBird. The group follows the mesh as it changes:

  * every node probes every member's Technitium (UDP 53 on its NetBird IP);
  * the group holds up to 3 answering nodes (NetBird's limit), best first by
    node priority, then name;
  * a node that stops answering is replaced within ~30 s, a new node is added
    when there's room (or when it outranks one), a forgotten node disappears;
  * it is never emptied: if no Technitium answers, the last good set stays.

Only one node writes: the first healthy node by (priority, name), the same rule
everywhere, so nodes agree without coordinating.
"""
from __future__ import annotations

import logging
import time

import requests

from .config import Mesh

log = logging.getLogger("netbird-dns")
MAX_NS = 3  # NetBird accepts 1..3 nameservers per group


def leader(mesh: Mesh, health) -> str | None:
    for n in sorted(mesh.nodes, key=lambda n: (n.priority, n.name)):
        h = health.get(n.name)
        if h is not None and h.up:
            return n.name
    return None


def desired_ips(mesh: Mesh, dns_health, limit: int = MAX_NS) -> list[str]:
    ok = [n for n in mesh.nodes if dns_health.get(n.name) is not None and dns_health[n.name].up]
    ok.sort(key=lambda n: (n.priority, n.name))
    return [n.netbird_ip for n in ok[:max(1, min(limit, MAX_NS))]]


class NetBirdError(RuntimeError):
    pass


class NetBirdAPI:
    def __init__(self, url: str, token: str):
        self.url = url.rstrip("/")
        if self.url.endswith(":443"):
            self.url = self.url[:-4]
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Token {token}", "Accept": "application/json"})

    def _req(self, method: str, path: str, **kw):
        r = self.s.request(method, f"{self.url}/api{path}", timeout=20, **kw)
        if r.status_code >= 400:
            raise NetBirdError(f"{method} {path}: HTTP {r.status_code} {r.text[:200]}")
        return r.json() if r.content else None

    def group_ids(self, names: list[str]) -> list[str]:
        groups = self._req("GET", "/groups")
        by_name = {g["name"]: g["id"] for g in groups}
        missing = [n for n in names if n not in by_name]
        if missing:
            raise NetBirdError(f"NetBird groups not found: {', '.join(missing)}")
        return [by_name[n] for n in names]

    def find(self, name: str) -> dict | None:
        return next((g for g in self._req("GET", "/dns/nameservers") if g.get("name") == name), None)

    def create(self, obj: dict) -> dict:
        return self._req("POST", "/dns/nameservers", json=obj)

    def update(self, gid: str, obj: dict) -> dict:
        return self._req("PUT", f"/dns/nameservers/{gid}", json=obj)


class Reconciler:
    def __init__(self, mesh: Mesh, api: NetBirdAPI):
        self.mesh, self.api = mesh, api
        # warm-up: let gossip and probes settle so a just-started writer
        # doesn't publish a group from a partial view
        self.next_run = time.monotonic() + float(__import__("os").environ.get("NETBIRD_DNS_WARMUP", "20"))
        self.group_ids: list[str] | None = None
        self.last: list[str] = []

    def body(self, ips: list[str]) -> dict:
        m = self.mesh
        return {
            "name": m.nbdns_name,
            "description": f"managed by mumble-mesh: {', '.join(m.nbdns_domains)} -> node Technitium",
            "nameservers": [{"ip": ip, "ns_type": "udp", "port": 53} for ip in ips],
            "enabled": True,
            "groups": self.group_ids,
            "primary": False,
            "domains": m.nbdns_domains,
            "search_domains_enabled": m.nbdns_search_domains,
        }

    def run(self, dns_health, force: bool = False) -> list[str]:
        if time.monotonic() < self.next_run and not force:
            return self.last
        self.next_run = time.monotonic() + self.mesh.nbdns_interval
        ips = desired_ips(self.mesh, dns_health, self.mesh.nbdns_max)
        if not ips:
            return self.last  # nothing answers: keep whatever is there
        if self.group_ids is None:
            self.group_ids = self.api.group_ids(self.mesh.nbdns_groups)
        want = self.body(ips)
        cur = self.api.find(self.mesh.nbdns_name)
        if cur is None:
            self.api.create(want)
            log.info("created nameserver group %r: %s -> %s", want["name"], ",".join(want["domains"]), ", ".join(ips))
        else:
            have = {k: cur.get(k) for k in want}
            have["nameservers"] = [{"ip": n["ip"], "ns_type": n.get("ns_type", "udp"), "port": n.get("port", 53)}
                                   for n in cur.get("nameservers", [])]
            if have != want:
                self.api.update(cur["id"], want)
                old = [n["ip"] for n in cur.get("nameservers", [])]
                log.info("nameserver group %r: %s -> %s", want["name"], ", ".join(old) or "-", ", ".join(ips))
        self.last = ips
        return ips
