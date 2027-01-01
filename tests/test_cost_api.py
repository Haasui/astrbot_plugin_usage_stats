"""Exercise 1.2 assembly with an in-memory ledger, synthetic messages and no network."""
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
import importlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_integration import host_modules
from test_web_settings import AsyncHostConfig

PKG = "astrbot_plugin_usage_stats"
TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 4, 5, 12, tzinfo=TZ).timestamp()


class Message:
    event_kind = "message"
    _execution_active = True
    unified_msg_origin = "do-not-expose-session"


class CostAPITests(unittest.IsolatedAsyncioTestCase):
    def stub(self, name, obj):
        # Reverting a snapshot of all sys.modules also evicts SQLAlchemy’s lazy compiler.
        if name in sys.modules:
            self.addCleanup(sys.modules.__setitem__, name, sys.modules[name])
        else:
            self.addCleanup(sys.modules.pop, name, None)
        sys.modules[name] = obj

    def setUp(self):
        modules = host_modules()
        self.request = modules["astrbot.api.web"].request = NS(username="admin", query={})
        self.current = ContextVar("mock_message", default=None)
        modules["astrbot.core.platform.astr_message_event"] = NS(current_message_event=self.current)
        for name, module in modules.items():
            self.stub(name, module)
        if PKG + ".main" not in sys.modules:
            self.addCleanup(sys.modules.pop, PKG + ".main", None)
        self.main = importlib.import_module(PKG + ".main")
        self.cfg = AsyncHostConfig({"detail_history": True, "enabled": True, "save_every": 0})
        self.ctx = NS(register_web_api=Mock(), get_all_providers=Mock(return_value=[]))
        self.plugin = self.main.UsageStatsPlugin(self.ctx, self.cfg)
        self.db = self.plugin._events = importlib.import_module(PKG + ".event_store").EventStore()
        self.addCleanup(self.db.close)
        self.plugin._event_persistent = True
        self.plugin._register_view()
        self.routes = {c.args[0].split("/")[-1]: c.args[1:3] for c in self.ctx.register_web_api.call_args_list}
        self.clock = NOW
        self.enterContext(patch.object(self.main, "time", NS(time=lambda: self.clock)))
        self.db.save_prices([dict(model="m", input=2, output=4, cache_read=1, cache_write=3)])

    def authorize(self):
        self.enterContext(patch(PKG + ".dashboard_access.allow_dashboard_write", return_value=True))

    async def get(self, view, **params):
        handler, methods = self.routes["insights"]
        self.assertEqual(methods, ["GET"])
        self.request.query = {"view": view, "days": "1", **params}
        return await handler()

    async def post(self, route, body):
        handler, methods = self.routes[route]
        self.assertEqual(methods, ["POST"])
        self.request.body = AsyncMock(return_value=json.dumps(body).encode())
        self.request.json = AsyncMock(return_value=body)
        return await handler()

    def record(self, provider="a", role="assistant", seconds=1):
        self.clock = NOW - seconds
        try:
            source = NS(provider_config={"id": provider}, get_model=lambda: "m")
            response = NS(role=role, usage=NS(input_other=800, input_cached=160, output=40),
                          raw_completion=NS(usage={"cache_write_tokens": 20}))
            self.plugin._record(source, "text_chat", response, {"prompt": "do-not-expose-text"}, 1000)
        finally:
            self.clock = NOW

    async def test_registered_views_correlate_but_do_not_expose_or_reallocate(self):
        self.current.set(Message())
        self.record(seconds=6)
        self.record(provider="b", role="err", seconds=4)
        self.current.set(Message())
        self.record(seconds=3)
        self.current.set(None)
        self.record()
        result = (await self.get("tasks"))["data"]["report"]
        self.assertEqual((result["total"], result["linked_calls"], result["unlinked_calls"]), (2, 3, 1))
        self.assertIsNone(result["detail"])
        with patch.object(self.db, "_snapshot", wraps=self.db._snapshot) as snapshot:
            first = (await self.get("tasks", select_first="1"))["data"]["report"]
        snapshot.assert_called_once()
        self.assertEqual(first["items"], result["items"])
        self.assertEqual(first["detail"]["task_key"], result["items"][0]["task_key"])
        self.assertNotIn("do-not-expose", json.dumps(first))
        key = result["items"][-1]["task_key"]
        detail = (await self.get("tasks", task_key=key))["data"]["report"]["detail"]
        self.assertEqual([r["provider"] for r in detail["items"]], ["a", "b"])
        self.assertEqual((detail["tokens"], detail["failed"], detail["priced_calls"]), (2000, 1, 2))
        self.assertAlmostEqual(detail["estimated_cost"], 0.00388)
        self.assertNotIn("do-not-expose", json.dumps(detail))
        groups = (await self.get("routes"))["data"]["report"]
        self.assertTrue(groups["comparable"])
        self.assertEqual(groups["rows"][0]["tps"], 40)
        cache = (await self.get("cache"))["data"]["report"]
        self.assertAlmostEqual(cache["rows"][0]["net_savings"], 0.00042)
        anomalies = (await self.get("anomalies"))["data"]["report"]
        self.assertEqual(anomalies["failures"][0]["tokens"], 1000)
        self.assertFalse(anomalies["upstream"]["available"])
        self.assertEqual((await self.get("tasks", task_key="untrusted"))["http_status"], 400)
        self.assertEqual((await self.get("budget"))["data"]["report"]["month"]["calls"], 4)

    async def test_budget_save_revision_rollback_banner_and_deduplicated_log(self):
        self.authorize()
        self.record()
        data = (await self.get("budget"))["data"]
        limits = {"monthly_budget_usd": 2, "daily_budget_usd": 0.001, "budget_warn_percent": 80}
        body = {"budget": limits, "revision": data["revision"]}
        self.assertEqual((await self.post("settings", {"budget": limits}))["http_status"], 400)
        self.assertEqual((await self.post("settings", {**body, "settings": {}}))["http_status"], 400)
        self.assertEqual((await self.post("settings", {**body, "budget": {**limits, "balance_monitor": True}}))["http_status"], 400)
        with patch.object(self.plugin, "_apply_settings_runtime", new_callable=AsyncMock) as apply:
            saved = (await self.post("settings", body))["data"]
            apply.assert_not_awaited()
        self.assertTrue(self.cfg["enabled"])
        self.assertEqual(self.cfg.saved["daily_budget_usd"], limits["daily_budget_usd"])
        self.assertEqual((await self.post("settings", body))["http_status"], 409)
        self.cfg.commit = False
        change = {"budget": {**limits, "daily_budget_usd": 0}, "revision": saved["revision"]}
        self.assertEqual((await self.post("settings", change))["http_status"], 503)
        self.assertEqual(self.cfg["daily_budget_usd"], 0.001)
        self.request.query = {"view": "dashboard", "days": "1", "model": "no-match"}
        dashboard = (await self.plugin.api_stats())["data"]
        self.assertIn("今日已达预算", dashboard["budget_alerts"][0])
        with patch.object(self.main.logger, "warning") as warn:
            await self.plugin._budget_alerts(log=True)
            await self.plugin._budget_alerts(log=True)
            warn.assert_called_once()

    async def test_denials_and_snapshot_do_not_query_balances(self):
        self.request.username = None
        self.assertEqual((await self.get("tasks"))["http_status"], 401)
        self.assertEqual((await self.post("balance", {}))["http_status"], 401)
        self.request.username = "admin"
        # A bare host username does not authorize balance snapshots or budget writes.
        self.assertEqual((await self.post("balance", {"action": "snapshot"}))["http_status"], 403)
        self.assertEqual((await self.post("settings", {"budget": {}}))["http_status"], 403)
        self.authorize()
        request = {"action":"refresh", "provider_id":"one"}
        self.assertEqual((await self.post("balance", request))["http_status"], 403)
        self.assertFalse((await self.post("balance", {"action":"snapshot"}))["data"]["enabled"])
        self.ctx.get_all_providers.assert_not_called()
        self.plugin.config["balance_monitor"] = True
        monitor = self.plugin._balance_monitor = NS(snapshot=AsyncMock(return_value={"providers":[]}),
                                                    refresh=AsyncMock(return_value={"ok":True}))
        await self.post("balance", {"action":"snapshot"})
        self.assertEqual((await self.post("balance", {**request, "url":"https://invalid.example"}))["http_status"], 400)
        monitor.refresh.assert_not_awaited()
        self.assertTrue((await self.post("balance", request))["data"]["ok"])
        monitor.refresh.assert_awaited_once_with("one")

    async def test_equal_elapsed_baseline_and_midnight(self):
        self.record(seconds=86401)  # yesterday, one second before noon
        self.record(seconds=86399)  # yesterday after the cutoff
        self.record(seconds=86400)  # upper bound is excluded
        self.record(seconds=2)
        self.record(seconds=1)
        d = (await self.get("anomalies"))["data"]["report"]
        self.assertEqual((d["previous_detail_calls"], d["detail_calls"]), (1, 2))
        self.assertEqual(len(d["spikes"]), 1)
        self.clock = datetime(2026, 5, 1, tzinfo=TZ).timestamp()
        self.assertEqual((await self.get("tasks"))["data"]["report"]["total"], 0)
        self.assertIsNone((await self.get("budget"))["data"]["report"]["day"]["spent"])

    async def test_host_failures_stay_separate_readonly_and_bounded(self):
        try:
            import sqlalchemy as sa
        except ImportError:
            self.skipTest("optional host dependency sqlalchemy")
        engine = sa.create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        meta = sa.MetaData()
        table = sa.Table("chat_request_stats", meta, sa.Column("created_at", sa.DateTime),
                         *(sa.Column(k, sa.String) for k in ("status", "plugin_id", "provider_id", "provider_model", "umo")),
                         *(sa.Column(k, sa.Integer) for k in ("token_input_other", "token_input_cached", "token_output")),
                         sa.Column("duration", sa.Float), sa.Column("time_to_first_token", sa.Float))
        meta.create_all(engine)
        start = datetime(2026, 4, 4, 16)  # 00:00 at UTC+8
        def attempt(status="aborted", plugin="x", tokens=800, stamp=start):
            return dict(status=status, provider_id="a", provider_model="m", created_at=stamp, plugin_id=plugin,
                        token_input_other=tokens, token_input_cached=160, token_output=40, umo="sensitive")
        with engine.begin() as conn:
            conn.execute(table.insert(), [attempt(), attempt("error", tokens=None), attempt("completed"),
                attempt(plugin="haasui/astrbot_plugin_usage_stats"), attempt(stamp=start-timedelta(microseconds=1)),
                attempt(stamp=start+timedelta(hours=12))])
            conn.exec_driver_sql("PRAGMA query_only = ON")
            async def execute(query):
                self.assertNotIn("umo", str(query))
                return conn.execute(query)
            @asynccontextmanager
            async def session():
                yield NS(execute=execute)
            self.ctx.get_db = lambda: NS(inited=True, get_db=session)
            self.stub("astrbot.core.db.po", NS(ChatRequestStat=table.c))
            result = (await self.get("anomalies"))["data"]["report"]
            upstream = result["upstream"]
            self.assertTrue(upstream["available"], upstream)
            self.assertEqual((upstream["attempts"], upstream["usage_calls"], upstream["priced_calls"]), (2, 1, 1))
            self.assertEqual(upstream["rows"][0]["tokens"], 1000)
            self.assertAlmostEqual(upstream["rows"][0]["estimated_cost"], 0.00192)
            self.assertEqual(result["failed_calls"], 0)
            self.assertNotIn("sensitive",json.dumps(result))
            with patch(PKG+".usage_analytics.ROW_LIMIT", 1):
                limited = (await self.get("anomalies"))["data"]["report"]["upstream"]
                self.assertEqual(limited["reason"], "row_limit")
