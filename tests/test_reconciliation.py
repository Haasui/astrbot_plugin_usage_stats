"""Independent counts for the same interval; no real host, network, or persistent data."""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from astrbot_plugin_usage_stats import reconciliation as audit
from astrbot_plugin_usage_stats.event_store import EventStore
from astrbot_plugin_usage_stats.stats import Bucket, Usage


NOW = datetime(2025, 2, 8, 3, tzinfo=timezone.utc)


class WindowTests(unittest.TestCase):
    def test_shared_bounds(self):
        utc = audit.window_for("analysis", 7, now=NOW)
        self.assertEqual(utc["start"], "2025-02-01T00:00:00+00:00")
        self.assertEqual(utc["end"], "2025-02-08T00:00:00+00:00")
        today = audit.window_for("today", 1, now=NOW)
        prior = audit.window_for("yesterday", 1, now=NOW)
        self.assertEqual(prior["end"], today["start"])
        self.assertTrue(today["ongoing"])
        self.assertFalse(prior["ongoing"])
        self.assertEqual(audit.window_for("date", 1, prior["start"][:10], now=NOW), prior)
        for bad in ("", "2025-02-30", "2025-12-31", "20250201", None):
            with self.assertRaises(ValueError):
                audit.window_for("date", 1, bad, now=NOW)
        with self.assertRaises(ValueError):
            audit.window_for("all", 1, now=NOW)

    def test_daily_only_plugin_history_is_not_prorated(self):
        store = EventStore()
        self.addCleanup(store.close)
        data = {"p": {"2025-02-07": {"p|model": Bucket(calls=2, usage=Usage(800, 160, 40, 1, usage_reported=1))}}}
        whole = {"start": "2025-02-07T00:00:00+08:00", "end": "2025-02-08T00:00:00+08:00"}
        totals = store.reconciliation_totals(whole, data, set())
        self.assertEqual((totals["calls"], totals["tokens"], totals["excluded"]), (2, 1000, 0))
        self.assertTrue(totals["incomplete"])
        part = store.reconciliation_totals(audit.window_for("analysis", 1, now=NOW), data, set())
        self.assertEqual((part["calls"], part["tokens"], part["excluded"]), (0, None, 2))

    def test_no_usage_is_not_reported_zero(self):
        missing = audit.summarize([(False, None, "aborted", None, None, None)])
        zero = audit.summarize([(False, None, "error", 0, 0, 0)])
        self.assertEqual(missing["home_tokens"], 0)
        self.assertIsNone(missing["complete"]["tokens"])
        self.assertIsNone(missing["gap_tokens"])
        self.assertEqual(zero["gap_tokens"], 0)
        self.assertEqual(zero["complete"], {"calls": 1, "tokens": 0})
        self.assertEqual(zero["interrupted"], {"calls": 1, "tokens": 0})
        self.assertIsNone(audit.summarize([])["complete"]["tokens"])


class HostLedgerTests(unittest.IsolatedAsyncioTestCase):
    async def test_aggregate_projection_and_limits(self):
        try:
            import sqlalchemy as sa
        except ImportError:
            self.skipTest("requires optional host dependency sqlalchemy")
        engine = sa.create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        meta = sa.MetaData()
        def ledger(name, kind):
            return sa.Table(name, meta, sa.Column("created_at", sa.DateTime), sa.Column(kind, sa.String),
                            sa.Column("status", sa.String), sa.Column("umo", sa.String),
                            *(sa.Column(k, sa.Integer) for k in ("token_input_other", "token_input_cached", "token_output")))
        req, old = ledger("chat_request_stats", "plugin_id"), ledger("provider_stats", "agent_type")
        meta.create_all(engine)
        start = datetime(2025, 2, 7)
        def item(other, cached, output, plugin=None, status="completed", stamp=start):
            return dict(created_at=stamp, status=status, plugin_id=plugin, token_input_other=other,
                        token_input_cached=cached, token_output=output, umo="private-user")
        with engine.begin() as conn:
            conn.execute(req.insert(), [item(800, 160, 40, "private-plugin"), item(20, 3, 2, status="aborted"),
                item(10, 0, 5, status="error"), item(None, None, None), item(None, 40, 20), item(-1, 0, 2),
                item(10, 0, 2, "haasui/astrbot_plugin_usage_stats"), item(999, 0, 0, stamp=start + timedelta(days=1)),
                item(999, 0, 0, stamp=start - timedelta(microseconds=1))])
            conn.execute(old.insert(), [dict(created_at=start, agent_type=kind, token_input_other=3000,
                                              token_input_cached=0, token_output=0) for kind in ("internal", "external")])
            conn.exec_driver_sql("PRAGMA query_only = ON")
            async def execute(query):
                self.assertNotIn("umo", str(query))
                return conn.execute(query)
            @asynccontextmanager
            async def session():
                yield NS(execute=execute)
            host = NS(get_db=lambda: NS(inited=True, get_db=session))
            window = audit.window_for("analysis", 1, now=NOW)
            with patch.dict(sys.modules, {"astrbot.core.db.po": NS(ChatRequestStat=req.c, ProviderStat=old.c)}):
                result = await audit.read_host_totals(host, window)
                self.assertTrue(result["available"], result)
                self.assertEqual(result["home_tokens"], 4113)
                self.assertEqual(result["gap_tokens"], 3073)
                self.assertEqual(result["complete"], {"calls": 3, "tokens": 1040})
                self.assertEqual(result["legacy"]["tokens"], 3000)
                self.assertEqual(result["experiment"]["tokens"], 12)
                self.assertEqual(result["partial"], {"calls": 2, "tokens": 61})
                self.assertEqual(result["absent"], 1)
                self.assertEqual(result["interrupted"], {"calls": 2, "tokens": 40})
                self.assertNotIn("private", json.dumps(result))
                with patch.object(audit, "ROW_LIMIT", 7):
                    self.assertEqual((await audit.read_host_totals(host, window))["reason"], "row_limit")
                self.assertFalse((await audit.read_host_totals(NS(get_db=lambda: NS(inited=False)), window))["available"])
                def broken():
                    raise RuntimeError("private")
                failure = await audit.read_host_totals(NS(get_db=broken), window)
                self.assertEqual(failure, {"available": False, "reason": "error"})
