"""
NOMAD link: keeps a paired NOMAD handheld with this Atlas when Atlas changes Wi-Fi.

Atlas already lets paired devices *find* it again (mDNS, the LAN beacon, the
hotspot gateway). What none of those can do is tell a device which network to
join next. NOMAD has no keyboard-friendly way to ask its owner for a password
every time, so Atlas hands it the network Atlas itself is joining, two ways:

  1. Over Wi-Fi, just before the switch. NOMAD keeps one long poll open
     (GET /api/nomad/next). announce() answers it and waits a few seconds for
     the acknowledgement before the caller drops the hotspot.
  2. Over LoRa, for a NOMAD that missed it (asleep, out of Wi-Fi range,
     switched off). It asks "where are you?" on the mesh; Atlas answers.
     Both messages are ChaCha20-Poly1305 sealed with a key only this pair holds, on
     top of Meshtastic's own encryption, and each answer is bound to the
     question's random challenge, so a recorded one is useless later.

Sharing a Wi-Fi password is the primary user's decision: a NOMAD receives
networks only when it is the primary user itself or the primary user has
switched "share Wi-Fi" on for it. Removing the device ends it.

State: DATA_DIR/nomad_links.json (0600). Erased by a factory reset (clear()).
"""
import base64
import json
import logging
import os
import secrets
import struct
import threading
import time

try:                              # needs PyNaCl (requirements.txt). Without it only the Wi-Fi handoff works.
    from nacl.bindings import (crypto_aead_chacha20poly1305_ietf_decrypt as _open,
                               crypto_aead_chacha20poly1305_ietf_encrypt as _seal)
    from nacl.exceptions import CryptoError
    HAS_SEAL = True
except ImportError:
    HAS_SEAL, CryptoError = False, ValueError

logger = logging.getLogger("nomad-link")

PORTNUM = 256                    # Meshtastic PRIVATE_APP
MAGIC = b"NM1"
ASK, HERE = 1, 2
ASK_MIN_INTERVAL = 8             # seconds between answers to one NOMAD (airtime)
KIND_WIFI, KIND_HOTSPOT = 0, 1


def _mesh_id(client_id):
    return bytes.fromhex(client_id)[:4]


def seal(key, kind, client_id, plain, nonce=None):
    head = MAGIC + bytes([kind]) + _mesh_id(client_id)
    nonce = nonce or secrets.token_bytes(12)
    return head + nonce + _seal(plain, head, nonce, key)


def unseal(key, data):
    return _open(data[20:], data[:8], data[8:20], key)


def pack_network(seq, challenge, net):
    ssid, psk = net["ssid"].encode()[:32], net["psk"].encode()[:63]
    ip = bytes(int(x) for x in (net.get("ip") or "0.0.0.0").split("."))
    return (struct.pack("<IB", seq, net["kind"]) + challenge + ip
            + bytes([len(ssid)]) + ssid + bytes([len(psk)]) + psk)


class NomadLink:
    def __init__(self, path, is_active, is_owner, send_mesh=None, clock=time.time):
        """is_active(client_id) and is_owner(client_id) ask pairing; send_mesh(node_id, bytes)."""
        self.path, self.is_active, self.is_owner, self.send_mesh, self.clock = path, is_active, is_owner, send_mesh, clock
        self._cv = threading.Condition()
        self._last_answer = {}
        self._acked = {}
        self._seen = {}                 # client id -> last poll, monotonic
        self._previous = None
        self._state = {"seq": 0, "network": None, "links": {}}
        try:
            with open(path, encoding="utf-8") as f:
                self._state.update(json.load(f))
        except (OSError, ValueError):
            pass

    def _save(self):
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self._state, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    def _allowed(self, client_id):
        link = self._state["links"].get(client_id)
        return bool(link and self.is_active(client_id) and (self.is_owner(client_id) or link.get("share_wifi")))

    # ── called by the HTTP routes ────────────────────────────────────────
    def register(self, client_id, node_id=""):
        """First contact after pairing (and after a new radio). Same key every time."""
        with self._cv:
            link = self._state["links"].setdefault(client_id, {"key": base64.b64encode(secrets.token_bytes(32)).decode(), "share_wifi": False})
            if node_id:
                link["node_id"] = str(node_id)[:16]
            self._save()
            return {"key": link["key"], "mesh_id": _mesh_id(client_id).hex(), "share_wifi": self._allowed(client_id), "seq": self._state["seq"]}

    def shares(self, client_id):
        """May this NOMAD follow Atlas to new Wi-Fi networks? None: it has not connected yet, so there is nothing to switch."""
        with self._cv:
            return self._allowed(client_id) if client_id in self._state["links"] else None

    def set_share(self, client_id, on):
        with self._cv:
            link = self._state["links"].get(client_id)
            if not link:
                return False
            link["share_wifi"] = bool(on)
            self._save()
            self._cv.notify_all()
            return True

    def next_network(self, client_id, after, timeout=25.0):
        """Long poll: the network Atlas is on or moving to, once it is newer than `after`."""
        deadline = time.monotonic() + timeout
        with self._cv:
            while True:
                net = self._state["network"]
                if net and self._state["seq"] > after and self._allowed(client_id):
                    return dict(net, seq=self._state["seq"])
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self._cv.wait(left)

    def ack(self, client_id, seq):
        with self._cv:
            self._acked[client_id] = max(int(seq), self._acked.get(client_id, 0))
            self._cv.notify_all()

    # ── called by the Wi-Fi code ─────────────────────────────────────────
    def announce(self, ssid, psk, hotspot=False, ip="", wait=4.0):
        """Atlas is moving to this network. Returns how many NOMADs confirmed in time."""
        with self._cv:
            self._state["seq"] += 1
            seq = self._state["seq"]
            self._previous = self._state["network"]
            self._state["network"] = {"ssid": ssid, "psk": psk or "", "kind": KIND_HOTSPOT if hotspot else KIND_WIFI, "ip": ip or ""}
            self._save()
            self._cv.notify_all()
            due = [c for c in self._state["links"] if self._allowed(c) and self._polling_recently(c)]
            deadline = time.monotonic() + wait
            while any(self._acked.get(c, 0) < seq for c in due) and time.monotonic() < deadline:
                self._cv.wait(deadline - time.monotonic())
            return sum(self._acked.get(c, 0) >= seq for c in due)

    def rollback(self):
        """The switch failed and Atlas is still where it was: call the handhelds back."""
        with self._cv:
            old = self._previous
        if old:
            self.announce(old["ssid"], old["psk"], hotspot=old["kind"] == KIND_HOTSPOT, ip=old["ip"], wait=0)

    def _polling_recently(self, client_id):
        return time.monotonic() - self._seen.get(client_id, -1e9) < 40

    def seen(self, client_id):
        with self._cv:
            self._seen[client_id] = time.monotonic()

    def clear(self):
        with self._cv:
            self._state = {"seq": self._state["seq"] + 1, "network": None, "links": {}}
            self._acked.clear()
            try:
                os.remove(self.path)
            except OSError:
                pass

    # ── called by the mesh receive handler ───────────────────────────────
    def on_mesh(self, from_id, payload):
        """A PRIVATE_APP packet. Answers an authentic question from an allowed NOMAD; ignores the rest."""
        if not HAS_SEAL or len(payload) < 44 or payload[:3] != MAGIC or payload[3] != ASK:
            return False
        with self._cv:
            hit = next((c for c in self._state["links"] if _mesh_id(c) == payload[4:8]), None)
            if not hit or not self._allowed(hit) or not self._state["network"]:
                return False
            key = base64.b64decode(self._state["links"][hit]["key"])
            try:
                challenge = unseal(key, payload)[:8]
            except (CryptoError, ValueError):
                logger.warning("NOMAD question with a bad seal from %s ignored", from_id)
                return False
            now = time.monotonic()
            if len(challenge) != 8 or now - self._last_answer.get(hit, -1e9) < ASK_MIN_INTERVAL:
                return False
            self._last_answer[hit] = now
            answer = seal(key, HERE, hit, pack_network(self._state["seq"], challenge, self._state["network"]))
        if self.send_mesh:
            self.send_mesh(from_id, answer)
        logger.info("Told a paired NOMAD where Atlas is, over the mesh")
        return True
