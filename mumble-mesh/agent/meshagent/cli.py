"""Local admin commands, run inside the dns-sync container:
    python -m meshagent members
    python -m meshagent forget <node>
"""
import json
import sys
import time

import requests

from .config import env, load


def _call(method: str, path: str):
    mesh = load()
    r = requests.request(method, f"http://{env('AGENT_API_HOST', '127.0.0.1')}:{mesh.status_port}{path}", timeout=5,
                         headers={"Authorization": f"Bearer {env('MESH_SECRET', required=True)}"})
    r.raise_for_status()
    return r.json()


def members():
    rows = sorted(_call("GET", "/members")["members"], key=lambda r: r["name"])
    print(f"{'node':<10} {'state':<8} {'netbird':<16} {'public':<16} {'lan':<16} updated")
    for r in rows:
        pub = ("auto:" if r.get("public_ip_auto") else "") + (r.get("public_ip") or "-")
        print(f"{r['name']:<10} {'removed' if r.get('removed') else 'member':<8} {r['netbird_ip']:<16} "
              f"{pub:<16} {r.get('lan_ip') or '-':<16} "
              f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(r['updated'])) if r['updated'] else 'mesh.yaml'}")


def forget(name: str):
    res = _call("POST", f"/forget?name={name}")
    print(json.dumps(res))
    if not res.get("forgotten"):
        sys.exit(f"{name}: not a member here (or it is this node)")
    print(f"{name} removed; the change reaches every node within a minute. "
          "Stop that node first, or it will re-announce itself.")


ROOMS_USAGE = """usage: python -m meshagent rooms [list]
       python -m meshagent rooms add NAME [--local] [--description TEXT]
       python -m meshagent rooms rename NAME NEW_NAME
       python -m meshagent rooms remove NAME
       python -m meshagent rooms link NAME | unlink NAME
       python -m meshagent rooms describe NAME TEXT
Changes are shared with every node within about a minute."""


def rooms(argv: list[str]):
    if not argv or argv[0] == "list":
        rows = [r for r in _call("GET", "/rooms")["rooms"] if not r.get("removed")]
        rows.sort(key=lambda r: (r.get("position", 0), r["name"]))
        print(f"{'room':<24} {'scope':<8} {'changed by':<12} updated")
        for r in rows:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["updated"])) if r["updated"] else "-"
            print(f"{r['name']:<24} {'shared' if r.get('linked', True) else 'local':<8} "
                  f"{r.get('by') or '-':<12} {when}")
        return
    action, rest = argv[0], argv[1:]
    body = {"action": action}
    if action == "add" and rest:
        body["name"] = rest[0]
        body["linked"] = "--local" not in rest
        if "--description" in rest:
            body["description"] = rest[rest.index("--description") + 1]
    elif action == "rename" and len(rest) == 2:
        body["name"], body["new_name"] = rest
    elif action in ("remove", "link", "unlink") and len(rest) == 1:
        body["name"] = rest[0]
    elif action == "describe" and len(rest) == 2:
        body["name"], body["description"] = rest
    else:
        sys.exit(ROOMS_USAGE)
    mesh = load()
    r = requests.post(f"http://{env('AGENT_API_HOST', '127.0.0.1')}:{mesh.status_port}/rooms", json=body,
                      timeout=5, headers={"Authorization": f"Bearer {env('MESH_SECRET', required=True)}"})
    res = r.json()
    if not res.get("ok"):
        sys.exit(f"error: {res.get('error')}")
    print(f"{action}: {res['room']['name']} - spreading to every node now")


def status():
    """This node's view: members, health, votes, rooms, DNS records."""
    path = env("STATUS_FILE", "/tmp/dns-sync-status.json")
    try:
        st = json.load(open(path))
    except (OSError, ValueError):
        sys.exit("no status yet (is dns-sync running?)")
    age = time.time() - st["time"]
    print(f"node {st['node']}  (status {age:.0f}s old)")
    print("members:", ", ".join(st.get("members", [])))
    print("rooms:  ", ", ".join(f"{n}{'' if s == 'linked' else ' (local)'}" for n, s in st.get("rooms", [])))
    print("health over NetBird:")
    for n, h in sorted(st.get("health", {}).items()):
        print(f"  {n:<10} {'up' if h['up'] else 'DOWN':<5} {h['rtt_ms']:.0f} ms")
    _self_test(st)
    pd = st.get("public_dns") or {}
    if pd.get("votes"):
        print(f"public reachability votes (need {pd.get('quorum')}):")
        for n, v in sorted(pd["votes"].items()):
            print(f"  {n:<10} up {v['up']}  down {v['down']}")
        if "records" in pd:
            print("cloudflare A records:", ", ".join(pd["records"]))


def _self_test(st: dict):
    """Mumble (TCP 64738) and DNS (UDP 53) on each of this node's own addresses,
    tested from the node itself. Fails here = not listening (config); passes here
    but a LAN client still can't connect = something between them (host firewall,
    network). """
    import socket

    from .dns_sync import dns_answers, probe

    me = st.get("self") or {}
    addrs = [("NetBird", me.get("netbird_ip")), ("LAN", me.get("lan_ip")), ("public", me.get("public_ip"))]
    print("self-test (from this node to its own addresses):")
    for label, ip in addrs:
        if not ip:
            hint = "  <- NODE_LAN_IP is empty: Technitium won't listen on the LAN" if label == "LAN" else ""
            print(f"  {label:<8} -{hint}")
            continue
        port = int(me.get("mumble_port", 64738))
        mumble = probe(ip, port, timeout=2) is not None
        ping = mumble_ping(ip, port)
        dns = dns_answers(ip, st.get("fqdn", "mumble.radiomesh.me"), timeout=2)
        print(f"  {label:<8} {ip:<16} mumble tcp {'ok' if mumble else 'FAIL'}  udp {'ok' if ping else 'FAIL'}"
              f"   dns {'ok' if dns else 'FAIL'}"
              + ("   (public DNS isn't served by design)" if label == "public" and not dns else ""))
    if me.get("listen"):
        print("  technitium listens on:", ", ".join(me["listen"]))
    if me.get("local_rules_error"):
        print("  local clients bypass NetBird: ERROR", me["local_rules_error"])
    elif me.get("local_rules") is not None:
        print("  local clients bypass NetBird:", ", ".join(me["local_rules"]) or
              "- (NODE_LAN_CIDRS is empty)")


def mumble_ping(ip: str, port: int = 64738, timeout: float = 2.0):
    """Mumble's UDP ping (what client server lists use for 'online' and user
    counts). Returns (users, max_users) or None if there's no answer."""
    import os
    import socket
    import struct

    ident = os.urandom(8)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.sendto(b"\0\0\0\0" + ident, (ip, port))
        data, _ = s.recvfrom(64)
        if len(data) >= 24 and data[4:12] == ident:
            users, max_users = struct.unpack(">II", data[12:20])
            return users, max_users
    except OSError:
        pass
    finally:
        s.close()
    return None
