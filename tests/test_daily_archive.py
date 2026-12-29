"""Archive contract: bounded retained rows, explicit freeze, no raw-event copying."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from astrbot_plugin_usage_stats import daily_archive as archive
from astrbot_plugin_usage_stats.usage_analytics import analysis_window, analyze_attempts


class ArchiveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "daily.db"
        self.prices = AsyncMock(return_value=[{"model":"m", "provider":"p", "price_source":"manual",
                                              "input":10, "cache_read":1, "output":20}])
        self.rows = [{"plugin":None, "provider":"p", "model":"m", "status":"completed",
                      "input_other":10, "input_cached":0, "output":2, "secret":"secret-marker"}]
        async def read(context, days, *, end_day, prices):
            day = (date.fromisoformat(end_day) - timedelta(days=1)).isoformat()
            result = analyze_attempts([{**r, "created_at":day+"T07:11:22Z"} for r in self.rows], analysis_window(days, end_day), prices)
            for p in result["paths"]:
                p["samples"].append({"body":"secret-marker", "id":"secret-id", "umo":"secret-umo"})
            return result
        self.reader = AsyncMock(side_effect=read)
        p = patch.object(archive, "read_usage_analysis", self.reader)
        p.start()
        self.addCleanup(p.stop)

    async def act(self, action, **kwargs):
        return await archive.handle_archive(self.path, {"action":action, **kwargs}, context="bot", get_prices=self.prices)

    async def test_explicit_save_freezes_server_data_without_identifiers(self):
        self.assertEqual((await self.act("list"))["days"], [])
        self.assertFalse(self.path.exists())
        self.reader.assert_not_called()
        with self.assertRaises(ValueError):
            await self.act("save", day="2025-02-01", paths=self.rows)
        first = (await self.act("save", day="2025-02-01"))["archive"]
        self.assertEqual(first["metrics"]["tokens"], 12)
        self.assertAlmostEqual(first["metrics"]["estimated_usd"], .00014)
        self.assertEqual(first["paths"][0]["plugin"], None)
        self.assertEqual(self.reader.await_args.kwargs["end_day"], "2025-02-02")
        self.rows = []
        self.prices.return_value = []
        self.assertEqual((await self.act("save", day="2025-02-01"))["archive"], first)
        self.assertEqual((await self.act("get", day="2025-02-01"))["archive"], first)
        self.reader.assert_awaited_once()
        self.prices.assert_awaited_once()
        for forbidden in (b'secret-', b'07:11:22', b'"samples"', b'"created_at"'):
            self.assertNotIn(forbidden, self.path.read_bytes())

    async def test_partial_coverage_and_changed_tariffs(self):
        await self.act("save", day="2025-02-01")
        self.rows.append({**self.rows[0], "plugin":"other", "output":None})
        b = (await self.act("save", day="2025-02-02"))["archive"]
        self.assertEqual(b["metrics"]["usage_calls"], 1)
        c = (await self.act("compare", left="2025-02-01", right="2025-02-02"))["comparison"]
        self.assertEqual(c["delta"]["calls"], 1)
        self.assertIsNone(c["delta"]["tokens"])
        self.assertIsNone(c["delta"]["estimated_usd"])
        self.rows.pop()
        self.prices.return_value[0]["input"] *= 2
        await self.act("save", day="2025-02-03")
        c = (await self.act("compare", left="2025-02-01", right="2025-02-03"))["comparison"]
        self.assertFalse(c["same_price"])
        self.assertIsNone(c["delta"]["estimated_usd"])
        self.assertEqual(c["delta"]["tokens"], 0)
        self.assertNotEqual(c["before"]["estimated_usd"], c["after"]["estimated_usd"])

    async def test_missing_prices_and_parallel_idempotence(self):
        self.prices.return_value = []
        a,b = await asyncio.gather(*(self.act("save", day="2025-02-01") for _ in range(2)))
        self.assertEqual(a["archive"], b["archive"])
        self.assertIsNone(a["archive"]["metrics"]["estimated_usd"])
        self.assertEqual((await self.act("list"))["days"], ["2025-02-01"])

    async def test_unknown_schema_refuses_every_action_without_modification(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA user_version=99")
            db.execute("CREATE TABLE keep_me(id)")
        before = self.path.read_bytes()
        for action, args in (("list",{}), ("save",{"day":"2025-02-01"}), ("delete",{"day":"2025-02-01","confirm":True}), ("clear",{"confirm":True})):
            with self.assertRaises(ValueError):
                await self.act(action, **args)
        self.assertEqual(self.path.read_bytes(), before)
        self.reader.assert_not_called()

    async def test_truncation_zero_samples_and_capacity_fail_closed(self):
        self.rows *= 0
        with self.assertRaises(ValueError):
            await self.act("save", day="2025-02-01")
        self.assertFalse(self.path.exists())
        self.rows = [{"plugin":str(i), "provider":"p", "model":"m"} for i in range(101)]
        with self.assertRaises(ValueError):
            await self.act("save", day="2025-02-01")
        self.assertFalse(self.path.exists())
        self.reader.side_effect = None
        self.reader.return_value = {"available":False, "reason":"row_limit"}
        with self.assertRaises(ValueError):
            await self.act("save", day="2025-02-01")
        self.assertFalse(self.path.exists())

    async def test_capacity_and_explicit_deletion_scope(self):
        with patch.object(archive, "LIMIT_DAYS", 1):
            await self.act("save", day="2025-02-01")
            with self.assertRaises(ValueError):
                await self.act("save", day="2025-02-02")
            self.reader.assert_awaited_once()
        for action,args in (("delete",{"day":"2025-02-01"}), ("clear",{})):
            with self.assertRaises(ValueError):
                await self.act(action, **args, confirm=False)
        after = await self.act("delete", day="2025-02-01", confirm=True)
        self.assertEqual(after["days"], [])
        self.assertIn("不影响宿主", after["scope"])
        await self.act("save", day="2025-02-02")
        await self.act("save", day="2025-02-03")
        self.assertEqual((await self.act("clear",confirm=True))["days"], [])

    async def test_incompatible_days_and_future_day_rejected(self):
        with self.assertRaises(ValueError):
            await self.act("save", day="9999-01-01")
        self.reader.assert_not_called()
        for d in ("2025-02-01", "2025-02-02"):
            await self.act("save", day=d)
        with closing(sqlite3.connect(self.path)) as db, db:
            raw = json.loads(db.execute("SELECT payload FROM days ORDER BY day LIMIT 1").fetchone()[0])
            raw["policy"] = "different"
            db.execute("UPDATE days SET payload=? WHERE day=?", (json.dumps(raw),raw["day"]))
        with self.assertRaises(ValueError):
            await self.act("compare", left="2025-02-01", right="2025-02-02")


if __name__ == "__main__":
    unittest.main()
