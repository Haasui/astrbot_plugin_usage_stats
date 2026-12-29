"""Offline only: fake AstrBot providers, clock and HTTP transport."""

import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import provider_balance as balance


DEEPSEEK = "https://api.deepseek.com/v1"
OPENROUTER = "https://openrouter.ai/api/v1"
FAKE_KEY = "example-only-not-a-credential"
PRIVATE = "identity@example.invalid"
DS_BODY = json.dumps({
    "is_available": False,
    "balance_infos": [
        {"currency": "CNY", "total_balance": "0.00", "granted_balance": "0.00"},
        {"currency": "USD", "total_balance": "-0.00001"},
    ],
    "user": PRIVATE, "raw": FAKE_KEY,
}).encode()


def provider(name="主渠道/模型", base=DEEPSEEK):
    router = base == OPENROUTER
    return SimpleNamespace(
        provider_config={
            "id": name, "api_base": base, "enable": True, "provider_type": "chat_completion",
            "type": "openrouter_chat_completion" if router else "openai_chat_completion",
            "provider": "openrouter" if router else "deepseek", "key": ["other-example", FAKE_KEY],
            "custom_headers": {"X-Test": PRIVATE}, "proxy": "http://proxy.invalid",
        },
        client=SimpleNamespace(base_url=base + "/"),
        get_current_key=Mock(return_value=FAKE_KEY), get_keys=Mock(), set_key=Mock(),
    )


class BalanceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ds = provider()
        self.router = provider("备用", OPENROUTER)
        self.routes = [self.ds, self.router]
        self.context = SimpleNamespace(get_all_providers=Mock(return_value=self.routes))
        self.monitor = balance.BalanceMonitor(self.context)
        self.now = 1000
        clock = SimpleNamespace(monotonic=lambda: self.now, time=lambda: 1700000000 + self.now)
        self.enterContext(patch.object(balance, "time", clock))
        self.http = MagicMock()
        self.enterContext(patch.dict(sys.modules, {"aiohttp": self.http}))
        self.session = self.http.ClientSession.return_value.__aenter__.return_value
        self.session.get = MagicMock()  # aiohttp get() returns an async context manager, not a coroutine.
        self.response = self.session.get.return_value.__aenter__.return_value
        self.response.status, self.response.headers = 200, {}
        self.body = DS_BODY

        async def chunks(size):
            for pos in range(0, len(self.body), size):
                yield self.body[pos:pos + size]

        self.response.content.iter_chunked = Mock(side_effect=chunks)

    def assert_private(self, result):
        text = json.dumps(result, ensure_ascii=False, allow_nan=False) + repr(self.monitor._states)
        for secret in (FAKE_KEY, PRIVATE, "other-example", "proxy.invalid"):
            self.assertNotIn(secret, text)

    async def test_snapshot_does_not_read_keys_or_make_requests(self):
        result = await self.monitor.snapshot()
        self.assertEqual(result["ttl_seconds"], 900)
        self.assertEqual(result["cooldown_seconds"], 60)
        self.assertFalse(result["truncated"])
        self.assertEqual(result["providers"][0], {
            "provider_id": "主渠道/模型", "vendor": "deepseek", "status": "idle", "error": "",
            "balances": [], "available": None, "updated_at": 0, "attempted_at": 0,
            "stale": False, "retry_after": 0,
        })
        self.assertEqual(result["providers"][1]["vendor"], "openrouter")
        for route in self.routes:
            route.get_current_key.assert_not_called()
        self.http.ClientSession.assert_not_called()
        self.assert_private(result)

    async def test_selected_deepseek_only_fixed_url_no_mutation_or_double_counting(self):
        self.routes.append(provider("共享同一账户"))
        result = await self.monitor.refresh("主渠道/模型")
        self.assertTrue(result["ok"], result)
        self.http.ClientSession.assert_called_once_with(trust_env=False, auto_decompress=False)
        self.session.get.assert_called_once_with(
            "https://api.deepseek.com/user/balance", allow_redirects=False,
            headers={"Authorization": "Bearer " + FAKE_KEY, "Accept": "application/json",
                     "Accept-Encoding": "identity"},
        )
        self.ds.get_current_key.assert_called_once_with()
        self.ds.get_keys.assert_not_called()
        self.ds.set_key.assert_not_called()
        self.assertEqual(self.ds.provider_config["key"], ["other-example", FAKE_KEY])
        self.router.get_current_key.assert_not_called()
        self.routes[-1].get_current_key.assert_not_called()
        row = result["providers"][0]
        self.assertEqual(row["status"], "ok")
        self.assertFalse(row["available"])
        self.assertEqual(row["balances"], [
            {"currency": "CNY", "amount": "0.00"}, {"currency": "USD", "amount": "-0.00001"},
        ])
        row["balances"][0]["amount"] = "changed"
        second = await self.monitor.refresh("共享同一账户")
        self.assertEqual(second["providers"][0]["balances"], second["providers"][2]["balances"])
        self.assertNotIn("total", second)
        self.assert_private(second)

    async def test_openrouter_exact_purchased_credit_difference_not_grants_or_key_limits(self):
        self.body = (b'{"data":{"total_credits":0.3,"total_usage":0.1,"grant_credits":9,'
                     b'"grant_usage":2,"limit_remaining":19,"email":"identity@example.invalid"}}')
        result = await self.monitor.refresh("备用")
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.session.get.call_args.args, ("https://openrouter.ai/api/v1/credits",))
        self.assertFalse(self.session.get.call_args.kwargs["allow_redirects"])
        row = result["providers"][1]
        self.assertEqual(row["balances"], [{"currency": "USD", "amount": "0.2"}])
        self.assertIsNone(row["available"])
        self.assert_private(result)
        self.now += 60
        self.body = b'{"data":{"total_credits":2,"total_usage":2.005}}'
        row = (await self.monitor.refresh("备用"))["providers"][1]
        self.assertEqual(row["balances"], [{"currency": "USD", "amount": "-0.005"}])

    async def test_official_compatible_and_responses_templates(self):
        root = provider("原生", "https://api.deepseek.com")
        self.ds.provider_config.update(type="openai_responses", provider="openai")
        self.router.provider_config.update(type="openai_chat_completion", provider="openai")
        anthropic = provider("兼容", "https://api.deepseek.com/anthropic")
        anthropic.provider_config.update(type="anthropic_chat_completion", provider="anthropic")
        self.routes.extend([root, anthropic])
        self.assertEqual(len((await self.monitor.snapshot())["providers"]), 4)

    async def test_block_nonofficial_and_mismatched_config_or_live_address_before_reading_key(self):
        self.routes.clear()
        for index, address in enumerate([
            "http://api.deepseek.com/v1", "https://api.deepseek.com.invalid/v1",
            "https://api.deepseek.com@proxy.invalid/v1", "https://user:pass@api.deepseek.com/v1",
            "https://api.deepseek.com:8443/v1", DEEPSEEK + "?token=x", DEEPSEEK + "#",
            DEEPSEEK + "//", DEEPSEEK + "/../v1", "https://openrouter.ai/api/v1/relay",
            "https://relay.invalid/api.deepseek.com/v1", "https://proxy.invalid", "", None, OPENROUTER,
        ]):
            for which in ("config", "client", "both"):
                route = provider(f"deepseek-{index}-{which}")
                if which != "client":
                    route.provider_config["api_base"] = address
                if which != "config":
                    route.client.base_url = address
                self.routes.append(route)
        for key, value in [("provider", "relay"), ("type", "openrouter_chat_completion"),
                           ("custom_headers", {"AUTHORIZATION": FAKE_KEY}),
                           ("base_url", OPENROUTER), ("enable", False), ("api_version", "azure")]:
            route = provider(key)
            route.provider_config[key] = value
            self.routes.append(route)
        override = provider("自定义路由")
        override.request_headers = {"Host": "proxy.invalid"}
        self.routes.append(override)
        missing = provider("无客户端")
        del missing.client
        self.routes.extend([missing, provider("重复"), provider("重复", OPENROUTER),
                            provider("x" * 129), provider("换行\n"), provider(PRIVATE)])
        self.assertEqual((await self.monitor.snapshot())["providers"], [])
        for route in self.routes:
            result = await self.monitor.refresh(route.provider_config["id"])
            self.assertFalse(result["ok"])
            route.get_current_key.assert_not_called()
            self.assert_private(result)
        self.http.ClientSession.assert_not_called()

    async def test_only_displayed_ids_can_refresh_and_unknown_inputs_are_not_echoed(self):
        self.routes[:] = [provider(str(i)) for i in range(51)]
        result = await self.monitor.snapshot()
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["providers"]), 50)
        for name in ("50", None, 1, {}, ["0"], "", PRIVATE):
            result = await self.monitor.refresh(name)
            self.assertFalse(result["ok"])
            self.assert_private(result)
        self.http.ClientSession.assert_not_called()

    async def test_invalid_missing_or_changed_credentials_are_never_substituted(self):
        for key in (None, "", "  ", "hidden\r\nX: value", "${UNRESOLVED}", "not-configured"):
            self.ds.get_current_key.return_value = key
            result = await self.monitor.refresh("主渠道/模型")
            self.assertFalse(result["ok"])
            self.assertIn("凭证", result["error"])
            self.now += 60
        self.ds.get_current_key.side_effect = RuntimeError(FAKE_KEY)
        self.assert_private(await self.monitor.refresh("主渠道/模型"))
        self.ds.get_keys.assert_not_called()
        self.ds.set_key.assert_not_called()
        self.http.ClientSession.assert_not_called()

    async def test_cooldown_then_failure_preserves_success_expiry_and_recovery(self):
        original = (await self.monitor.refresh("主渠道/模型"))["providers"][0]
        self.now += 59.5
        blocked = await self.monitor.refresh("主渠道/模型")
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["providers"][0]["retry_after"], 1)
        self.assertEqual(self.session.get.call_count, 1)
        self.now += 0.5
        self.response.status = 403
        failed = (await self.monitor.refresh("主渠道/模型"))["providers"][0]
        self.assertEqual(failed["status"], "error")
        self.assertIn("权限", failed["error"])
        self.assertEqual(failed["updated_at"], original["updated_at"])
        self.assertEqual(failed["attempted_at"], original["updated_at"] + 60)
        self.assertEqual(failed["balances"], original["balances"])
        self.assertFalse(failed["stale"])
        self.now += 840
        self.assertTrue((await self.monitor.snapshot())["providers"][0]["stale"])
        self.assertEqual(self.session.get.call_count, 2)
        self.response.status = 200
        row = (await self.monitor.refresh("主渠道/模型"))["providers"][0]
        self.assertEqual(row["status"], "ok")
        self.assertFalse(row["stale"])
        self.assertEqual(row["error"], "")

    async def test_redirect_auth_server_and_rate_limit_errors_ignore_body_and_headers(self):
        self.response.headers = {"Location": "https://proxy.invalid/", "Retry-After": "150"}
        for code, reason in [(302, "重定向"), (401, "权限"), (503, "失败"), (429, "限流")]:
            self.response.status = code
            result = await self.monitor.refresh("备用")
            self.assertFalse(result["ok"])
            self.assertIn(reason, result["error"])
            self.assert_private(result)
            self.now += 60
        blocked = await self.monitor.refresh("备用")
        self.assertEqual(blocked["providers"][1]["retry_after"], 90)
        self.assertEqual(self.session.get.call_count, 4)
        self.response.content.iter_chunked.assert_not_called()

    async def test_reject_unsafe_malformed_and_oversized_amounts(self):
        info = {"currency": "CNY", "total_balance": "1.00"}
        for rows in ([], [info, info], [{**info, "currency": PRIVATE}], [{**info, "total_balance": PRIVATE}],
                     [{**info, "total_balance": 0}], [{**info, "total_balance": "NaN"}]):
            self.body = json.dumps({"balance_infos": rows, "is_available": True}).encode()
            result = await self.monitor.refresh("主渠道/模型")
            self.assertFalse(result["ok"])
            self.assert_private(result)
            self.now += 60
        for body in [b"not-json", b"x" * 16385, b"{}", b'{"data":{"total_credits":1,"total_usage":false}}',
                     b'{"data":{"total_credits":1,"total_usage":1e99999999}}',
                     b'{"data":{"total_credits":1,"total_usage":NaN}}']:
            self.body = body
            result = await self.monitor.refresh("备用")
            self.assertFalse(result["ok"])
            self.assertIn("过大" if len(body) > 16384 else "无法识别", result["error"])
            self.assert_private(result)
            self.now += 60

    async def test_network_errors_and_timeouts_are_sanitized(self):
        self.session.get.side_effect = OSError(PRIVATE + FAKE_KEY)
        result = await self.monitor.refresh("备用")
        self.assertFalse(result["ok"])
        self.assert_private(result)
        self.now += 60
        self.session.get.side_effect = None
        self.session.get.return_value.__aenter__.side_effect = asyncio.Event().wait
        with patch.object(balance, "TIMEOUT", 0.01):
            result = await self.monitor.refresh("备用")
        self.assertIn("超时", result["error"])
        self.assertEqual(result["providers"][1]["status"], "error")

    async def test_concurrent_clicks_and_cancellation(self):
        started = asyncio.Event()

        async def stalled():
            started.set()
            await asyncio.Event().wait()

        self.session.get.return_value.__aenter__.side_effect = stalled
        pending = asyncio.create_task(self.monitor.refresh("备用"))
        await asyncio.wait_for(started.wait(), 1)
        blocked = await self.monitor.refresh("备用")
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["providers"][1]["status"], "refreshing")
        self.session.get.assert_called_once()
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertEqual((await self.monitor.snapshot())["providers"][1]["status"], "error")

    async def test_reload_discards_old_account_even_during_request(self):
        class LoadedProvider:
            def __init__(self):
                self.__dict__.update(vars(provider()))

        self.routes[0] = LoadedProvider()
        self.assertTrue((await self.monitor.refresh("主渠道/模型"))["ok"])
        self.routes[0] = LoadedProvider()
        row = (await self.monitor.snapshot())["providers"][0]
        self.assertEqual(row["balances"], [])

        async def reload_while_awaiting():
            self.routes[0] = provider()
            return self.response

        self.session.get.return_value.__aenter__.side_effect = reload_while_awaiting
        result = await self.monitor.refresh("主渠道/模型")
        self.assertFalse(result["ok"])
        self.assertFalse(result["providers"][0]["balances"])
        self.context.get_all_providers.side_effect = RuntimeError(PRIVATE)
        result = await self.monitor.refresh("主渠道/模型")
        self.assertEqual(result["providers"], [])
        self.assert_private(result)
