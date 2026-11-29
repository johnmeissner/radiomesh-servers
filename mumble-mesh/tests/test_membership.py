"""Membership store rules.   python tests/test_membership.py"""
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "agent"))
from meshagent.config import Node  # noqa: E402
from meshagent.membership import Store, read_members, to_record  # noqa: E402

fails = 0


def check(label, cond):
    global fails
    print(("PASS " if cond else "FAIL ") + label)
    fails += not cond


d = tempfile.mkdtemp()
path = os.path.join(d, "members.json")
me = Node(name="rn1", netbird_ip="100.92.0.1", public_ip="auto")
s = Store(path, me)
names = lambda: [n.name for n in s.active()]  # noqa: E731

check("starts with only itself", names() == ["rn1"])
rn2 = to_record(Node(name="rn2", netbird_ip="100.92.0.2"), updated=100)
check("learns a new member", s.merge([rn2]) == ["rn2"] and names() == ["rn1", "rn2"])
old = dict(rn2, netbird_ip="100.92.9.9", updated=50)
check("older record ignored", s.merge([old]) == [] and s.active()[1].netbird_ip == "100.92.0.2")
check("newer record wins", s.merge([dict(rn2, netbird_ip="100.92.0.22", updated=200)]) == ["rn2"]
      and s.active()[1].netbird_ip == "100.92.0.22")
fake_me = to_record(Node(name="rn1", netbird_ip="6.6.6.6"), updated=time.time() + 999)
s.merge([fake_me])
check("nobody else can rewrite this node's record", s.active()[0].netbird_ip == "100.92.0.1")
check("garbage records rejected", s.merge([{"name": "x"}, {"name": "rn9", "netbird_ip": "nope", "updated": 1}]) == [])
check("auto public IP flag survives", s.active()[0].public_ip_auto)

s.forget("rn2")
check("forget tombstones a member", names() == ["rn1"])
check("stale gossip can't resurrect it", s.merge([dict(rn2, updated=300)]) == [] and names() == ["rn1"])
check("a newer announce from the node itself brings it back",
      s.merge([dict(rn2, updated=time.time() + 5)]) == ["rn2"] and names() == ["rn1", "rn2"])
s.merge([dict(to_record(me, time.time() + 10), removed=True)])
check("this node re-announces if someone forgets it while running", "rn1" in names())

check("persisted for the bridge", [n.name for n in read_members(path)] == names())
s2 = Store(path, me)
check("reloads from disk after restart", [n.name for n in s2.active()] == names())

# ---- shared rooms
from meshagent.config import Channel  # noqa: E402
from meshagent.membership import read_rooms  # noqa: E402

r = Store(os.path.join(d, "rooms.json"), me, rooms=[Channel(name="Local", linked=False), Channel(name="Radio")])
rn = lambda: [(c.name, c.linked) for c in r.active_rooms()]  # noqa: E731
check("rooms seeded from mesh.yaml", rn() == [("Local", False), ("Radio", True)])
r.edit_room("add", "Ops")
check("add appends a shared room", rn()[-1] == ("Ops", True))
key = r.active_rooms()[-1].key
r.edit_room("rename", "Ops", "Operations")
c = r.active_rooms()[-1]
check("rename keeps the room's id and remembers the old name", c.key == key and c.name == "Operations" and c.aliases == ["Ops"])
r.edit_room("unlink", "Radio")
check("unlink makes a room local", ("Radio", False) in rn())
for bad in (("add", "Radio"), ("rename", "Operations", "Local"), ("remove", "Nope"), ("add", "bad/name")):
    try:
        r.edit_room(*bad)
        check(f"rejects {bad}", False)
    except ValueError:
        check(f"rejects {bad}", True)

other = Store(os.path.join(d, "other.json"), Node(name="rn2", netbird_ip="100.92.0.2"),
              rooms=[Channel(name="Local", linked=False), Channel(name="Radio")])
other.edit_room("add", "Trunk")
other.merge_rooms(r.all_rooms())
r.merge_rooms(other.all_rooms())
check("concurrent edits on two nodes both survive (per-room merge)",
      [c.name for c in r.active_rooms()] == [c.name for c in other.active_rooms()]
      and {"Operations", "Trunk"} <= {c.name for c in r.active_rooms()})
check("mesh.yaml seeds never override a later edit", ("Radio", False) in [(c.name, c.linked) for c in other.active_rooms()])
r.edit_room("remove", "Operations")
other.merge_rooms(r.all_rooms())
check("remove spreads as a tombstone", "Operations" not in [c.name for c in other.active_rooms()])
active, removed = read_rooms(os.path.join(d, "other.json"))
check("bridge sees active and removed rooms", "Operations" in [c.name for c in removed] and "Trunk" in [c.name for c in active])
r.edit_room("add", "Operations")
check("a removed name can be added again (new id)", r.active_rooms()[-1].key != key)
sys.exit(1 if fails else 0)
