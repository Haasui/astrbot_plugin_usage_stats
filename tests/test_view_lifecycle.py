"""A Web API route may outlive the plugin instance that registered it."""
import asyncio
import importlib
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_integration import host_modules


class Dashboard:
    """AstrBot 4.30 registers by path/method pair and selects the first match."""

    def __init__(self):
        self.registered_web_apis = []

    def register_web_api(self, path, handler, methods, description):
        entry = path, handler, methods, description
        for i, row in enumerate(self.registered_web_apis):
            if row[0] == path and row[2] == methods:
                self.registered_web_apis[i] = entry
                return
        self.registered_web_apis.append(entry)

    def lookup(self, name):
        return next((handler for path, handler, _, _ in self.registered_web_apis
                     if path == "/astrbot_plugin_usage_stats/" + name), None)


class WebLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        path = self.enterContext(tempfile.TemporaryDirectory())
        modules = host_modules()
        modules["astrbot.core.utils.astrbot_path"] = SimpleNamespace(get_astrbot_plugin_data_path=lambda: path)
        self.web = modules["astrbot.api.web"]
        self.web.request = SimpleNamespace(username="admin", query={"view":"dashboard", "days":"30"})
        self.enterContext(patch.dict(sys.modules, modules))
        self.mod = importlib.import_module("astrbot_plugin_usage_stats.main")
        self.ctx = Dashboard()

    async def start(self):
        owner = self.mod.UsageStatsPlugin(self.ctx, {})
        await owner.initialize()
        self.assertTrue(owner._event_persistent)
        self.addAsyncCleanup(owner.terminate)
        return owner

    async def test_shutdown_detaches_only_owned_routes_and_rejects_captured_callbacks(self):
        self.ctx.register_web_api("/other/stats", self.start, ["GET"], "other")
        routes = self.ctx.registered_web_apis
        instance = await self.start()
        old = self.ctx.lookup("stats")
        captured = self.ctx.lookup("reset")
        self.assertEqual((await old())["http_status"], 200)
        await instance.terminate()
        self.assertIs(routes, self.ctx.registered_web_apis)
        self.assertEqual([r[0] for r in routes], ["/other/stats"])
        self.assertIsNone(instance._events)
        with patch.object(instance, "_reset_all") as reset:
            for handler in (old, captured):
                response = await handler()
                self.assertEqual(response["http_status"], 503)
                self.assertIn("重新", response["error"])
            reset.assert_not_called()
        self.assertIsNone(instance._events)

    async def test_reload_preserves_rows_and_never_unbinds_new_owner(self):
        instance = await self.start()
        call = self.mod.Call(plugin="demo", provider_id="p", model="m", timestamp=self.mod.time.time() - 5,
                             usage=self.mod.Usage(100, 10, 5, 1, usage_reported=1), result="success")
        instance._calls.append(call)
        instance._event_queue.append(call)
        await instance.terminate()
        other = await self.start()
        await instance.terminate()
        self.assertEqual(len(self.ctx.registered_web_apis), 12)
        response = await self.ctx.lookup("stats")()
        self.assertEqual(response["data"]["overview"]["tokens"], 115)
        self.assertEqual(response["data"]["events"]["total"], 1)
        self.web.request.query = {"view":"tasks", "days":"30"}
        self.assertEqual((await self.ctx.lookup("insights")())["data"]["report"]["unlinked_calls"], 1)
        await other.terminate()
        self.assertEqual(self.ctx.registered_web_apis, [])

    async def test_late_shutdown_cannot_remove_already_replaced_handler(self):
        first = await self.start()
        second = await self.start()
        await first.terminate()
        self.assertIs(self.ctx.lookup("stats").__self__, second)
        self.assertEqual((await self.ctx.lookup("stats")())["http_status"], 200)

    async def test_shutdown_waits_for_accepted_query_before_closing(self):
        instance = await self.start()
        entered, resume = asyncio.Event(), asyncio.Event()
        original = asyncio.to_thread

        async def delayed(fn, *args, **kwargs):
            entered.set()
            await resume.wait()
            return await original(fn, *args, **kwargs)

        with patch.object(self.mod.asyncio, "to_thread", delayed):
            request = asyncio.create_task(self.ctx.lookup("stats")())
            await asyncio.wait_for(entered.wait(), 2)
            stop = asyncio.create_task(instance.terminate())
            await asyncio.sleep(0)  # The reload starts while the worker has not entered SQLite yet.
            pending = not stop.done()
            resume.set()
            result = await request
            await asyncio.wait_for(stop, 2)
            self.assertTrue(pending)
            self.assertEqual(result["http_status"], 200)
            self.assertIsNone(instance._events)
