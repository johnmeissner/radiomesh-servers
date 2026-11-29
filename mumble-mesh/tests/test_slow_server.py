"""Bridge against a slow Mumble server (handshake takes ~2.5 s, as on a small or
busy node). Connections must be given time to finish, not cut off and retried.

    bash tests/start-test-servers.sh /tmp/mt
    python tests/test_slow_server.py
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = os.path.join(HERE, "..", "agent")
DELAY = 2.5
fails = 0


def check(label, cond):
    global fails
    print(("PASS " if cond else "FAIL ") + label)
    fails += not cond


def slow_proxy(listen_port, target_port):
    """TCP proxy that holds each new connection's first server bytes for DELAY seconds."""
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", listen_port))
    srv.listen(64)

    def pipe(a, b, delay=0.0):
        first = True
        try:
            while True:
                data = a.recv(65536)
                if not data:
                    break
                if first and delay:
                    time.sleep(delay)
                first = False
                b.sendall(data)
        except OSError:
            pass
        finally:
            for s in (a, b):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def serve():
        while True:
            c, _ = srv.accept()
            u = socket.create_connection(("127.0.0.1", target_port))
            threading.Thread(target=pipe, args=(c, u), daemon=True).start()
            threading.Thread(target=pipe, args=(u, c, DELAY), daemon=True).start()

    threading.Thread(target=serve, daemon=True).start()


def main():
    slow_proxy(64760, 64738)  # slow front for node a's server
    tmp = tempfile.mkdtemp()
    cfg = os.path.join(tmp, "mesh.yaml")
    open(cfg, "w").write("""
mesh: {fqdn: mumble.example.test}
channels: [Radio, Trunk]
nodes:
  - {name: a, netbird_ip: 127.0.0.1, mumble_port: 64760}
  - {name: b, netbird_ip: 127.0.0.1, mumble_port: 64739}
""")
    procs, logs = [], {}
    for n, port in (("a", 64760), ("b", 64739)):
        logs[n] = os.path.join(tmp, f"bridge-{n}.log")
        env = dict(os.environ, MESH_CONFIG=cfg, NODE_NAME=n, LOCAL_MUMBLE_HOST="127.0.0.1",
                   LOCAL_MUMBLE_PORT=str(port), MUMBLE_SUPERUSER_PASSWORD="testpw",
                   MESH_STATE=os.path.join(tmp, "none.json"), BRIDGE_STATUS_FILE=os.path.join(tmp, f"st-{n}.json"),
                   PYTHONUNBUFFERED="1")
        procs.append(subprocess.Popen([sys.executable, "-m", "meshagent", "bridge"], cwd=AGENT, env=env,
                                      stdout=open(logs[n], "w"), stderr=subprocess.STDOUT))
    try:
        time.sleep(45)
        st = {n: json.load(open(os.path.join(tmp, f"st-{n}.json"))) for n in ("a", "b")}
        check("bots on the slow server finish connecting (local listeners)",
              all(c["rx"] for c in st["a"]["channels"].values()))
        check("other node's bots finish connecting to the slow server",
              all(c["tx"].get("a") for c in st["b"]["channels"].values()))
        lost = {n: open(logs[n]).read().count("connection to 127.0.0.1 lost") for n in logs}
        print(f"  'connection lost' lines: a={lost['a']} b={lost['b']}")
        check("no connect/drop loop", lost["a"] == 0 and lost["b"] == 0)
    finally:
        for p in procs:
            p.terminate()
        print(f"logs in {tmp}")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
