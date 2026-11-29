"""Text chat bridging across three local mumble-server instances.

    bash tests/start-test-servers.sh /tmp/mt
    python tests/test_text_bridge.py
"""
import os
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "agent"))
sys.path.insert(0, HERE)
from meshagent import compat  # noqa: E402,F401
import pymumble_py3 as pm  # noqa: E402
from pymumble_py3.constants import PYMUMBLE_CLBK_TEXTMESSAGERECEIVED  # noqa: E402
from test_bridge import MESH, PORTS  # noqa: E402

fails = 0


def check(label, cond):
    global fails
    print(("PASS " if cond else "FAIL ") + label)
    fails += not cond


class Chatter:
    def __init__(self, node, name, channel):
        self.got = []
        self.m = pm.Mumble("127.0.0.1", name, port=PORTS[node])
        self.m.callbacks.set_callback(PYMUMBLE_CLBK_TEXTMESSAGERECEIVED,
                                      lambda msg: self.got.append(((self.m.users.get(msg.actor) or {}).get("name", "server"), msg.message)))
        self.m.start()
        self.m.is_ready()
        self.m.channels.find_by_name(channel).move_in()
        time.sleep(0.5)

    def say(self, text):
        self.m.channels[self.m.users.myself["channel_id"]].send_text_message(text)

    def texts(self, contains=""):
        return [t for _, t in self.got if contains in t]


def main():
    tmp = tempfile.mkdtemp()
    cfg = os.path.join(tmp, "mesh.yaml")
    open(cfg, "w").write(MESH)
    procs = []
    for n, p in PORTS.items():
        env = dict(os.environ, MESH_CONFIG=cfg, NODE_NAME=n, LOCAL_MUMBLE_HOST="127.0.0.1", LOCAL_MUMBLE_PORT=str(p),
                   MUMBLE_SUPERUSER_PASSWORD="testpw", MESH_STATE=os.path.join(tmp, "none.json"),
                   BRIDGE_STATUS_FILE=os.path.join(tmp, f"bridge-{n}.json"))
        procs.append(subprocess.Popen([sys.executable, "-m", "meshagent", "bridge"], cwd=os.path.join(HERE, "..", "agent"),
                                      env=env, stdout=open(os.path.join(tmp, f"bridge-{n}.log"), "w"),
                                      stderr=subprocess.STDOUT))
    try:
        print("waiting for bridges ...")
        time.sleep(25)
        alice, bob, carol = Chatter("a", "alice", "Radio"), Chatter("b", "bob", "Radio"), Chatter("c", "carol", "Radio")
        dave, erin = Chatter("a", "dave", "Local"), Chatter("b", "erin", "Local")

        alice.say("anyone on the repeater?")
        time.sleep(3)
        b = bob.texts("anyone on the repeater?")
        check("node b gets node a's chat in Radio", len(b) == 1)
        check("node c gets it too", len(carol.texts("anyone on the repeater?")) == 1)
        check("shows who said it and where", b and "<b>alice</b>" in b[0] and "@a" in b[0])
        check("posted by the bridge bot for node a",
              bob.got and bob.got[-1][0].startswith("[link]a."))
        check("no echo back to the sender", alice.texts("anyone on the repeater?") == [])

        bob.say("copy, loud and clear")
        time.sleep(3)
        check("replies flow the other way (b -> a, c)",
              len(alice.texts("loud and clear")) == 1 and len(carol.texts("loud and clear")) == 1)
        check("no relay loops (each message arrives exactly once)",
              len(carol.texts("anyone on the repeater?")) == 1 and len(bob.texts("loud and clear")) == 0)

        alice.say('<a href="https://example.com">link</a> &amp; <b>bold</b>')
        time.sleep(3)
        check("HTML formatting passes through", any('<a href="https://example.com">link</a>' in t for t in bob.texts()))

        for i in range(15):
            alice.say(f"burst {i:02d}")
            time.sleep(0.05)
        time.sleep(8)
        got = [t.rsplit(": ", 1)[1] for t in bob.texts("burst ")]
        check("a burst of 15 messages all arrives, in order", got == [f"burst {i:02d}" for i in range(15)])

        dave.say("local only")
        time.sleep(3)
        check("unlinked room 'Local' chat stays local", erin.texts("local only") == [])
    finally:
        for p in procs:
            p.terminate()
        print(f"logs in {tmp}")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
