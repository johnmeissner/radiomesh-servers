"""Mesh configuration: one mesh.yaml shared by every node, plus per-node env."""
from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass, field
from typing import Optional

import yaml

LINK_PREFIX = "[link]"  # every bridge bot's username starts with this


def slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return s or "root"


@dataclass
class Node:
    name: str
    netbird_ip: str
    public_ip: Optional[str] = None
    lan_ip: Optional[str] = None
    lan_cidrs: list[str] = field(default_factory=list)
    mumble_port: int = 64738
    priority: int = 100  # lower = preferred as a fallback target
    # public_ip: "auto" = this node detects its own (dynamic) public IP and
    # tells its peers; the value then lives here at runtime.
    public_ip_auto: bool = field(default=False, init=False)

    @property
    def is_public(self) -> bool:
        return self.public_ip_auto or bool(self.public_ip)

    def __post_init__(self):
        if str(self.public_ip).lower() == "auto":
            self.public_ip, self.public_ip_auto = None, True
        for ip in (self.netbird_ip, self.public_ip, self.lan_ip):
            if ip:
                ipaddress.ip_address(ip)
        for c in self.lan_cidrs:
            ipaddress.ip_network(c, strict=False)


@dataclass
class Channel:
    name: str
    linked: bool = True
    description: str = ""
    key: str = ""        # stable id; survives renames (defaults to the slug of the first name)
    position: int = 0
    aliases: list[str] = field(default_factory=list)  # earlier names (renames)

    def __post_init__(self):
        if not self.key:
            self.key = slug(self.name)

    @property
    def slug(self) -> str:
        return self.key


@dataclass
class Mesh:
    fqdn: str          # what clients type, e.g. mumble.radiomesh.me
    zone: str          # Technitium zone holding the records (default: fqdn itself)
    ttl: int
    manage_ns: bool
    netbird_cidr: str
    per_node_records: bool
    channels: list[Channel]
    nodes: list[Node]
    bitrate: int = 40000
    acme_challenge_alias: str = ""  # only when the fqdn is delegated away from Cloudflare
    pdns_enabled: bool = False      # self-healing public A records in Cloudflare
    pdns_zone: str = ""
    pdns_ttl: int = 60
    pdns_interval: int = 30         # seconds between Cloudflare reconciliations
    status_port: int = 7380         # dns-sync health reports, served on the NetBird IP
    nbdns_enabled: bool = False     # keep a NetBird nameserver group -> node Technitium
    nbdns_name: str = "radiomesh"
    nbdns_domains: list = field(default_factory=list)
    nbdns_groups: list = field(default_factory=lambda: ["All"])
    nbdns_max: int = 3
    nbdns_interval: int = 30
    nbdns_search_domains: bool = False

    def node_fqdn(self, name: str) -> str:
        return f"{name}.{self.fqdn}"

    def ns_fqdn(self, name: str) -> str:
        return f"ns-{name}.{self.fqdn}"

    def node(self, name: str) -> Node:
        for n in self.nodes:
            if n.name == name:
                return n
        raise SystemExit(f"NODE_NAME={name!r} is not listed under nodes: in mesh.yaml")

    def peers(self, name: str) -> list[Node]:
        return [n for n in self.nodes if n.name != name]

    @property
    def linked_channels(self) -> list[Channel]:
        return [c for c in self.channels if c.linked]


def load(path: str | None = None) -> Mesh:
    path = path or os.environ.get("MESH_CONFIG", "/config/mesh.yaml")
    with open(path) as f:
        raw = yaml.safe_load(f)
    m = raw.get("mesh", {})
    # nodes: may be empty. Nodes normally describe themselves in their own .env
    # and find each other through the membership gossip (membership.py).
    nodes = [Node(**n) for n in (raw.get("nodes") or [])]
    names = [n.name for n in nodes]
    if len(set(names)) != len(names):
        raise SystemExit("duplicate node names in mesh.yaml")
    chans = [Channel(**c) if isinstance(c, dict) else Channel(name=str(c)) for c in (raw.get("channels") or [])]
    for i, c in enumerate(chans):
        c.position = c.position or i
    slugs = [c.slug for c in chans]
    if len(set(slugs)) != len(slugs):
        raise SystemExit("two channels reduce to the same slug; rename one")
    fqdn = m.get("fqdn", "mumble.radiomesh.me").rstrip(".").lower()
    zone = m.get("zone", fqdn).rstrip(".").lower()
    if not (fqdn == zone or fqdn.endswith("." + zone)):
        raise SystemExit(f"mesh.fqdn {fqdn} is not inside mesh.zone {zone}")
    alias = str((raw.get("acme") or {}).get("challenge_alias") or "").rstrip(".").lower()
    if alias and (alias == zone or alias.endswith("." + zone)):
        raise SystemExit(f"acme.challenge_alias {alias} must be OUTSIDE {zone} (in the Cloudflare-hosted zone)")
    pd = raw.get("public_dns") or {}
    nd = raw.get("netbird_dns") or {}
    base_domain = ".".join(fqdn.split(".")[-2:])
    domains = [str(d).rstrip(".").lower() for d in (nd.get("domains") or [base_domain])]
    if len(str(nd.get("name", "radiomesh"))) > 40:
        raise SystemExit("netbird_dns.name must be at most 40 characters")
    return Mesh(
        nbdns_enabled=bool(nd.get("enabled", False)),
        nbdns_name=str(nd.get("name", base_domain.split(".")[0])),
        nbdns_domains=domains,
        nbdns_groups=[str(g) for g in (nd.get("groups") or ["All"])],
        nbdns_max=max(1, min(3, int(nd.get("max_nameservers", 3)))),
        nbdns_interval=max(10, int(nd.get("interval", 30))),
        nbdns_search_domains=bool(nd.get("search_domains", False)),
        pdns_enabled=bool(pd.get("enabled", False)),
        pdns_zone=str(pd.get("zone") or ".".join(fqdn.split(".")[-2:])).lower(),
        pdns_ttl=max(60, int(pd.get("ttl", 60))),
        pdns_interval=max(10, int(pd.get("interval", 30))),
        status_port=int(m.get("status_port", 7380)),
        acme_challenge_alias=alias,
        fqdn=fqdn,
        zone=zone,
        ttl=int(m.get("ttl", 30)),
        manage_ns=bool(m.get("manage_ns", False)),
        netbird_cidr=m.get("netbird_cidr", "100.64.0.0/10"),
        per_node_records=bool(m.get("per_node_records", True)),
        bitrate=int(m.get("bitrate", 40000)),
        channels=chans,
        nodes=nodes,
    )


def node_from_env() -> Node:
    """This node's own description, from its .env (NODE_*)."""
    from .netinfo import interface_ipv4

    name = env("NODE_NAME", required=True)
    nb = env("NODE_NETBIRD_IP") or interface_ipv4(env("NETBIRD_IFACE", "wt0"))
    if not nb:
        raise SystemExit("set NODE_NETBIRD_IP (could not read it from the NetBird interface)")
    cidrs = [c.strip() for c in env("NODE_LAN_CIDRS").split(",") if c.strip()]
    return Node(name=name, netbird_ip=nb, public_ip=env("NODE_PUBLIC_IP") or None,
                lan_ip=env("NODE_LAN_IP") or None, lan_cidrs=cidrs,
                mumble_port=int(env("NODE_MUMBLE_PORT", "64738")),
                priority=int(env("NODE_PRIORITY", "100")))


def env(name: str, default: str | None = None, required: bool = False) -> str:
    v = os.environ.get(name, default)
    if required and not v:
        raise SystemExit(f"environment variable {name} is required")
    return v or ""
