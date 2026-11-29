"""Shared room changes, live: real mumble-server instances, agents and bridges.

  add a room on rn2        -> it appears on every node and is linked
  rename it on rn3         -> renamed everywhere; people in it stay put
  unlink Radio on rn1      -> Radio stops crossing nodes
  a node joining later     -> gets the current room list
  remove the room          -> deleted on every node

    python tests/test_shared_rooms.py        (needs the mumble-server package)
"""
import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = os.path.join(HERE, "..", "agent")
sys.path.insert(0, AGENT)
from meshagent import compat  # noqa: E402,F401
import pymumble_py3 as pm  # noqa: E402
from pymumble_py3.constants import PYMUMBLE_CLBK_SOUNDRECEIVED  # noqa: E402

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
    return f"127.0.3.{i}"


class User:
    def __init__(self, i, name, chan):
        self.heard = defaultdict(int)
        self.m = pm.Mumble(ip(i), name, port=64738)
        self.m.set_receive_sound(True)
        self.m.callbacks.set_callback(PYMUMBLE_CLBK_SOUNDRECEIVED,
                                      lambda u, c: self.heard.__setitem__(u["name"], self.heard[u["name"]] + len(c.pcm)))
        self.m.start()
        self.m.is_ready()
        if chan:
            self.join(chan)

    def channels(self):
        return sorted(c["name"] for c in list(self.m.channels.values()) if c.get("channel_id", 0) != 0)

    def where(self):
        return self.m.channels[self.m.users.myself["channel_id"]]["name"]

    def join(self, chan):
        self.m.channels.find_by_name(chan).move_in()
        time.sleep(0.5)

    def talk(self, seconds=2):
        for i in range(int(seconds * 50)):
            pcm = b"".join(int(8000 * math.sin(2 * math.pi * 440 * (i * 960 + k) / 48000)).to_bytes(2, "little", signed=True)
                           for k in range(960))
            self.m.sound_output.add_sound(pcm)
            time.sleep(0.02)
        time.sleep(1.5)

    def secs(self, prefix):
        return sum(v for k, v in self.heard.items() if k.startswith(prefix)) / 96000


def main():
    tmp = tempfile.mkdtemp()
    os.chmod(tmp, 0o777)
    cfg = os.path.join(tmp, "mesh.yaml")
    open(cfg, "w").write(MESH)
    procs = []

    def start_node(i, seeds):
        ini = os.path.join(tmp, f"m{i}.ini")
        open(ini, "w").write(f"database={tmp}/m{i}.sqlite\nhost={ip(i)}\nport=64738\nautobanAttempts=0\n"
                             f"logfile={tmp}/m{i}.log\npidfile={tmp}/m{i}.pid\n")
        subprocess.run(["mumble-server", "-ini", ini, "-supw", "testpw"], capture_output=True)
        subprocess.run(["mumble-server", "-ini", ini], capture_output=True)
        n, d = f"rn{i}", os.path.join(tmp, f"rn{i}")
        os.makedirs(d, exist_ok=True)
        base = dict(os.environ, MESH_CONFIG=cfg, NODE_NAME=n, MESH_SECRET=SECRET, MESH_STATE=f"{d}/state.json",
                    PYTHONUNBUFFERED="1")
        for role, extra in (("dns-sync", dict(NODE_NETBIRD_IP=ip(i), MESH_SEEDS=",".join(ip(s) for s in seeds),
                                              LOCAL_MUMBLE_PROBE_HOST=ip(i), TECHNITIUM_URL="http://127.0.0.1:9",
                                              PROBE_INTERVAL="2", STATUS_FILE=f"{d}/status.json",
                                              AGENT_LOCAL_BIND="")),
                            ("bridge", dict(LOCAL_MUMBLE_HOST=ip(i), MUMBLE_SUPERUSER_PASSWORD="testpw",
                                            BRIDGE_STATUS_FILE=f"{d}/bridge.json"))):
            procs.append(subprocess.Popen([sys.executable, "-m", "meshagent", role], cwd=AGENT,
                                          env=dict(base, **extra), stdout=open(f"{d}/{role}.log", "a"),
                                          stderr=subprocess.STDOUT))

    def rooms(i, *args):
        return subprocess.run([sys.executable, "-m", "meshagent", "rooms", *args], cwd=AGENT, capture_output=True,
                              text=True, env=dict(os.environ, MESH_CONFIG=cfg, MESH_SECRET=SECRET,
                                                  AGENT_API_HOST=ip(i)))

    def wait(cond, timeout=60):
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return True
            time.sleep(1)
        return False

    try:
        for i, seeds in ((1, []), (2, [1]), (3, [1])):
            start_node(i, seeds)
        print("waiting for 3 nodes ...")
        time.sleep(25)
        obs = {i: User(i, f"obs{i}", None) for i in (1, 2, 3)}
        check("starting rooms on every node", all(o.channels() == ["Local", "Radio"] for o in obs.values()))

        out = rooms(2, "add", "Ops")
        check("`rooms add Ops` on rn2", out.returncode == 0)
        check("Ops appears on all three nodes", wait(lambda: all("Ops" in o.channels() for o in obs.values())))
        time.sleep(12)
        alice, carol = User(1, "alice", "Ops"), User(3, "carol", "Ops")
        alice.talk()
        check("Ops is linked: rn1 heard on rn3", carol.secs("[link]rn1.") > 1.5)

        out = rooms(3, "rename", "Ops", "Operations")
        check("`rooms rename Ops Operations` on rn3", out.returncode == 0)
        check("renamed on every node",
              wait(lambda: all(o.channels() == ["Local", "Operations", "Radio"] for o in obs.values())))
        check("people in the room stay in it through the rename",
              alice.where() == "Operations" and carol.where() == "Operations")
        time.sleep(15)
        carol.heard.clear()
        alice.talk()
        check("still linked after the rename", carol.secs("[link]rn1.") > 1.5)

        out = rooms(1, "unlink", "Radio")
        check("`rooms unlink Radio` on rn1", out.returncode == 0)
        time.sleep(25)
        bob, dave = User(1, "bob", "Radio"), User(2, "dave", "Radio")
        bob.talk()
        check("Radio no longer crosses nodes", dave.secs("[link]") == 0)

        print("adding rn4 later ...")
        start_node(4, [2])
        o4 = None
        if wait(lambda: os.path.exists(f"{tmp}/m4.pid"), 10):
            time.sleep(25)
            o4 = User(4, "obs4", None)
        check("a node that joins later gets the current rooms",
              o4 is not None and wait(lambda: o4.channels() == ["Local", "Operations", "Radio"], 30))

        listing = rooms(4, "list").stdout
        check("`rooms list` shows scope and who changed it",
              "Operations" in listing and "shared" in listing and "rn3" in listing and "local" in listing)

        out = rooms(1, "remove", "Operations")
        check("`rooms remove Operations` on rn1", out.returncode == 0)
        everyone = list(obs.values()) + ([o4] if o4 else [])
        check("removed on every node", wait(lambda: all(o.channels() == ["Local", "Radio"] for o in everyone)))
        check("bad edits are refused", rooms(1, "add", "Radio").returncode != 0)
    finally:
        for p in procs:
            p.terminate()
        for i in range(1, 5):
            pid = os.path.join(tmp, f"m{i}.pid")
            if os.path.exists(pid):
                subprocess.run(["kill", open(pid).read().strip()], capture_output=True)
        print(f"logs in {tmp}")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
