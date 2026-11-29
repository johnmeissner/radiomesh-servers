"""Local-client routing rules against the real kernel (needs root + iproute2).
Uses the benchmarking range 198.18.0.0/15 (never a real LAN) and a spare
priority, and removes everything it adds.   sudo python tests/test_local_routes.py"""
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "agent"))
from meshagent import localroutes as lr  # noqa: E402

PRIO = 93
NB = "100.64.0.0/10"
fails = 0


def check(label, cond):
    global fails
    print(("PASS " if cond else "FAIL ") + label)
    fails += not cond


def route_get(ip):
    r = subprocess.run(["ip", "route", "get", ip], capture_output=True, text=True)
    return (r.stdout + r.stderr).lower()


try:
    # stand-in for a NetBird route that covers a local client network
    subprocess.run(["ip", "route", "add", "unreachable", "198.18.0.0/24", "table", "7120"], check=True)
    subprocess.run(["ip", "rule", "add", "lookup", "7120", "priority", "110"], check=True)
    check("setup: the 'NetBird' route captures the client range", "no route" in route_get("198.18.0.10"))

    added, removed = lr.reconcile(["198.18.0.0/24", "198.18.1.7/24"], NB, PRIO)
    check("rules added for each NODE_LAN_CIDRS range (normalized)",
          sorted(added) == ["198.18.0.0/24", "198.18.1.0/24"] and removed == [])
    check("local clients now route via the main table, not the tunnel", "no route" not in route_get("198.18.0.10"))

    added, removed = lr.reconcile(["198.18.0.0/24", "198.18.1.0/24"], NB, PRIO)
    check("re-running changes nothing", added == [] and removed == [])

    added, removed = lr.reconcile(["198.18.0.0/24", "198.18.2.0/24"], NB, PRIO)
    check("changed CIDRs: new one added, dropped one removed",
          added == ["198.18.2.0/24"] and removed == ["198.18.1.0/24"])

    check("refuses a default route or anything overlapping NetBird",
          lr.wanted(["0.0.0.0/0", "100.65.0.0/16", "198.18.0.0/24"], NB) == ["198.18.0.0/24"])

    added, removed = lr.reconcile([], NB, PRIO)
    check("empty NODE_LAN_CIDRS removes all of its rules", added == [] and sorted(removed) == ["198.18.0.0/24", "198.18.2.0/24"])
    check("...and the tunnel route applies again", "no route" in route_get("198.18.0.10"))
finally:
    lr.reconcile([], NB, PRIO)
    subprocess.run(["ip", "rule", "del", "lookup", "7120", "priority", "110"], capture_output=True)
    subprocess.run(["ip", "route", "del", "unreachable", "198.18.0.0/24", "table", "7120"], capture_output=True)
    left = subprocess.run(["ip", "rule", "show"], capture_output=True, text=True).stdout
    check("cleanup: no test rules left", f"{PRIO}:" not in left and "7120" not in left)
sys.exit(1 if fails else 0)
