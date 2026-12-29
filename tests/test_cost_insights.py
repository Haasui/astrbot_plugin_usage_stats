"""Retained cost insights against the same normalized rows as the dashboard."""
from __future__ import annotations

import json
import sys
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from astrbot_plugin_usage_stats.cost_insights import anomaly_report, cache_report, route_report
from astrbot_plugin_usage_stats.cost_report import cost_report
from astrbot_plugin_usage_stats.event_store import EventStore
from astrbot_plugin_usage_stats.stats import Call, Usage, fold_by_day_model

PRICE = {"provider": "", "model": "m", "input": 4, "cache_read": 1, "cache_write": 7,
         "output": 2, "price_source": "models.dev"}
LEGACY = {"legacy": True, "plugin": "a", "calls": 19, "failed": 10, "canceled": 9, "tokens": 999_999,
          "estimated_cost": 50, "provider": "p", "model": "m", "task_kind": "text"}


def row(prices=(PRICE,), mode="total", **changes):
    raw = {"event_id": "private-event", "task_key": "private-key", "plugin": "a", "task_kind": "text",
           "provider": "p", "model": "m", "result": "success", "latency_ms": 1000, "ttft_ms": None,
           "input_other": 10, "input_cached": 2, "cache_write": 5, "output": 10, "reasoning": 3,
           "usage_reported": 1, "cache_reported": 1, **changes}
    return EventStore._prepare(raw, {(p["provider"], p["model"]): p for p in prices}, mode)


class SnapshotTests(unittest.TestCase):
    def test_equal_hours_omit_daily_residuals_and_keep_current_route_identity(self):
        db = EventStore()
        self.addCleanup(db.close)
        db.save_prices([{"model": "m", "input": 4, "output": 2, "cache_read": 1, "cache_write": 7}])
        now = datetime(2028, 2, 3, 12, tzinfo=timezone(timedelta(hours=8))).timestamp()
        usage = Usage(10, 2, 10, cache_reported=1, cache_write=5, usage_reported=1)
        calls = [Call("a", "p", "m", now - 86401, usage, task_kind="tools"),
                 Call("a", "p", "m", now - 86400, usage, task_kind="tools"),  # exactly at previous cutoff
                 Call("a", "p", "m", now - 7200, usage, task_kind="tools"),
                 Call("a", "q", "m", now - 3600, usage, task_kind="tools", result="failed")]
        for call in calls:
            db.append(call)
        daily_only = Call("a", "q", "m", now - 90, usage, task_kind="tools", result="canceled")
        daily = fold_by_day_model([*calls, daily_only])
        covered = {call.event_id for call in calls}
        reports = [cost_report(db, daily, covered, {"view": view, "days": "1"}, now, {})["report"]
                   for view in ("anomalies", "cache", "routes")]
        for report in reports:
            self.assertEqual((report["detail_calls"], report["legacy_calls"]), (2, 1))
        alerts, cache, routes = reports
        self.assertEqual((alerts["previous_detail_calls"], alerts["failed_calls"]), (1, 1))
        self.assertEqual(alerts["spikes"][0]["metrics"], ["calls", "tokens", "estimated_cost"])
        self.assertEqual(alerts["failures"][0]["tokens"], 22)
        self.assertAlmostEqual(cache["rows"][1]["net_savings"], -9 / 1_000_000)
        self.assertEqual(routes["selected"], {"plugin": "a", "kind": "tools", "calls": 2, "routes": 2})


class AnomalyTests(unittest.TestCase):
    def test_positive_baseline_and_complete_coverage_required_per_metric(self):
        missing = row(plugin="missing", usage_reported=0)
        zero = row(plugin="zero", input_other=0, input_cached=0, cache_write=0, output=0)
        old = [row(), zero, row(plugin="old"), missing, row(plugin="missing"),
               row(plugin="unpriced", prices=[]), row(plugin="partial"), LEGACY]
        current = [row(), row(), row(plugin="new"), row(plugin="zero"), row(plugin="partial"),
                   row(plugin="partial", usage_reported=0), row(plugin="missing", output=5000),
                   row(plugin="missing"), row(plugin="unpriced", output=40), LEGACY]
        report = anomaly_report(current, old)
        self.assertEqual((report["detail_calls"], report["previous_detail_calls"]), (9, 7))
        self.assertEqual((report["legacy_calls"], report["previous_legacy_calls"]), (19, 19))
        self.assertEqual([(s["plugin"], s["metrics"]) for s in report["spikes"]], [
            ("unpriced", ["tokens"]), ("a", ["calls", "tokens", "estimated_cost"]), ("partial", ["calls"])])
        self.assertIsNone(report["spikes"][0]["previous"]["estimated_cost"])
        self.assertEqual(report["spikes"][1]["current"]["tokens"], 44)
        self.assertEqual(report["spikes"][2]["current"]["usage_calls"], 1)
        for unavailable in (None, [], [LEGACY]):
            self.assertEqual(anomaly_report(current, unavailable)["spikes"], [])

    def test_tiny_positive_cost_not_swamped_by_unpriced_tokens(self):
        tiny = row(result="failed", input_other=0, input_cached=0, cache_write=0, output=1)
        unknown = row(result="canceled", usage_reported=0)
        free = row(plugin="free", result="failed", input_other=0, input_cached=0, cache_write=0, output=0)
        current = [tiny, unknown, free, row(plugin="absent", result="failed", usage_reported=0),
                   row(output=500), LEGACY, row(plugin="b", result="canceled", prices=[], output=500)]
        report = anomaly_report(current, [])
        self.assertEqual([report[k] for k in ("failed_calls", "failed_usage_calls", "failed_priced_calls")],
                         [5, 3, 2])
        self.assertEqual([r["plugin"] for r in report["failures"]], ["a", "b"])
        self.assertEqual(report["failures"][0],
                         {"plugin": "a", "calls": 2, "failed": 1, "canceled": 1, "tokens": 1,
                          "usage_calls": 1, "priced_calls": 1, "estimated_cost": 0.000002})
        self.assertIsNone(report["failures"][1]["estimated_cost"])

    def test_zero_cost_is_not_a_positive_baseline(self):
        prices = [PRICE, {**PRICE, "provider": "free", "input": 0, "output": 0, "cache_read": 0, "cache_write": 0},
                  {**PRICE, "provider": "costly", "output": 100}]
        current = [row(prices, plugin="free"), row(prices, provider="costly")]
        old = [row(prices, plugin="free", provider="free"), row(prices)]
        spikes = anomaly_report(current, old)["spikes"]
        self.assertEqual([(s["plugin"], s["metrics"]) for s in spikes], [("a", ["estimated_cost"])])

    def test_rank_before_truncation_and_keep_full_coverage(self):
        old = [row(plugin=f"p{i:02}") for i in range(25)]
        now = [row(plugin=f"p{i:02}", output=100 + 30 * i, result="failed") for i in range(25)]
        report = anomaly_report(now, old)
        self.assertEqual(report["failed_priced_calls"], 25)
        for key in ("spikes", "failures"):
            self.assertEqual((len(report[key]), report[key + "_omitted"]), (20, 5))
            self.assertEqual([r["plugin"] for r in report[key]], [f"p{i:02}" for i in range(24, 4, -1)])


class CacheTests(unittest.TestCase):
    def test_known_reads_and_writes_share_the_same_ordinary_input_baseline(self):
        report = cache_report([row(), row(input_other=30, input_cached=8, cache_write=3), LEGACY], [PRICE])
        self.assertEqual((report["detail_calls"], report["legacy_calls"]), (2, 19))
        item, = report["rows"]
        self.assertEqual([item[k] for k in ("input_cached", "input_tokens", "cache_write", "cache_hit_rate")],
                         [10, 50, 8, 0.2])
        self.assertAlmostEqual(item["read_savings"], 30 / 1_000_000)
        self.assertAlmostEqual(item["write_premium"], 24 / 1_000_000)
        self.assertAlmostEqual(item["net_savings"], 6 / 1_000_000)

    def test_partial_or_invalid_write_is_not_a_zero_premium(self):
        for write in (None, 11):
            incomplete = row(cache_write=write)
            item, = cache_report([incomplete], [PRICE])["rows"]
            self.assertEqual(item["write_calls"], 0)
            self.assertIsNone(item["cache_write"])
            self.assertIsNone(item["write_premium"])
            self.assertIsNone(item["net_savings"])
            item, = cache_report([row(), incomplete], [PRICE])["rows"]
            self.assertEqual((item["calls"], item["cache_calls"], item["write_calls"]), (2, 2, 1))
            self.assertAlmostEqual(item["read_savings"], 12 / 1_000_000)
            self.assertAlmostEqual(item["write_premium"], 15 / 1_000_000)
            self.assertIsNone(item["net_savings"])

    def test_no_read_report_excludes_its_input_and_never_fills_in_missing_writes(self):
        no_read = row(cache_reported=0, input_cached=0, input_other=999)
        no_usage = row(usage_reported=0)
        item, = cache_report([row(cache_write=None), no_read, no_usage], [PRICE])["rows"]
        self.assertEqual((item["cache_calls"], item["write_calls"], item["calls"]), (1, 1, 3))
        self.assertEqual(item["cache_hit_rate"], 2 / 12)
        self.assertIsNone(item["net_savings"])
        item, = cache_report([no_read], [PRICE])["rows"]
        for key in ("input_cached", "input_tokens", "cache_hit_rate", "read_savings", "net_savings"):
            self.assertIsNone(item[key])

    def test_exact_generic_and_missing_price_are_not_interchangeable(self):
        store = EventStore()
        self.addCleanup(store.close)
        store.save_catalog([{"model": "m", "source_provider": "reference", "input": 4, "output": 2,
                             "cache_read": 1, "cache_write": 7}], updated_at=10)
        store.save_prices([{"provider": "p", "model": "m", "input": 5, "cache_write": 6},
                           {"provider": "r", "model": "m", "input": 3, "cache_read": 6, "cache_write": 0}])
        prices = store.price_rows()
        rows = [row(prices, provider=name) for name in ("r", "q", "p")] + [row(prices, model="m-other")]
        result = cache_report(rows, prices)["rows"]
        self.assertEqual([(x["provider"], x["model"]) for x in result],
                         [("p", "m"), ("p", "m-other"), ("q", "m"), ("r", "m")])
        exact, missing, generic, reversed_rates = result
        self.assertEqual((exact["price_source"], exact["price_scope"]), ("manual", "provider_model"))
        self.assertIsNone(exact["read_savings"])
        self.assertAlmostEqual(exact["write_premium"], 5 / 1_000_000)
        self.assertIsNone(exact["net_savings"])
        for key in ("price_scope", "price_source", "read_savings", "write_premium", "net_savings"):
            self.assertIsNone(missing[key])
        self.assertEqual((generic["price_source"], generic["price_scope"]), ("models.dev", "model"))
        self.assertAlmostEqual(generic["net_savings"], -9 / 1_000_000)
        self.assertAlmostEqual(reversed_rates["read_savings"], -6 / 1_000_000)
        self.assertAlmostEqual(reversed_rates["write_premium"], -15 / 1_000_000)

    def test_explicit_zero_counter_or_rate_and_unavailable_baseline(self):
        zeros = row(input_other=0, input_cached=0, cache_write=0)
        item, = cache_report([zeros], [{**PRICE, "cache_read": None, "cache_write": None}])["rows"]
        for key in ("cache_hit_rate", "input_tokens", "read_savings", "write_premium", "net_savings"):
            self.assertEqual(item[key], 0)
        self.assertNotIn("-0.0", json.dumps(item))
        item, = cache_report([row()], [{**PRICE, "input": 0, "cache_read": 0, "cache_write": 0}])["rows"]
        self.assertEqual(item["net_savings"], 0)
        item, = cache_report([row()], [{**PRICE, "input": None}])["rows"]
        self.assertIsNone(item["net_savings"])


class RouteTests(unittest.TestCase):
    def test_joint_groups_only_unknown_kind_and_legacy_do_not_leak_into_routes(self):
        old = row(provider="old")
        old.pop("task_kind")
        rows = [old, LEGACY, row(task_kind=None), row(task_kind="other"), row(), row(provider="q"),
                row(model="m2"), row(plugin="b", provider="r"), row(provider="q", task_kind="tools"),
                row(task_kind="audio"), row(task_kind="image")] + [row(task_kind="mixed")] * 5
        data = route_report(rows)
        self.assertEqual((data["legacy_calls"], data["unknown_kind_calls"], data["detail_calls"]), (19, 3, 15))
        self.assertEqual(data["selected"], {"plugin": "a", "kind": "text", "calls": 3, "routes": 3})
        self.assertTrue(data["comparable"])
        self.assertEqual(len(data["groups"]), 6)
        self.assertEqual([(r["provider"], r["model"]) for r in data["rows"]],
                         [("p", "m"), ("p", "m2"), ("q", "m")])
        for filters in ({"plugin": "b"}, {"kind": "image"}, {"plugin": "a", "kind": "tools"}):
            single = route_report(rows, **filters)
            self.assertFalse(single["comparable"])
            self.assertEqual(single["groups"], data["groups"])
            self.assertEqual(single["rows"][0]["calls"], 1)
        empty = route_report(rows, plugin="b", kind="mixed")
        self.assertIsNone(empty["selected"])
        self.assertFalse(empty["comparable"])
        self.assertEqual(empty["rows"], [])

    def test_independent_samples_weighted_speed_and_cancellations(self):
        known = row(mode="ttft", latency_ms=1200, ttft_ms=200)
        free = row(result="canceled", input_other=0, input_cached=0, cache_write=0, output=0, latency_ms=None)
        rows = [known, row(prices=[], mode="ttft", latency_ms=3300, ttft_ms=300, output=90),
                row(result="failed", usage_reported=0, latency_ms=0), free,
                row(provider="x", result="canceled", usage_reported=0, latency_ms=None)]
        main, missing = route_report(rows)["rows"]
        self.assertEqual([main[k] for k in ("calls", "success", "failed", "canceled", "success_rate")],
                         [4, 2, 1, 1, 2 / 3])
        self.assertEqual([main[k] for k in ("priced_calls", "latency_samples", "tps_samples")], [2, 3, 2])
        self.assertEqual(main["average_cost"], known["estimated_cost"] / 2)
        self.assertEqual((main["average_latency_ms"], main["tps"]), (1500, 25))
        for key in ("average_cost", "average_latency_ms", "tps", "success_rate"):
            self.assertIsNone(missing[key])

    def test_bounded_and_stable_results_include_an_explicit_selection(self):
        rows = [row(provider=f"p{i:03}") for i in range(125)] + [row(provider="z")] * 3
        for report in (route_report(rows), cache_report(rows, [PRICE])):
            self.assertEqual((len(report["rows"]), report["omitted"]), (100, 26))
            self.assertEqual([report["rows"][i]["provider"] for i in (0, 1, -1)], ["z", "p000", "p098"])
        rows.extend(row(plugin=f"b{i:03}") for i in range(125))
        selected = route_report(rows, plugin="b124", kind="text")
        self.assertEqual((len(selected["groups"]), selected["groups_omitted"]), (100, 26))
        self.assertEqual(selected["selected"], selected["groups"][-1])
        self.assertEqual(selected["selected"]["plugin"], "b124")
        self.assertEqual(selected, route_report(rows[::-1], plugin="b124", kind="text"))

    def test_full_retention_window_counts_before_limiting_output(self):
        rows = [row(provider=f"p{i:04}") for i in range(2000)] * 100
        for report in (cache_report(rows, [PRICE]), route_report(rows)):
            self.assertEqual(report["detail_calls"], 200_000)
            self.assertEqual(report["omitted"], 1900)
            self.assertEqual(len(report["rows"]), 100)
            self.assertTrue(all(item["calls"] == 100 for item in report["rows"]))

    def test_reports_are_read_only_and_return_no_event_identifiers(self):
        samples = [row(plugin="z", provider="q"), LEGACY, row(result="failed"), row()]
        original = deepcopy(samples)
        for report in (anomaly_report(samples, [row()]), cache_report(samples, [PRICE]), route_report(samples)):
            self.assertNotIn("private", json.dumps(report, allow_nan=False))
        self.assertEqual(samples, original)
        for report in (anomaly_report([], []), cache_report([], []), route_report([LEGACY])):
            self.assertEqual(report["detail_calls"], 0)
            self.assertEqual(report.get("rows", report.get("failures")), [])
