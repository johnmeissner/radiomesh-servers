"""Exercises the Technitium API client against a small fake server.  python tests/test_technitium_client.py"""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "agent"))
from meshagent.dns_sync import Technitium  # noqa: E402

calls = []
state = {"apps": [], "zones": [{"name": "radiomesh.me", "type": "Primary"}], "token_valid": False,
         "listen": ["0.0.0.0:53", "[::]:53"]}


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        p = {k: v[0] for k, v in body.items()}
        path = self.path.split("?")[0][len("/api/"):]
        calls.append((path, p))
        if path == "user/login":
            state["token_valid"] = True
            out = {"status": "ok", "token": "t1"}
        elif p.get("token") != "t1" or not state["token_valid"]:
            out = {"status": "invalid-token"}
        elif path == "apps/list":
            out = {"status": "ok", "response": {"apps": state["apps"]}}
        elif path == "apps/listStoreApps":
            out = {"status": "ok", "response": {"storeApps": [
                {"name": "Split Horizon", "url": "https://download.technitium.com/dns/apps/SplitHorizonApp.zip"}]}}
        elif path == "apps/downloadAndInstall":
            state["apps"].append({"name": p["name"]})
            out = {"status": "ok", "response": {}}
        elif path == "zones/list":
            out = {"status": "ok", "response": {"zones": state["zones"]}}
        elif path == "zones/create":
            state["zones"].append({"name": p["zone"], "type": p["type"]})
            out = {"status": "ok", "response": {}}
        elif path == "settings/get":
            out = {"status": "ok", "response": {"dnsServerLocalEndPoints": state["listen"]}}
        elif path == "settings/set":
            state["listen"] = p["dnsServerLocalEndPoints"].split(",")
            state.setdefault("sets", []).append(state["listen"])
            out = {"status": "ok", "response": {}}
        elif path == "zones/records/add":
            out = {"status": "ok", "response": {}}
        else:
            out = {"status": "error", "errorMessage": "unknown " + path}
        data = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main():
    srv = HTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    t = Technitium(f"http://127.0.0.1:{srv.server_port}", "admin", "pw")
    t.ensure_app()
    t.ensure_zone("mumble.radiomesh.me")
    t.set_app_record("mumble.radiomesh.me", "mumble.radiomesh.me", {"public": ["203.0.113.1"]}, 30)
    t.set_cname("mumble.radiomesh.me", "_acme-challenge.mumble.radiomesh.me",
                "_acme-challenge.acme-mumble.radiomesh.me", 300)
    state["token_valid"] = False  # session expired -> client must log in again
    t.set_ns("mumble.radiomesh.me", [("ns-rn1.mumble.radiomesh.me", "203.0.113.1"),
                                     ("ns-rn2.mumble.radiomesh.me", "198.51.100.2")], 3600)
    state["token_valid"] = True
    eps = ["100.92.0.1:53", "192.168.1.20:53"]
    changed1 = t.ensure_listen(eps)
    changed2 = t.ensure_listen(eps)
    sets_before_nudge = len(state["sets"])
    t.ensure_listen(eps, nudge=True)
    import socket as so
    from meshagent.dns_sync import dns_answers
    u = so.socket(so.AF_INET, so.SOCK_DGRAM); u.bind(("127.0.0.53", 53))
    def echo():
        data, addr = u.recvfrom(512); u.sendto(data[:2] + b"\x81\x80" + data[4:], addr)
    threading.Thread(target=echo, daemon=True).start()
    answered = dns_answers("127.0.0.53", "mumble.radiomesh.me", 1)
    silent = dns_answers("127.0.0.54", "mumble.radiomesh.me", 0.5)
    names = [c[0] for c in calls]
    checks = {
        "logs in first": names[0] == "user/login",
        "installs Split Horizon from store url": any(c[0] == "apps/downloadAndInstall" and c[1]["url"].endswith("SplitHorizonApp.zip") for c in calls),
        "creates missing zone as Primary": ("zones/create", {"token": "t1", "zone": "mumble.radiomesh.me", "type": "Primary"}) in calls,
        "APP record params": any(c[0] == "zones/records/add" and c[1].get("type") == "APP" and c[1]["appName"] == "Split Horizon"
                                 and c[1]["classPath"] == "SplitHorizon.SimpleAddress" and c[1]["overwrite"] == "true"
                                 and json.loads(c[1]["recordData"]) == {"public": ["203.0.113.1"]} for c in calls),
        "CNAME record params": any(c[1].get("type") == "CNAME" and c[1]["cname"] == "_acme-challenge.acme-mumble.radiomesh.me"
                                   and c[1]["domain"] == "_acme-challenge.mumble.radiomesh.me" for c in calls),
        "Technitium told to listen only on NetBird + LAN :53": changed1 and state["sets"][0] == eps,
        "...and left alone when already right": changed2 is False and sets_before_nudge == 1,
        "nudge rebinds (drop then restore) even if unchanged": state["sets"][1:] == [eps[1:], eps],
        "DNS watchdog: answer detected / silence detected": answered and not silent,
        "re-logs in after invalid-token": names.count("user/login") == 2,
        "NS: first overwrites, rest append": [c[1]["overwrite"] for c in calls[len(calls) - 1 - names[::-1].index("user/login"):] if c[1].get("type") == "NS"] == ["true", "false"],
    }
    for k, v in checks.items():
        print(("PASS " if v else "FAIL ") + k)
    srv.shutdown()
    sys.exit(0 if all(checks.values()) else 1)


if __name__ == "__main__":
    main()
