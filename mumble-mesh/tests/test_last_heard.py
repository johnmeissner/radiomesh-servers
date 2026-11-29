"""'Last heard' in the bridge bots' comments, against real mumble-server instances.

    bash tests/start-test-servers.sh /tmp/mt
    python tests/test_last_heard.py
"""
import os
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "agent"))
sys.path.insert(0, HERE)
from test_bridge import MESH, PORTS, Client  # noqa: E402
from pymumble_py3 import mumble_pb2, users as pm_users  # noqa: E402
from pymumble_py3.constants import PYMUMBLE_MSG_TYPES_REQUESTBLOB  # noqa: E402

# pymumble drops a user's comment unless it arrives together with its hash, and
# the server sends short comments (and blob replies) without one. Keep the text.
_orig_update = pm_users.User.update


def _update_keeping_comment(self, message):
    if message.HasField("comment"):
        self["comment"] = message.comment
    return _orig_update(self, message)


pm_users.User.update = _update_keeping_comment

fails = 0


def check(label, cond):
    global fails
    print(("PASS " if cond else "FAIL ") + label)
    fails += not cond


def bot_comment(client, bot):
    m = client.m
    for u in list(m.users.values()):
        if u["name"] == bot:
            h = u.get("comment_hash")
            if h:  # long comment: the server sent only its hash; fetch the current text
                u["comment"] = ""
                # pymumble's own blob request puts the hash where the session id
                # belongs, so ask for this user's comment by session instead
                req = mumble_pb2.RequestBlob()
                req.session_comment.append(u["session"])
                m.send_message(PYMUMBLE_MSG_TYPES_REQUESTBLOB, req)
                for _ in range(30):
                    if u.get("comment"):
                        break
                    time.sleep(0.1)
            return u.get("comment", "")
    return ""


def main():
    tmp = tempfile.mkdtemp()
    cfg = os.path.join(tmp, "mesh.yaml")
    open(cfg, "w").write(MESH)
    procs = []
    for n, p in PORTS.items():
        env = dict(os.environ, MESH_CONFIG=cfg, NODE_NAME=n, LOCAL_MUMBLE_HOST="127.0.0.1", LOCAL_MUMBLE_PORT=str(p),
                   MUMBLE_SUPERUSER_PASSWORD="testpw", MESH_STATE=os.path.join(tmp, "none.json"),
                   BRIDGE_STATUS_FILE=os.path.join(tmp, f"st-{n}.json"), TZ="America/Chicago")
        procs.append(subprocess.Popen([sys.executable, "-m", "meshagent", "bridge"], cwd=os.path.join(HERE, "..", "agent"),
                                      env=env, stdout=open(os.path.join(tmp, f"bridge-{n}.log"), "w"),
                                      stderr=subprocess.STDOUT))
    try:
        print("waiting for bridges ...")
        time.sleep(25)
        alice, bob, carol = Client("a", "alice", "Radio"), Client("a", "bob", "Radio"), Client("a", "carol", "Radio")
        watcher = Client("b", "watcher", "Radio")  # on another node, looks at a's bot
        bot = "[link]a.radio"

        t = alice.talk(3)
        time.sleep(2.2)
        mid = bot_comment(watcher, bot)
        t.join()
        check("while someone talks, the bot shows them on air", "On air:</b> alice" in mid)

        time.sleep(4)
        c = bot_comment(watcher, bot)
        check("after they stop: last heard alice with time and duration",
              "Last heard:</b> alice," in c and "(0:03)" in c and ("CST" in c or "CDT" in c))
        check("'on air' cleared after the transmission", "On air" not in c)

        bob.talk(0.4).join()  # a key click
        time.sleep(4)
        history = bot_comment(watcher, bot).split("<br>", 1)[-1]  # everything after the roster line
        check("key-ups under a second are skipped", "bob" not in history)

        carol.talk(1.2).join()
        time.sleep(1.0)       # short pause: same transmission
        carol.talk(1.2).join()
        time.sleep(4)
        c = bot_comment(watcher, bot)
        check("a short pause is merged into one transmission",
              "Last heard:</b> carol," in c and c.split("<br>", 1)[-1].count("carol") == 1 and "(0:03)" in c)
        check("earlier transmissions listed, newest first", "Earlier: alice" in c)
        check("still lists who is in the room on that node", "Linked from <b>a</b>: alice, bob, carol" in c)
        print("  comment:", c.replace("<br>", " | "))
    finally:
        for p in procs:
            p.terminate()
        print(f"logs in {tmp}")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
