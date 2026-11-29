"""NetBird DNS forwarder group: rules (unit) and a live run of dns-sync agents
against a fake NetBird management API, with stand-in Technitium servers.
    python tests/test_netbird_dns.py"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = os.path.join(HERE, "..", "agent")
sys.path.insert(0, AGENT)
sys.path.insert(0, HERE)
from meshagent import netbird_dns as nd  # noqa: E402
from meshagent.config import load  # noqa: E402
from meshagent.dns_sync import Health  # noqa: E402
from test_public_dns import Listener  # noqa: E402

SECRET = "test-mesh-secret-0123456789"
fails = 0


def check(label, cond):
    global fails
    print(("PASS " if cond else "FAIL ") + label)
    fails += not cond


def unit():
    p = os.path.join(tempfile.mkdtemp(), "mesh.yaml")
    open(p, "w").write("""
mesh: {fqdn: mumble.radiomesh.me}
netbird_dns: {enabled: true}
channels: [Radio]
nodes:
  - {name: rn1, netbird_ip: 100.92.0.1, priority: 10}
  - {name: rn2, netbird_ip: 100.92.0.2, priority: 20}
  - {name: rn3, netbird_ip: 100.92.0.3}
  - {name: rn4, netbird_ip: 100.92.0.4, priority: 5}
""")
    m = load(p)
    check("defaults: forward radiomesh.me, group 'radiomesh', distribute to All",
          m.nbdns_domains == ["radiomesh.me"] and m.nbdns_name == "radiomesh" and m.nbdns_groups == ["All"])

    def h(up):
        out = {}
        for n in ("rn1", "rn2", "rn3", "rn4"):
            out[n] = Health()
            out[n].up = n in up
        return out
    check("best three by priority", nd.desired_ips(m, h({"rn1", "rn2", "rn3", "rn4"})) ==
          ["100.92.0.4", "100.92.0.1", "100.92.0.2"])
    check("a dead Technitium is replaced by the next one", nd.desired_ips(m, h({"rn1", "rn3", "rn4"})) ==
          ["100.92.0.4", "100.92.0.1", "100.92.0.3"])
    check("nothing answering -> empty (reconciler keeps the old set)", nd.desired_ips(m, h(set())) == [])
    check("writer = first healthy node by priority", nd.leader(m, h({"rn1", "rn2"})) == "rn1")


# ------------------------------------------------------------------ fake NetBird API
groups_store = {}
auth_seen = set()
lock = threading.Lock()


class FakeNB(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, obj, code=200):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        return json.loads(self.rfile.read(int(self.headers["Content-Length"])))

    def _auth(self):
        auth_seen.add(self.headers.get("Authorization"))
        if self.headers.get("Authorization") != "Token nb-test-token":
            self._send({"message": "unauthorized"}, 401)
            return False
        return True

    def do_GET(self):
        if not self._auth():
            return
        if self.path == "/api/groups":
            return self._send([{"id": "g-all", "name": "All"}, {"id": "g-mesh", "name": "mumble-mesh"}])
        if self.path == "/api/dns/nameservers":
            with lock:
                return self._send(list(groups_store.values()))
        self._send({}, 404)

    def do_POST(self):
        if not self._auth():
            return
        b = self._body()
        ok = 1 <= len(b["nameservers"]) <= 3 and len(b["name"]) <= 40
        if not ok:
            return self._send({"message": "invalid"}, 422)
        with lock:
            b["id"] = f"ns{len(groups_store) + 1}"
            groups_store[b["id"]] = b
        self._send(b)

    def do_PUT(self):
        if not self._auth():
            return
        gid = self.path.rsplit("/", 1)[1]
        b = self._body()
        if not 1 <= len(b["nameservers"]) <= 3:
            return self._send({"message": "invalid"}, 422)
        with lock:
            b["id"] = gid
            groups_store[gid] = b
        self._send(b)


def ns_ips():
    with lock:
        gs = list(groups_store.values())
    return [n["ip"] for n in gs[0]["nameservers"]] if gs else []


class FakeTechnitium:
    """Answers any DNS query on ip:53 (the agents only check that it answers)."""

    def __init__(self, ip):
        self.s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.s.bind((ip, 53))
        self.alive = True
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while self.alive:
            try:
                data, addr = self.s.recvfrom(512)
                self.s.sendto(data[:2] + b"\x81\x80" + data[4:], addr)
            except OSError:
                return

    def close(self):
        self.alive = False
        self.s.close()


def wait_for(cond, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(1)
    return False


def live():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeNB)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    tmp = tempfile.mkdtemp()
    cfg = os.path.join(tmp, "mesh.yaml")
    open(cfg, "w").write("""
mesh: {fqdn: mumble.radiomesh.me}
public_dns: {enabled: false}
netbird_dns: {enabled: true, interval: 10, groups: [mumble-mesh]}
channels: [Radio]
""")
    ip = lambda i: f"127.0.4.{i}"  # noqa: E731
    prio = {1: 10, 2: 20, 3: 30, 4: 5}
    mumble, dns, procs = {}, {}, {}

    def start(i, seeds):
        mumble[i] = Listener(ip(i))
        dns[i] = FakeTechnitium(ip(i))
        d = os.path.join(tmp, f"rn{i}")
        os.makedirs(d, exist_ok=True)
        env = dict(os.environ, MESH_CONFIG=cfg, NODE_NAME=f"rn{i}", NODE_NETBIRD_IP=ip(i), NODE_PRIORITY=str(prio[i]),
                   MESH_SECRET=SECRET, MESH_SEEDS=",".join(ip(s) for s in seeds), MESH_STATE=f"{d}/state.json",
                   STATUS_FILE=f"{d}/status.json", LOCAL_MUMBLE_PROBE_HOST=ip(i), AGENT_LOCAL_BIND="",
                   TECHNITIUM_URL="http://127.0.0.1:9", PROBE_INTERVAL="2", PYTHONUNBUFFERED="1",
                   NETBIRD_API_TOKEN="nb-test-token", NETBIRD_API_URL=f"http://127.0.0.1:{srv.server_port}")
        procs[i] = subprocess.Popen([sys.executable, "-m", "meshagent", "dns-sync"], cwd=AGENT, env=env,
                                    stdout=open(f"{d}/dns-sync.log", "a"), stderr=subprocess.STDOUT)

    def stop(i):
        procs[i].terminate()
        mumble[i].close()
        dns[i].close()

    try:
        for i, seeds in ((1, []), (2, [1]), (3, [1])):
            start(i, seeds)
        check("live: group created with the three nodes, best first",
              wait_for(lambda: ns_ips() == [ip(1), ip(2), ip(3)]))
        with lock:
            g = list(groups_store.values())[0]
        check("live: forwards radiomesh.me only, to the configured distribution group",
              g["domains"] == ["radiomesh.me"] and g["groups"] == ["g-mesh"] and g["primary"] is False
              and g["enabled"] and all(n["ns_type"] == "udp" and n["port"] == 53 for n in g["nameservers"]))
        check("live: API token sent as 'Token ...'", auth_seen == {"Token nb-test-token"})
        check("live: exactly one group (no duplicates from several writers)", len(groups_store) == 1)

        print("  adding rn4 (priority 5, seed rn2) ...")
        start(4, [2])
        check("live: new node added, outranking the lowest", wait_for(lambda: ns_ips() == [ip(4), ip(1), ip(2)]))

        print("  rn1's Technitium stops answering ...")
        dns[1].close()
        check("live: dead Technitium replaced by the next node", wait_for(lambda: ns_ips() == [ip(4), ip(2), ip(3)]))

        print("  rn4 (the writer) goes down entirely ...")
        stop(4)
        check("live: next node takes over writing and drops rn4", wait_for(lambda: ns_ips() == [ip(2), ip(3)]))
        check("live: still exactly one group", len(groups_store) == 1)
    finally:
        for p in procs.values():
            p.terminate()
        srv.shutdown()
        print(f"  logs in {tmp}")


if __name__ == "__main__":
    unit()
    live()
    sys.exit(1 if fails else 0)
