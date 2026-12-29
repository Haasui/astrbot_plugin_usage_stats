"""Retained host attempts: complete days, joint paths, coverage and comparison limits."""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from astrbot_plugin_usage_stats.usage_analytics import analysis_window, analyze_attempts

WINDOW = analysis_window(1, "2025-05-03")
PRICE = dict(model="m", provider="", input=1, output=2, cache_read=0.5, price_source="models.dev")


def row(day="2025-05-02", **changes):
    return {"day": day, "plugin": "a", "provider": "p", "model": "m", "status": "completed",
            "input_other": 10, "input_cached": 2, "output": 5, "duration": 2, "time_to_first_token": .25,
            "umo": "SECRET", "text": "SECRET", **changes}


class AnalysisTests(unittest.TestCase):
    def test_completed_utc_days_across_leap_day(self):
        window = analysis_window(7, "2024-03-03")
        self.assertEqual(window["start"], "2024-02-25")
        self.assertEqual(window["previous_start"], "2024-02-18")
        self.assertEqual(analysis_window(30, "2024-03-03")["start"], "2024-02-02")
        for days, end in ((2, None), (True, None), (1, "9999-12-31"), (1, "0001-01-01")):
            with self.assertRaises(ValueError):
                analysis_window(days, end)
        rows = [row(day) for day in ("2024-02-17", "2024-02-18", "2024-02-29", "2024-03-03")]
        report = analyze_attempts(rows, window)
        self.assertEqual(report["current"]["calls"], 1)
        self.assertEqual(report["previous"]["calls"], 1)
        self.assertEqual(len(report["daily"]), 7)
        leap = report["daily"][4]
        self.assertEqual((leap["date"], leap["previous_date"], leap["current"]["calls"]),
                         ("2024-02-29", "2024-02-22", 1))

    def test_changes_are_additive_joint_paths_not_cross_product(self):
        rows = [row("2025-05-01", plugin="b", provider="q"), row("2025-05-01"),
                row(), row(), row(plugin=None, status="aborted")]
        report = analyze_attempts(rows, WINDOW, [PRICE, {**PRICE, "provider": "p", "input": 4, "price_source": "manual"}])
        paths = report["paths"]
        self.assertEqual({(x["plugin"], x["provider"], x["delta_calls"]) for x in paths},
                         {("b", "q", -1), ("a", "p", 1), (None, "p", 1)})
        self.assertEqual(report["changes"]["state"], "comparable")
        for key in ("delta_calls", "delta_usd", "delta_tokens"):
            for group in (paths, report["routes"]):
                self.assertAlmostEqual(sum(x[key] for x in group), report["changes"][key])
        self.assertEqual(report["routes"][0]["price"]["source"], "manual")
        self.assertAlmostEqual(report["current"]["estimated_usd"], 3 * 51 / 1_000_000)
        self.assertEqual(report["previous"]["tokens"], 34)
        self.assertNotIn("SECRET", json.dumps(report))

    def test_cost_partition_and_partial_comparisons(self):
        prices = [{**PRICE, "cache_read": None}]
        rows = [row("2025-05-01"), row(input_other=True), row(model="unpriced"), row(),
                row(input_cached=0), row(input_other=0, input_cached=0, output=0)]
        report = analyze_attempts(rows, WINDOW, prices)
        m = report["current"]
        self.assertEqual([m[k] for k in ("calls", "usage_calls", "priced_calls", "missing_usage_calls",
                                        "missing_price_calls", "missing_rate_calls")], [5, 4, 2, 1, 1, 1])
        self.assertAlmostEqual(m["estimated_usd"], 20 / 1_000_000)
        self.assertEqual(report["changes"]["delta_calls"], 4)
        self.assertIsNone(report["changes"]["delta_tokens"])
        self.assertIsNone(report["changes"]["delta_usd"])
        zero = analyze_attempts([row(input_other=0, input_cached=0, output=0)], WINDOW, prices)["current"]
        self.assertEqual((zero["tokens"], zero["estimated_usd"]), (0, 0))

    def test_line_performance_uses_sample_specific_denominators(self):
        report = analyze_attempts([row(duration=1, output=11), row(duration=2, output=1, time_to_first_token=5),
                                   row(status="error", duration=float("nan"), time_to_first_token=None),
                                   row(status="SECRET", duration=0, time_to_first_token=0)], WINDOW)
        m = report["routes"][0]["current"]
        self.assertEqual((m["completed"], m["errors"], m["unknown_status"]), (2, 1, 1))
        self.assertEqual((m["duration_calls"], m["ttft_calls"], m["tps_calls"]), (3, 2, 2))
        self.assertEqual((m["mean_duration_ms"], m["mean_ttft_ms"], m["output_tps"]), (1000, 125, 4))
        self.assertNotIn('SECRET', json.dumps(report, allow_nan=False))

    def test_missing_baseline_is_not_a_zero_baseline(self):
        for rows, expected in (([], "empty"), ([row()], "no_previous"), ([row("2025-05-01")], "no_current")):
            report = analyze_attempts(rows, WINDOW)
            self.assertEqual(report["changes"]["state"], expected)
            self.assertIsNone(report["changes"]["delta_calls"])
            self.assertIsNone(report["current"]["estimated_usd"])
            self.assertIsNone(report["changes"]["delta_usd"])
            self.assertIsNone(report["changes"]["delta_tokens"])
            self.assertEqual(report["changes"]["configuration_history"], "not_observed")

    def test_diagnostic_attempts_are_counted_separately_by_exact_host_plugin_id(self):
        plugin = "haasui/astrbot_plugin_usage_stats"
        genuine = [row("2025-05-01", plugin=None, model="diagnostic"),
                   row(plugin="another/astrbot_plugin_usage_stats", model="diagnostic"),
                   row(plugin=plugin + "-other"), row(plugin="astrbot_plugin_usage_stats")]
        probe = dict(plugin=plugin, provider="diagnostic-route", duration=120, input_other=1_000_000)
        probes = [row(created_at="2025-05-02T00:00:00Z", **probe), row(created_at="2025-05-02T00:01:00Z", **probe),
                  row("2025-05-01", **probe), row("2025-05-03", **probe)]
        production = analyze_attempts(genuine, WINDOW, [PRICE])
        combined = analyze_attempts(genuine + probes, WINDOW, [PRICE])
        self.assertEqual(combined.pop("experimental"), {"current": 2, "previous": 1})
        self.assertEqual(production.pop("experimental"), {"current": 0, "previous": 0})
        self.assertEqual(combined, production)
        self.assertEqual(combined["current"]["calls"], 3)
        isolated = analyze_attempts(probes, WINDOW, [PRICE])
        self.assertEqual((isolated["changes"]["state"], isolated["paths"], isolated["routes"]), ("empty", [], []))
        self.assertIsNone(isolated["current"]["estimated_usd"])

    def test_sliding_five_minutes_normalize_utc_and_exclude_previous(self):
        rows = [row(created_at=s) for s in ("2025-05-01T23:59:59Z", "2025-05-02T00:04:59Z",
            "2025-05-02T08:05:01+08:00", "2025-05-02T00:06:00Z", "2025-05-02T00:09:59Z",
            "2025-05-02T23:59:59Z")]
        load = analyze_attempts(rows[::-1], WINDOW)["load"]
        self.assertEqual(load["timestamp_calls"], 5)
        self.assertEqual(load["hourly"], [4] + [0] * 22 + [1])
        self.assertEqual(load["weekdays"], [0, 0, 0, 0, 5, 0, 0])
        self.assertEqual(load["peak_5m"], {"start": "2025-05-02T00:04:59Z", "end": "2025-05-02T00:09:59Z", "calls": 3})
        self.assertEqual(analyze_attempts(rows[-1:], WINDOW)["load"]["peak_5m"],
                         {"start": "2025-05-02T23:55:00Z", "end": "2025-05-03T00:00:00Z", "calls": 1})
        no_time = analyze_attempts([row()], WINDOW)["load"]
        self.assertIsNone(no_time["peak_5m"])
        self.assertEqual(no_time["timestamp_calls"], 0)

    def test_exact_local_route_distribution_and_threshold_partition(self):
        rows = [row(duration=i) for i in range(1, 21)] + [row(duration=None),
            row(status="error", duration=None), row(status="aborted", duration=1),
            row(status="private", duration=1), row(provider="other", duration=999)]
        out = analyze_attempts(rows, WINDOW)
        route = next(r for r in out["routes"] if r["provider"] == "p")
        m = route["current"]
        self.assertEqual(out["route_policy"], {"duration_threshold_ms": 10000, "percentile": "nearest_rank"})
        self.assertEqual((m["duration_calls"], m["p50_duration_ms"], m["p95_duration_ms"]), (22, 9000, 19000))
        self.assertEqual((m["target_met_calls"], m["target_missed_calls"], m["target_unknown_calls"]), (10, 12, 2))
        self.assertIsNone(route["previous"]["p95_duration_ms"])

    def test_path_evidence_privacy_budget_and_reproducible_estimate(self):
        rows = [row(created_at=f"2025-05-02T01:0{j}:00Z", plugin=str(i), status="SECRET", id="SECRET",
                    conversation_id="SECRET", error="SECRET") for i in range(40) for j in range(4)]
        out = analyze_attempts(rows, WINDOW, [PRICE])
        self.assertEqual(sum(len(p["samples"]) for p in out["paths"]), 30)
        self.assertTrue(all(len(p["samples"]) <= 3 for p in out["paths"]))
        samples = out["paths"][0]["samples"]
        self.assertEqual([s["created_at"][14:16] for s in samples], ["03", "02", "01"])
        s = samples[0]
        self.assertIsNone(s["status"])
        self.assertEqual(s["cost_parts"], {"input": 10e-6, "cache_read": 1e-6, "output": 10e-6})
        self.assertAlmostEqual(sum(s["cost_parts"].values()), s["estimated_usd"])
        self.assertEqual(s["price"]["source"], "models.dev")
        self.assertNotIn("SECRET", json.dumps(out))
        s = analyze_attempts(rows[:1], WINDOW, [{**PRICE, "cache_read": None}])["paths"][0]["samples"][0]
        self.assertIsNone(s["estimated_usd"])
        self.assertIsNone(s["cost_parts"]["cache_read"])
        self.assertEqual(s["cost_state"], "missing_rate")
        self.assertEqual(s["cost_parts"]["output"], 10e-6)

    def test_group_limit_does_not_truncate_totals(self):
        report = analyze_attempts([row(provider=str(i)) for i in range(102)], WINDOW)
        for key in ("paths", "routes"):
            self.assertEqual(len(report[key]), 100)
            self.assertEqual(report["omitted_" + key], 2)
        self.assertEqual(report["daily"][0]["current"]["calls"], 102)


if __name__ == "__main__":
    unittest.main()
