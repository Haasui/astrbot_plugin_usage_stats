"""Dashboard write eligibility, using synthetic login records only."""
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

try:
    import jwt
except ImportError:
    jwt = None

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from astrbot_plugin_usage_stats.dashboard_access import allow_dashboard_write


class DashboardAccessTests(unittest.TestCase):
    def setUp(self):
        self.host = SimpleNamespace(DEMO_MODE=False)
        self.enterContext(patch.dict(sys.modules, {"astrbot.core": self.host}))
        self.key = "synthetic-local-test-secret-not-for-use"
        self.settings = {"dashboard": {"username": "operator", "jwt_secret": self.key}}
        self.ctx = SimpleNamespace(get_config=lambda: self.settings)
        self.req = SimpleNamespace(username="operator", headers={}, cookies={}, query={})

    def token(self, key=None, **changes):
        if jwt is None:
            self.skipTest("host PyJWT unavailable in standalone Python")
        claims = {"username": "operator", "exp": int(time.time()) + 180, **changes}
        return jwt.encode(claims, key or self.key, algorithm="HS256")

    def allowed(self):
        return allow_dashboard_write(self.ctx, self.req)

    def test_bridge_login_and_desktop_cookie(self):
        self.req.headers["Authorization"] = "Bearer " + self.token()
        self.assertTrue(self.allowed())
        self.req.headers.clear()
        self.req.cookies["astrbot_dashboard_jwt"] = self.token(auth_source="desktop")
        self.assertTrue(self.allowed())

    def test_header_precedes_cookie_without_retry(self):
        self.req.cookies["astrbot_dashboard_jwt"] = self.token()
        self.req.headers["Authorization"] = "Bearer invalid"
        self.assertFalse(self.allowed())

    def test_credential_contract(self):
        for kwargs in ({"exp": 1}, {"username": "different"}, {"auth_source": "unknown"},
                       {"purpose": "page_session"}, {"token_type": "plugin_page_asset"},
                       {"key": "different-synthetic-local-test-secret"}):
            with self.subTest(fields=list(kwargs)):
                self.req.headers["Authorization"] = "Bearer " + self.token(**kwargs)
                self.assertFalse(self.allowed())

    def test_rejects_keys_with_cookie(self):
        self.req.cookies["astrbot_dashboard_jwt"] = self.token()
        for headers, query in (({"Authorization": "ApiKey example"}, {}),
                               ({"X-API-Key": "example"}, {}), ({}, {"api_key": "example"}), ({}, {"key": "example"})):
            self.req.headers, self.req.query = headers, query
            self.assertFalse(self.allowed())

    def test_authentication_and_account_required(self):
        self.req.headers["Authorization"] = "Bearer " + self.token()
        for username in (None, "api_key:example", "other"):
            self.req.username = username
            self.assertFalse(self.allowed())
        self.req.username = "operator"
        self.host.DEMO_MODE = True
        self.assertFalse(self.allowed())
        self.host.DEMO_MODE = False
        del self.settings["dashboard"]["jwt_secret"]
        self.assertFalse(self.allowed())

    def test_missing_host_capabilities_deny(self):
        self.assertFalse(allow_dashboard_write(object(), object()))
        with patch.dict(sys.modules, {"jwt": None}):
            self.assertFalse(self.allowed())


if __name__ == "__main__":
    unittest.main()
