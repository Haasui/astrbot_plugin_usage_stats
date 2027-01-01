"""Dashboard projections on synthetic calls and a single in-memory ledger."""
import importlib
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_integration import host_modules
from astrbot_plugin_usage_stats import event_store
from astrbot_plugin_usage_stats.stats import Call, Usage, fold_by_day_model

TZ = timezone(timedelta(hours=8))
DAY = datetime(2026, 4, 5, tzinfo=TZ).timestamp()
NOW = DAY + 4 * 3600


def sample(model="paid", *, plugin="a", provider="p", at=DAY + 10, units=1, task=None):
    usage = Usage(input_other=units * 1_000_000, usage_reported=1) if units is not None else Usage()
    return Call(plugin, provider, model, at, usage, task_key=task, task_kind="text")


def totals(cell):
    return cell["calls"], cell["priced_calls"], cell["estimated_cost"]


class OverviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = event_store.EventStore()
        self.addCleanup(self.store.close)
        self.store.save_prices([{"model": "paid", "input": 1}, {"model": "free", "input": 0}])

    def test_costs_and_coverage_distinguish_unpriced_free_and_empty(self):
        calls = [sample(), sample("unknown"), sample("free", at=DAY + 1800),
                 sample("unknown", plugin="b", provider="q", at=DAY + 3600),
                 sample(units=None, at=DAY + 5400)]
        for call in calls:
            self.store.append(call)
        with patch.object(event_store, "_cost", wraps=event_store._cost) as price:
            data = self.store.dashboard({"days": "1"}, fold_by_day_model(calls), NOW)
        self.assertEqual(price.call_count, len(calls))
        self.assertEqual(totals(data["overview"]), (5, 2, 1))
        points = data["timeline"]
        self.assertEqual([totals(point) for point in points[:5]],
                         [(2, 1, 1), (1, 1, 0), (1, 0, None), (1, 0, None), (0, 0, 0)])
        self.assertIsNone(points[3]["tokens"])
        self.assertEqual(points[4]["tokens"], 0)
        self.assertEqual(totals(points[0]["plugins"][0]), (2, 1, 1))
        self.assertEqual({r["key"]: totals(r) for r in points[0]["models"]},
                         {"paid": (1, 1, 1), "unknown": (1, 0, None)})
        for group in ("plugins", "models"):
            self.assertEqual(totals(points[1][group][0]), (1, 1, 0))
            self.assertEqual(totals(points[2][group][0]), (1, 0, None))
        groups = {k: {r["key"]: totals(r) for r in rows} for k, rows in data["analysis"].items()}
        self.assertEqual(groups["plugins"], {"a": (4, 2, 1), "b": (1, 0, None)})
        self.assertEqual(groups["providers"], {"p": (4, 2, 1), "q": (1, 0, None)})
        self.assertEqual(groups["models"], {"paid": (2, 1, 1), "free": (1, 1, 0), "unknown": (2, 0, None)})

    def test_daily_residuals_use_reported_calls_without_recounting_detail(self):
        detail = sample()
        self.store.append(detail)
        daily = fold_by_day_model([detail, sample(units=2), sample(units=None)])
        data = self.store.dashboard({"days": "1"}, daily, NOW)
        point = data["timeline"][0]
        for cell in [data["overview"], point, point["plugins"][0], point["models"][0],
                     *(rows[0] for rows in data["analysis"].values())]:
            self.assertEqual(totals(cell), (3, 2, 3))
        self.assertEqual(data["top_tasks"], {"total": 0, "items": [], "linked_calls": 0,
                                            "unlinked_calls": 1, "legacy_calls": 2, "priced_calls": 0})

    def test_event_summary_covers_all_matching_details_but_no_daily_residuals(self):
        failed = sample("unknown", units=2)
        failed.ok, failed.result = False, "failed"
        calls = [sample(), failed, sample(provider="missing", units=None), sample("free", plugin="b")]
        for call in calls:
            self.store.append(call)
        daily = fold_by_day_model([*calls, sample(units=10)])
        query = {"plugin": "a", "page": "2", "page_size": "1"}
        events = self.store.dashboard(query, daily, NOW)["events"]
        self.assertEqual((events["total"], len(events["items"])), (3, 1))
        self.assertEqual(events["summary"], {"tokens": 3_000_000, "usage_calls": 2,
                                             "estimated_cost": 1, "priced_calls": 1, "failed": 1})
        for query in ({"provider": "missing"}, {"plugin": "no-match"}):
            summary = self.store.dashboard(query, daily, NOW)["events"]["summary"]
            self.assertEqual(summary, {"tokens": None, "usage_calls": 0, "estimated_cost": None,
                                       "priced_calls": 0, "failed": 0})
        free = self.store.dashboard({"plugin": "b"}, daily, NOW)["events"]["summary"]
        self.assertEqual((free["estimated_cost"], free["priced_calls"]), (0, 1))
        unpriced = self.store.dashboard({"result": "failed"}, daily, NOW)["events"]["summary"]
        self.assertEqual((unpriced["tokens"], unpriced["estimated_cost"]), (2_000_000, None))

    def test_top_tasks_rank_before_event_pagination_from_the_same_snapshot(self):
        a, b, c, free, unknown = [str(uuid4()) for _ in range(5)]
        calls = [sample(task=a), sample(task=a, units=2), sample(task=b, units=4),
                 sample(task=c, at=DAY - 10), sample("free", task=free), sample("unknown", task=unknown),
                 sample(units=10)]
        for call in calls:
            self.store.append(call)
        daily = fold_by_day_model(calls)
        query = {"days": "1", "page": "2", "page_size": "1", "plugin": "", "group": "plugin"}
        with patch.object(self.store, "_snapshot", wraps=self.store._snapshot) as snapshot:
            day = self.store.dashboard(query, daily, NOW)["top_tasks"]
        snapshot.assert_called_once_with(DAY, DAY + 86400)
        self.assertEqual((day["total"], day["linked_calls"], day["priced_calls"], day["unlinked_calls"]),
                         (4, 5, 4, 1))
        self.assertEqual([(t["task_key"], t["estimated_cost"]) for t in day["items"]],
                         [(b, 4), (a, 3), (free, 0)])
        self.assertNotIn("detail", day)
        for query in ({}, {"days": "7"}, {"days": "30"}):
            top = self.store.dashboard(query, daily, NOW)["top_tasks"]
            self.assertEqual(top["total"], 5)
            self.assertEqual([item["task_key"] for item in top["items"]], [b, a, c])

    def test_only_drillable_windows_offer_tasks(self):
        self.store.append(sample("unknown", task=str(uuid4())))
        self.assertEqual(self.store.dashboard({}, {}, NOW)["top_tasks"]["items"], [])
        for query in ({"days": "0"}, {"plugin": "a"}, {"provider": "p"}, {"model": "unknown"},
                      {"result": "success"}, {"start": datetime.fromtimestamp(DAY, TZ).isoformat()},
                      {"end": datetime.fromtimestamp(NOW, TZ).isoformat()}):
            with self.subTest(query=query):
                self.assertIsNone(self.store.dashboard(query, {}, NOW)["top_tasks"])

    async def test_only_unfiltered_month_to_date_reuses_the_dashboard_snapshot(self):
        modules = host_modules()
        request = modules["astrbot.api.web"].request = SimpleNamespace(username="admin", query={})
        self.enterContext(patch.dict(sys.modules, modules))
        main = importlib.import_module("astrbot_plugin_usage_stats.main")
        self.enterContext(patch.object(main, "time", SimpleNamespace(time=lambda: NOW)))
        plugin = main.UsageStatsPlugin(SimpleNamespace(), {"daily_budget_usd": 1, "monthly_budget_usd": 5})
        plugin._events = self.store
        # Include last month, earlier this month, today and a daily-only residual.
        calls = [sample(at=DAY - 5 * 86400), sample(at=DAY - 10), sample(), sample(units=2)]
        self.store.append_many(calls[:3])
        plugin._calls = calls
        expected = (await plugin._read_costs({"view": "budget"}))["report"]
        self.assertEqual(expected["month"]["spent"], 4)
        for params, reads in [({"days": "7"}, 1), ({"days": "0", "page": 2}, 1),
                              ({"days": "1"}, 2), ({"model": "other"}, 2), ({"result": "failed"}, 2),
                              ({"end": datetime.fromtimestamp(NOW, TZ).isoformat()}, 2)]:
            request.query = {"view": "dashboard", **params}
            with self.subTest(params=params), patch.object(self.store, "_snapshot", wraps=self.store._snapshot) as snap:
                data = (await plugin.api_stats())["data"]
                self.assertEqual(snap.call_count, reads)
                self.assertEqual(data["budget_progress"], {key: expected[key] for key in ("day", "month", "rules")})
                self.assertEqual(data["budget_alerts"], [item["text"] for item in expected["alerts"]])
                self.assertNotIn("budget_report", data)
        request.query = {"view": "dashboard"}
        with patch("astrbot_plugin_usage_stats.cost_report.budget_summary", side_effect=RuntimeError("injected")):
            failed = (await plugin.api_stats())["data"]
        self.assertIsNone(failed["budget_progress"])
        self.assertEqual(failed["overview"]["calls"], 4)
        self.assertEqual(failed["budget_alerts"], ["无法核算预算，请检查预算设置与统计存储。"])
        plugin.config["daily_budget_usd"] = -1
        invalid = (await plugin.api_stats())["data"]
        self.assertIsNone(invalid["budget_progress"])
        self.assertTrue(invalid["budget_alerts"])
        self.assertEqual(invalid["overview"]["calls"], 4)

    async def test_budget_progress_reuses_global_alert_report_and_fails_independently(self):
        modules = host_modules()
        modules["astrbot.api.web"].request = SimpleNamespace(
            username="admin", query={"view": "dashboard", "days": "1", "plugin": "no-match"})
        self.enterContext(patch.dict(sys.modules, modules))
        main = importlib.import_module("astrbot_plugin_usage_stats.main")
        self.enterContext(patch.object(main, "time", SimpleNamespace(time=lambda: NOW)))
        plugin = main.UsageStatsPlugin(SimpleNamespace(), {})
        plugin._events = self.store
        self.store.append(sample())
        self.store.append(sample(at=DAY - 10))
        with patch.object(plugin, "_read_costs", wraps=plugin._read_costs) as read:
            off = (await plugin.api_stats())["data"]
            read.assert_not_awaited()
            self.assertIsNone(off["budget_progress"])
            self.assertEqual(off["budget_alerts"], [])
            plugin.config["daily_budget_usd"] = 1
            data = (await plugin.api_stats())["data"]
            read.assert_awaited_once_with({"view": "budget"})
        self.assertEqual(data["overview"]["calls"], 0)
        progress = data["budget_progress"]
        self.assertEqual(progress["rules"], plugin._budget_rules())
        self.assertEqual((progress["day"]["spent"], progress["month"]["spent"]), (1, 2))
        self.assertEqual(progress["month"]["status"], "off")
        self.assertIn("今日已达预算", data["budget_alerts"][0])
        self.assertFalse(plugin._budget_logged)
        plugin.config.update(daily_budget_usd=0, monthly_budget_usd=1000)
        quiet = (await plugin.api_stats())["data"]
        self.assertEqual(quiet["budget_alerts"], [])
        self.assertEqual(quiet["budget_progress"]["month"]["remaining"], 998)
        with patch.object(plugin, "_read_costs", side_effect=RuntimeError("private")):
            failed = (await plugin.api_stats())["data"]
        self.assertIsNone(failed["budget_progress"])
        self.assertEqual(failed["budget_alerts"], ["无法核算预算，请检查预算设置与统计存储。"])
