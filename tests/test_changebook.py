"""Opt-in local changebook: comparison, privacy, data guard and concurrent writes."""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from astrbot_plugin_usage_stats import changebook as cb


def marker(label="升级插件"):
    return {"action": "add_marker", "marker": {"category": "plugin", "label": label, "at": 86400}}


def snapshot(n=4, **overrides):
    m = {"calls": n, "completed": n, "aborted": 0, "errors": 0, "unknown_status": 0,
         "priced_calls": n, "usage_calls": n, "tokens": n * 10 if n else None,
         "estimated_usd": n * 0.05 if n else None}
    return {"action": "save_snapshot", "snapshot": {"source": "host_attempts_v1", "timezone": "UTC", "days": 1,
            "start": "2025-01-01", "end": "2025-01-02", "metrics": m, **overrides}}


class ChangebookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "变更簿.sqlite3"
        self.book = cb.Changebook(self.path)
        self.list = {"action": "list"}

    def save(self, body):
        seen = {v["id"] for v in self.book.handle(self.list)["snapshots"]}
        return next(v["id"] for v in self.book.handle(body)["snapshots"] if v["id"] not in seen)

    def compare(self, a, b):
        return self.book.handle({"action": "compare", "before": a, "after": b})

    def test_no_auto_creation_and_lifecycle(self):
        self.assertEqual(self.book.handle(self.list), {"markers": [], "snapshots": []})
        self.assertFalse(self.path.exists())
        first = self.book.handle(marker())["markers"][0]
        self.assertEqual(first["at"], 86400)
        key = self.save(snapshot())
        fresh = cb.Changebook(self.path)
        self.assertEqual(fresh.handle(self.list)["snapshots"][0]["id"], key)
        self.assertEqual(fresh.handle({"action": "delete", "id": first["id"]})["markers"], [])
        self.assertEqual(fresh.handle({"action": "delete", "id": key})["snapshots"], [])
        with self.assertRaises(ValueError):
            fresh.handle({"action": "delete", "id": key})

    def test_delta_requires_same_scope_and_measured_samples(self):
        a = self.save(snapshot())
        b = self.save(snapshot(7, start="2025-01-02", end="2025-01-03"))
        delta = self.compare(a, b)["delta"]
        self.assertEqual((delta["calls"], delta["tokens"]), (3, 30))
        self.assertIsNone(delta["estimated_usd"])
        self.assertEqual(self.compare(b, a)["delta"]["calls"], -3)
        partial = snapshot(7)
        partial["snapshot"]["metrics"].update(usage_calls=5, priced_calls=4, tokens=20)
        self.assertIsNone(self.compare(a, self.save(partial))["delta"]["tokens"])
        wide = self.save(snapshot(8, days=7, end="2025-01-08"))
        self.assertEqual(self.compare(a, wide), {"state": "scope_mismatch", "delta": {}})
        self.assertEqual(self.compare(a, self.save(snapshot(0))), {"state": "no_samples", "delta": {}})
        with self.assertRaises(ValueError):
            self.compare(a, a)

    def test_unknown_fields_rejected_at_every_layer_before_io(self):
        for target in (None, "snapshot", "metrics"):
            body = snapshot()
            obj = body if target is None else body["snapshot"] if target == "snapshot" else body["snapshot"]["metrics"]
            obj["prompt"] = "not allowed"
            with self.subTest(target=target), self.assertRaises(ValueError):
                self.book.handle(body)
        for body in [None, [], {"action": []}, marker(" "), marker("x" * 49), marker("a\nb"),
                     snapshot(timezone="local"), snapshot(source="raw"), snapshot(end="2025-01-04"),
                     snapshot(days=True), snapshot(start="invalid"), snapshot(start="2099-01-01", end="2099-01-02")]:
            with self.subTest(body=body), self.assertRaises(ValueError):
                self.book.handle(body)
        for field, val in [("calls", True), ("completed", 9), ("tokens", None), ("priced_calls", 5),
                           ("estimated_usd", float("nan")), ("estimated_usd", -1), ("tokens", 2**54)]:
            body = snapshot()
            body["snapshot"]["metrics"][field] = val
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.book.handle(body)
        self.assertFalse(self.path.exists())

    def test_quota_is_atomic_under_competing_instances(self):
        def attempt(i):
            try:
                cb.Changebook(self.path).handle(marker(str(i)))
                return True
            except ValueError:
                return False
        with patch.dict(cb.LIMITS, marker=3, snapshot=1), ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(attempt, range(12))), 3)
            self.save(snapshot())
            with self.assertRaises(ValueError):
                self.book.handle(snapshot())
        self.assertEqual(len(self.book.handle(self.list)["markers"]), 3)

    def test_future_schema_and_foreign_objects_are_never_overwritten(self):
        self.book.handle(marker())
        for sql in ["PRAGMA user_version=2", "PRAGMA application_id=0", "CREATE TABLE foreign_data (raw TEXT)"]:
            with closing(sqlite3.connect(self.path)) as conn, conn:
                conn.execute("PRAGMA user_version=1")
                conn.execute(f"PRAGMA application_id={cb.APP_ID}")
                conn.execute(sql)
            before = self.path.read_bytes()
            for body in [self.list, marker(), {"action": "delete", "id": "a" * 32}]:
                with self.assertRaises(cb.ChangebookUnavailable):
                    self.book.handle(body)
                self.assertEqual(self.path.read_bytes(), before)

    def test_invalid_stored_payload_fails_closed_without_leaking_data(self):
        key = self.save(snapshot())
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE entries SET payload=? WHERE id=?", (json.dumps({"prompt": "private_text"}), key))
        for body in [marker(), self.list, {"action": "delete", "id": key}]:
            with self.assertRaises(cb.ChangebookUnavailable) as caught:
                self.book.handle(body)
            self.assertNotIn("private_text", str(caught.exception))
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM entries").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
