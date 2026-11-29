"""Self-healing public DNS in Cloudflare for mumble.radiomesh.me.

Every node probes every public node's PUBLIC address (TCP 64738), the way an
internet client would, and serves its findings to its peers over NetBird.
From the collected reports each public node then reconciles Cloudflare:

  * it ADDS its own A record when a majority of all mesh nodes report it
    reachable (its own vote = its local Mumble health, since many routers
    can't hairpin to their own public IP);
  * any node DELETES a node's A record when a majority report it unreachable;
  * nothing happens without a majority, so a node with a broken view, or one
    cut off from the mesh, can neither wipe records nor make them flap;
  * the last A record on the name is never deleted.

Records whose IP belongs to a mesh node are managed (including ones you added
by hand); any other A record on the name is left alone. Records are always
DNS-only: Cloudflare's proxy doesn't carry Mumble.
"""
from __future__ import annotations

import logging
import time

import requests

from .config import Mesh

log = logging.getLogger("public-dns")
API = "https://api.cloudflare.com/client/v4"


def comment(node: str) -> str:
    return f"mumble-mesh node={node}"


# --------------------------------------------------------------------------- votes
def tally(mesh: Mesh, reports: dict[str, dict], target: str) -> tuple[int, int]:
    """(up votes, down votes) for target's public reachability across fresh reports."""
    up = down = 0
    for r in reports.values():
        v = r.get("public", {}).get(target)
        if v is True:
            up += 1
        elif v is False:
            down += 1
    return up, down


def quorum(mesh: Mesh) -> int:
    return len(mesh.nodes) // 2 + 1


def decide(mesh: Mesh, me: str, reports: dict[str, dict]) -> tuple[bool, set[str]]:
    """Returns (should this node publish itself, public nodes whose record must go)."""
    need = quorum(mesh)
    remove = set()
    for n in mesh.nodes:
        if not n.is_public:
            continue
        _, down = tally(mesh, reports, n.name)
        if down >= need:
            remove.add(n.name)
    me_node = mesh.node(me)
    up, _ = tally(mesh, reports, me)
    add_self = me_node.is_public and bool(me_node.public_ip) and up >= need and me not in remove
    return add_self, remove


def plan(mesh: Mesh, me: str, reports: dict[str, dict], records: list[dict]) -> tuple[list[str], list[dict]]:
    """Given current Cloudflare A records for the shared name, return (ips to add,
    records to delete)."""
    add_self, remove = decide(mesh, me, reports)
    by_ip = {n.public_ip: n.name for n in mesh.nodes if n.public_ip}
    me_ip = mesh.node(me).public_ip
    have = {r["content"] for r in records}
    adds = [me_ip] if add_self and me_ip not in have else []
    deletes = []
    members = {n.name for n in mesh.nodes}
    for r in records:
        owner = by_ip.get(r["content"])
        note = r.get("comment") or ""
        stale_self = (note == comment(me) and r["content"] != me_ip and me_ip)
        # tagged by a node that has since been forgotten (and the IP isn't reused)
        orphan = (note.startswith("mumble-mesh node=") and owner is None
                  and note.split("=", 1)[1] not in members)
        if (owner and owner in remove) or stale_self or orphan:
            deletes.append(r)
    # never leave the shared name with no A record at all
    remaining = len(records) + len(adds) - len(deletes)
    while deletes and remaining < 1:
        deletes.pop()
        remaining += 1
    return adds, deletes


# --------------------------------------------------------------------------- IP detection
def detect_public_ip(timeout: float = 5.0) -> str | None:
    """This node's public IPv4, as seen from the internet."""
    for url in ("https://1.1.1.1/cdn-cgi/trace", "https://1.0.0.1/cdn-cgi/trace"):
        try:
            r = requests.get(url, timeout=timeout)
            for line in r.text.splitlines():
                if line.startswith("ip=") and "." in line:
                    return line[3:].strip()
        except requests.RequestException:
            continue
    return None


# --------------------------------------------------------------------------- Cloudflare
class CloudflareError(RuntimeError):
    pass


class Cloudflare:
    def __init__(self, zone: str, token: str = "", zone_id: str = "", api_key: str = "",
                 email: str = "", api: str = API):
        if token:
            self.headers = {"Authorization": f"Bearer {token}"}
        elif api_key and email:
            self.headers = {"X-Auth-Key": api_key, "X-Auth-Email": email}
        else:
            raise CloudflareError("set CLOUDFLARE_API_TOKEN (or CLOUDFLARE_API_KEY + CLOUDFLARE_EMAIL)")
        self.zone, self.zone_id, self.api = zone, zone_id, api.rstrip("/")
        self.s = requests.Session()

    def _req(self, method: str, path: str, ok_missing: bool = False, **kw):
        r = self.s.request(method, f"{self.api}{path}", headers=self.headers, timeout=20, **kw)
        if ok_missing and r.status_code == 404:
            return None  # another node deleted it first
        try:
            j = r.json()
        except ValueError:
            raise CloudflareError(f"{method} {path}: HTTP {r.status_code}")
        if not j.get("success"):
            raise CloudflareError(f"{method} {path}: {j.get('errors')}")
        return j["result"]

    def zid(self) -> str:
        if not self.zone_id:
            res = self._req("GET", "/zones", params={"name": self.zone})
            if not res:
                raise CloudflareError(f"zone {self.zone} not visible to this token; set CLOUDFLARE_ZONE_ID")
            self.zone_id = res[0]["id"]
        return self.zone_id

    def list_a(self, name: str) -> list[dict]:
        return self._req("GET", f"/zones/{self.zid()}/dns_records",
                         params={"type": "A", "name": name, "per_page": 100})

    def add_a(self, name: str, ip: str, ttl: int, note: str):
        self._req("POST", f"/zones/{self.zid()}/dns_records",
                  json={"type": "A", "name": name, "content": ip, "ttl": ttl, "proxied": False,
                        "comment": note})

    def fix_a(self, rec: dict, ttl: int, note: str):
        self._req("PATCH", f"/zones/{self.zid()}/dns_records/{rec['id']}",
                  json={"ttl": ttl, "proxied": False, "comment": note})

    def delete(self, rec: dict):
        self._req("DELETE", f"/zones/{self.zid()}/dns_records/{rec['id']}", ok_missing=True)


class Reconciler:
    def __init__(self, mesh: Mesh, me: str, cf: Cloudflare):
        self.mesh, self.me, self.cf = mesh, me, cf
        self.next_run = 0.0

    def run(self, reports: dict[str, dict]) -> dict:
        """One reconciliation pass; returns a summary for the status file."""
        mesh, me = self.mesh, self.me
        if time.monotonic() < self.next_run:
            return {}
        self.next_run = time.monotonic() + mesh.pdns_interval
        recs = self.cf.list_a(mesh.fqdn)
        adds, deletes = plan(mesh, me, reports, recs)
        by_ip = {n.public_ip: n.name for n in mesh.nodes if n.public_ip}
        for r in deletes:
            self.cf.delete(r)
            log.info("- %s A %s (%s unreachable for a majority of nodes)", mesh.fqdn, r["content"],
                     by_ip.get(r["content"], "stale address"))
        for ip in adds:
            self.cf.add_a(mesh.fqdn, ip, mesh.pdns_ttl, comment(me))
            log.info("+ %s A %s (%s reachable for a majority of nodes)", mesh.fqdn, ip, me)
        # keep our own record DNS-only with the right TTL and owner tag
        me_ip = mesh.node(me).public_ip
        for r in recs:
            if r["content"] == me_ip and r not in deletes and (
                    r.get("proxied") or r.get("ttl") != mesh.pdns_ttl or r.get("comment") != comment(me)):
                self.cf.fix_a(r, mesh.pdns_ttl, comment(me))
                log.info("~ %s A %s set DNS-only, ttl %s", mesh.fqdn, me_ip, mesh.pdns_ttl)
        # this node's own pinned name follows its current IP
        if mesh.per_node_records and me_ip:
            name = mesh.node_fqdn(me)
            mine = self.cf.list_a(name)
            if [r["content"] for r in mine] != [me_ip]:
                for r in mine:
                    if r["content"] != me_ip:
                        self.cf.delete(r)
                if me_ip not in {r["content"] for r in mine}:
                    self.cf.add_a(name, me_ip, mesh.pdns_ttl, comment(me))
                log.info("%s A -> %s", name, me_ip)
        return {"records": sorted({r["content"] for r in recs} - {r["content"] for r in deletes} | set(adds))}
