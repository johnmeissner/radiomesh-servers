"""Channel bridge: makes channel X on every node one shared room.

For every linked channel this node runs:
  * one RX bot on the LOCAL server, sitting in the channel, listening;
  * one TX bot on EACH PEER server, sitting in the same channel there.

Audio spoken by real (non-bot) users on this node is mixed and played into the
channel on every peer by that peer's TX bot. Bots ignore audio from any user
whose name starts with LINK_PREFIX, so audio is relayed exactly one hop:
a full mesh with no loops and no echo.
"""
from __future__ import annotations

import collections
import html
import json
import logging
import os
import threading
import time

import numpy as np

from . import compat  # noqa: F401
import pymumble_py3 as pymumble
from pymumble_py3.constants import (
    PYMUMBLE_CLBK_SOUNDRECEIVED,
    PYMUMBLE_CLBK_TEXTMESSAGERECEIVED,
    PYMUMBLE_CONN_STATE_CONNECTED,
    PYMUMBLE_CONN_STATE_FAILED,
    PYMUMBLE_CONN_STATE_NOT_CONNECTED,
)
from pymumble_py3.errors import ImageTooBigError, TextTooLongError, UnknownChannelError

from .config import LINK_PREFIX, Channel, Mesh, env, load
from .membership import read_members, read_rooms

log = logging.getLogger("bridge")

RATE = 48000
FRAME_MS = 20
FRAME_BYTES = RATE * FRAME_MS // 1000 * 2  # 16-bit mono
PREBUFFER = FRAME_BYTES * 2               # 40 ms jitter buffer before playout
MAX_BUFFER = FRAME_BYTES * 15             # drop audio older than 300 ms
IDLE_AFTER = 0.25                         # seconds without audio = speaker stopped
CONNECT_TIMEOUT = float(os.environ.get("BRIDGE_CONNECT_TIMEOUT", "30"))  # handshake + server sync
# "last heard" in the bridge bots' comments
HEARD_MIN = float(os.environ.get("LAST_HEARD_MIN_SECONDS", "1.0"))   # shorter key-ups are skipped
HEARD_GAP = float(os.environ.get("LAST_HEARD_MERGE_SECONDS", "2.0"))  # pauses shorter than this = same transmission
HEARD_KEEP = int(os.environ.get("LAST_HEARD_ENTRIES", "5"))
TEXT_PER_TICK = 4                         # text messages per peer per second (server limit raised to match)
TEXT_MAX_AGE = 120                        # seconds; older queued chat is dropped


def _clock(wall: float) -> str:
    """Local wall-clock time (container TZ) with the zone, e.g. 16:05:12 CST."""
    return time.strftime("%H:%M:%S %Z", time.localtime(wall)).strip()


def _dur(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s // 60}:{s % 60:02d}"


def find_channel(m, name: str):
    try:
        return m.channels.find_by_name(name)
    except UnknownChannelError:
        return None


class ManagedClient:
    """A pymumble connection that is recreated whenever it drops."""

    def __init__(self, label, host, port, user, password="", on_tick=None, on_sound=None,
                 bitrate=40000, on_text=None):
        self.label, self.host, self.port, self.user, self.password = label, host, port, user, password
        self.on_tick, self.on_sound, self.bitrate, self.on_text = on_tick, on_sound, bitrate, on_text
        self.outbox: collections.deque = collections.deque(maxlen=200)  # (queued_at, html)
        self.m = None
        self.next_try = 0.0
        self.backoff = 2.0

    @property
    def ready(self) -> bool:
        return self.m is not None and self.m.connected == PYMUMBLE_CONN_STATE_CONNECTED

    def _start(self):
        log.info("[%s] connecting to %s:%s as %s", self.label, self.host, self.port, self.user)
        m = pymumble.Mumble(self.host, self.user, port=self.port, password=self.password,
                            reconnect=False, debug=False)
        m.set_application_string("mumble-mesh-bridge")
        m.set_codec_profile("audio")
        if self.on_sound:
            m.set_receive_sound(True)
            m.callbacks.set_callback(PYMUMBLE_CLBK_SOUNDRECEIVED, self.on_sound)
        else:
            m.set_receive_sound(False)
        if self.on_text:
            m.callbacks.set_callback(PYMUMBLE_CLBK_TEXTMESSAGERECEIVED, lambda msg: self.on_text(m, msg))
            # pymumble runs text callbacks in a new thread each, which can reorder a
            # quick burst of messages; run them in order on its own thread instead
            cb = m.callbacks

            def in_order(callback, *args, _cb=cb):
                for func in (_cb.get(callback) or []):
                    func(*args)
            cb.call_callback = in_order
        m.start()
        self.m = m
        self.connected_once = False
        self.started_at = time.monotonic()

    def stop(self):
        if self.m is not None:
            try:
                self.m.stop()
            except Exception:
                pass
            self.m = None

    def tick(self):
        """Called by the supervisor ~every second (always from the main thread)."""
        dead, why = False, ""
        if self.m is None:
            dead = True
        elif not self.m.is_alive() or self.m.connected == PYMUMBLE_CONN_STATE_FAILED:
            dead, why = True, "lost" if self.connected_once else "failed"
        elif self.m.connected != PYMUMBLE_CONN_STATE_CONNECTED:
            # pymumble says NOT_CONNECTED until the TCP+TLS handshake is done and
            # AUTHENTICATING until the server has sent its state: on a slow or busy
            # server that can take seconds. Only give up after a real timeout, or if
            # an established connection dropped.
            if self.connected_once:
                dead, why = True, "lost"
            elif time.monotonic() - self.started_at > CONNECT_TIMEOUT:
                dead, why = True, f"timed out after {CONNECT_TIMEOUT:.0f}s"
        if dead:
            if self.m is not None:
                log.warning("[%s] connection to %s %s", self.label, self.host, why)
                self.stop()
                self.next_try = time.monotonic() + self.backoff
                self.backoff = min(self.backoff * 2, 30)
            if time.monotonic() >= self.next_try:
                self._start()
            return
        if self.ready:
            if not self.connected_once:
                self.connected_once = True
                self.backoff = 2.0
                self.m.sound_output.set_bandwidth(self.bitrate)
                log.info("[%s] connected", self.label)
            if self.on_tick:
                try:
                    self.on_tick(self.m, self)
                except Exception:
                    log.exception("[%s] tick failed", self.label)


class ChannelLink:
    def __init__(self, mesh: Mesh, me: str, chan: Channel, local_host: str, local_port: int,
                 password: str):
        self.chan = chan
        self.me = me
        self.lock = threading.Lock()
        self.buffers: dict[int, bytearray] = {}
        self.active: dict[int, bool] = {}
        self.last_audio: dict[int, float] = {}
        self.local_names: list[str] = []
        self.talking: dict[int, list] = {}   # session -> [name, wall_start, mono_start, mono_last]
        self.heard: collections.deque = collections.deque(maxlen=HEARD_KEEP)  # (name, wall_start, seconds)
        self.frames_out = 0
        self.texts_out = 0

        self.rx = ManagedClient(f"{chan.slug}/rx", local_host, local_port,
                                f"{LINK_PREFIX}{me}.rx.{chan.slug}", password,
                                on_tick=self._rx_tick, on_sound=self._on_sound, on_text=self._on_text)
        self.password, self.bitrate = password, mesh.bitrate
        self.tx: dict[str, ManagedClient] = {}
        self._targets: dict[str, tuple] = {}
        self._comment = {}
        self.set_peers(mesh.peers(me))
        self._stop = threading.Event()
        self.mixer = threading.Thread(target=self._mix_loop, name=f"mix-{chan.slug}", daemon=True)

    # ---- connections -------------------------------------------------------
    def set_peers(self, peers):
        """Add TX links to new peers, drop links to removed ones (main thread)."""
        want = {p.name: (p.netbird_ip, p.mumble_port) for p in peers if p.name != self.me}
        if want == self._targets:
            return
        tx = dict(self.tx)
        for name in set(tx) - set(want):
            log.info("[%s] peer %s left the mesh; closing link", self.chan.slug, name)
            tx.pop(name).stop()
        for name, (ip, port) in want.items():
            if name in tx and self._targets.get(name) == (ip, port):
                continue
            if name in tx:
                tx.pop(name).stop()
            else:
                log.info("[%s] linking to peer %s (%s)", self.chan.slug, name, ip)
            tx[name] = ManagedClient(f"{self.chan.slug}/tx->{name}", ip, port,
                                     f"{LINK_PREFIX}{self.me}.{self.chan.slug}", self.password,
                                     on_tick=self._tx_tick, bitrate=self.bitrate)
        self.tx = tx  # swapped whole, so the mixer thread never sees a half-updated dict
        self._targets = want

    def _join(self, m, listen_only: bool):
        target = find_channel(m, self.chan.name)
        if target is None:
            return  # not provisioned yet on that server; retry next tick
        me = m.users.myself
        if me is None:
            return
        if me["channel_id"] != target["channel_id"]:
            target.move_in()
        # RX bots never talk, so they self-mute. TX bots must stay unmuted (the
        # server drops voice from self-muted users) and therefore cannot
        # self-deafen either (deaf implies mute in Mumble).
        if listen_only and not me.get("self_mute"):
            me.mute()

    def _rx_tick(self, m, client=None):
        self._join(m, listen_only=True)
        target = find_channel(m, self.chan.name)
        if target is not None:
            names = sorted(u["name"] for u in list(m.users.values())
                           if u.get("channel_id") == target["channel_id"]
                           and not u["name"].startswith(LINK_PREFIX))
            with self.lock:
                self.local_names = names

    def _finish_talks(self):
        """Close transmissions that have been silent for HEARD_GAP; log the real ones."""
        now = time.monotonic()
        with self.lock:
            for sid, (name, wall, start, last) in list(self.talking.items()):
                if now - last >= HEARD_GAP:
                    del self.talking[sid]
                    seconds = last - start + FRAME_MS / 1000
                    if seconds >= HEARD_MIN:
                        self.heard.appendleft((name, wall, seconds))

    def comment_html(self) -> str:
        with self.lock:
            names = list(self.local_names)
            now = time.monotonic()
            on_air = [t[0] for t in self.talking.values() if t[3] - t[2] >= HEARD_MIN and now - t[3] < HEARD_GAP]
            heard = list(self.heard)
        esc = html.escape
        lines = [f"Linked from <b>{esc(self.me)}</b>: " + (", ".join(map(esc, names)) if names else "<i>nobody</i>")]
        if on_air:
            lines.append("<b>On air:</b> " + ", ".join(map(esc, sorted(set(on_air)))))
        if heard:
            name, wall, secs = heard[0]
            lines.append(f"<b>Last heard:</b> {esc(name)}, {_clock(wall)} ({_dur(secs)})")
            if len(heard) > 1:
                lines.append("<small>Earlier: " + " · ".join(
                    f"{esc(n)} {_clock(w)} ({_dur(d)})" for n, w, d in heard[1:]) + "</small>")
        return "<br>".join(lines)

    def _tx_tick(self, m, client=None):
        self._join(m, listen_only=False)
        if client is not None and client.outbox:
            self._send_text(m, client)
        text = self.comment_html()
        if self._comment.get(id(m)) != text and m.users.myself is not None:
            m.users.myself.comment(text)
            self._comment[id(m)] = text
        # never let a slow peer accumulate latency
        if m.sound_output.get_buffer_size() > 0.5:
            m.sound_output.clear_buffer()

    # ---- text ----------------------------------------------------------------
    def _on_text(self, m, msg):
        """Channel/tree text seen by the RX bot: queue it for every peer."""
        if not (list(msg.channel_id) or list(msg.tree_id)):
            return  # private message to the bot itself
        sender = m.users.get(msg.actor) if msg.HasField("actor") else None
        name = sender["name"] if sender is not None else "?"
        if name.startswith(LINK_PREFIX):
            return  # relayed from another node: never re-relay
        body = f"<b>{html.escape(name)}</b> <i>@{html.escape(self.me)}</i>: {msg.message}"
        now = time.monotonic()
        for c in list(self.tx.values()):
            c.outbox.append((now, body))
        self.texts_out += 1

    def _send_text(self, m, client, per_tick=TEXT_PER_TICK):
        target = find_channel(m, self.chan.name)
        if target is None or m.users.myself is None or m.users.myself["channel_id"] != target["channel_id"]:
            return  # not in the room yet; keep the queue
        now = time.monotonic()
        for _ in range(per_tick):
            if not client.outbox:
                break
            queued, body = client.outbox[0]
            if now - queued > TEXT_MAX_AGE:  # don't replay stale chat after a long outage
                client.outbox.popleft()
                continue
            try:
                target.send_text_message(body)
            except (TextTooLongError, ImageTooBigError):
                target.send_text_message(body.split(":", 1)[0] + ": <i>[message too large to relay]</i>")
            client.outbox.popleft()

    def tick(self):
        self._finish_talks()
        self.rx.tick()
        for c in list(self.tx.values()):
            c.tick()

    # ---- audio -------------------------------------------------------------
    def _on_sound(self, user, chunk):
        name = user["name"] if "name" in user else ""
        if name.startswith(LINK_PREFIX):
            return  # audio relayed in from another node: never re-relay
        sid = user["session"]
        now = time.monotonic()
        with self.lock:
            t = self.talking.get(sid)
            if t is None:
                self.talking[sid] = [name, time.time(), now, now]
            else:
                t[3] = now
            buf = self.buffers.setdefault(sid, bytearray())
            buf.extend(chunk.pcm)
            if len(buf) > MAX_BUFFER:
                del buf[: len(buf) - MAX_BUFFER]
            self.last_audio[sid] = time.monotonic()

    def _next_frame(self):
        now = time.monotonic()
        frames = []
        with self.lock:
            for sid in list(self.buffers):
                buf = self.buffers[sid]
                if not self.active.get(sid):
                    if len(buf) >= PREBUFFER:
                        self.active[sid] = True
                    elif now - self.last_audio.get(sid, 0) > IDLE_AFTER and buf:
                        self.active[sid] = True  # short blip: flush it
                    else:
                        continue
                if buf:
                    take = bytes(buf[:FRAME_BYTES])
                    del buf[:FRAME_BYTES]
                    if len(take) < FRAME_BYTES:
                        take += b"\x00" * (FRAME_BYTES - len(take))
                    frames.append(np.frombuffer(take, dtype="<i2").astype(np.int32))
                elif now - self.last_audio.get(sid, 0) > IDLE_AFTER:
                    self.active[sid] = False
                    del self.buffers[sid]
        if not frames:
            return None
        mixed = np.clip(np.sum(frames, axis=0), -32768, 32767).astype("<i2")
        return mixed.tobytes()

    def _mix_loop(self):
        period = FRAME_MS / 1000
        nxt = time.monotonic()
        while not self._stop.is_set():
            nxt += period
            frame = self._next_frame()
            if frame is not None:
                self.frames_out += 1
                for c in list(self.tx.values()):
                    if c.ready:
                        c.m.sound_output.add_sound(frame)
            delay = nxt - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            elif delay < -0.2:
                nxt = time.monotonic()  # fell behind; resync

    def start(self):
        self.mixer.start()

    def stop(self):
        self._stop.set()
        self.rx.stop()
        for c in list(self.tx.values()):
            c.stop()

    def status(self):
        return {
            "rx": self.rx.ready,
            "tx": {k: v.ready for k, v in self.tx.items()},
            "local_users": self.local_names,
            "frames_out": self.frames_out,
            "texts_out": self.texts_out,
            "last_heard": [{"name": n, "at": w, "seconds": round(d, 1)} for n, w, d in list(self.heard)],
        }


def apply_rooms(rooms: list[Channel], removed: list[Channel], mesh_nodes: list[str], host: str,
                port: int, superuser_pw: str):
    """Make the local server's top-level channels match the shared room list (as
    SuperUser): create missing rooms, rename ones that were renamed elsewhere,
    delete removed ones, and keep descriptions and order in step."""
    while True:
        m = None
        try:
            m = pymumble.Mumble(host, "SuperUser", port=port, password=superuser_pw, reconnect=False)
            m.set_receive_sound(False)
            m.start()
            deadline = time.monotonic() + 15
            while m.connected != PYMUMBLE_CONN_STATE_CONNECTED:
                if time.monotonic() > deadline or not m.is_alive():
                    raise TimeoutError("SuperUser login did not complete")
                time.sleep(0.2)
            wanted = {c.name for c in rooms}
            for ch in rooms:
                if find_channel(m, ch.name) is not None:
                    continue
                old = next((find_channel(m, a) for a in reversed(ch.aliases)
                            if a not in wanted and find_channel(m, a) is not None), None)
                if old is not None:
                    log.info("renaming channel %r -> %r", old["name"], ch.name)
                    old.rename_channel(ch.name)
                else:
                    log.info("creating channel %r", ch.name)
                    m.channels.new_channel(0, ch.name, temporary=False)
            for ch in removed:
                c = find_channel(m, ch.name)
                if c is not None and ch.name not in wanted and c["channel_id"] != 0 and c.get("parent") == 0:
                    log.info("removing channel %r", ch.name)
                    c.remove()
            deadline = time.monotonic() + 10
            while any(find_channel(m, c.name) is None for c in rooms):
                if time.monotonic() > deadline:
                    raise TimeoutError("channels were not created/renamed (wrong SuperUser password?)")
                time.sleep(0.2)
            for ch in rooms:
                desc = ch.description or (
                    f"Shared across the mesh ({', '.join(mesh_nodes)})" if ch.linked
                    else "Local to this node only")
                c = find_channel(m, ch.name)
                if c.get("description") != desc:
                    c.set_channel_description(desc)
                if c.get("position", 0) != ch.position:
                    c.set_channel_position(ch.position)
            time.sleep(1)
            m.stop()
            log.info("rooms in place: %s", ", ".join(
                f"{c.name}{'' if c.linked else ' (local)'}" for c in rooms))
            return
        except Exception as e:  # server still starting, etc.
            log.warning("applying rooms failed (%s); retrying in 5s", e)
            if m is not None:
                try:
                    m.stop()
                except Exception:
                    pass
            time.sleep(5)


def _thread_excepthook(args):
    # pymumble raises in its own thread when a connection attempt fails; the
    # supervisor already handles that, so log one line instead of a traceback.
    if issubclass(args.exc_type, pymumble.errors.ConnectionRejectedError):
        log.debug("connection attempt in %s rejected", args.thread.name)
        return
    threading.__excepthook__(args)


def main():
    logging.basicConfig(level=env("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    threading.excepthook = _thread_excepthook
    cfg = env("MESH_CONFIG", "/config/mesh.yaml")
    while not os.path.exists(cfg):  # a new node's dns-sync fetches it from a seed
        log.info("waiting for %s (dns-sync fetches it from a seed) ...", cfg)
        time.sleep(5)
    mesh = load(cfg)
    me = env("NODE_NAME", required=True)
    state = env("MESH_STATE", "/state/members.json")
    host = env("LOCAL_MUMBLE_HOST", "mumble")
    port = int(env("LOCAL_MUMBLE_PORT", "64738"))
    password = env("MUMBLE_SERVER_PASSWORD", "")
    supw = env("MUMBLE_SUPERUSER_PASSWORD", required=True)

    def current_members():
        # live member list kept by dns-sync; falls back to nodes: in mesh.yaml
        got = read_members(state)
        return got if got is not None else list(mesh.nodes)

    def current_rooms():
        # shared room list kept by dns-sync; falls back to channels: in mesh.yaml
        got = read_rooms(state)
        return got if got is not None else (list(mesh.channels), [])

    while me not in {n.name for n in current_members()}:
        log.info("waiting for dns-sync to register this node (%s) ...", state)
        time.sleep(5)

    links: dict[str, ChannelLink] = {}
    applied = None
    last_status = last_sync = 0.0
    while True:
        if time.monotonic() - last_sync > 10:
            last_sync = time.monotonic()
            mesh.nodes = current_members()
            rooms, removed = current_rooms()
            sig = json.dumps([[c.key, c.name, c.linked, c.description, c.position] for c in rooms]
                             + [["-", c.name] for c in removed])
            if sig != applied:
                apply_rooms(rooms, removed, [n.name for n in mesh.nodes], host, port, supw)
                applied = sig
                want = {c.key: c for c in rooms if c.linked}
                for key in list(links):
                    c = want.get(key)
                    if c is None or c.name != links[key].chan.name:
                        log.info("unlinking room %r", links[key].chan.name)
                        links.pop(key).stop()
                for key, c in want.items():
                    if key not in links:
                        links[key] = ChannelLink(mesh, me, c, host, port, password)
                        links[key].start()
                        log.info("linking room %r to %d peer(s)", c.name, len(mesh.peers(me)))
            for link in links.values():
                link.set_peers(mesh.peers(me))
        for link in list(links.values()):
            link.tick()
        if time.monotonic() - last_status > 5:
            last_status = time.monotonic()
            status = {l.chan.name: l.status() for l in links.values()}
            with open(env("BRIDGE_STATUS_FILE", "/tmp/bridge-status.json"), "w") as f:
                json.dump({"node": me, "time": time.time(), "channels": status}, f)
        time.sleep(1)


if __name__ == "__main__":
    main()
