"""NOMAD handheld link (nomad_link.py): who gets a network, when, and that the mesh answer can't be forged or replayed."""
import base64
import json
import os
import stat
import threading
import time

import pytest

import nomad_link as nl

A, B = "a1" * 8, "b2" * 8


@pytest.fixture
def link(tmp_path):
    sent, active, owner = [], {A, B}, {A}
    lk = nl.NomadLink(str(tmp_path / "n.json"), lambda c: c in active, lambda c: c in owner, lambda n, d: sent.append((n, d)))
    lk.sent, lk.active = sent, active
    return lk


def ask(key, cid, challenge=b"12345678"):
    return nl.seal(base64.b64decode(key), nl.ASK, cid, challenge)


def test_poll_gets_the_network_before_the_switch(link):
    link.register(A)
    link.seen(A)
    got = {}

    def nomad():
        got.update(link.next_network(A, 0, timeout=5))
        link.ack(A, got["seq"])
    t = threading.Thread(target=nomad)
    t.start()
    time.sleep(0.1)
    t0 = time.monotonic()
    assert link.announce("Cabin WiFi", "hunter2hunter2", wait=4) == 1
    assert time.monotonic() - t0 < 1          # no needless wait once it has confirmed
    t.join()
    assert (got["ssid"], got["psk"]) == ("Cabin WiFi", "hunter2hunter2")


def test_an_absent_nomad_does_not_delay_the_switch(link):
    link.register(A)
    t0 = time.monotonic()
    assert link.announce("X", "password1") == 0
    assert time.monotonic() - t0 < 0.5


def test_a_member_needs_the_primary_users_permission(link):
    key = link.register(B)["key"]
    link.announce("X", "password1", wait=0)
    assert link.next_network(B, 0, timeout=0) is None
    assert not link.on_mesh("!b", ask(key, B))
    assert link.set_share(B, True)
    assert link.next_network(B, 0, timeout=0)["ssid"] == "X"


def test_mesh_answer_is_bound_to_the_question(link):
    key = link.register(A)["key"]
    link.announce("Home", "correct horse", ip="192.168.1.20", wait=0)
    assert link.on_mesh("!0000000a", ask(key, A, b"ABCDEFGH"))
    node, data = link.sent[0]
    assert node == "!0000000a" and len(data) <= 233
    plain = nl.unseal(base64.b64decode(key), data)
    assert plain[5:13] == b"ABCDEFGH" and b"correct horse" in plain and plain[13:17] == bytes([192, 168, 1, 20])
    assert b"correct horse" not in data


def test_forged_and_flooded_questions_are_ignored(link):
    key = link.register(A)["key"]
    link.announce("Home", "correct horse", wait=0)
    assert not link.on_mesh("!x", nl.seal(b"\0" * 32, nl.ASK, A, b"12345678"))
    assert not link.on_mesh("!x", b"NM1\x01")
    assert link.on_mesh("!x", ask(key, A))
    assert not link.on_mesh("!x", ask(key, A))        # airtime limit
    assert len(link.sent) == 1


def test_longest_network_fits_one_mesh_packet(link):
    key = link.register(A)["key"]
    link.announce("S" * 32, "P" * 63, ip="255.255.255.255", wait=0)
    link.on_mesh("!x", ask(key, A))
    assert len(link.sent[0][1]) <= 233


def test_removed_device_gets_nothing(link):
    key = link.register(A)["key"]
    link.announce("Home", "correct horse", wait=0)
    link.active.discard(A)
    assert link.next_network(A, 0, timeout=0) is None and not link.on_mesh("!x", ask(key, A))


def test_failed_switch_calls_the_handheld_back(link):
    link.register(A)
    link.announce("Old", "password1", wait=0)
    link.announce("New", "wrongpass", wait=0)
    link.rollback()
    assert link.next_network(A, 2, timeout=0)["ssid"] == "Old"


def test_state_is_private_survives_restart_and_clears(link):
    key = link.register(A)["key"]
    link.announce("Home", "correct horse", wait=0)
    assert stat.S_IMODE(os.stat(link.path).st_mode) == 0o600
    again = nl.NomadLink(link.path, lambda c: True, lambda c: True)
    assert again.register(A)["key"] == key and again.next_network(A, 0, timeout=0)["ssid"] == "Home"
    again.clear()
    assert not os.path.exists(link.path)


# ── through the real app: pair, register, follow a switch ────────────────
from test_pairing import BASE, ENV, PairingTestBase  # noqa: E402


class NomadApiTests(PairingTestBase):
    def test_pair_register_poll_ack(self):
        r = self.post("/api/pair/claim", json={"setup_code": self.setup_code, "name": "NOMAD", "kind": "nomad"})
        token = r.get_json()["token"]
        self.client = self.app.app.test_client()               # no cookie: NOMAD only sends the bearer token
        h = {"Authorization": "Bearer " + token}
        reg = self.post("/api/nomad/register", headers=h, json={"node_id": "!0000000a"}).get_json()
        self.assertTrue(reg["ok"] and reg["share_wifi"])       # first device = primary user
        self.app.nomad_links.announce("Cabin WiFi", "hunter2hunter2", wait=0)
        net = self.get(f"/api/nomad/next?after={reg['seq']}", headers=h).get_json()["network"]
        self.assertEqual((net["ssid"], net["psk"], net["kind"]), ("Cabin WiFi", "hunter2hunter2", 0))
        self.assertTrue(self.post("/api/nomad/ack", headers=h, json={"seq": net["seq"]}).get_json()["ok"])

    def test_the_primary_user_lets_a_nomad_follow(self):
        csrf = {"X-Atlas-CSRF": self.pair_browser()["csrf"]}    # first device = primary user
        client_id, token = self.app.pairing._issue("NOMAD", "nomad", "test")[:2]
        row = lambda: next(c for c in self.get("/api/pair/clients").get_json() if c["id"] == client_id)
        self.assertIsNone(row()["share_wifi"])                 # it has not connected yet
        nomad = self.app.app.test_client(use_cookies=False)
        h = {"Authorization": "Bearer " + token}
        nomad.post("/api/nomad/register", headers=h, json={}, base_url=BASE, environ_base=ENV)
        self.assertIs(row()["share_wifi"], False)
        for on in (True, False):
            r = self.client.put(f"/api/nomad/{client_id}/share", json={"share_wifi": on}, headers=csrf, base_url=BASE, environ_base=ENV)
            self.assertTrue(r.get_json()["ok"])
            self.assertIs(row()["share_wifi"], on)
        r = nomad.put(f"/api/nomad/{client_id}/share", headers=h, json={"share_wifi": True}, base_url=BASE, environ_base=ENV)
        self.assertEqual(r.status_code, 403)                   # never by itself

    def test_other_devices_cannot_read_networks(self):
        self.pair_browser()
        self.assertEqual(self.get("/api/nomad/next").status_code, 403)
        self.client = self.app.app.test_client()
        self.assertEqual(self.get("/api/nomad/next").status_code, 401)
