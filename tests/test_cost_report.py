"""Cost diagnostics: calendar boundaries, incomplete measurement and opt-in alerts."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from astrbot_plugin_usage_stats.cost_report import budget_summary, check_budget, cost_report

TZ = timezone(timedelta(hours=8))
NOW = datetime(2028, 2, 3, 12, tzinfo=TZ).timestamp()
RULES = {"daily_budget_usd": 5.0, "monthly_budget_usd": 50.0, "budget_warn_percent": 80}


def row(day, amount, calls=1, priced=None):
    return {"timestamp": datetime(2028, 2, day, tzinfo=TZ).timestamp(), "calls": calls,
            "_priced_calls": int(amount is not None) if priced is None else priced, "estimated_cost": amount}


class BudgetTests(unittest.TestCase):
    def test_month_and_today_use_current_pricing_and_calendar(self):
        result = budget_summary([row(1, 2), row(2, 4), row(3, 4)], NOW, RULES)
        self.assertEqual(result["day"]["spent"], 4)
        self.assertEqual(result["month"]["spent"], 10)
        self.assertEqual(result["day"]["status"], "warning")
        self.assertEqual(result["month"]["status"], "normal")
        self.assertEqual(result["month"]["remaining"], 40)
        self.assertEqual(result["forecast_days"], 2)
        self.assertEqual(result["forecast"], 10 + 3 * 26.5)  # leap year, half of the third remains
        self.assertEqual([x["code"] for x in result["alerts"]], ["day:warning", "month:forecast"])

    def test_no_price_never_means_free_or_safe(self):
        for rows in ([], [row(3, None)]):
            data = budget_summary(rows, NOW, RULES)
            self.assertIsNone(data["day"]["spent"])
            self.assertEqual(data["day"]["status"], "unknown")
            self.assertIsNone(data["forecast"])
            self.assertIsNone(data["day"]["remaining"])
            self.assertEqual(data["alerts"], [])
        free = budget_summary([row(3, 0.0)], NOW, RULES)
        self.assertEqual(free["day"]["spent"], 0)
        self.assertEqual(free["day"]["status"], "normal")
        self.assertIsNone(free["forecast"])

    def test_exceeded_lower_bound_still_warns_but_partial_does_not_forecast(self):
        data = budget_summary([row(1, 3), row(3, 6, 2)], NOW, RULES)
        self.assertEqual(data["day"]["status"], "exceeded")
        self.assertEqual(data["month"]["status"], "partial")
        self.assertIsNone(data["forecast"])
        self.assertIsNone(data["month"]["remaining"])
        self.assertEqual(data["alerts"][0]["code"], "day:exceeded")
        off = budget_summary([row(3, 2000)], NOW, {**RULES, "daily_budget_usd": 0, "monthly_budget_usd": 0})
        self.assertEqual(off["day"]["status"], "off")
        self.assertEqual(off["alerts"], [])

    def test_invalid_budget_is_rejected(self):
        for key, value in (("daily_budget_usd", -1), ("monthly_budget_usd", True), ("daily_budget_usd", float("nan")),
                           ("monthly_budget_usd", 10**500), ("budget_warn_percent", 0), ("budget_warn_percent", 101),
                           ("budget_warn_percent", 90.5), ("daily_budget_usd", "1"), ("key", "private")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                check_budget({**RULES, key: value})
        self.assertEqual(check_budget(RULES), RULES)

    def test_budget_window_is_independent_of_filters_and_history_starts_at_midnight(self):
        db = Mock()
        db.insight_rows.return_value = ([row(1, 1), row(3, 2)], [])
        data = cost_report(db, {}, set(), {"view": "budget", "days": "1", "provider": "ignored"}, NOW, RULES)
        self.assertEqual(db.insight_rows.call_args.args[0], {"start": "2028-02-01T00:00:00+08:00"})
        self.assertEqual(data["report"]["month"]["spent"], 3)
        self.assertNotIn("ignored", json.dumps(data))
        for query in ({"days": "-1"}, {"view": "all"}, {"view": "routes", "days": "3650"}):
            with self.assertRaises(ValueError):
                cost_report(db, {}, set(), query, NOW, RULES)
