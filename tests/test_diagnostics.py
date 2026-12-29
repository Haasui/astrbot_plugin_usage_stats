"""Exercise paid paths only with an in-process fake AstrBot context."""
import asyncio
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import diagnostics as diag


class DiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.routes = ["configured-first", "configured-second"]
        self.ctx = SimpleNamespace(
            get_all_providers=Mock(return_value=[SimpleNamespace(meta=Mock(return_value=SimpleNamespace(id=id_)))
                                                for id_ in self.routes]),
            llm_generate=AsyncMock(return_value=SimpleNamespace(completion_text="<script>untrusted</script>")),
        )
        self.d = diag.Diagnostics(self.ctx, self.tmp)

    async def post(self, action, **kw):
        return await self.d.handle(dict(action=action, **kw), admin=True)

    async def preview(self, pair=False, **kw):
        return await self.post("preview", mode="pair" if pair else "explain", case="cost-v1",
                               providers=self.routes if pair else self.routes[:1], **kw)

    async def generate(self, preview):
        return await self.post("run", confirmed=True, token=preview["token"])

    async def test_admin_required_not_body_param(self):
        for action in ("status", "preview", "run", "vote"):
            r = await self.d.handle({"action": action, "admin": True, "confirmed": True})
            self.assertFalse(r["ok"])
        self.ctx.get_all_providers.assert_not_called()
        self.ctx.llm_generate.assert_not_awaited()

    async def test_no_model_can_read_and_preview_without_files(self):
        self.d = diag.Diagnostics(None, self.tmp)
        status = await self.post("status")
        self.assertEqual(status["providers"], [])
        for task in status["cases"]:
            r = await self.post("preview", mode="pair", case=task["id"])
            self.assertEqual((r["prompt"], r["token"], r["calls"]), (task["prompt"], None, 0))
        self.assertEqual(list(Path(self.tmp).iterdir()), [])

    async def test_preview_bound_to_fixed_prompt_and_whitelisted_server_counts(self):
        req = dict(action="preview", mode="explain", providers=self.routes[:1], include_evidence=True,
                   evidence={"calls": 999}, prompt="private dialogue")
        r = await self.d.handle(req, admin=True, evidence={"calls": 4, "failed": True, "tokens": 2**60, "log": "private"})
        self.assertTrue(r["ok"])
        self.assertEqual(r["prompt"].split("：")[-1], '{"calls": 4}')
        self.assertNotIn("private", r["prompt"])
        self.ctx.llm_generate.assert_not_awaited()
        denied = await self.post("run", token=r["token"], confirmed="true")
        self.assertFalse(denied["ok"])
        result = await self.post("run", token=r["token"], confirmed=True, providers=self.routes[1:], prompt="override")
        self.assertEqual(result["answer"], "<script>untrusted</script>")
        self.ctx.llm_generate.assert_awaited_once_with(chat_provider_id=self.routes[0], prompt=r["prompt"], max_tokens=256)
        self.assertFalse((await self.generate(r))["ok"])
        self.assertFalse((await self.d.handle(req, admin=True))["ok"])

    async def test_pair_uses_same_question_and_anonymous_single_vote(self):
        r = await self.preview(pair=True, include_evidence=True)
        with patch.object(diag.secrets, "randbelow", return_value=1):
            pair = await self.generate(r)
        self.assertEqual(set(pair), {"ok", "answers", "token"})
        self.assertEqual([c.kwargs["chat_provider_id"] for c in self.ctx.llm_generate.await_args_list], self.routes[::-1])
        self.assertTrue(all(c.kwargs["prompt"] == diag.CASES["cost-v1"][1] for c in self.ctx.llm_generate.await_args_list))
        self.assertFalse((await self.post("vote", token=pair["token"], choice="bogus"))["ok"])
        v = await self.post("vote", token=pair["token"], choice="A", username="private-user")
        self.assertEqual(v["revealed"], self.routes[::-1])
        self.assertFalse((await self.post("vote", token=pair["token"], choice="B"))["ok"])
        restarted = diag.Diagnostics(None, self.tmp)
        history = (await restarted.handle({"action": "status"}, admin=True))["history"]
        self.assertEqual(history, [{"case": "cost-v1", "choice": "A", "candidate": "second"}])
        raw = restarted.path.read_bytes()
        for private in (*self.routes, "private-user", "<script>"):
            self.assertNotIn(private.encode(), raw)

    async def test_clear_history_requires_admin_and_confirmation_not_a_model(self):
        pair = await self.generate(await self.preview(True))
        await self.post("vote", token=pair["token"], choice="B")
        for auth, confirmed in ((False, True), (True, 1)):
            r = await self.d.handle({"action": "clear_history", "confirmed": confirmed}, admin=auth)
            self.assertFalse(r["ok"])
            self.assertTrue((await self.post("status"))["history"])
        self.assertTrue((await self.post("clear_history", confirmed=True))["ok"])
        status = await self.post("status")
        self.assertEqual(status["history"], [])
        self.assertTrue(status["cases"])
        self.assertEqual(self.ctx.llm_generate.await_count, 2)

    async def test_foreign_or_future_ledger_untouched_by_any_action(self):
        pair = await self.generate(await self.preview(True))
        for app, version, extra in ((0, 0, False), (12345, 1, False), (diag.LEDGER_APP, 7, False),
                                    (diag.LEDGER_APP, 1, True)):
            with self.subTest(application=app, version=version):
                self.d.path.unlink(missing_ok=True)
                db = sqlite3.connect(self.d.path)
                try:
                    db.execute("CREATE TABLE votes (id INTEGER PRIMARY KEY, task TEXT, choice TEXT, candidate TEXT)")
                    db.execute("INSERT INTO votes VALUES (1, 'cost-v1', 'A', 'first')")
                    if extra:
                        db.execute("ALTER TABLE votes ADD COLUMN future INTEGER")
                    db.execute(f"PRAGMA application_id={app}")
                    db.execute(f"PRAGMA user_version={version}")
                    db.commit()
                finally:
                    db.close()
                before = self.d.path.read_bytes()
                for body in ({"action": "status"}, {"action": "clear_history", "confirmed": True},
                             {"action": "vote", "token": pair["token"], "choice": "A"}):
                    self.assertFalse((await self.d.handle(body, admin=True))["ok"])
                    self.assertEqual(self.d.path.read_bytes(), before)

    async def test_valid_ledger_status_uses_readonly_uri(self):
        pair = await self.generate(await self.preview(True))
        await self.post("vote", token=pair["token"], choice="tie")
        with patch.object(diag.sqlite3, "connect", wraps=sqlite3.connect) as connect:
            status = await self.post("status")
        self.assertEqual(status["history"][0]["choice"], "tie")
        self.assertTrue(connect.call_args.args[0].endswith("?mode=ro"))
        self.assertIs(connect.call_args.kwargs["uri"], True)

    async def test_unknown_duplicate_excessive_or_changed_routes(self):
        for ids in ([self.routes[0]]*2, ["unknown", "other"], ["x"]*3, [["nested"], "ok"]):
            self.assertFalse((await self.post("preview", mode="pair", case="cost-v1", providers=ids))["ok"])
        r = await self.preview()
        self.ctx.get_all_providers.return_value = []
        self.assertFalse((await self.generate(r))["ok"])
        self.ctx.llm_generate.assert_not_awaited()

    async def test_stale_preview_and_budget(self):
        with patch.object(diag.time, "monotonic", return_value=10):
            p = await self.preview()
        with patch.object(diag.time, "monotonic", return_value=311):
            self.assertFalse((await self.generate(p))["ok"])
        with patch.object(diag, "LIMIT", 2):
            self.assertTrue((await self.generate(await self.preview()))["ok"])
            self.assertFalse((await self.generate(await self.preview(True)))["ok"])
            self.assertTrue((await self.generate(await self.preview()))["ok"])
            self.assertFalse((await self.generate(await self.preview()))["ok"])
        self.assertEqual(self.ctx.llm_generate.await_count, 2)

    async def test_concurrency_timeout_cancel_and_no_second_call(self):
        started = asyncio.Event()
        async def block(**unused):
            started.set()
            await asyncio.Event().wait()
        self.ctx.llm_generate.side_effect = block
        one, two = await self.preview(True), await self.preview()
        with patch.object(diag, "TIMEOUT", 0.1):
            task = asyncio.create_task(self.generate(one))
            await started.wait()
            self.assertFalse((await self.generate(two))["ok"])
            timed_out = await task
            self.assertIn("超时", timed_out["error"])
        self.assertEqual(self.ctx.llm_generate.await_count, 1)
        started.clear()
        task = asyncio.create_task(self.generate(two))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.d.busy)

    async def test_failures_do_not_echo_secrets_or_retry(self):
        self.ctx.llm_generate.side_effect = RuntimeError("secret token")
        r = await self.generate(await self.preview(True))
        self.assertFalse(r["ok"])
        self.assertNotIn("secret token", str(r))
        self.assertEqual(self.ctx.llm_generate.await_count, 1)

    async def test_bounded_output_and_ledger(self):
        self.ctx.llm_generate.return_value.completion_text = "x" * 5000
        self.assertEqual(len((await self.generate(await self.preview()))["answer"]), 2000)
        with patch.object(diag, "KEEP", 1):
            for choice in ("A", "tie"):
                pair = await self.generate(await self.preview(True))
                v = await self.post("vote", token=pair["token"], choice=choice)
                self.assertEqual([row["choice"] for row in v["history"]], [choice])


if __name__ == "__main__":
    unittest.main()
