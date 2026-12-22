"""The view session behind Atlas's page on a NOMAD handheld: who gets one, what it may do, and when it ends.
The service itself (nomad_view.py) is tested with a real browser and nginx in NOMAD's repository, sim/test_view.py."""
import json
import os
import re
import time
import unittest
from unittest import mock

import pairing
from test_pairing import BASE, ENV, PairingTestBase

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ViewSessionTests(PairingTestBase):
    def setUp(self):
        super().setUp()
        self.nomad_first = pairing._issue("NOMAD", "nomad", "test")       # paired first: the primary user
        self.phone = pairing._issue("Phone", "android", "test")
        self.call = self.app.app.test_client(use_cookies=False)

    def ask(self, method, path, token, **kw):
        return self.call.open(path, method=method, base_url=BASE, environ_base=ENV,
                              headers={"Authorization": f"Bearer {token}"}, **kw)

    def open(self):
        r = self.ask("GET", "/api/nomad/view/open", self.nomad_first[1])
        self.assertEqual(r.status_code, 204)
        self.assertEqual(r.headers["X-Atlas-View-Client"], self.nomad_first[0])
        return r.headers["X-Atlas-View"]

    def test_only_a_nomad_gets_one(self):
        self.assertEqual(self.call.get("/api/nomad/view/open", base_url=BASE, environ_base=ENV).status_code, 401)
        self.assertEqual(self.ask("GET", "/api/nomad/view/open", self.phone[1]).status_code, 403)
        view = self.open()
        self.assertNotEqual(view, self.nomad_first[1])
        self.assertEqual(self.open(), view)                               # coming back quickly keeps the page
        for path in ("/api/nomad/view/open", "/api/nomad/next"):         # a view can't make views, or read Wi-Fi passwords
            self.assertEqual(self.ask("GET", path, view).status_code, 403)
        self.assertEqual(self.ask("GET", "/api/nomad/view/wait", self.phone[1]).status_code, 403)

    def test_it_is_that_nomad_but_never_the_primary_user(self):
        view = self.open()
        c = self.app.app.test_client()
        c.set_cookie(pairing.COOKIE, view, domain="192.168.1.20", secure=True)
        status = c.get("/api/pair/status", base_url=BASE, environ_base=ENV).get_json()
        self.assertEqual((status["client"]["id"], status["client"]["role"]), (self.nomad_first[0], "member"))
        self.assertTrue(status["csrf"])
        phone = f"/api/pair/clients/{self.phone[0]}"
        self.assertEqual(self.ask("DELETE", phone, view).status_code, 403)
        self.assertEqual(self.ask("POST", phone + "/primary", view, json={}).status_code, 403)
        self.assertEqual(self.ask("DELETE", f"/api/pair/clients/{self.nomad_first[0]}", view).status_code, 409)
        self.assertEqual(self.ask("GET", "/api/nodes", view).status_code, 200)

    def test_removing_the_nomad_ends_it_at_once(self):
        view = self.open()
        self.assertEqual(self.ask("GET", "/api/nodes", view).status_code, 200)
        started = time.monotonic()
        with mock.patch.object(self.app.atlas_blocking, "sleep", lambda _s: pairing.revoke(self.nomad_first[0])):
            self.assertEqual(self.ask("GET", "/api/nomad/view/wait", view).status_code, 410)
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(self.ask("GET", "/api/nodes", view).status_code, 401)
        self.assertEqual(self.ask("GET", "/api/nomad/view/open", self.nomad_first[1]).status_code, 401)

    def test_it_ends_when_nobody_keeps_it(self):
        view = self.open()
        later = time.monotonic() + pairing.VIEW_TTL + 1
        with mock.patch.object(pairing.time, "monotonic", lambda: later):
            self.assertIsNone(pairing.lookup(view))
        view = self.open()
        pairing.revoke_all()
        self.assertIsNone(pairing.lookup(view))


class ViewServiceFiles(unittest.TestCase):
    def read(self, *path):
        with open(os.path.join(REPO, *path), encoding="utf-8") as f:
            return f.read()

    def test_nginx_never_passes_on_nomads_token(self):
        conf = self.read("system", "nginx", "atlas.conf")
        block = re.search(r"location = /nomad-view \{(.*?)\n    \}", conf, re.S).group(1)
        self.assertIn('proxy_set_header Authorization       "";', block)
        self.assertIn('proxy_set_header Cookie              "";', block)
        self.assertIn("auth_request     /api/nomad/view/open;", block)
        self.assertRegex(conf, r"location = /api/nomad/view/open \{\s+internal;")

    def test_the_service_is_confined(self):
        unit = self.read("system", "systemd", "atlas-nomad-view.service")
        for line in ("DynamicUser=yes", "IPAddressDeny=any", "IPAddressAllow=localhost", "MemoryMax=1500M",
                     "NoNewPrivileges=yes", "CapabilityBoundingSet="):
            self.assertIn(line + "\n", unit)
        users = json.loads(self.read("system", "firewall", "policy.json"))["app_port_users"]
        self.assertEqual(users, ["root", "www-data", "atlas"])           # not the browser

    def test_the_browser_fits_playwright(self):
        stage = self.read("tools", "install", "stages", "35-nomad-view.sh")
        version = re.search(r"^playwright==(\S+)$", self.read("requirements.txt"), re.M).group(1)
        self.assertIn(f"playwright=={version} (requirements.txt)", stage)
        self.assertRegex(self.read("requirements.lock"), rf"(?m)^playwright=={re.escape(version)} --hash=sha256:")


if __name__ == "__main__":
    unittest.main()
