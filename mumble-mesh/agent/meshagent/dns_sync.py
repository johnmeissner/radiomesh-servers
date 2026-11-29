"""Keeps this node's Technitium answers for mumble.<zone> pointed at the best node.

Every node's Technitium hosts its own copy of the zone (no zone transfer: each
copy deliberately answers differently). The answer depends on who is asking,
via Technitium's Split Horizon app:

  client on this node's LAN     -> this node's LAN IP
  client on NetBird             -> this node's NetBird IP
  client on the public internet -> this node's public IP (public nodes)

...as long as the local Mumble server is healthy. When it is not, each class
of client is sent to the healthy peer with the lowest priority value, then the
lowest measured RTT, that it can actually reach.
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import socket
import struct
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from dataclasses import dataclass, field

import requests

from . import localroutes, membership, netbird_dns, publicdns
from .config import Mesh, Node, env, load, node_from_env

log = logging.getLogger("dns-sync")

APP_NAME = "Split Horizon"
APP_CLASS = "SplitHorizon.SimpleAddress"


# --------------------------------------------------------------------------- health
@dataclass
class Health:
    up: bool = False
    rtt: float = 9.9
    fails: int = 0
    oks: int = 0
    history: list = field(default_factory=list)

    def record(self, ok: bool, rtt: float | None):
        if ok:
            self.oks += 1
            self.fails = 0
            self.rtt = rtt if self.rtt >= 9.9 else 0.7 * self.rtt + 0.3 * rtt
            if not self.up and self.oks >= 2:
                self.up = True
                return "up"
        else:
            self.fails += 1
            self.oks = 0
            if self.up and self.fails >= 3:
                self.up = False
                self.rtt = 9.9
                return "down"
        return None

    def state(self):
        """True = up, False = confirmed down, None = not enough probes yet."""
        if self.up:
            return True
        return False if self.fails >= 3 else None


def mumble_ping(host: str, port: int = 64738, timeout: float = 1.5):
    """Mumble's UDP ping (what client server lists use). Returns
    (rtt_seconds, users, max_users), or None if there's no answer."""
    ident = os.urandom(8)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    t0 = time.monotonic()
    try:
        s.sendto(b"\0\0\0\0" + ident, (host, port))
        while True:
            data, _ = s.recvfrom(64)
            if len(data) >= 24 and data[4:12] == ident:
                users, max_users = struct.unpack(">II", data[12:20])
                return time.monotonic() - t0, users, max_users
    except OSError:
        return None
    finally:
        s.close()


def probe(host: str, port: int, timeout: float = 2.0) -> float | None:
    """Is a Mumble server up? Returns the round-trip time, or None.

    Uses the UDP ping first: Mumble answers it without logging anything. Only
    if that gets no answer (UDP filtered somewhere) does it fall back to a TCP
    connect, which the server logs as a connection that was opened and closed.
    """
    got = mumble_ping(host, port, timeout=min(timeout, 1.5))
    if got is not None:
        return got[0]
    t0 = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return time.monotonic() - t0
    except OSError:
        return None


# --------------------------------------------------------------------------- answers
def best(mesh: Mesh, me: str, health: dict[str, Health], need) -> Node | None:
    cands = [n for n in mesh.nodes if health[n.name].up and need(n)]
    cands.sort(key=lambda n: (n.name != me, n.priority, health[n.name].rtt, n.name))
    return cands[0] if cands else None


def main_record(mesh: Mesh, me: str, health: dict[str, Health]) -> dict:
    """Split Horizon record data for the shared name (mumble.radiomesh.me)."""
    self_node = mesh.node(me)
    self_up = health[me].up
    rec: dict[str, list[str]] = {}

    via_public = best(mesh, me, health, lambda n: bool(n.public_ip))
    via_netbird = best(mesh, me, health, lambda n: True)

    if via_netbird:
        rec[mesh.netbird_cidr] = [via_netbird.netbird_ip]

    for cidr in self_node.lan_cidrs:
        if self_up and self_node.lan_ip:
            rec[cidr] = [self_node.lan_ip]
        elif via_public:
            rec[cidr] = [via_public.public_ip]

    if via_public:
        rec["public"] = [via_public.public_ip]
        rec["private"] = [via_public.public_ip]
    elif self_up and self_node.lan_ip:
        rec["private"] = [self_node.lan_ip]

    if not rec:  # nothing healthy anywhere: answer with ourselves rather than nothing
        rec = static_node_record(mesh, self_node)
    return rec


def static_node_record(mesh: Mesh, n: Node) -> dict:
    """Record data for <node>.mumble.radiomesh.me: always that node, best path."""
    rec: dict[str, list[str]] = {mesh.netbird_cidr: [n.netbird_ip]}
    if n.lan_ip:
        for cidr in n.lan_cidrs:
            rec[cidr] = [n.lan_ip]
    if n.public_ip:
        rec["public"] = [n.public_ip]
        rec["private"] = [n.public_ip]
    return rec


def desired_records(mesh: Mesh, me: str, health: dict[str, Health]) -> list[tuple[str, str, object]]:
    """Every record this node's Technitium should hold: (type, name, data)."""
    out: list[tuple[str, str, object]] = [("APP", mesh.fqdn, main_record(mesh, me, health))]
    if mesh.per_node_records:
        for n in mesh.nodes:
            out.append(("APP", mesh.node_fqdn(n.name), static_node_record(mesh, n)))
    if mesh.acme_challenge_alias:
        # DNS-01 alias mode: Let's Encrypt asks for _acme-challenge.<name> here,
        # follows the CNAME to Cloudflare, where acme.sh wrote the TXT record.
        target = f"_acme-challenge.{mesh.acme_challenge_alias}"
        names = [mesh.fqdn] + [mesh.node_fqdn(n.name) for n in mesh.nodes]
        for name in names:
            out.append(("CNAME", f"_acme-challenge.{name}", target))
    return out


# --------------------------------------------------------------------------- technitium
class TechnitiumError(RuntimeError):
    pass


class Technitium:
    def __init__(self, url: str, user: str, password: str, token: str = ""):
        self.url = url.rstrip("/")
        self.user, self.password = user, password
        self.static_token = token
        self.token = token
        self.s = requests.Session()

    def login(self):
        if self.static_token:
            self.token = self.static_token
            return
        r = self.s.post(f"{self.url}/api/user/login",
                        data={"user": self.user, "pass": self.password}, timeout=10)
        j = r.json()
        if j.get("status") != "ok":
            raise TechnitiumError(f"login failed: {j.get('errorMessage', j)}")
        self.token = j["token"]

    def call(self, path: str, **params):
        for attempt in (1, 2):
            if not self.token:
                self.login()
            r = self.s.post(f"{self.url}/api/{path}", data={"token": self.token, **params}, timeout=60)
            j = r.json()
            status = j.get("status")
            if status == "ok":
                return j.get("response", {})
            if status == "invalid-token" and attempt == 1 and not self.static_token:
                self.token = ""
                continue
            raise TechnitiumError(f"{path}: {j.get('errorMessage', j)}")

    def ensure_app(self):
        apps = self.call("apps/list").get("apps", [])
        if any(a["name"] == APP_NAME for a in apps):
            return
        store = self.call("apps/listStoreApps").get("storeApps", [])
        app = next((a for a in store if a["name"] == APP_NAME), None)
        if not app:
            raise TechnitiumError(f"'{APP_NAME}' not found in the Technitium app store")
        log.info("installing Technitium app %s", APP_NAME)
        self.call("apps/downloadAndInstall", name=APP_NAME, url=app["url"])

    def ensure_zone(self, zone: str):
        zones = self.call("zones/list").get("zones", [])
        z = next((z for z in zones if z["name"].lower() == zone), None)
        if z is None:
            log.info("creating primary zone %s", zone)
            self.call("zones/create", zone=zone, type="Primary")
        elif z["type"] not in ("Primary", "Forwarder"):
            raise TechnitiumError(
                f"zone {zone} is a {z['type']} zone here; this node needs its own Primary copy "
                "(each node answers differently, so the zone must not be transferred/clustered)")

    def set_app_record(self, zone: str, name: str, data: dict, ttl: int):
        self.call("zones/records/add", zone=zone, domain=name, type="APP", ttl=str(ttl),
                  overwrite="true", appName=APP_NAME, classPath=APP_CLASS,
                  recordData=json.dumps(data, indent=2))

    def set_cname(self, zone: str, name: str, target: str, ttl: int):
        self.call("zones/records/add", zone=zone, domain=name, type="CNAME", ttl=str(ttl),
                  overwrite="true", cname=target)

    def ensure_listen(self, endpoints: list[str], nudge: bool = False) -> bool:
        """Listen for DNS only on these ip:port endpoints (avoids the host's own
        resolver on 127.0.0.53:53). With nudge, rebinds even if unchanged
        (e.g. NetBird's address appeared after Technitium started)."""
        cur = self.call("settings/get").get("dnsServerLocalEndPoints", [])
        if sorted(cur) == sorted(endpoints) and not nudge:
            return False
        if nudge and len(endpoints) > 0 and sorted(cur) == sorted(endpoints):
            others = endpoints[1:] or ["127.0.0.1:53"]
            self.call("settings/set", dnsServerLocalEndPoints=",".join(others))
        self.call("settings/set", dnsServerLocalEndPoints=",".join(endpoints))
        log.info("technitium now listens on %s", ", ".join(endpoints))
        return True

    def delete_records(self, zone: str, name: str, rtype: str):
        try:
            self.call("zones/records/delete", zone=zone, domain=name, type=rtype)
        except TechnitiumError as e:
            if "no such record" not in str(e).lower():
                raise

    def set_ns(self, zone: str, ns: list[tuple[str, str]], ttl: int):
        for i, (host, glue) in enumerate(ns):
            self.call("zones/records/add", zone=zone, domain=zone, type="NS", ttl=str(ttl),
                      overwrite="true" if i == 0 else "false", nameServer=host, glue=glue)


# --------------------------------------------------------------------------- agent API
class AgentServer:
    """Peer API on status_port, bound to the NetBird IP (and 127.0.0.1 for local
    tools). Every request needs `Authorization: Bearer <MESH_SECRET>`.

      GET  /report      this node's health/vote report
      GET  /members     the member list (and shared rooms)
      POST /members     exchange: merge the caller's members + rooms, reply with ours (gossip)
      GET  /rooms       the shared room list
      POST /rooms       (127.0.0.1 only) edit rooms: {"action", "name", ...}
      GET  /mesh.yaml   the shared config, so new nodes can fetch it
      POST /forget?name=X   (127.0.0.1 only) tombstone a retired node
    """

    def __init__(self, hosts: list[str], port: int, secret: str, store: membership.Store,
                 mesh_path: str):
        self.report: dict = {}
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _authed(self):
                got = self.headers.get("Authorization", "")
                if hmac.compare_digest(got.encode(), f"Bearer {secret}".encode()):
                    return True
                self.send_error(401)
                return False

            def _send(self, body: bytes, ctype="application/json"):
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if not self._authed():
                    return
                if self.path == "/report":
                    self._send(json.dumps(outer.report).encode())
                elif self.path == "/members":
                    self._send(json.dumps({"members": store.all(), "rooms": store.all_rooms()}).encode())
                elif self.path == "/rooms":
                    self._send(json.dumps({"rooms": store.all_rooms()}).encode())
                elif self.path == "/mesh.yaml":
                    with open(mesh_path, "rb") as f:
                        self._send(f.read(), "text/yaml")
                else:
                    self.send_error(404)

            def do_POST(self):
                if not self._authed():
                    return
                u = urlparse(self.path)
                if u.path == "/members":
                    try:
                        n = int(self.headers.get("Content-Length") or 0)
                        body = json.loads(self.rfile.read(n))
                        store.merge(body.get("members", []))
                        store.merge_rooms(body.get("rooms", []))
                    except (ValueError, AttributeError):
                        self.send_error(400)
                        return
                    self._send(json.dumps({"members": store.all(), "rooms": store.all_rooms()}).encode())
                    return
                if u.path == "/rooms" and self.client_address[0] == "127.0.0.1":
                    try:
                        n = int(self.headers.get("Content-Length") or 0)
                        b = json.loads(self.rfile.read(n))
                        rec = store.edit_room(b["action"], b["name"], b.get("new_name", ""),
                                              b.get("description", ""), bool(b.get("linked", True)))
                        self._send(json.dumps({"ok": True, "room": rec}).encode())
                    except (ValueError, KeyError, AttributeError) as e:
                        data = json.dumps({"ok": False, "error": str(e)}).encode()
                        self.send_response(400)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        self.wfile.write(data)
                    return
                if u.path != "/forget" or self.client_address[0] != "127.0.0.1":
                    self.send_error(404)
                    return
                name = parse_qs(u.query).get("name", [""])[0]
                ok = store.forget(name)
                self._send(json.dumps({"forgotten": ok, "name": name}).encode())

        def serve(host):
            while True:  # NetBird may not have its IP yet at boot
                try:
                    ThreadingHTTPServer((host, port), H).serve_forever()
                except OSError as e:
                    log.warning("agent API on %s:%s: %s (retrying)", host, port, e)
                    time.sleep(10)

        for h in dict.fromkeys(hosts):
            threading.Thread(target=serve, args=(h,), daemon=True, name=f"api-{h}").start()


class Peers:
    """Authenticated HTTP calls to other nodes' agent API."""

    def __init__(self, port: int, secret: str, timeout: float = 2.0):
        self.port, self.timeout = port, timeout
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Bearer {secret}"

    def get(self, ip: str, path: str, body: dict | None = None):
        try:
            url = f"http://{ip}:{self.port}{path}"
            r = (self.s.post(url, json=body, timeout=self.timeout) if body is not None
                 else self.s.get(url, timeout=self.timeout))
            return r.json() if r.status_code == 200 else None
        except (requests.RequestException, ValueError):
            return None


def gossip(peers: Peers, store: membership.Store, me: str, seeds: list[str]):
    targets = {n.netbird_ip for n in store.active() if n.name != me} | set(seeds)
    for ip in sorted(targets):
        got = peers.get(ip, "/members", body={"members": store.all(), "rooms": store.all_rooms()})
        if got:  # pushed ours, pulled theirs
            store.merge(got.get("members", []))
            store.merge_rooms(got.get("rooms", []))


def fetch_reports(mesh: Mesh, me: str, own: dict, peers: Peers) -> dict[str, dict]:
    reports = {me: own}
    for n in mesh.peers(me):
        r = peers.get(n.netbird_ip, "/report")
        if r and r.get("node") == n.name and abs(time.time() - r.get("time", 0)) < 120:
            reports[n.name] = r
    return reports


# --------------------------------------------------------------------------- bootstrap
def wait_for_netbird() -> Node:
    """This node's description; waits until the NetBird container has an IP."""
    from .netinfo import interface_ipv4

    iface = env("NETBIRD_IFACE", "wt0")
    warned = False
    while not env("NODE_NETBIRD_IP") and not interface_ipv4(iface):
        if not warned:
            log.info("waiting for NetBird (%s) to come up ...", iface)
            warned = True
        time.sleep(3)
    n = node_from_env()
    log.info("this node: %s, NetBird %s", n.name, n.netbird_ip)
    return n


def fetch_config(path: str, seeds: list[str], secret: str, port: int):
    """First start of a new node: get the shared mesh.yaml from a seed."""
    if not seeds:
        raise SystemExit(f"{path} is missing and MESH_SEEDS is empty (the first node needs config/mesh.yaml)")
    hdr = {"Authorization": f"Bearer {secret}"}
    attempt = 0
    while True:
        for ip in seeds:
            try:
                r = requests.get(f"http://{ip}:{port}/mesh.yaml", headers=hdr, timeout=5)
                if r.status_code == 200 and r.text.strip():
                    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
                    tmp = path + ".tmp"
                    with open(tmp, "w") as f:
                        f.write(r.text)
                    os.replace(tmp, path)
                    log.info("fetched shared config from seed %s", ip)
                    return
                if r.status_code == 401:
                    log.error("seed %s refused our MESH_SECRET; it must match the other nodes", ip)
            except requests.RequestException:
                pass
        if attempt % 10 == 0:
            log.info("waiting for a seed (%s) to hand over mesh.yaml ...", ", ".join(seeds))
        attempt += 1
        time.sleep(6)


def dns_answers(ip: str, name: str, timeout: float = 2.0) -> bool:
    """Does a DNS server on ip:53 answer at all? (any response counts)"""
    qname = b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\0"
    query = b"\x13\x37\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + qname + b"\x00\x01\x00\x01"
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.sendto(query, (ip, 53))
        data, _ = s.recvfrom(512)
        return data[:2] == b"\x13\x37"
    except OSError:
        return False
    finally:
        s.close()


# --------------------------------------------------------------------------- loop
def main():
    logging.basicConfig(level=env("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    mesh_path = env("MESH_CONFIG", "/config/mesh.yaml")
    me = env("NODE_NAME", required=True)
    secret = env("MESH_SECRET", required=True)
    if len(secret) < 16:
        raise SystemExit("MESH_SECRET must be at least 16 characters (same on every node)")
    seeds = [s.strip() for s in env("MESH_SEEDS").split(",") if s.strip()]
    self_node = None
    if os.path.exists(mesh_path) and not env("NODE_NETBIRD_IP"):
        static = {n.name: n for n in load(mesh_path).nodes}  # legacy: nodes listed in mesh.yaml
        self_node = static.get(me)
    if self_node is None:
        self_node = wait_for_netbird()
    if not os.path.exists(mesh_path):
        fetch_config(mesh_path, seeds, secret, int(env("STATUS_PORT", "7380")))
    mesh = load(mesh_path)
    store = membership.Store(env("MESH_STATE", "/state/members.json"), self_node,
                             [n for n in mesh.nodes if n.name != me], rooms=mesh.channels)
    local_host = env("LOCAL_MUMBLE_PROBE_HOST", "127.0.0.1")
    interval = float(env("PROBE_INTERVAL", "10"))
    reassert = float(env("REASSERT_INTERVAL", "600"))

    tdns = Technitium(env("TECHNITIUM_URL", "http://127.0.0.1:5380"),
                      env("TECHNITIUM_USER", "admin"), env("TECHNITIUM_PASSWORD", ""),
                      env("TECHNITIUM_TOKEN", ""))

    health: dict[str, Health] = {}
    pub_health: dict[str, Health] = {}
    pub_ip_seen: dict[str, str] = {}
    published: dict[str, str] = {}

    reconciler = None
    if mesh.pdns_enabled:
        try:
            cf = publicdns.Cloudflare(mesh.pdns_zone, token=env("CLOUDFLARE_API_TOKEN"),
                                      zone_id=env("CLOUDFLARE_ZONE_ID"), api_key=env("CLOUDFLARE_API_KEY"),
                                      email=env("CLOUDFLARE_EMAIL"),
                                      api=env("CLOUDFLARE_API_URL", publicdns.API))
            reconciler = publicdns.Reconciler(mesh, me, cf)
        except publicdns.CloudflareError as e:
            log.warning("public_dns is enabled but %s; this node won't manage Cloudflare records", e)
    nb = None
    if mesh.nbdns_enabled:
        token = env("NETBIRD_API_TOKEN")
        if not token:
            log.warning("netbird_dns.enabled but NETBIRD_API_TOKEN is empty; not managing NetBird DNS")
        else:
            nb = netbird_dns.Reconciler(mesh, netbird_dns.NetBirdAPI(
                env("NETBIRD_API_URL") or env("NB_MANAGEMENT_URL", "https://api.netbird.io"), token))
    dns_health: dict[str, Health] = {}
    nb_leader = None
    nb_status: list[str] = []
    peers = Peers(mesh.status_port, secret)
    local_bind = env("AGENT_LOCAL_BIND", "127.0.0.1")  # for `members` / `forget`
    server = AgentServer([self_node.netbird_ip] + ([local_bind] if local_bind else []),
                         mesh.status_port, secret, store, mesh_path)
    reports: dict[str, dict] = {}
    pdns_status: dict = {}
    next_ip_check = 0.0
    last_full = 0.0
    bootstrapped = False
    known: set[str] = set()
    # Technitium binds only these, so the host's resolver (127.0.0.53) can keep port 53
    lst = env("TECHNITIUM_LISTEN", "auto")
    if lst == "auto":
        listen = [f"{self_node.netbird_ip}:53"] + ([f"{self_node.lan_ip}:53"] if self_node.lan_ip else [])
    else:
        listen = [x.strip() for x in lst.split(",") if x.strip() and x.strip() != "off"]
    dns_fail: dict[str, int] = {}
    nudge = False
    local_rules_on = env("LOCAL_ROUTES", "on").lower() not in ("off", "0", "false", "no")
    local_prio = int(env("LOCAL_ROUTE_PRIORITY", "90"))
    local_rules: list[str] = []
    local_rules_err = ""

    while True:
        t0 = time.monotonic()

        # ---- keep this site's client networks out of the NetBird tunnel
        if local_rules_on:
            try:
                localroutes.reconcile(self_node.lan_cidrs, mesh.netbird_cidr, local_prio)
                local_rules = localroutes.current(local_prio)
                local_rules_err = ""
            except (RuntimeError, OSError, subprocess.CalledProcessError, ValueError) as e:
                msg = getattr(e, "stderr", "") or str(e)
                if msg != local_rules_err:
                    log.warning("could not manage local routing rules: %s", msg.strip())
                local_rules_err = msg

        # ---- membership
        if self_node.public_ip_auto and time.monotonic() >= next_ip_check:
            next_ip_check = time.monotonic() + 300
            ip = publicdns.detect_public_ip()
            if ip and ip != self_node.public_ip:
                log.info("public IP is %s (was %s)", ip, self_node.public_ip)
                self_node.public_ip = ip
                store.set_self(self_node)
        gossip(peers, store, me, seeds)
        mesh.nodes = store.active()
        names = {n.name for n in mesh.nodes}
        if names != known:
            log.info("members (%d): %s", len(names), ", ".join(sorted(names)))
            known = names
        for n in mesh.nodes:
            health.setdefault(n.name, Health())
            if n.is_public and n.public_ip and pub_ip_seen.get(n.name) != n.public_ip:
                pub_health[n.name] = Health()  # new node or new address: start fresh
                pub_ip_seen[n.name] = n.public_ip
        for gone in set(health) - names:
            health.pop(gone, None)
            pub_health.pop(gone, None)
            pub_ip_seen.pop(gone, None)

        # ---- reachability over NetBird
        for n in mesh.nodes:
            host = local_host if n.name == me else n.netbird_ip
            rtt = probe(host, n.mumble_port)
            change = health[n.name].record(rtt is not None, rtt)
            if change:
                log.info("node %s is %s", n.name, change.upper())

        # ---- public reachability (what an internet client would see)
        for n in mesh.nodes:
            if n.name == me or n.name not in pub_health:
                continue
            rtt = probe(n.public_ip, n.mumble_port)
            change = pub_health[n.name].record(rtt is not None, rtt)
            if change:
                log.info("node %s public address %s is %s", n.name, n.public_ip, change.upper())
        votes = {n: h.state() for n, h in pub_health.items()}
        if me in votes:  # routers often can't hairpin to their own public IP
            votes[me] = health[me].state()
        server.report = {"node": me, "time": time.time(), "public_ip": self_node.public_ip,
                         "public": votes, "mesh": {k: v.up for k, v in health.items()}}
        reports = fetch_reports(mesh, me, server.report, peers)
        if reconciler is not None:
            try:
                pdns_status = reconciler.run(reports) or pdns_status
            except (requests.RequestException, publicdns.CloudflareError) as e:
                log.warning("cloudflare update failed: %s", e)

        # ---- NetBird DNS: nameserver group for radiomesh.me -> answering Technitiums
        if nb is not None:
            for n in mesh.nodes:
                ok = dns_answers(n.netbird_ip, mesh.fqdn, timeout=1.0)
                change = dns_health.setdefault(n.name, Health()).record(ok, 0.0 if ok else None)
                if change:
                    log.info("node %s Technitium is %s", n.name, change.upper())
            for gone in set(dns_health) - names:
                dns_health.pop(gone)
            lead = netbird_dns.leader(mesh, health)
            if lead != nb_leader:
                log.info("NetBird DNS writer is now %s%s", lead, " (this node)" if lead == me else "")
                nb_leader = lead
            if lead == me:
                try:
                    nb_status = nb.run(dns_health)
                except (requests.RequestException, netbird_dns.NetBirdError) as e:
                    log.warning("NetBird DNS update failed: %s", e)
                    nb.next_run = 0.0

        # ---- Technitium (LAN / NetBird answers)
        try:
            if listen:
                tdns.ensure_listen(listen, nudge=nudge)
                nudge = False
            if not bootstrapped:
                tdns.ensure_app()
                tdns.ensure_zone(mesh.zone)
                if mesh.manage_ns:
                    ns = [(mesh.ns_fqdn(n.name), n.public_ip) for n in mesh.nodes if n.public_ip]
                    if ns:
                        tdns.set_ns(mesh.zone, ns, 3600)
                bootstrapped = True

            force = time.monotonic() - last_full > reassert
            wanted = set()
            for rtype, name, data in desired_records(mesh, me, health):
                key = f"{rtype} {name}"
                wanted.add(key)
                blob = json.dumps(data, sort_keys=True)
                if force or published.get(key) != blob:
                    if rtype == "APP":
                        tdns.set_app_record(mesh.zone, name, data, mesh.ttl)
                    else:
                        tdns.set_cname(mesh.zone, name, data, 300)
                    if published.get(key) != blob:
                        log.info("%s -> %s", key, blob)
                    published[key] = blob
            for key in set(published) - wanted:  # a member was forgotten
                rtype, name = key.split(" ", 1)
                tdns.delete_records(mesh.zone, name, rtype)
                published.pop(key)
                log.info("%s removed", key)
            if force:
                last_full = time.monotonic()
            # watchdog: an address that wasn't up when Technitium bound (NetBird after a
            # reboot) leaves that endpoint dead; rebind once it keeps failing
            for ep in listen:
                ep_ip = ep.rsplit(":", 1)[0]
                if ep_ip in ("0.0.0.0", "::", "[::]"):
                    continue
                dns_fail[ep] = 0 if dns_answers(ep_ip, mesh.fqdn) else dns_fail.get(ep, 0) + 1
                if dns_fail[ep] == 3:
                    log.warning("technitium not answering on %s; rebinding", ep)
                    nudge = True
                    dns_fail[ep] = -30  # give it a few minutes before trying again
        except (requests.RequestException, TechnitiumError, ValueError) as e:
            log.warning("technitium update failed: %s", e)
            published = {k: "" for k in published}  # rewrite everything next round

        with open(env("STATUS_FILE", "/tmp/dns-sync-status.json"), "w") as f:
            json.dump({"node": me, "time": time.time(),
                       "members": sorted(names),
                       "netbird_dns": {"writer": nb_leader, "nameservers": nb_status,
                                       "technitium_up": sorted(k for k, v in dns_health.items() if v.up)}
                       if nb else None,
                       "rooms": [(c.name, "linked" if c.linked else "local") for c in store.active_rooms()],
                       "public_dns": {"votes": {n: {"up": publicdns.tally(mesh, reports, n)[0],
                                                    "down": publicdns.tally(mesh, reports, n)[1]}
                                                for n in pub_health},
                                      "quorum": publicdns.quorum(mesh),
                                      "reports_from": sorted(reports), **pdns_status},
                       "fqdn": mesh.fqdn,
                       "self": {"netbird_ip": self_node.netbird_ip, "lan_ip": self_node.lan_ip,
                                "public_ip": self_node.public_ip, "mumble_port": self_node.mumble_port,
                                "lan_cidrs": self_node.lan_cidrs, "listen": listen,
                                "local_rules": local_rules if local_rules_on else None,
                                "local_rules_error": local_rules_err.strip()},
                       "health": {k: {"up": v.up, "rtt_ms": round(v.rtt * 1000, 1)}
                                  for k, v in health.items()},
                       "records": {k: json.loads(v) for k, v in published.items()}}, f)
        time.sleep(max(1.0, interval - (time.monotonic() - t0)))


if __name__ == "__main__":
    main()
