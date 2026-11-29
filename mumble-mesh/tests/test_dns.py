"""Unit tests for the DNS answer logic (no Technitium needed).  python tests/test_dns.py"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "agent"))
from meshagent.config import load  # noqa: E402
from meshagent.dns_sync import Health, desired_records, main_record, static_node_record  # noqa: E402

MESH = """
mesh: {fqdn: mumble.radiomesh.me}
acme: {challenge_alias: acme-mumble.radiomesh.me}
channels: [Radio]
nodes:
  - {name: rn1, netbird_ip: 100.92.0.1, public_ip: 203.0.113.1, lan_ip: 192.168.1.10, lan_cidrs: [192.168.1.0/24], priority: 10}
  - {name: rn2, netbird_ip: 100.92.0.2, public_ip: 198.51.100.2, priority: 20}
  - {name: rn3, netbird_ip: 100.92.0.3, lan_ip: 10.3.0.5, lan_cidrs: [10.3.0.0/24]}
"""


def health(up, rtt=None):
    h = {}
    for n in ("rn1", "rn2", "rn3"):
        x = Health()
        x.up = n in up
        x.rtt = (rtt or {}).get(n, 0.05)
        h[n] = x
    return h


def main():
    p = os.path.join(tempfile.mkdtemp(), "mesh.yaml")
    open(p, "w").write(MESH)
    mesh = load(p)
    nb = mesh.netbird_cidr
    failures = 0

    def eq(label, got, want):
        nonlocal failures
        ok = got == want
        failures += not ok
        print(("PASS " if ok else "FAIL ") + label + ("" if ok else f"\n   got  {got}\n   want {want}"))

    r = main_record(mesh, "rn3", health({"rn1", "rn2", "rn3"}))
    eq("private node, healthy: LAN -> own LAN IP", r["10.3.0.0/24"], ["10.3.0.5"])
    eq("private node, healthy: NetBird -> own NetBird IP", r[nb], ["100.92.0.3"])
    eq("private node: public -> best public peer (priority)", r["public"], ["203.0.113.1"])

    r = main_record(mesh, "rn3", health({"rn1", "rn2"}))
    eq("private node, mumble down: LAN -> public peer", r["10.3.0.0/24"], ["203.0.113.1"])
    eq("private node, mumble down: NetBird -> peer", r[nb], ["100.92.0.1"])

    r = main_record(mesh, "rn1", health({"rn1", "rn2", "rn3"}))
    eq("public node, healthy: public -> itself", r["public"], ["203.0.113.1"])
    eq("public node, healthy: LAN -> own LAN IP", r["192.168.1.0/24"], ["192.168.1.10"])

    r = main_record(mesh, "rn1", health({"rn2", "rn3"}))
    eq("public node down: public -> other public node", r["public"], ["198.51.100.2"])
    eq("public node down: NetBird -> lowest-priority peer", r[nb], ["100.92.0.2"])

    m2 = load(p)
    for n in m2.nodes:
        n.priority = 100
    r = main_record(m2, "rn1", health({"rn2", "rn3"}, rtt={"rn2": 0.09, "rn3": 0.02}))
    eq("equal priority: NetBird fallback picks lowest RTT", r[nb], ["100.92.0.3"])

    r = main_record(mesh, "rn3", health(set()))
    eq("nothing healthy: still answers with itself", r[nb], ["100.92.0.3"])

    eq("per-node record rn2", static_node_record(mesh, mesh.node("rn2")),
       {nb: ["100.92.0.2"], "public": ["198.51.100.2"], "private": ["198.51.100.2"]})

    cnames = {name: data for t, name, data in desired_records(mesh, "rn1", health({"rn1"})) if t == "CNAME"}
    eq("ACME challenge CNAMEs for shared + every per-node name", cnames, {
        f"_acme-challenge.{n}": "_acme-challenge.acme-mumble.radiomesh.me"
        for n in ("mumble.radiomesh.me", "rn1.mumble.radiomesh.me", "rn2.mumble.radiomesh.me", "rn3.mumble.radiomesh.me")})

    bad = os.path.join(os.path.dirname(p), "bad.yaml")
    open(bad, "w").write(MESH.replace("acme-mumble.radiomesh.me", "x.mumble.radiomesh.me"))
    try:
        load(bad)
        eq("alias inside the delegated zone is rejected", "accepted", "rejected")
    except SystemExit:
        eq("alias inside the delegated zone is rejected", "rejected", "rejected")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
