"""Offline access integration; synthetic accounts and no device/model activity."""
import json
from pathlib import Path
import stat
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from occupancy_counter.ui.tablepulse import create_server
from occupancy_counter.ui.auth import WorkspaceAccess, SESSION_SECONDS, IDLE_SECONDS


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class WorkspaceAccessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="tablepulse-SYNTHETIC-access-")
        self.root = Path(self.temp.name)
        self.server = create_server(self.root, "127.0.0.1", 0)
        self.collect = patch.object(self.server.analytics, "start")
        self.collect.start()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.opener = build_opener(ProxyHandler({}), NoRedirect())
        self.cookie = ""

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.collect.stop()
        self.temp.cleanup()

    def request(self, path, payload=None, *, cookie=None, headers=None):
        body = json.dumps(payload).encode() if payload is not None else None
        h = {"Content-Type": "application/json", "Cookie": self.cookie if cookie is None else cookie, **(headers or {})}
        try:
            response = self.opener.open(Request(self.base + path, data=body, headers=h), timeout=10)
        except HTTPError as error:
            response = error
        with response:
            raw = response.read()
            data = json.loads(raw) if response.headers.get_content_type() == "application/json" else raw.decode()
            return response.status, data, response.headers

    def setup_account(self):
        status, result, headers = self.request("/api/auth/setup", {
            "username": "demo-operator", "password": "synthetic-long-password", "password_confirm": "synthetic-long-password"})
        self.assertEqual(status, 200, result)
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]
        return headers

    def test_public_pages_and_no_account_side_effect(self):
        self.assertEqual(self.request("/")[0], 303)
        self.assertEqual(self.request("/")[2]["Location"], "/login")
        for path in ["/login", "/about", "/static/pages.css", "/static/access.js"]:
            self.assertEqual(self.request(path)[0], 200)
        status = self.request("/api/auth/session")[1]
        self.assertEqual(status, {"configured": False, "authenticated": False})
        self.assertFalse(self.server.access.path.exists())
        self.assertEqual(self.server.RequestHandlerClass.engine.snapshot()["frame_index"], 0)

    def test_every_data_and_control_endpoint_requires_login(self):
        for path in ["/api/models", "/api/status", "/api/stream", "/api/camera-snapshot", "/api/sensors", "/api/analytics", "/api/forecast-history", "/api/forecast-history/export"]:
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 401)
                self.assertTrue(self.request(path)[1]["login_required"])
        for path in ["/api/start", "/api/stop", "/api/frame", "/api/ignore-regions", "/api/doorways", "/api/sensor-mode"]:
            with self.subTest(path=path):
                self.assertEqual(self.request(path, {})[0], 401)

    def test_setup_hash_permissions_and_no_overwrite(self):
        headers = self.setup_account()
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])
        stored = self.server.access.path.read_text()
        self.assertNotIn("synthetic-long-password", stored)
        self.assertEqual(stat.S_IMODE(self.server.access.path.stat().st_mode), 0o600)
        self.assertEqual(self.request("/api/auth/session")[1]["username"], "demo-operator")
        self.assertEqual(self.request("/")[0], 200)
        self.assertEqual(self.request("/login")[0], 303)
        self.assertEqual(self.request("/api/status")[1]["status"], "idle")
        self.assertEqual(self.request("/api/auth/setup", {"username":"new", "password":"replacement-password", "password_confirm":"replacement-password"})[0], 409)
        self.assertEqual(self.server.access.path.read_text(), stored)

    def test_logout_revokes_cookie_and_login_issues_new_session(self):
        self.setup_account()
        old_cookie = self.cookie
        result = self.request("/api/auth/logout", {})
        self.assertEqual(result[0], 200)
        self.assertIn("Max-Age=0", result[2]["Set-Cookie"])
        self.assertEqual(self.request("/api/status", cookie=old_cookie)[0], 401)
        self.assertEqual(self.request("/api/auth/login", {"username":"demo-operator", "password":"wrong"})[0], 401)
        result = self.request("/api/auth/login", {"username":"DEMO-OPERATOR", "password":"synthetic-long-password"})
        self.assertEqual(result[0], 200)
        new_cookie = result[2]["Set-Cookie"].split(";",1)[0]
        self.assertNotEqual(old_cookie, new_cookie)
        self.assertEqual(self.request("/api/status", cookie=new_cookie)[0], 200)
        self.assertEqual(self.request("/api/status", cookie="tablepulse_session_"+str(self.server.server_port)+"=forged")[0], 401)

    def test_account_survives_restart_but_sessions_do_not(self):
        self.setup_account()
        access = WorkspaceAccess(self.root)
        token = self.cookie.split("=",1)[1]
        self.assertEqual(access.status(token), {"configured": True, "authenticated": False})
        self.assertTrue(access.session(access.login("demo-operator", "synthetic-long-password")))

    def test_requested_manager_default_is_hashed_persistent_and_never_overwrites(self):
        access = self.server.access
        with self.assertRaises(ValueError):
            access.create_account("manager", "manager")
        access.create_default_manager_account()
        original = access.path.read_bytes()
        stored = json.loads(original)
        self.assertNotEqual(stored['password_hash'], 'manager')
        self.assertEqual(stat.S_IMODE(access.path.stat().st_mode), 0o600)
        restarted = WorkspaceAccess(self.root)
        self.assertEqual(restarted.session(restarted.login('manager', 'manager'))['username'], 'manager')
        with self.assertRaises(ValueError):
            restarted.login('manager', 'wrong-password')
        with self.assertRaises(ValueError):
            restarted.create_default_manager_account()
        self.assertEqual(access.path.read_bytes(), original)

    def test_public_branding_uses_occupai(self):
        for path in ['/login', '/about']:
            status, body, _ = self.request(path)
            self.assertEqual(status, 200)
            self.assertIn('OccupAI', body)
            self.assertNotIn('TablePulse', body)

    def test_expiry_is_enforced_on_the_server(self):
        self.setup_account()
        token = self.cookie.split("=",1)[1]
        session = next(iter(self.server.access.sessions.values()))
        now = time.monotonic()
        session["created"] = now - SESSION_SECONDS - 1
        session["last_seen"] = now
        self.assertEqual(self.request("/api/status")[0], 401)
        token = self.server.access._issue("fixture")
        session = next(iter(self.server.access.sessions.values()))
        session["last_seen"] = now - IDLE_SECONDS - 1
        self.assertIsNone(self.server.access.session(token))

    def test_validation_throttling_and_cross_origin_rejection(self):
        for path in ["/api/auth/login", "/api/auth/setup", "/api/auth/logout"]:
            self.assertEqual(self.request(path, {}, headers={"Origin":"https://foreign.invalid"})[0], 403)
            self.assertEqual(self.request(path, {}, headers={"Sec-Fetch-Site":"cross-site"})[0], 403)
        self.assertEqual(self.request("/api/auth/setup", {"password":"a", "password_confirm":"b"})[0], 400)
        for _ in range(10):
            self.assertEqual(self.request("/api/auth/setup", {"username":"a", "password":"x", "password_confirm":"x"})[0], 400)
        self.assertEqual(self.request("/api/auth/setup", {"username":"a", "password":"x", "password_confirm":"x"})[0], 429)
        self.assertFalse(self.server.access.path.exists())
        with patch("occupancy_counter.ui.auth.time.monotonic", return_value=time.monotonic()+901):
            self.assertEqual(self.request("/api/auth/setup", {"username":"a", "password":"x", "password_confirm":"x"})[0], 400)

    def test_corrupt_account_fails_closed(self):
        self.server.access.path.parent.mkdir(parents=True)
        self.server.access.path.write_text('{"scheme":"invalid"}')
        self.assertEqual(self.request("/api/auth/session")[0], 503)
        self.assertEqual(self.request("/api/auth/login", {"username":"demo", "password":"synthetic-long-password"})[0], 503)
        self.assertEqual(self.request("/api/auth/setup", {"username":"demo", "password":"synthetic-long-password", "password_confirm":"synthetic-long-password"})[0], 503)
        self.assertEqual(self.request("/api/status")[0], 401)

    def test_login_page_and_credentials_are_loopback_only(self):
        with patch("occupancy_counter.ui.tablepulse.ipaddress.ip_address", return_value=SimpleNamespace(is_loopback=False)):
            self.assertEqual(self.request("/login")[0], 403)
            self.assertEqual(self.request("/api/auth/session")[0], 403)
            self.assertEqual(self.request("/api/auth/login", {"username":"demo", "password":"synthetic-password"})[0], 403)
            self.assertEqual(self.request("/about")[0], 200)


if __name__ == "__main__":
    unittest.main()
