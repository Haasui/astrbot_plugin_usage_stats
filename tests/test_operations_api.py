"""Route-level checks with a local host stub; never open a real account or provider."""
import importlib
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_integration import host_modules

PKG = "astrbot_plugin_usage_stats"


class OperationsApiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        modules = host_modules()
        self.host = modules["astrbot.core"] = SimpleNamespace(DEMO_MODE=False)
        self.enterContext(patch.dict(sys.modules, modules))
        self.main = importlib.import_module(PKG + ".main")
        self.req = SimpleNamespace(username="admin", headers={}, cookies={}, query={})
        modules["astrbot.api.web"].request = self.req
        self.key = "not-a-real-dashboard-secret-unit-tests-only"
        self.ctx = SimpleNamespace(get_config=lambda: {"dashboard": {"username": "admin", "jwt_secret": self.key}},
                                   register_web_api=Mock(), get_all_providers=Mock(return_value=[]), llm_generate=AsyncMock())
        self.plugin = self.main.UsageStatsPlugin(self.ctx, {"save_every": 0})
        self.plugin._data_file = self.directory / "usage.json"
        self.plugin._register_view()
        self.routes = {path.rsplit("/", 1)[1]: (handler, methods) for path, handler, methods, _ in
                       (c.args for c in self.ctx.register_web_api.call_args_list)}

    def business_auth(self):
        self.enterContext(patch(PKG + ".dashboard_access.allow_dashboard_write",
                                side_effect=lambda context, req: req.username == "admin"))

    async def post(self, route, payload, size=2):
        handler, methods = self.routes[route]
        self.assertEqual(methods, ["POST"])
        self.req.body, self.req.json = AsyncMock(return_value=b"x" * size), AsyncMock(return_value=payload)
        return await handler()

    async def test_all_write_routes_refuse_before_body_or_side_effects(self):
        self.plugin._reset_all = Mock()
        for name, status in ((None, 401), ("api_key:test", 403), ("admin", 403)):
            self.req.username = name  # last case: older host supplies only a name, no login credential
            for route in ("changebook", "archive", "diagnostics", "reset", "settings", "price_sync", "prices"):
                with self.subTest(name=name, route=route):
                    self.assertEqual((await self.post(route, {"action": "run"}))["http_status"], status)
                    self.req.body.assert_not_awaited()
        self.plugin._reset_all.assert_not_called()
        self.ctx.llm_generate.assert_not_awaited()
        self.assertIsNone(self.plugin._diagnostic_service)
        self.assertEqual(list(self.directory.iterdir()), [])

    async def test_demo_and_page_credentials_refused_at_route(self):
        try:
            import jwt
        except ImportError:
            self.skipTest("run with host SDK PyJWT for signed route fixtures")
        # Positive control: identical host/schema and signing key, normal login only.
        self.req.headers["Authorization"] = "Bearer " + jwt.encode(
            {"username": "admin", "exp": int(time.time()) + 300}, self.key, algorithm="HS256")
        self.assertEqual((await self.post("archive", {"action": "list"}))["http_status"], 200)
        for demo, extra in ((True, {}), (False, {"token_type": "plugin_page_asset", "purpose": "page_session"})):
            self.host.DEMO_MODE = demo
            self.req.headers["Authorization"] = "Bearer " + jwt.encode(
                {"username": "admin", "exp": int(time.time()) + 300, **extra}, self.key, algorithm="HS256")
            for route in ("diagnostics", "changebook", "archive", "reset", "settings", "price_sync", "prices"):
                self.assertEqual((await self.post(route, {"action": "run"}))["http_status"], 403)
                self.req.body.assert_not_awaited()
        self.assertIsNone(self.plugin._diagnostic_service)
        self.ctx.llm_generate.assert_not_awaited()
        self.assertFalse(list(self.directory.iterdir()))

    async def test_reconciliation_is_separate_and_read_only(self):
        get, _ = self.routes["operations"]
        self.plugin._usage_analysis = AsyncMock()
        self.plugin._flush_event_history = Mock()
        self.req.query = {"view": "reconcile", "period": "date", "date": "not-a-day"}
        with patch(PKG + ".reconciliation.read_host_totals", new_callable=AsyncMock) as totals:
            self.req.username = None
            self.assertEqual((await get())["http_status"], 401)
            self.req.username = "admin"
            self.assertEqual((await get())["http_status"], 400)
            totals.assert_not_awaited()
            self.req.query["date"] = "2025-02-07"
            totals.return_value = {"available": True, "home_tokens": 1000}
            response = (await get())["data"]
            self.assertEqual(response["host"]["home_tokens"], 1000)
            self.assertFalse(response["plugin"]["available"])
            self.assertEqual(response["window"]["start"][:10], "2025-02-07")
            totals.assert_awaited_once()
        self.plugin._usage_analysis.assert_not_awaited()
        self.ctx.llm_generate.assert_not_awaited()
        self.plugin._flush_event_history.assert_not_called()
        self.assertEqual(list(self.directory.iterdir()), [])

    async def test_get_auth_and_window_before_either_source(self):
        get, methods = self.routes["operations"]
        self.assertEqual(methods, ["GET"])
        self.plugin._usage_analysis = AsyncMock()
        with patch(PKG + ".runtime_observer.read_runtime", new_callable=AsyncMock) as runtime:
            self.req.username = None
            self.assertEqual((await get())["http_status"], 401)
            self.req.username, self.req.query = "admin", {"days": "31"}
            self.assertEqual((await get())["http_status"], 400)
            runtime.assert_not_awaited()
            self.plugin._usage_analysis.assert_not_awaited()

    async def test_get_one_source_failure_keeps_other_source(self):
        get = self.routes["operations"][0]
        self.req.query = {"days": "30"}
        for broken, healthy in (("usage", "runtime"), ("runtime", "usage")):
            sources = {broken: AsyncMock(side_effect=RuntimeError("sensitive-internal")),
                       healthy: AsyncMock(return_value={"source": healthy})}
            self.plugin._usage_analysis = sources["usage"]
            with patch(PKG + ".runtime_observer.read_runtime", sources["runtime"]):
                result = await get()
            self.assertEqual(result["http_status"], 200)
            self.assertEqual(result["data"]["scope"]["days"], 30)
            self.assertEqual(result["data"][healthy], {"source": healthy})
            self.assertEqual(result["data"][broken]["reason"], "error")
            self.assertNotIn("sensitive-internal", str(result))
        self.ctx.llm_generate.assert_not_awaited()

    async def test_diagnostic_status_and_disabled_run_never_generate(self):
        self.business_auth()
        result = (await self.post("diagnostics", {"action": "status"}))["data"]
        self.assertTrue(result["ok"])
        self.assertFalse(result["model_enabled"])
        self.assertEqual(result["providers"], [])
        for payload in ({"action": "run", "confirmed": True}, {"action": "preview", "providers": ["local"]}):
            self.assertEqual((await self.post("diagnostics", payload))["http_status"], 403)
        self.ctx.llm_generate.assert_not_awaited()
        self.assertFalse(list(self.directory.iterdir()))

    async def test_confirmed_synthetic_run_excludes_only_experiment_from_production(self):
        self.business_auth()
        self.plugin.config["manual_diagnostics"] = True
        provider = SimpleNamespace(meta=lambda: SimpleNamespace(id="local"), provider_config={"id": "local"})
        self.ctx.get_all_providers.return_value = [provider]
        async def local_response(instance, **kwargs):
            return SimpleNamespace(role="assistant", completion_text="synthetic answer")
        wrapped = self.main.make_wrapper(self.plugin._record, capture_timing=True)(local_response, "text_chat")
        async def generate(**kwargs):
            return await wrapped(provider, **kwargs)
        self.ctx.llm_generate = AsyncMock(side_effect=generate)
        preview = (await self.post("diagnostics", {"action": "preview", "mode": "explain", "providers": ["local"]}))["data"]
        self.ctx.llm_generate.assert_not_awaited()
        result = (await self.post("diagnostics", {"action": "run", "confirmed": True, "token": preview["token"]}))["data"]
        self.assertEqual(result["answer"], "synthetic answer")
        self.ctx.llm_generate.assert_awaited_once()
        self.assertEqual(self.plugin._run_calls, 0)
        self.assertFalse(self.plugin._calls)
        await wrapped(provider)
        self.assertEqual(self.plugin._run_calls, 1)

    async def test_changebook_and_archive_validators_precede_storage(self):
        self.business_auth()
        for route, cap in (("changebook", 16384), ("archive", 2048)):
            self.assertEqual((await self.post(route, {"action": "list"}, cap+1))["http_status"], 413)
            self.req.json.assert_not_awaited()
            self.assertEqual((await self.post(route, []))["http_status"], 400)
            self.assertEqual((await self.post(route, {"action": "list"}))["http_status"], 200)
        for route, payload in (("archive", {"action": "save", "day": "9999-12-31"}),
                               ("archive", {"action": "clear", "confirm": False}),
                               ("changebook", {"action": "add_marker", "marker": {"category": "plugin", "label": "x"*49, "at": 1}})):
            self.assertEqual((await self.post(route, payload))["http_status"], 400)
        self.assertFalse(list(self.directory.iterdir()))
        marker = {"category": "plugin", "label": "example", "at": 86400}
        self.assertEqual((await self.post("changebook", {"action": "add_marker", "marker": marker}))["data"]["markers"][0]["label"], "example")

    async def test_protected_startup_and_shutdown_preserve_originals(self):
        path = self.directory / self.main.PLUGIN_NAME
        path.mkdir()
        daily, details = path / "usage.json", path / "events.db"
        for raw in (b'{"version":9999,"buckets":{}}', b"truncated"):
            daily.write_bytes(raw)
            details.write_bytes(b"detail-sentinel")
            with patch.dict(sys.modules, {"astrbot.core.utils.astrbot_path": SimpleNamespace(
                    get_astrbot_plugin_data_path=lambda: self.directory)}):
                await self.plugin.initialize()
            self.assertTrue(self.plugin._history_readonly)
            self.assertFalse(self.plugin._event_persistent)
            await self.plugin.terminate()
            self.assertEqual(daily.read_bytes(), raw)
            self.assertEqual(details.read_bytes(), b"detail-sentinel")


if __name__ == "__main__":
    unittest.main()
