"""The optional host ledger projects only fields allowed in the read-only view."""

from __future__ import annotations

import asyncio
import importlib
import sys
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_integration import host_modules


PO_MODULE = "astrbot.core.db.po"
COLUMNS = (
    "created_at", "provider_id", "provider_model", "plugin_id", "status",
    "token_input_other", "token_input_cached", "token_output",
)
UNSUPPORTED = {"available": False, "rows": [], "reason": "unsupported"}
ERROR = {"available": False, "rows": [], "reason": "error"}


class HostUsageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        modules = host_modules()
        host_patch = patch.dict(sys.modules, modules)
        host_patch.start()
        self.addCleanup(host_patch.stop)
        module_name = "astrbot_plugin_usage_stats.main"
        self.main = importlib.import_module(module_name)
        self.addCleanup(sys.modules.pop, module_name, None)
        self.web = modules["astrbot.api.web"]
        self.web.request = SimpleNamespace(username="admin", query={"limit": 999})
        defaults = vars(SimpleNamespace(**{column: column for column in COLUMNS}))
        self.model = SimpleNamespace(**defaults, id=SimpleNamespace(desc=Mock(return_value="id DESC")))
        self.select = Mock()
        self.statement = self.select.return_value.order_by.return_value.limit.return_value
        self.orm = {
            PO_MODULE: SimpleNamespace(ChatRequestStat=self.model),
            "sqlalchemy": SimpleNamespace(select=self.select),
        }
        self.execute = AsyncMock(return_value=SimpleNamespace(all=Mock(return_value=[])))
        self.sessions_opened = 0
        self.sessions_closed = 0
        self.database = SimpleNamespace(get_db=self.session)
        self.context = SimpleNamespace(get_db=Mock(return_value=self.database), register_web_api=Mock())
        self.plugin = self.main.UsageStatsPlugin(self.context)

    @asynccontextmanager
    async def session(self):
        self.sessions_opened += 1
        try:
            yield SimpleNamespace(execute=self.execute)
        finally:
            self.sessions_closed += 1

    async def test_projection_order_limit_and_no_bookkeeping(self):
        source = dict(zip(COLUMNS, (datetime(2026, 1, 2, 3, 4), "provider", "model/v1", "plugin", "completed", 2, 0, 7)))
        source.update(umo="private origin", conversation_id="private session", text="private prompt")

        def result_from_projection():
            return [tuple(source[column] for column in self.select.call_args.args)]

        self.execute.return_value.all.side_effect = result_from_projection
        with patch.dict(sys.modules, self.orm):
            response = await self.plugin.api_host_usage()
        self.assertEqual(response["data"], {"available": True, "rows": [{
            "created_at": "2026-01-02T03:04:00Z", "provider_id": "provider", "model": "model/v1",
            "plugin_id": "plugin", "status": "completed", "input_other": 2, "input_cached": 0, "output": 7,
        }]})
        self.select.assert_called_once_with(*COLUMNS)
        self.model.id.desc.assert_called_once_with()
        self.select.return_value.order_by.assert_called_once_with("id DESC")
        self.select.return_value.order_by.return_value.limit.assert_called_once_with(50)
        self.execute.assert_awaited_once_with(self.statement)
        self.assertEqual((self.sessions_opened, self.sessions_closed), (1, 1))
        self.assertEqual(self.plugin._run_calls, 0)
        self.assertEqual(self.plugin._calls, [])
        self.assertEqual(self.plugin._event_queue, [])

    async def test_nulls_invalid_fields_and_offset_time(self):
        self.execute.return_value.all.return_value = [
            (None, "", "  ", None, "unrecognized private status", None, -1, True),
            (datetime(2026, 1, 2, 3, 4, tzinfo=timezone(timedelta(hours=8))), "p", "m", None, "aborted", 0, None, None),
            (None, "p", "m", "plugin", "error", None, None, None),
        ]
        with patch.dict(sys.modules, self.orm):
            response = await self.plugin.api_host_usage()
        rows = response["data"]["rows"]
        self.assertEqual(rows[0], dict.fromkeys((
            "created_at", "provider_id", "model", "plugin_id", "status", "input_other", "input_cached", "output",
        )))
        self.assertEqual(rows[1]["created_at"], "2026-01-01T19:04:00Z")
        self.assertEqual(rows[1]["status"], "aborted")
        self.assertIsNone(rows[1]["plugin_id"])
        self.assertEqual(rows[1]["input_other"], 0)
        self.assertEqual(rows[2]["status"], "error")

    async def test_empty_ledger_is_available(self):
        with patch.dict(sys.modules, self.orm):
            response = await self.plugin.api_host_usage()
        self.assertEqual(response["data"], {"available": True, "rows": []})

    async def test_missing_orm_or_database_capability_is_unsupported(self):
        for modules in (
            {**self.orm, PO_MODULE: None},
            {**self.orm, PO_MODULE: SimpleNamespace(ChatRequestStat=SimpleNamespace())},
            {**self.orm, "sqlalchemy": None},
        ):
            with self.subTest(modules=modules), patch.dict(sys.modules, modules):
                response = await self.plugin.api_host_usage()
                self.assertEqual(response["data"], UNSUPPORTED)
        self.database.inited = False
        for database in (None, self.database):
            self.context.get_db.return_value = database
            with self.subTest(database=database), patch.dict(sys.modules, self.orm):
                response = await self.plugin.api_host_usage()
                self.assertEqual(response["data"], UNSUPPORTED)
        self.assertEqual(self.sessions_opened, 0)
        self.execute.assert_not_awaited()

    async def test_read_failure_keeps_private_exception_out_of_response(self):
        self.execute.side_effect = OSError("private DB path and session ID")
        with patch.dict(sys.modules, self.orm):
            response = await self.plugin.api_host_usage()
        self.assertEqual(response["data"], ERROR)
        self.assertEqual((self.sessions_opened, self.sessions_closed), (1, 1))

    async def test_cancelled_read_closes_session_and_propagates_cancellation(self):
        self.execute.side_effect = asyncio.CancelledError
        with patch.dict(sys.modules, self.orm), self.assertRaises(asyncio.CancelledError):
            await self.plugin.api_host_usage()
        self.assertEqual((self.sessions_opened, self.sessions_closed), (1, 1))

    async def test_registration_is_get_only_and_unauthenticated_requests_do_not_query(self):
        with patch.dict(sys.modules, {PO_MODULE: None, "sqlalchemy": None}):
            self.plugin._register_view()
        registrations = [call.args for call in self.context.register_web_api.call_args_list]
        host_routes = [args for args in registrations if args[0].endswith("/host_usage")]
        (path, handler, methods, _description), = host_routes
        self.assertEqual(path, f"/{self.main.PLUGIN_NAME}/host_usage")
        self.assertEqual(methods, ["GET"])
        self.web.request.username = None
        with patch.dict(sys.modules, self.orm):
            response = await handler()
        self.assertEqual(response["http_status"], 401)
        self.context.get_db.assert_not_called()
        self.select.assert_not_called()


if __name__ == "__main__":
    unittest.main()
