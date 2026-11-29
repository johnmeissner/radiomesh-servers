"""Self-healing public DNS: vote rules (unit) and a live run of three dns-sync
processes against a fake Cloudflare API.   python tests/test_public_dns.py"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = os.path.join(HERE, "..", "agent")
sys.path.insert(0, AGENT)
from meshagent import publicdns as pd  # noqa: E402
from meshagent.config import load  # noqa: E402

FQDN = "mumble.radiomesh.me"
fails = 0


def check(label, cond):
    global fails
    print(("PASS " if cond else "FAIL ") + label)
    fails += not cond


# ------------------------------------------------------------------ unit tests
def unit():
    p = os.path.join(tempfile.mkdtemp(), "mesh.yaml")
    open(p, "w").write(f"""
mesh: {{fqdn: {FQDN}}}
public_dns: {{enabled: true}}
channels: [Radio]
nodes:
  - {{name: rn1, netbird_ip: 100.92.0.1, public_ip: 203.0.113.1}}
  - {{name: rn2, netbird_ip: 100.92.0.2, public_ip: 198.51.100.2}}
  - {{name: rn3, netbird_ip: 100.92.0.3}}
  - {{name: rn4, netbird_ip: 100.92.0.4, public_ip: auto}}
""")
    m = load(p)
    check("public_ip: auto parsed", m.node("rn4").public_ip_auto and m.node("rn4").is_public)

    def rep(**votes):  # node -> {target: vote}
        return {n: {"public": v} for n, v in votes.items()}

    rec = lambda ip, c="": {"id": ip, "content": ip, "comment": c}  # noqa: E731
    everyone_up = rep(rn1={"rn1": True, "rn2": True}, rn2={"rn1": True, "rn2": True},
                      rn3={"rn1": True, "rn2": True})
    check("quorum is a majority of all nodes (4 nodes -> 3)", pd.quorum(m) == 3)
    adds, dels = pd.plan(m, "rn1", everyone_up, [])
    check("node adds itself once a majority sees it", adds == ["203.0.113.1"] and dels == [])
    adds, _ = pd.plan(m, "rn1", rep(rn1={"rn1": True}, rn3={"rn1": True}), [])
    check("no majority -> no add (partitioned node stays quiet)", adds == [])

    down = rep(rn1={"rn1": True, "rn2": False}, rn3={"rn2": False}, rn4={"rn2": False})
    _, dels = pd.plan(m, "rn1", down, [rec("203.0.113.1"), rec("198.51.100.2"), rec("192.0.2.50")])
    check("majority-down node removed by a peer", [r["content"] for r in dels] == ["198.51.100.2"])
    _, dels = pd.plan(m, "rn1", rep(rn1={"rn2": False}, rn3={"rn2": False}), [rec("203.0.113.1"), rec("198.51.100.2")])
    check("2 of 4 down votes is not enough", dels == [])
    check("unrelated manual records never touched",
          all(r["content"] != "192.0.2.50" for r in pd.plan(m, "rn1", down, [rec("192.0.2.50"), rec("198.51.100.2")])[1]))
    _, dels = pd.plan(m, "rn3", down, [rec("198.51.100.2")])
    check("last record on the name is never deleted", dels == [])

    m.node("rn4").public_ip = "192.0.2.77"  # rn4 changed address
    adds, dels = pd.plan(m, "rn4", rep(rn1={"rn4": True}, rn2={"rn4": True}, rn4={"rn4": True}),
                         [rec("203.0.113.1"), rec("192.0.2.66", pd.comment("rn4"))])
    check("dynamic IP: new address added, old self-tagged one removed",
          adds == ["192.0.2.77"] and [r["content"] for r in dels] == ["192.0.2.66"])


# ------------------------------------------------------------------ fake Cloudflare
records = {}
lock = threading.Lock()


class FakeCF(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, result, code=200, ok=True):
        data = json.dumps({"success": ok, "errors": [], "result": result}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n)) if n else {}

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/zones":
            return self._send([{"id": "Z1"}])
        with lock:
            self._send([r for r in records.values() if r["name"] == q.get("name") and r["type"] == "A"])

    def do_POST(self):
        b = self._body()
        with lock:
            b["id"] = f"r{len(records)}-{time.time_ns()}"
            records[b["id"]] = b
        self._send(b)

    def do_PATCH(self):
        rid = self.path.rsplit("/", 1)[1]
        with lock:
            records[rid].update(self._body())
            self._send(records[rid])

    def do_DELETE(self):
        rid = self.path.rsplit("/", 1)[1]
        with lock:
            if records.pop(rid, None) is None:
                return self._send(None, code=404, ok=False)
        self._send({"id": rid})


def shared():
    with lock:
        return sorted(r["content"] for r in records.values() if r["name"] == FQDN)


class Listener:
    """Stands in for a Mumble server: accepts TCP on ip:64738."""

    def __init__(self, ip):
        self.s = socket.socket()
        self.s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.s.bind((ip, 64738))
        self.s.listen(16)
        self.alive = True
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while self.alive:
            try:
                c, _ = self.s.accept()
                c.close()
            except OSError:
                return

    def close(self):
        self.alive = False
        self.s.close()


def wait_for(cond, timeout):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(1)
    return False


def live():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeCF)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    tmp = tempfile.mkdtemp()
    cfg = os.path.join(tmp, "mesh.yaml")
    open(cfg, "w").write(f"""
mesh: {{fqdn: {FQDN}}}
public_dns: {{enabled: true, interval: 10}}
channels: [Radio]
nodes:
  - {{name: rn1, netbird_ip: 127.0.1.1, public_ip: 127.0.2.1, priority: 10}}
  - {{name: rn2, netbird_ip: 127.0.1.2, public_ip: 127.0.2.2, priority: 20}}
  - {{name: rn3, netbird_ip: 127.0.1.3}}
""")
    # one hand-added record for rn2 (should be adopted) and an unrelated one (left alone)
    records["manual-rn2"] = {"id": "manual-rn2", "type": "A", "name": FQDN, "content": "127.0.2.2",
                             "ttl": 1, "proxied": True}
    records["manual-x"] = {"id": "manual-x", "type": "A", "name": FQDN, "content": "192.0.2.50",
                           "ttl": 300, "proxied": False}

    listeners = {n: [Listener(f"127.0.1.{i}")] + ([Listener(f"127.0.2.{i}")] if i < 3 else [])
                 for i, n in ((1, "rn1"), (2, "rn2"), (3, "rn3"))}
    procs = {}

    def start(n, i):
        env = dict(os.environ, MESH_CONFIG=cfg, NODE_NAME=n, LOCAL_MUMBLE_PROBE_HOST=f"127.0.1.{i}",
                   TECHNITIUM_URL="http://127.0.0.1:9", PROBE_INTERVAL="1", PYTHONUNBUFFERED="1",
                   CLOUDFLARE_API_TOKEN="t", MESH_SECRET="test-mesh-secret-0123456789", AGENT_LOCAL_BIND="",
                   MESH_STATE=os.path.join(tmp, f"{n}-members.json"), CLOUDFLARE_API_URL=f"http://127.0.0.1:{srv.server_port}")
        procs[n] = subprocess.Popen([sys.executable, "-m", "meshagent", "dns-sync"], cwd=AGENT, env=env,
                                    stdout=open(os.path.join(tmp, f"{n}.log"), "a"), stderr=subprocess.STDOUT)

    for i, n in ((1, "rn1"), (2, "rn2"), (3, "rn3")):
        start(n, i)
    try:
        ok = wait_for(lambda: shared() == ["127.0.2.1", "127.0.2.2", "192.0.2.50"], 60)
        check("live: both healthy public nodes published, manual record kept", ok)
        with lock:
            r2 = next((r for r in records.values() if r["name"] == FQDN and r["content"] == "127.0.2.2"), {})
        check("live: hand-added rn2 record adopted (DNS-only, ttl 60, tagged)",
              r2.get("proxied") is False and r2.get("ttl") == 60 and r2.get("comment") == pd.comment("rn2"))
        with lock:
            pins = sorted((r["name"], r["content"]) for r in records.values() if r["name"] != FQDN)
        check("live: per-node pinned names published",
              pins == [("rn1." + FQDN, "127.0.2.1"), ("rn2." + FQDN, "127.0.2.2")])

        print("  stopping node rn2 entirely ...")
        procs["rn2"].terminate()
        for l in listeners["rn2"]:
            l.close()
        ok = wait_for(lambda: shared() == ["127.0.2.1", "192.0.2.50"], 60)
        check("live: dead node removed by its peers (2 of 3 votes)", ok)

        print("  bringing rn2 back ...")
        listeners["rn2"] = [Listener("127.0.1.2"), Listener("127.0.2.2")]
        start("rn2", 2)
        ok = wait_for(lambda: shared() == ["127.0.2.1", "127.0.2.2", "192.0.2.50"], 60)
        check("live: recovered node re-adds itself", ok)

        print("  rn1's Mumble dies but its dns-sync keeps running ...")
        for l in listeners["rn1"]:
            l.close()
        ok = wait_for(lambda: shared() == ["127.0.2.2", "192.0.2.50"], 60)
        check("live: node with dead Mumble is removed", ok)
    finally:
        for p in procs.values():
            p.terminate()
        srv.shutdown()
        print(f"  logs in {tmp}")


if __name__ == "__main__":
    unit()
    live()
    sys.exit(1 if fails else 0)
