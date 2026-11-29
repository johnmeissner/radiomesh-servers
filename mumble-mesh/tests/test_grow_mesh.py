"""Deploy three nodes, then add two more without touching the first three.

Runs real mumble-server instances on 127.0.1.1-5 (standing in for NetBird IPs),
with a dns-sync agent and a bridge per node. Nodes 4 and 5 are given different
seeds and must be discovered by everyone through gossip, and linked for audio,
while nodes 1-3 keep running untouched. Then node 5 is retired with `forget`.

    python tests/test_grow_mesh.py        (needs the mumble-server package)
"""
import hashlib
import os
import subprocess
import sys
import tempfile
import time

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = os.path.join(HERE, "..", "agent")
sys.path.insert(0, AGENT)
sys.path.insert(0, HERE)
from test_bridge import Client  # noqa: E402

SECRET = "test-mesh-secret-0123456789"
MESH = """
mesh: {fqdn: mumble.example.test}
public_dns: {enabled: false}
channels:
  - {name: Local, linked: false}
  - Radio
"""
fails = 0


def check(label, cond):
    global fails
    print(("PASS " if cond else "FAIL ") + label)
    fails += not cond


def ip(i):
    return f"127.0.1.{i}"


def main():
    tmp = tempfile.mkdtemp()
    os.chmod(tmp, 0o777)  # mumble-server drops privileges
    cfg = os.path.join(tmp, "mesh.yaml")
    open(cfg, "w").write(MESH)
    procs = {}

    def server(i):
        ini = os.path.join(tmp, f"m{i}.ini")
        open(ini, "w").write(f"database={tmp}/m{i}.sqlite\nhost={ip(i)}\nport=64738\nautobanAttempts=0\n"
                             f"logfile={tmp}/m{i}.log\npidfile={tmp}/m{i}.pid\n")
        subprocess.run(["mumble-server", "-ini", ini, "-supw", "testpw"], capture_output=True)
        subprocess.run(["mumble-server", "-ini", ini], capture_output=True)

    def node(i, seeds, own_config=False):
        n = f"rn{i}"
        d = os.path.join(tmp, n)
        os.makedirs(d, exist_ok=True)
        # own_config: start with NO mesh.yaml; the agent must fetch it from a seed
        base = dict(os.environ, MESH_CONFIG=f"{d}/config/mesh.yaml" if own_config else cfg, NODE_NAME=n, MESH_SECRET=SECRET,
                    MESH_STATE=f"{d}/members.json", PYTHONUNBUFFERED="1")
        agent_env = dict(base, NODE_NETBIRD_IP=ip(i), MESH_SEEDS=",".join(ip(s) for s in seeds),
                         LOCAL_MUMBLE_PROBE_HOST=ip(i), TECHNITIUM_URL="http://127.0.0.1:9",
                         PROBE_INTERVAL="2", STATUS_FILE=f"{d}/status.json", AGENT_LOCAL_BIND="")
        bridge_env = dict(base, LOCAL_MUMBLE_HOST=ip(i), LOCAL_MUMBLE_PORT="64738",
                          MUMBLE_SUPERUSER_PASSWORD="testpw")
        for role, env in (("dns-sync", agent_env), ("bridge", bridge_env)):
            procs[(n, role)] = subprocess.Popen(
                [sys.executable, "-m", "meshagent", role], cwd=AGENT, env=env,
                stdout=open(f"{d}/{role}.log", "a"), stderr=subprocess.STDOUT)

    def members(i):
        try:
            import json
            return json.load(open(os.path.join(tmp, f"rn{i}", "status.json")))["members"]
        except (OSError, ValueError, KeyError):
            return []

    def wait(cond, timeout):
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return True
            time.sleep(1)
        return False

    def client(i, name, chan="Radio"):
        c = Client.__new__(Client)
        import pymumble_py3 as pm
        from collections import defaultdict
        from pymumble_py3.constants import PYMUMBLE_CLBK_SOUNDRECEIVED
        c.name, c.heard = name, defaultdict(int)
        c.m = pm.Mumble(ip(i), name, port=64738)
        c.m.set_receive_sound(True)
        c.m.callbacks.set_callback(PYMUMBLE_CLBK_SOUNDRECEIVED,
                                   lambda u, ch: c.heard.__setitem__(u["name"], c.heard[u["name"]] + len(ch.pcm)))
        c.m.start()
        c.m.is_ready()
        c.m.channels.find_by_name(chan).move_in()
        time.sleep(0.5)
        return c

    try:
        print("--- deploying rn1, rn2, rn3 (rn2/rn3 seeded with rn1)")
        for i in (1, 2, 3):
            server(i)
        node(1, [])
        node(2, [1])
        node(3, [1])
        three = ["rn1", "rn2", "rn3"]
        check("all three nodes know each other", wait(lambda: all(members(i) == three for i in (1, 2, 3)), 60))
        time.sleep(15)  # bridges pick up members, link, connect
        alice, carol = client(1, "alice"), client(3, "carol")
        alice.talk(2).join(); time.sleep(1.5)
        check("rn1 -> rn3 audio in Radio", carol.secs("[link]rn1.") > 1.5)

        r = requests.get(f"http://{ip(1)}:7380/mesh.yaml", headers={"Authorization": f"Bearer {SECRET}"}, timeout=3)
        check("a new node can fetch mesh.yaml from a seed", r.status_code == 200 and r.text == MESH)
        r = requests.get(f"http://{ip(1)}:7380/members", timeout=3)
        check("agent API refuses requests without the mesh secret", r.status_code == 401)

        first_pids = {k: p.pid for k, p in procs.items()}
        first_inputs = hashlib.sha256(open(cfg, "rb").read()).hexdigest()

        print("--- adding rn4 (seed rn2) and rn5 (seed rn3); rn1-rn3 untouched")
        for i in (4, 5):
            server(i)
        node(4, [2], own_config=True)
        node(5, [3], own_config=True)
        five = ["rn1", "rn2", "rn3", "rn4", "rn5"]
        check("new nodes fetched mesh.yaml from their seeds",
              wait(lambda: all(os.path.exists(f"{tmp}/rn{i}/config/mesh.yaml") and
                               open(f"{tmp}/rn{i}/config/mesh.yaml").read() == MESH for i in (4, 5)), 30))
        check("every node learns both new nodes by gossip",
              wait(lambda: all(members(i) == five for i in range(1, 6)), 60))
        check("rn1-rn3 were not restarted and their config is unchanged",
              all(procs[k].pid == pid and procs[k].poll() is None for k, pid in first_pids.items())
              and hashlib.sha256(open(cfg, "rb").read()).hexdigest() == first_inputs)
        time.sleep(20)  # bridges re-read members every 10 s, then connect
        dave, erin = client(4, "dave"), client(5, "erin")
        for c in (alice, carol, erin):
            c.reset()
        dave.talk(2).join(); time.sleep(1.5)
        print(f"  dave (rn4) spoke 2s: alice/rn1 {alice.secs():.2f}s, carol/rn3 {carol.secs():.2f}s, erin/rn5 {erin.secs():.2f}s")
        check("new node rn4 is heard on rn1, rn3 and rn5",
              alice.secs("[link]rn4.") > 1.5 and carol.secs("[link]rn4.") > 1.5 and erin.secs("[link]rn4.") > 1.5)
        erin.reset(); dave.reset()
        alice.talk(2).join(); time.sleep(1.5)
        check("original node rn1 is heard on both new nodes",
              erin.secs("[link]rn1.") > 1.5 and dave.secs("[link]rn1.") > 1.5)

        print("--- retiring rn5: stop it, then `forget rn5` on rn1")
        for role in ("dns-sync", "bridge"):
            procs[("rn5", role)].terminate()
        erin.m.stop()
        subprocess.run(["kill", open(f"{tmp}/m5.pid").read().strip()])
        out = subprocess.run([sys.executable, "-m", "meshagent", "forget", "rn5"], cwd=AGENT, capture_output=True,
                             text=True, env=dict(os.environ, MESH_CONFIG=cfg, MESH_SECRET=SECRET,
                                                 AGENT_API_HOST=ip(1)))
        check("forget command accepted", out.returncode == 0)
        four = ["rn1", "rn2", "rn3", "rn4"]
        check("rn5 removed from every remaining node",
              wait(lambda: all(members(i) == four for i in range(1, 5)), 40))
        time.sleep(12)
        log1 = open(os.path.join(tmp, "rn1", "bridge.log")).read()
        check("bridges close their links to the retired node", "peer rn5 left the mesh" in log1)
    finally:
        for p in procs.values():
            p.terminate()
        for i in range(1, 6):
            pid = os.path.join(tmp, f"m{i}.pid")
            if os.path.exists(pid):
                subprocess.run(["kill", open(pid).read().strip()], capture_output=True)
        print(f"logs in {tmp}")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
