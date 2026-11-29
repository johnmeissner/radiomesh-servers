"""End-to-end bridge test against three local mumble-server instances.

    bash tests/start-test-servers.sh /tmp/mt
    python tests/test_bridge.py

Checks: channels are provisioned on every node, speech in a linked channel is
heard on every other node, nothing echoes back to the speaker or loops, two
simultaneous speakers on different nodes are both heard, and an unlinked
channel stays local.
"""
import math
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "agent"))

from meshagent import compat  # noqa: E402,F401
import pymumble_py3 as pymumble  # noqa: E402
from pymumble_py3.constants import PYMUMBLE_CLBK_SOUNDRECEIVED  # noqa: E402

PORTS = {"a": 64738, "b": 64739, "c": 64740}
MESH = """
mesh:
  fqdn: mumble.example.test
channels:
  - {name: Local, linked: false}
  - Radio
  - All Call
nodes:
""" + "".join(f"  - {{name: {n}, netbird_ip: 127.0.0.1, mumble_port: {p}}}\n" for n, p in PORTS.items())


class Client:
    def __init__(self, node, name, channel):
        self.name, self.heard = name, defaultdict(int)
        self.m = pymumble.Mumble("127.0.0.1", name, port=PORTS[node])
        self.m.set_receive_sound(True)
        self.m.callbacks.set_callback(PYMUMBLE_CLBK_SOUNDRECEIVED,
                                      lambda u, c: self.heard.__setitem__(u["name"], self.heard[u["name"]] + len(c.pcm)))
        self.m.start()
        self.m.is_ready()
        self.m.channels.find_by_name(channel).move_in()
        time.sleep(0.5)

    def talk(self, seconds, freq=440):
        def run():
            n = 960
            for i in range(int(seconds * 50)):
                samples = (int(8000 * math.sin(2 * math.pi * freq * (i * n + k) / 48000)) for k in range(n))
                self.m.sound_output.add_sound(b"".join(s.to_bytes(2, "little", signed=True) for s in samples))
                time.sleep(0.02)
        t = threading.Thread(target=run)
        t.start()
        return t

    def secs(self, prefix=""):
        return sum(v for k, v in self.heard.items() if k.startswith(prefix)) / 96000

    def reset(self):
        self.heard.clear()


def main():
    tmp = tempfile.mkdtemp()
    cfg = os.path.join(tmp, "mesh.yaml")
    open(cfg, "w").write(MESH)
    procs = []
    for n, p in PORTS.items():
        env = dict(os.environ, MESH_CONFIG=cfg, NODE_NAME=n, LOCAL_MUMBLE_HOST="127.0.0.1",
                   LOCAL_MUMBLE_PORT=str(p), MUMBLE_SUPERUSER_PASSWORD="testpw")
        procs.append(subprocess.Popen([sys.executable, "-m", "meshagent", "bridge"],
                                      cwd=os.path.join(HERE, "..", "agent"), env=env,
                                      stdout=open(os.path.join(tmp, f"bridge-{n}.log"), "w"),
                                      stderr=subprocess.STDOUT))
    ok = True

    def check(label, cond):
        nonlocal ok
        print(("PASS " if cond else "FAIL ") + label)
        ok &= bool(cond)

    try:
        print("waiting for bridges to provision and link ...")
        time.sleep(25)
        alice = Client("a", "alice", "Radio")
        bob = Client("b", "bob", "Radio")
        carol = Client("c", "carol", "Radio")
        dave = Client("a", "dave", "Local")
        erin = Client("b", "erin", "Local")

        users_b = [u["name"] for u in bob.m.users.values()]
        check("bridge bots present on node b", any(u.startswith("[link]a.") for u in users_b)
              and any(u.startswith("[link]c.") for u in users_b))

        for c in (alice, bob, carol):
            c.reset()
        alice.talk(3).join()
        time.sleep(1.5)
        print(f"  alice spoke 3.0s: bob heard {bob.secs():.2f}s, carol heard {carol.secs():.2f}s, "
              f"alice heard {alice.secs():.2f}s")
        check("node b hears node a in Radio", bob.secs("[link]a.radio") > 2.5)
        check("node c hears node a in Radio", carol.secs("[link]a.radio") > 2.5)
        check("no echo back to speaker", alice.secs() == 0)
        check("no relay loop (b/c never re-send a's audio)",
              bob.secs("[link]c.") == 0 and carol.secs("[link]b.") == 0)

        for c in (alice, bob, carol):
            c.reset()
        t1, t2 = alice.talk(2, 440), bob.talk(2, 660)
        t1.join(); t2.join()
        time.sleep(1.5)
        print(f"  a+b together: carol heard a={carol.secs('[link]a.'):.2f}s b={carol.secs('[link]b.'):.2f}s")
        check("simultaneous speakers on two nodes both reach node c",
              carol.secs("[link]a.") > 1.5 and carol.secs("[link]b.") > 1.5)

        dave.reset(); erin.reset()
        dave.talk(2).join()
        time.sleep(1.5)
        check("unlinked channel 'Local' stays local", erin.secs() == 0)

        pidfile = os.environ.get("RESTART_PIDFILE", "/tmp/mt/b.pid")
        if os.path.exists(pidfile):
            print("restarting node b's mumble server to test recovery ...")
            os.kill(int(open(pidfile).read().strip()), 15)
            time.sleep(3)
            subprocess.run(["mumble-server", "-ini", pidfile.replace(".pid", ".ini")],
                           stderr=subprocess.DEVNULL)
            time.sleep(30)
            bob2 = Client("b", "bob2", "Radio")
            alice.reset()
            alice.talk(2).join()
            time.sleep(1.5)
            check("link to node b recovers after its server restarts", bob2.secs("[link]a.") > 1.5)
            carol.reset(); bob2.talk(2).join(); time.sleep(1.5)
            check("node b's own RX recovers too (b -> c)", carol.secs("[link]b.") > 1.5)
    finally:
        for p in procs:
            p.terminate()
        print(f"bridge logs in {tmp}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
