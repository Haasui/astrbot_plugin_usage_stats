"""Manual, account-level balances for loaded AstrBot chat providers. Never sum channels."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from decimal import Decimal, DecimalException, localcontext
import json
import math
import re
import time
import weakref


LIMIT = 50
TTL = 900
COOLDOWN = 60
TIMEOUT = 8
MAX_BYTES = 16 * 1024

# Exact bases only. Neither a model name nor a vendor label establishes the destination.
_BASES = {
    "https://api.deepseek.com": "deepseek",
    "https://api.deepseek.com/v1": "deepseek",
    "https://api.deepseek.com/anthropic": "deepseek",
    "https://openrouter.ai/api/v1": "openrouter",
}
_ENDPOINTS = {
    "deepseek": "https://api.deepseek.com/user/balance",
    "openrouter": "https://openrouter.ai/api/v1/credits",
}


def _vendor(provider) -> str | None:
    config = provider.provider_config
    if config.get("enable", True) is not True or "api_version" in config:
        return None
    base = config["api_base"].removesuffix("/")
    vendor = _BASES.get(base)
    if not vendor or not callable(getattr(provider, "get_current_key", None)):
        return None
    # Check both the merged configuration and the live SDK client. In particular,
    # do not send a relay key to an official site after a partial config reload.
    for address in (provider.client.base_url, config.get("base_url", base),
                    getattr(provider, "base_url", base), getattr(provider, "api_base", base)):
        if str(address).removesuffix("/") != base:
            return None
    # An explicit routing or authentication override can make get_current_key()
    # unrelated to the key actually used by the loaded SDK.
    overrides = {"host", "authorization", "x-api-key", "api-key"}
    for headers in (config.get("custom_headers"), getattr(provider, "request_headers", None)):
        if isinstance(headers, dict) and any(str(name).strip().lower() in overrides for name in headers):
            return None
    if config.get("provider_type", "chat_completion") != "chat_completion":
        return None
    if base.endswith("/anthropic"):
        allowed_types = ("anthropic_chat_completion",)
        compatible = "anthropic"
    else:
        allowed_types = ("openai_chat_completion", "openai_responses")
        if vendor == "openrouter":
            allowed_types += ("openrouter_chat_completion",)
        compatible = "openai"
    if config.get("type", allowed_types[0]) not in allowed_types:
        return None
    if config.get("provider", vendor) not in (vendor, compatible):
        return None
    return vendor


def _credential(provider) -> str:
    # AstrBot 4.30.5 resolves configured keys before loading the provider. Only
    # use its current key; never rotate it, enumerate fallbacks or resolve env vars.
    try:
        key = provider.get_current_key()
        if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9._~-]{1,512}", key):
            return ""
        config = provider.provider_config
        if "key" in config:
            configured = config["key"]
            if key not in (configured if isinstance(configured, list) else [configured]):
                return ""
        return key
    except Exception:
        return ""


class _Failure(Exception):
    def __init__(self, message: str, retry_after: int = 0):
        super().__init__(message)
        self.retry_after = retry_after


async def _request(vendor: str, key: str) -> bytes:
    import aiohttp  # Provided by AstrBot; snapshots need no network dependencies.

    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json", "Accept-Encoding": "identity"}
    async with aiohttp.ClientSession(trust_env=False, auto_decompress=False) as session:
        async with session.get(_ENDPOINTS[vendor], headers=headers, allow_redirects=False) as response:
            if response.status == 429:
                delay = response.headers.get("Retry-After", "")
                seconds = min(int(delay), 86400) if re.fullmatch(r"[0-9]{1,8}", delay) else 0
                raise _Failure("供应商限流，请稍后重试。", seconds)
            if response.status in (401, 403):
                raise _Failure("供应商拒绝查询，请检查当前凭证和余额查询权限。")
            if 300 <= response.status < 400:
                raise _Failure("已拒绝余额接口重定向。")
            if response.status != 200:
                raise _Failure("供应商余额接口请求失败。")
            body = bytearray()
            async for chunk in response.content.iter_chunked(4096):
                if len(body) + len(chunk) > MAX_BYTES:
                    raise _Failure("余额响应过大。")
                body.extend(chunk)
            return bytes(body)


def _parse(vendor: str, body: bytes) -> tuple[tuple, bool | None]:
    """Copy only documented numeric balances; never relay arbitrary response fields."""
    try:
        data = json.loads(body, parse_float=Decimal, parse_int=Decimal)
        if vendor == "openrouter":
            # /credits: purchased credits only. Separate grants can have restrictions.
            purchased = data["data"]["total_credits"]
            used = data["data"]["total_usage"]
            for value in (purchased, used):
                if not isinstance(value, Decimal) or not 0 <= value < 10**16:
                    raise ValueError
                if value.as_tuple().exponent < -18:
                    raise ValueError
            with localcontext() as ctx:
                ctx.prec = 36
                return (("USD", format(purchased - used, "f")),), None

        available = data["is_available"]
        infos = data["balance_infos"]
        if not isinstance(available, bool) or not isinstance(infos, list) or not 1 <= len(infos) <= 2:
            raise ValueError
        balances = {}
        for info in infos:
            currency, total = info["currency"], info["total_balance"]
            if currency not in ("CNY", "USD") or currency in balances:
                raise ValueError
            if not isinstance(total, str) or not re.fullmatch(r"-?[0-9]{1,16}(?:\.[0-9]{1,18})?", total):
                raise ValueError
            balances[currency] = total
        return tuple(balances.items()), available
    except (ValueError, TypeError, KeyError, DecimalException, RecursionError):
        raise _Failure("无法识别供应商的余额数据。") from None


@dataclass
class _State:
    vendor: str
    instance: weakref.ReferenceType | int
    status: str = "idle"
    error: str = ""
    balances: tuple = ()
    available: bool | None = None
    updated_at: int = 0
    attempted_at: int = 0
    expires: float = 0
    retry_at: float = 0

    def row(self, name: str, now: float) -> dict:
        return {
            "provider_id": name, "vendor": self.vendor, "status": self.status, "error": self.error,
            "balances": [{"currency": unit, "amount": amount} for unit, amount in self.balances],
            "available": self.available, "updated_at": self.updated_at, "attempted_at": self.attempted_at,
            "stale": bool(self.balances) and now >= self.expires,
            "retry_after": max(0, math.ceil(self.retry_at - now)),
        }


class BalanceMonitor:
    """One plugin lifetime. The caller gates both methods by admin access and opt-in."""

    def __init__(self, context):
        self.context = context
        self._states: dict[str, _State] = {}

    def _channels(self) -> tuple[dict, bool]:
        try:
            providers = list(self.context.get_all_providers())
        except Exception:
            providers = []
        seen, channels = set(), {}
        for provider in providers:
            try:
                name = provider.provider_config["id"]
                if not isinstance(name, str) or not name.isprintable() or not name.strip() or len(name) > 128:
                    continue
                if re.search(r"(?i)\bsk-[\w-]{8,}|bearer\s|://|[^\s/]+@[^\s/]+\.[^\s/]+", name):
                    continue
                if name in seen:
                    channels.pop(name, None)  # An ambiguous id must never select a key.
                    continue
                seen.add(name)
                vendor = _vendor(provider)
                if vendor:
                    channels[name] = (provider, vendor)
            except Exception:
                continue

        visible = dict(list(channels.items())[:LIMIT])
        states = {}
        for name, (provider, vendor) in visible.items():
            state = self._states.get(name)
            # Do not keep unloaded providers (or their credentials) alive in this cache.
            try:
                instance = weakref.ref(provider)
            except TypeError:  # Lightweight adapters without weak-reference support.
                instance = id(provider)
            if state is None or state.vendor != vendor or state.instance != instance:
                state = _State(vendor, instance)
            states[name] = state
        self._states = states
        return visible, len(channels) > LIMIT

    async def snapshot(self) -> dict:
        """Metadata and last results only. No credential getters or network calls."""
        _, truncated = self._channels()
        now = time.monotonic()
        return {
            "providers": [state.row(name, now) for name, state in self._states.items()],
            "truncated": truncated, "ttl_seconds": TTL, "cooldown_seconds": COOLDOWN,
        }

    async def refresh(self, provider_id: str) -> dict:
        """Query only the requested visible channel. No retries or automatic refreshes."""
        channels, _ = self._channels()
        state = self._states.get(provider_id) if isinstance(provider_id, str) else None
        now = time.monotonic()
        if not state:
            return {**await self.snapshot(), "ok": False, "error": "未找到可查询的官方渠道。"}
        if state.status == "refreshing" or now < state.retry_at:
            return {**await self.snapshot(), "ok": False, "error": "正在查询或冷却中，请稍后重试。"}

        # Reserve before yielding so concurrent clicks cannot start another request.
        state.status, state.error = "refreshing", ""
        state.attempted_at = int(time.time())
        state.retry_at = now + COOLDOWN
        try:
            provider, vendor = channels[provider_id]
            key = _credential(provider)
            if not key or _vendor(provider) != vendor:
                raise _Failure("当前渠道没有可用的已配置凭证，或配置已变更。")
            body = await asyncio.wait_for(_request(vendor, key), timeout=TIMEOUT)
            state.balances, state.available = _parse(vendor, body)
            state.updated_at = int(time.time())
            state.expires = time.monotonic() + TTL
        except _Failure as exc:
            state.error = str(exc)
            state.retry_at = max(state.retry_at, time.monotonic() + exc.retry_after)
        except asyncio.TimeoutError:
            state.error = "余额查询超时，请稍后重试。"
        except asyncio.CancelledError:
            state.error = "余额查询已取消。"
            raise
        except Exception:
            state.error = "无法连接供应商余额接口。"
        finally:
            state.status = "error" if state.error else "ok"

        result = await self.snapshot()
        if self._states.get(provider_id) is not state:
            return {**result, "ok": False, "error": "查询期间渠道配置已变更，已丢弃结果。"}
        return {**result, "ok": not state.error, "error": state.error}
