"""Anonymous task attribution against a stub ContextVar and in-memory SQLite only."""
from __future__ import annotations

import asyncio
import gc
import json
import sys
import unittest
import weakref
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from types import ModuleType
from unittest.mock import patch
from uuid import UUID, uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from astrbot_plugin_usage_stats import store
from astrbot_plugin_usage_stats.event_store import EventStore
from astrbot_plugin_usage_stats.stats import Call, Shape, Usage, fold_by_day_model
from astrbot_plugin_usage_stats.task_cost import current_task_key, task_kind, task_report

HOST_MODULE = "astrbot.core.platform.astr_message_event"
STAMP = 1_800_000_000
NOW = STAMP + 1000


@dataclass
class Message:
    # Equal and unhashable even when two distinct messages arrive.
    session_id: str = "PRIVATE_SESSION"
    message_id: str = "PRIVATE_ID"
    message_str: str = "PRIVATE_TEXT"
    event_kind: str = "message"
    _execution_active: bool = True


class MessageTests(unittest.TestCase):
    def setUp(self):
        host = ModuleType(HOST_MODULE)
        self.current = host.current_message_event = ContextVar("current_message_event", default=None)
        modules = patch.dict(sys.modules, {HOST_MODULE: host})
        modules.start()
        self.addCleanup(modules.stop)
        self.addCleanup(self.current.reset, self.current.set(None))

    def test_identity_is_not_equality_or_a_session_and_does_not_retain_the_message(self):
        first, second = Message(), Message()
        before = vars(first).copy()
        self.current.set(first)
        key = current_task_key()
        self.assertEqual(UUID(key).version, 4)
        self.assertEqual(str(UUID(key)), key)
        self.assertEqual(vars(first), before)
        self.current.set(second)
        self.assertNotEqual(current_task_key(), key)
        self.current.set(first)
        self.assertEqual(current_task_key(), key)
        ref = weakref.ref(first)
        self.current.set(None)
        del first
        gc.collect()
        self.assertIsNone(ref())

    def test_parallel_tasks_inheriting_the_same_event_get_one_key(self):
        self.current.set(Message())

        async def collect():
            return await asyncio.gather(*(asyncio.to_thread(current_task_key) for _ in range(32)))

        keys = asyncio.run(collect())
        self.assertIsNotNone(keys[0])
        self.assertEqual(set(keys), {current_task_key()})

    def test_missing_unsupported_inactive_and_programmatic_events_are_not_guessed(self):
        for event in (None, object(), Message(_execution_active=False), Message(event_kind="agent_wakeup")):
            self.current.set(event)
            self.assertIsNone(current_task_key())
        self.current.set(Message())
        with patch.dict(sys.modules, {HOST_MODULE: None}):
            self.assertIsNone(current_task_key())

    def test_shape_is_classified_without_looking_at_content(self):
        for shape, expected in (
            (None, "text"), (Shape(prompt=42), "text"), (Shape(tool_count=1), "tools"),
            (Shape(tools=100), "tools"), (Shape(images=2), "image"), (Shape(audio=1), "audio"),
            (Shape(audio=2, images=1), "mixed"), (Shape(images=1, tool_count=1), "mixed"),
        ):
            with self.subTest(shape=shape):
                self.assertEqual(task_kind(shape), expected)


def call(offset, key=None):
    return Call("plugin", "vendor", "m", STAMP + offset,
                Usage(10, 3, 5, 1, reasoning=2, cache_write=3, usage_reported=1),
                shape=Shape(ms=250), ttft_ms=50, result="success", session="PRIVATE_SESSION",
                task_key=key, task_kind="text", event_id=f"event-{offset}")


class TaskReportTests(unittest.TestCase):
    def setUp(self):
        self.db = EventStore()
        self.addCleanup(self.db.close)
        self.db.save_prices([{"model": "m", "input": 1, "cache_read": 2, "cache_write": 3, "output": 4}])

    def test_filtered_snapshot_counts_only_linked_details_with_known_prices(self):
        key = str(uuid4())
        paid = call(0, key)
        missing = replace(call(1, key), task_kind="tools", model="unpriced", ok=False, result="failed")
        canceled = replace(call(2, key), usage=Usage(), ok=False, result="canceled")
        orphan = call(3)
        outside = call(-86400, key)
        details = [paid, missing, canceled, orphan, outside]
        for item in details:
            self.db.append(item)
        # Two calls now have only daily aggregates. The third has not yet
        # been published to that snapshot, so it must not consume a residual.
        daily = fold_by_day_model([call(-2), call(-1), *details[1:]])
        query = {"days": "1", "page_size": 1, "page": 9, "speed_mode": "ttft"}
        rows, prices = self.db.insight_rows(query, daily, NOW, {c.event_id for c in details[1:]})
        self.assertEqual(prices, self.db.price_rows())
        self.assertEqual(len(rows), 5)
        detail = next(r for r in rows if r.get("id") == paid.event_id)
        self.assertEqual((detail["_tps_duration"], detail["cache_write"], detail["cache_reported"],
                          detail["usage_reported"], detail["_priced_calls"]), (200, 3, 1, 1, 1))
        self.assertIsNone(task_report(rows)["detail"])
        report = task_report(rows, task_key=key)
        self.assertEqual((report["total"], report["linked_calls"], report["unlinked_calls"],
                          report["legacy_calls"], report["priced_calls"]), (1, 3, 1, 2, 1))
        task, = report["items"]
        self.assertEqual((task["first_at"], task["last_at"], task["task_kind"]), (STAMP, STAMP + 2, "mixed"))
        self.assertEqual((task["calls"], task["failed"], task["canceled"]), (3, 1, 1))
        self.assertEqual((task["tokens"], task["usage_calls"], task["priced_calls"]), (36, 2, 1))
        self.assertAlmostEqual(task["estimated_cost"], 42 / 1_000_000)
        self.assertFalse(report["detail"]["truncated"])
        self.assertEqual([r["result"] for r in report["detail"]["items"]], ["success", "failed", "canceled"])
        rows, _ = self.db.insight_rows({"result": "failed"}, daily, NOW)
        filtered = task_report(rows, task_key=key)
        self.assertEqual((filtered["legacy_calls"], filtered["detail"]["calls"]), (0, 1))
        self.assertIsNone(filtered["detail"]["estimated_cost"])

    def test_pagination_cost_order_zero_and_detail_truncation_are_independent(self):
        keys = [str(uuid4()) for _ in range(12)]
        calls = [call(i, keys[0]) for i in range(101)]
        calls.extend(call(100 + i, keys[i]) for i in range(1, 10))
        calls.append(replace(call(110, keys[10]), usage=Usage(usage_reported=1)))
        calls.append(replace(call(111, keys[11]), usage=Usage()))
        for item in calls:
            self.db.append(item)
        rows, _ = self.db.insight_rows({}, fold_by_day_model(calls), NOW)
        recent = task_report(rows, task_key=keys[0])
        self.assertEqual((recent["page_size"], recent["total"], recent["total_pages"]), (10, 12, 2))
        self.assertEqual([t["task_key"] for t in recent["items"]], keys[:1:-1])
        self.assertIsNone(recent["items"][0]["tokens"])
        self.assertIsNone(recent["items"][0]["estimated_cost"])
        self.assertEqual(recent["items"][1]["estimated_cost"], 0)
        detail = recent["detail"]
        self.assertTrue(detail["truncated"])
        self.assertEqual((detail["calls"], detail["priced_calls"]), (101, 101))
        self.assertEqual([r["timestamp"] for r in detail["items"]], list(range(STAMP, STAMP + 100)))
        self.assertEqual(task_report(rows, order="cost")["items"][0]["task_key"], keys[0])
        last = task_report(rows, page="2", order="cost")
        self.assertEqual([t["task_key"] for t in last["items"]], keys[-2:])
        self.assertEqual(task_report(rows, page=3)["items"], [])
        self.assertIsNone(task_report(rows, task_key=str(uuid4()))["detail"])
        self.assertEqual(task_report(rows, order="cost", select_first=True)["detail"], detail)
        second = task_report(rows, page=2, order="cost", select_first=True)
        self.assertEqual(second["detail"]["task_key"], keys[10])
        self.assertIsNone(task_report(rows, page=3, select_first=True)["detail"])
        self.assertEqual(task_report(rows, task_key=keys[0], select_first=True), recent)

    def test_pruning_never_attributes_daily_residuals_to_a_partially_retained_task(self):
        key = str(uuid4())
        calls = [call(i, key) for i in range(3)]
        for item in calls:
            self.db.append(item)
        daily = fold_by_day_model(calls)
        for retained in (1, 0):
            self.db.prune(keep_days=0, max_events=retained, now=NOW)
            rows, _ = self.db.insight_rows({}, daily, NOW)
            report = task_report(rows, task_key=key)
            self.assertEqual(report["legacy_calls"], 3 - retained)
            self.assertEqual(report["linked_calls"], retained)
            if retained:
                self.assertEqual(report["detail"]["calls"], 1)
                self.assertAlmostEqual(report["detail"]["estimated_cost"], 42 / 1_000_000)
            else:
                self.assertIsNone(report["detail"])

    def test_private_or_unknown_fields_do_not_escape_through_history_or_task_detail(self):
        key = str(uuid4())
        good = call(1, key)
        bad = replace(call(2, "PRIVATE_MESSAGE_ID"), task_kind="PRIVATE_TEXT")
        self.db.append(good)
        self.db.append(bad)
        daily = fold_by_day_model([good, bad])
        rows, _ = self.db.insight_rows({}, daily, NOW)
        self.assertNotIn("PRIVATE_", " ".join(self.db._db.iterdump()))
        dashboard = self.db.dashboard({}, daily, NOW)
        top = dashboard.pop("top_tasks")
        self.assertNotIn("PRIVATE_", json.dumps(top))
        self.assertEqual(json.dumps(top).count(key), 1)
        task, = top["items"]
        self.assertEqual(task["task_key"], key)
        self.assertEqual(UUID(task["task_key"]).version, 4)
        self.assertEqual(set(task), {"task_key", "last_at", "calls", "failed", "canceled",
                                     "tokens", "usage_calls", "estimated_cost", "priced_calls"})
        for public in (self.db.export({}, daily, NOW), dashboard, store.snapshot(daily)):
            text = json.dumps(public)
            self.assertNotIn("PRIVATE_", text)
            self.assertNotIn(key, text)
            self.assertNotIn("task_key", text)
            self.assertNotIn("task_kind", text)
        rows[0]["task_key"] = "PRIVATE_MESSAGE_ID"
        rows[1].update(session="PRIVATE_SESSION", prompt="PRIVATE_BODY", task_kind="PRIVATE_TEXT")
        rows.append({"legacy": True, "task_key": key, "calls": 8})
        report = task_report(rows, task_key=key)
        self.assertNotIn("PRIVATE_", json.dumps(report, allow_nan=False))
        self.assertEqual((report["linked_calls"], report["unlinked_calls"], report["legacy_calls"]), (1, 1, 8))
        item, = report["detail"]["items"]
        self.assertEqual(set(item), {"timestamp", "plugin", "provider", "model", "result", "task_kind",
                                     "tokens", "estimated_cost", "latency_ms"})

    def test_empty_and_invalid_requests(self):
        report = task_report([])
        self.assertEqual((report["items"], report["total_pages"], report["detail"]), ([], 0, None))
        for query in ({"order": "other"}, {"page": True}, {"page": 0}, {"page": "1.5"},
                      {"task_key": "PRIVATE_ID"}, {"task_key": "00000000-0000-0000-0000-000000000000"}):
            with self.subTest(query=query), self.assertRaises(ValueError):
                task_report([], **query)


if __name__ == "__main__":
    unittest.main()
