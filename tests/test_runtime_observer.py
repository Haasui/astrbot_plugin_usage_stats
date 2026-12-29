"""Passive runtime observation must not wake hosts, retain bodies or infer delivery."""

import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager, closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from astrbot_plugin_usage_stats import runtime_observer as observer
from astrbot_plugin_usage_stats.runtime_store import TRACE_LIMIT

NOW = 1_800_000_000
SECRET = "SECRET-BODY-ID-PATH-TOOL"


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "trace #1.db"
        self.context = SimpleNamespace(
            get_config=Mock(return_value={"trace_db_path": str(self.path), "trace_enable": True}),
            get_event_queue=Mock(return_value=SimpleNamespace(qsize=lambda: 0)),
        )

    def seed(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                PRAGMA application_id=1095980114;
                CREATE TABLE trace_meta(version); INSERT INTO trace_meta VALUES (1);
                CREATE TABLE traces(trace_id TEXT PRIMARY KEY, start_ns INTEGER, state TEXT, data TEXT);
                CREATE INDEX traces_time ON traces(start_ns DESC,trace_id DESC);
                CREATE TABLE spans(trace_id TEXT, data TEXT); CREATE INDEX spans_trace ON spans(trace_id);
                CREATE TABLE events(trace_id TEXT, data TEXT); CREATE INDEX events_trace ON events(trace_id);
            """)

    def add_root(self, db, ident, second=NOW-1, *, wake=False, truncated=False):
        attrs = {"astrbot.kind": "agent_wakeup" if wake else "message", "astrbot.message_outline": SECRET}
        if wake:
            attrs.update({"astrbot.source": "cron", "astrbot.source_id": SECRET})
        data = json.dumps({"attributes": attrs, "truncated": truncated, "has_commands": not wake})
        db.execute("INSERT INTO traces VALUES(?,?,?,?)", (ident, second * 10**9, "completed", data))

    async def report(self, **kwargs):
        return await observer.read_runtime(self.context, enabled=True, days=1, now=NOW, **kwargs)

    @staticmethod
    def counts(section):
        return {r["key"]: r["count"] for r in section["rows"]}

    async def test_off_never_touches_host(self):
        for value in (False, None, "true", 1):
            result = await observer.read_runtime(self.context, enabled=value)
            self.assertFalse(result["enabled"])
            self.assertEqual((result["examples"], result["activity"]["cells"]), ([], []))
            self.assertTrue(all(s["status"] == "disabled" and not s["rows"] for s in result["sections"].values()))
        self.context.get_config.assert_not_called()
        self.context.get_event_queue.assert_not_called()
        self.assertFalse(self.path.exists())

    async def test_trace_identity_projection_and_negative_evidence(self):
        self.seed()
        with closing(sqlite3.connect(self.path)) as db, db:
            # Identical timestamps do not imply a join. The reply belongs only to the message.
            self.add_root(db, SECRET + "-cron", wake=True)
            self.add_root(db, "message", second=NOW-1)
            self.add_root(db, "too-old", second=NOW-86401)
            self.add_root(db, "upper-bound", second=NOW)
            for _ in range(3):
                db.execute("INSERT INTO events VALUES(?,?)", ("message", json.dumps({"name":"response_sent", "body":SECRET})))
            for kind, runner, end, status in [("agent", "dify", "1", 1), ("agent", SECRET, "2", 1),
                                              ("tool", None, "3", 1), ("tool", None, None, 0), ("tool", None, "4", 2)]:
                db.execute("INSERT INTO spans VALUES(?,?)", (SECRET + "-cron", json.dumps({
                    "end_time_unix_nano":end, "status":{"code":status, "message":SECRET}, "name":SECRET,
                    "attributes":{"astrbot.kind":kind, "astrbot.runner_type":runner, "astrbot.tool_args":SECRET},
                })))
        original = self.path.read_bytes()
        with patch.object(observer, "_cron_counts", AsyncMock(return_value={"job_dispatched":1})):
            r = await self.report()
        s = r["sections"]
        self.assertEqual(self.counts(s["messages"]), {"message":1, "wakeup":1, "command":1})
        self.assertEqual(self.counts(s["delivery"]), {"marked":1, "unconfirmed":1})
        self.assertEqual(self.counts(s["tasks"]), {"job_dispatched":1, "wake":1, "wake_closed":1, "wake_agent":1, "wake_send":0})
        self.assertEqual(self.counts(s["workflow"]), {"dify":1, "other":1})
        self.assertEqual(self.counts(s["tools"]), {"closed":1, "open":1, "error":1})
        self.assertEqual(self.counts(s["load"]), {"peak_hour":2, "queue":0})
        self.assertNotIn(SECRET, json.dumps(r))
        self.assertEqual(self.path.read_bytes(), original)
        self.assertCountEqual(r["examples"], [
            dict(kind="message", command=True, runner=False, tools=0, sent=True, state="closed"),
            dict(kind="cron", command=False, runner=True, tools=3, sent=False, state="closed"),
        ])

    async def test_missing_cold_or_foreign_db_keeps_independent_sources(self):
        for foreign in (False, True):
            if foreign:
                with closing(sqlite3.connect(self.path)) as db:
                    db.execute("CREATE TABLE private(value)")
            with patch.object(observer, "_cron_counts", AsyncMock(side_effect=ValueError(SECRET))):
                r = await self.report()
            self.assertEqual(self.path.exists(), foreign)
            self.assertEqual(r["sections"]["delivery"]["status"], "unavailable")
            self.assertEqual(r["sections"]["tasks"]["rows"], [])
            self.assertEqual(r["sections"]["load"]["status"], "partial")
            self.assertEqual(self.counts(r["sections"]["load"]), {"queue":0})
            self.assertNotIn(SECRET, json.dumps(r))

    async def test_empty_retention_is_not_a_delivery_failure(self):
        self.seed()
        r = await self.report()
        self.assertEqual(r["sections"]["delivery"]["status"], "empty")
        self.assertEqual(self.counts(r["sections"]["health"])["sample"], 0)

    async def test_cap_and_truncation_are_exposed(self):
        self.seed()
        with closing(sqlite3.connect(self.path)) as db, db:
            for n in range(TRACE_LIMIT + 1):
                self.add_root(db, str(n), second=NOW-1-n, truncated=n==0)
        r = await self.report()
        self.assertEqual(r["sections"]["messages"]["status"], "partial")
        health = self.counts(r["sections"]["health"])
        self.assertEqual((health["sample"], health["truncated"]), (TRACE_LIMIT, 1))
        self.assertIn(str(TRACE_LIMIT), r["sections"]["messages"]["note"])

    async def test_examples_are_recent_anonymous_and_activity_uses_utc(self):
        # 2026-01-04 23:59:59 (Sunday), followed by Monday in UTC.
        monday = 1767571200
        self.seed()
        with closing(sqlite3.connect(self.path)) as db, db:
            for i in range(10):
                self.add_root(db, SECRET + str(i), second=monday - 1 + i, wake=i == 0)
            db.execute("UPDATE traces SET state='interrupted' WHERE trace_id=?", (SECRET + "9",))
            for cat in ("listener", "hook", "command", "llm_tool", SECRET):
                blob = json.dumps({"name": SECRET, "attributes": {
                    "astrbot.kind":"plugin_handler", "astrbot.handler_category":cat,
                }})
                db.execute("INSERT INTO spans VALUES(?,?)", (SECRET + "9", blob))
        r = await observer.read_runtime(self.context, enabled=True, days=1, now=monday + 10)
        self.assertEqual(len(r["examples"]), 8)
        self.assertEqual(r["examples"][0]["state"], "interrupted")
        self.assertTrue(all(row["kind"] == "message" for row in r["examples"]))
        self.assertEqual(r["activity"], dict(timezone="UTC", block_hours=4, cells=[
            dict(weekday=1, hour=0, count=9), dict(weekday=7, hour=20, count=1),
        ]))
        self.assertEqual({key: n for key,n in self.counts(r["sections"]["messages"]).items()
                          if key.startswith("handler_")}, {"handler_" + k:1 for k in
                          ("listener", "hook", "command", "llm_tool", "other")})
        self.assertNotIn(SECRET, json.dumps(r))

    async def test_scheduler_statement_queries_only_aggregated_status(self):
        try:
            from sqlalchemy import column, create_engine, table
        except ImportError:
            self.skipTest("optional host SQLAlchemy dependency is not installed")
        jobs = table("cron_jobs", column("status"), column("payload"))
        po = SimpleNamespace(CronJob=SimpleNamespace(status=jobs.c.status))
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE cron_jobs(status TEXT,payload TEXT)")
            conn.exec_driver_sql("INSERT INTO cron_jobs VALUES (?,?)", [("failed", SECRET), ("failed", SECRET), (SECRET, SECRET)])
            async def execute(stmt):
                self.assertNotIn("payload", str(stmt))
                self.assertNotIn("job_id", str(stmt))
                return conn.execute(stmt)

            @asynccontextmanager
            async def session():
                yield SimpleNamespace(execute=execute)

            db = SimpleNamespace(inited=True, get_db=session)
            ctx = SimpleNamespace(get_db=lambda: db)
            with patch.dict(sys.modules, {"astrbot.core.db.po": po}):
                self.assertEqual(await observer._cron_counts(ctx), {"job_failed":2, "job_other":1})
                db.inited = False
                db.get_db = Mock(side_effect=AssertionError("cold database accessed"))
                with self.assertRaises(ValueError):
                    await observer._cron_counts(ctx)
                db.get_db.assert_not_called()

    async def test_cancellation_propagates(self):
        with patch.object(observer, "_cron_counts", AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await self.report()
