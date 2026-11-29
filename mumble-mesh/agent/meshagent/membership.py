"""Mesh membership: who the nodes are, learned at runtime instead of hand-edited.

Each node describes itself in its own .env (NODE_*). The dns-sync agent on
every node keeps a member list, persists it to /state/members.json, and swaps
it with every peer (and the configured seeds) over NetBird on status_port,
authenticated with the shared MESH_SECRET. Records carry an `updated`
timestamp and the newest one wins, so a new node only needs ONE seed: within a
couple of gossip rounds every node knows it, and every node's bridge and DNS
pick it up without a restart.

Rooms are shared the same way: one record per room (keyed by a stable id, so
a rename keeps the room), newest change wins per room. `meshagent rooms ...`
on any node edits them; mesh.yaml's channels: only seed the initial list.

Removing a retired node: `docker compose exec dns-sync python -m meshagent forget rn5`
on any node writes a tombstone that spreads the same way. A node that is still
running re-announces itself, so stop it first.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time

from .config import Channel, Node, slug

log = logging.getLogger("membership")

FIELDS = ("name", "netbird_ip", "public_ip", "lan_ip", "lan_cidrs", "mumble_port", "priority")


def to_record(n: Node, updated: float, removed: bool = False) -> dict:
    r = {k: getattr(n, k) for k in FIELDS}
    r.update(public_ip_auto=n.public_ip_auto, updated=updated, removed=removed)
    return r


def to_node(r: dict) -> Node:
    n = Node(**{k: r[k] for k in FIELDS if k in r})
    n.public_ip_auto = bool(r.get("public_ip_auto"))
    return n


def same(a: dict, b: dict) -> bool:
    keys = FIELDS + ("public_ip_auto", "removed")
    return all(a.get(k) == b.get(k) for k in keys)


ROOM_NAME_OK = re.compile(r"^[ \-=\w#\[\]{}()@|]{1,64}$")  # mumble's default channelname rule


def room_record(c: Channel, updated: float, by: str = "", removed: bool = False) -> dict:
    return {"key": c.key, "name": c.name, "linked": c.linked, "description": c.description,
            "position": c.position, "aliases": list(c.aliases), "updated": updated, "by": by,
            "removed": removed}


def room_channel(r: dict) -> Channel:
    return Channel(name=r["name"], linked=bool(r.get("linked", True)),
                   description=r.get("description", ""), key=r["key"], position=int(r.get("position", 0)),
                   aliases=[str(a) for a in r.get("aliases", [])][-10:])


class Store:
    def __init__(self, path: str, me: Node, static: list[Node] = (), rooms: list[Channel] = ()):
        self.path, self.me = path, me.name
        self.lock = threading.Lock()
        self.records: dict[str, dict] = {}
        self.rooms: dict[str, dict] = {}
        for n in static:  # nodes still listed in mesh.yaml: lowest precedence
            self.records[n.name] = to_record(n, updated=0)
        for c in rooms:   # channels: in mesh.yaml seed the room list
            self.rooms[c.key] = room_record(c, updated=0, by="mesh.yaml")
        try:
            with open(path) as f:
                saved = json.load(f)
            for r in saved.get("members", []):
                self._accept(r)
            for r in saved.get("rooms", []):
                self._accept_room(r)
        except (OSError, ValueError):
            pass
        self.set_self(me, force=True)

    # -- rooms --------------------------------------------------------------
    def _accept_room(self, r: dict) -> bool:
        try:
            room_channel(r)
            key, updated = str(r["key"]), float(r["updated"])
            if not ROOM_NAME_OK.match(r["name"]):
                return False
        except (KeyError, TypeError, ValueError):
            return False
        cur = self.rooms.get(key)
        if cur is not None and (updated, r.get("by", "")) <= (cur["updated"], cur.get("by", "")):
            return False
        self.rooms[key] = dict(r, updated=updated)
        return True

    def merge_rooms(self, records: list[dict]) -> list[str]:
        changed = []
        with self.lock:
            for r in records:
                if self._accept_room(r):
                    changed.append(r["key"])
                    log.info("room %r %s (by %s)", r["name"], "removed" if r.get("removed") else "updated",
                             r.get("by") or "?")
            if changed:
                self._save()
        return changed

    def all_rooms(self) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.rooms.values()]

    def active_rooms(self) -> list[Channel]:
        with self.lock:
            live = [r for r in self.rooms.values() if not r.get("removed")]
        return [room_channel(r) for r in sorted(live, key=lambda r: (r.get("position", 0), r["name"]))]

    def _find_room(self, name: str):
        for r in self.rooms.values():
            if not r.get("removed") and r["name"].lower() == name.lower():
                return r
        return None

    def edit_room(self, action: str, name: str, new_name: str = "", description: str = "",
                  linked: bool = True) -> dict:
        """add / remove / rename / link / unlink / describe; returns the new record or raises ValueError."""
        with self.lock:
            now = time.time()
            r = self._find_room(name)
            if action == "add":
                if r is not None:
                    raise ValueError(f"room {name!r} already exists")
                if not ROOM_NAME_OK.match(name):
                    raise ValueError(f"room name {name!r} has characters Mumble doesn't allow")
                key = slug(name)
                if key in self.rooms and not self.rooms[key].get("removed"):
                    raise ValueError(f"room {name!r} clashes with {self.rooms[key]['name']!r}")
                pos = max([x.get("position", 0) for x in self.rooms.values()] + [-1]) + 1
                if key in self.rooms:  # re-adding a removed room: new id avoids stale renames
                    key = f"{key}-{int(now)}"
                new = room_record(Channel(name=name, linked=linked, key=key, position=pos,
                                          description=description), now, self.me)
            else:
                if r is None:
                    raise ValueError(f"no room named {name!r}")
                new = dict(r, updated=now, by=self.me)
                if action == "remove":
                    new["removed"] = True
                elif action == "rename":
                    if not ROOM_NAME_OK.match(new_name):
                        raise ValueError(f"room name {new_name!r} has characters Mumble doesn't allow")
                    if self._find_room(new_name) is not None and new_name.lower() != name.lower():
                        raise ValueError(f"room {new_name!r} already exists")
                    new["aliases"] = (list(r.get("aliases", [])) + [r["name"]])[-10:]
                    new["name"] = new_name
                elif action in ("link", "unlink"):
                    new["linked"] = action == "link"
                elif action == "describe":
                    new["description"] = description
                else:
                    raise ValueError(f"unknown action {action!r}")
            self.rooms[new["key"]] = new
            self._save()
            log.info("room %r: %s (here)", new["name"], action)
            return new

    # -- merging ------------------------------------------------------------
    def _accept(self, r: dict) -> bool:
        try:
            to_node(r)  # validate
            name, updated = r["name"], float(r["updated"])
        except (KeyError, TypeError, ValueError, SystemExit):
            return False
        cur = self.records.get(name)
        if cur is not None and updated <= cur["updated"]:
            return False
        if name == self.me and not r.get("removed"):
            return False  # only this node speaks for itself
        self.records[name] = dict(r, updated=updated)
        return True

    def merge(self, records: list[dict]) -> list[str]:
        """Merge gossip; returns names that changed."""
        changed = []
        with self.lock:
            for r in records:
                if self._accept(r):
                    changed.append(r["name"])
                    log.info("member %s %s", r["name"], "removed" if r.get("removed") else "updated")
            mine = self.records.get(self.me)
            if mine and mine.get("removed"):  # someone forgot us, but we're alive
                log.warning("this node was marked removed elsewhere; re-announcing")
                self.records[self.me] = dict(mine, removed=False, updated=time.time())
            if changed:
                self._save()
        return changed

    def set_self(self, me: Node, force: bool = False):
        with self.lock:
            new = to_record(me, updated=time.time())
            cur = self.records.get(self.me)
            if force or cur is None or not same(cur, new):
                self.records[self.me] = new
                self._save()

    def forget(self, name: str) -> bool:
        with self.lock:
            cur = self.records.get(name)
            if cur is None or name == self.me:
                return False
            self.records[name] = dict(cur, removed=True, updated=time.time())
            self._save()
            log.info("member %s forgotten", name)
            return True

    # -- views --------------------------------------------------------------
    def all(self) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.records.values()]

    def active(self) -> list[Node]:
        with self.lock:
            return [to_node(r) for _, r in sorted(self.records.items()) if not r.get("removed")]

    def _save(self):
        if not self.path:
            return
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"saved": time.time(), "members": list(self.records.values()),
                       "rooms": list(self.rooms.values())}, f, indent=1)
        os.replace(tmp, self.path)


def read_members(path: str) -> list[Node] | None:
    """Active members from a store file (used by the bridge), or None if absent."""
    try:
        with open(path) as f:
            recs = json.load(f).get("members", [])
    except (OSError, ValueError):
        return None
    out = []
    for r in recs:
        if not r.get("removed"):
            try:
                out.append(to_node(r))
            except (TypeError, ValueError, SystemExit):
                pass
    return sorted(out, key=lambda n: n.name)


def read_rooms(path: str) -> tuple[list[Channel], list[Channel]] | None:
    """(active rooms, removed rooms) from a store file (used by the bridge), or None."""
    try:
        with open(path) as f:
            saved = json.load(f)
    except (OSError, ValueError):
        return None
    if "rooms" not in saved:
        return None
    active, removed = [], []
    for r in sorted(saved["rooms"], key=lambda r: (r.get("position", 0), r["name"])):
        try:
            (removed if r.get("removed") else active).append(room_channel(r))
        except (KeyError, TypeError, ValueError):
            pass
    return active, removed
