"""模型用量统计的生命周期、记账、指令与 Web 接口。

采集默认关闭；包装器不修改请求或响应，记账错误不向模型调用方抛出。
卸载时通过注册表写回原方法。类级包装与归因的约束见 docs/ARCHITECTURE.md。
"""

from __future__ import annotations

import asyncio
import copy
import contextvars
import importlib
import secrets
import sys
import time
from functools import wraps
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

from . import store
from .cost_report import check_budget, cost_report
from .host_usage import read_host_usage
from .log_tail import append_log_batch, parse_tail_request, read_call_log
from .attribute import (
    measure_request,
    plugin_from_modules,
    provider_id_from_config,
    session_from_locals,
)
from .patch import PatchRegistry, collect_targets, make_wrapper
from .stats import (
    Call,
    Usage,
    cache_hit_text,
    cutoff_for_days,
    day_key,
    fold_by_day_model,
    fold_by_model_across,
    render_call_line,
    render_model_table,
    render_plugin_table,
    tidy_model_key,
    usage_from,
)

PLUGIN_NAME = "astrbot_plugin_usage_stats"
VERSION = "1.3.3"

STACK_DEPTH_CAP = 40
_EVENT_BATCH_SIZE = 256
MAX_CALL_LOG_TAIL_LINES = 5000
MAX_CALL_LOG_READ_BYTES = 8 * 1024 * 1024
"""调用栈扫描有层数上限，避免逐调用遍历过深。"""

# 记账回调执行期间抑制重入，避免重复记录。
_DEPTH: contextvars.ContextVar[int] = contextvars.ContextVar(
    f"{PLUGIN_NAME}_depth", default=0
)


_MANUAL_EXPERIMENT = contextvars.ContextVar("usage_stats_manual_experiment", default=False)


def _scan_call_stack(cap: int = STACK_DEPTH_CAP) -> tuple[list[str], list[Any]]:
    """一次遍历取回归因所需的模块名和会话查找所需的局部变量。

    Returns:
        (模块名, 各层局部变量)，均由内向外。局部变量不复制，
        交给 session_from_locals 只读使用。
    """
    modules: list[str] = []
    locals_seq: list[Any] = []
    try:
        frame = sys._getframe(2)
    except ValueError:  # pragma: no cover
        return modules, locals_seq
    while frame is not None and len(modules) < cap:
        modules.append(frame.f_globals.get("__name__", "") or "")
        try:
            locals_seq.append(frame.f_locals)
        except Exception:  # noqa: BLE001
            locals_seq.append({})
        frame = frame.f_back
    return modules, locals_seq


def _page_api(handler):
    """Do not let a captured Web callback outlive its own storage."""
    @wraps(handler)
    async def guarded(self):
        if self._stopping:
            from astrbot.api.web import error_response

            return error_response("用量统计正在重载或已停用，请重新启用插件后刷新页面。", status_code=503)
        self._web_requests += 1
        self._web_idle.clear()
        try:
            return await handler(self)
        finally:
            self._web_requests -= 1
            if not self._web_requests:
                self._web_idle.set()

    return guarded


@register(PLUGIN_NAME, "Haasui", "按插件归因的模型 token 用量统计", VERSION)
class UsageStatsPlugin(Star):
    """模型用量统计。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self._config_handle = config
        self.config: dict[str, Any] = copy.deepcopy(dict(config or {}))
        self._registry = PatchRegistry()
        self._calls: list[Call] = []
        # 保存会清空 _calls；运行期计数独立保留，不随保存清零。
        self._run_calls = 0
        # 调用日志：攒在内存里，跟着重扫的节拍写出去。默认关。
        self._call_log: list[str] = []
        self._call_log_path: Path | None = None
        self._call_log_flush_uncertain = False
        self._patched: list[str] = []
        self._skipped_reentrant = 0
        self._record_failures = 0
        self._save_failures = 0
        self._unsaved = 0
        # 最近一次成功保存的基线，与尚未保存的 _calls 不重叠。
        # 保存成功后更新基线并清空 _calls，保持重复保存幂等。
        self._baseline: dict = {}
        self._data_file: Any = None
        self._history_readonly = ""
        self._refresh_task: asyncio.Task | None = None
        self._stopping = False
        self._web_requests = 0
        self._web_idle = asyncio.Event()
        self._web_idle.set()
        self._events: Any = None
        self._event_queue: list[Call] = []
        self._event_error = ""
        self._event_persistent = False
        self._event_dropped = 0
        self._event_checkpoint = ""
        self._covered_event_ids: set[str] = set()
        self._price_sync_lock = asyncio.Lock()
        self._price_sync_error = ""
        self._settings_lock = asyncio.Lock()
        self._settings_revision = secrets.randbits(52)
        self._settings_error = ""
        self._settings_reload_required = False
        self._diagnostic_service = None
        self._balance_monitor = None
        self._budget_logged = set()
        self._budget_check_after = 0.0

    # ------------------------------------------------------------------ 配置

    def _cfg(self, key: str, default: Any = None) -> Any:
        advanced = self.config.get("advanced")
        if isinstance(advanced, dict):
            value = advanced.get(key)
            if value is not None:
                return value
        value = self.config.get(key, default)
        return default if value is None else value

    # ------------------------------------------------------- 生命周期：装/卸

    async def initialize(self) -> None:
        self._load_history()
        self._open_event_store()
        self._stopping = False
        self._register_view()
        if not self._cfg("enabled", False):
            logger.info(
                f"[{PLUGIN_NAME}] 已加载 {VERSION} | enabled=false，未安装任何补丁"
            )
            return
        done = self._hook_providers()
        logger.info(
            f"[{PLUGIN_NAME}] 已加载 {VERSION} | 装了 {len(done)} 处补丁："
            + (", ".join(done) or "（一个都没装上，检查 provider 结构）")
        )
        # provider 子类可能在初始化后才导入；定时重扫不依赖先收到调用。
        self._refresh_task = asyncio.create_task(self._refresh_loop())

    async def terminate(self) -> None:
        if self._stopping:
            return
        self._stopping = True
        self._unregister_view()
        # A request dispatched before removal can still be waiting for to_thread.
        await self._web_idle.wait()
        if self._refresh_task is not None:
            self._refresh_task.cancel()
            self._refresh_task = None
        self._save()
        self._flush_call_log()
        self._flush_event_history()
        events, self._events = self._events, None
        self._event_persistent = False
        if events is not None:
            try:
                events.close()
            except Exception:  # noqa: BLE001
                logger.warning(f"[{PLUGIN_NAME}] 关闭详细统计存储失败")
        restored = self._registry.restore()
        logger.info(
            f"[{PLUGIN_NAME}] 已卸载 | 还原 {len(restored)} 处补丁 | "
            f"记录 {self._run_calls} 次调用 | 跳过重入 {self._skipped_reentrant} | "
            f"记账失败 {self._record_failures}"
        )

    # ------------------------------------------------------------ 记账

    def _append_call_log(self, call: Call) -> None:
        """缓冲调用日志；此处在 provider 调用路径上，不直接写盘。"""
        if not self._cfg("call_log", False):
            return
        try:
            self._call_log.append(render_call_line(call))
            cap = int(self._cfg("call_log_lines", 20000) or 0)
            if cap > 0 and len(self._call_log) > cap:
                del self._call_log[: len(self._call_log) - cap]
        except Exception:  # noqa: BLE001；日志错误与记账隔离
            pass

    def _flush_call_log(self) -> bool:
        """Flush pending rows; never retry a batch whose rollback is uncertain."""
        if not self._call_log:
            return not self._call_log_flush_uncertain
        if self._call_log_path is None:
            return False
        try:
            self._call_log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._call_log_path, "a+b") as fh:
                ok, rollback_ok = append_log_batch(fh, self._call_log)
            if ok:
                self._call_log.clear()
                self._trim_call_log()
                return not self._call_log_flush_uncertain
            if not rollback_ok:
                # The append may have partially reached disk; drop it to prevent duplicate retry.
                self._call_log.clear()
                self._call_log_flush_uncertain = True
            logger.warning(f"[{PLUGIN_NAME}] 调用日志写入失败；rollback_ok={rollback_ok}")
            return False
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[{PLUGIN_NAME}] 调用日志写入失败：{e!r}")
            return False

    def _trim_call_log(self) -> None:
        """超过两倍保留行数后裁剪，避免每次追加都重写文件。"""
        cap = int(self._cfg("call_log_lines", 20000) or 0)
        if cap <= 0 or self._call_log_path is None:
            return
        try:
            with open(self._call_log_path, encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()
            if len(lines) <= cap * 2:
                return
            with open(self._call_log_path, "w", encoding="utf-8") as fh:
                fh.writelines(lines[-cap:])
        except OSError:
            pass

    def _record(
        self,
        provider: Any,
        method_name: str,
        response: Any,
        kwargs: dict,
        elapsed_ms: int = 0,
        meta: dict | None = None,
    ) -> None:
        """一次模型调用的记账。由 patch.py 调用，异常必须自己吞掉。"""
        try:
            if self._stopping:
                return
            if _MANUAL_EXPERIMENT.get():
                # Visible in the host attempt ledger, excluded from this production-call ledger.
                return
            if _DEPTH.get() > 0:
                # 记账回调重入时跳过
                self._skipped_reentrant += 1
                return
            token = _DEPTH.set(1)
            try:
                provider_id = provider_id_from_config(
                    getattr(provider, "provider_config", None),
                    type(provider).__name__,
                )

                model = ""
                try:
                    model = str(provider.get_model() or "")
                except Exception:  # noqa: BLE001
                    pass

                modules, locals_seq = _scan_call_stack()

                # 会话两条路：主对话经 kwargs 传（runner 传的是 conversation_id，
                # session_id 是废弃字段但仍在传）；插件调用只能从栈上找 event。
                session = str(
                    kwargs.get("conversation_id") or kwargs.get("session_id") or ""
                ).strip()
                if not session:
                    session = session_from_locals(locals_seq)
                images = len(kwargs.get("image_urls") or [])

                shape = measure_request(kwargs, elapsed_ms)
                plugin_name = plugin_from_modules(modules, ignore=(PLUGIN_NAME,))
                if self._cfg("debug", False):
                    # 会话标识仅用于日志，不进入日汇总
                    logger.info(
                        f"[{PLUGIN_NAME}] {plugin_name} -> {provider_id}|{model} "
                        f"via {method_name} | 会话={session} | 图片={images}"
                        f" | sys={shape.system} ctx={shape.context}/{shape.turns}"
                        f" prompt={shape.prompt} tools={shape.tools}/{shape.tool_count}"
                        f" | {shape.ms}ms"
                    )

                result = str((meta or {}).get("result") or ("success" if _looks_ok(response) else "failed"))
                if result not in ("success", "failed", "canceled"):
                    result = "failed"
                if response is not None and not _looks_ok(response):
                    result = "failed"
                task_key = kind = None
                if self._cfg("detail_history", False):
                    try:
                        from .task_cost import current_task_key, task_kind
                        task_key, kind = current_task_key(), task_kind(shape)
                    except Exception:  # Missing task context cannot invalidate an otherwise countable call.
                        pass
                call = Call(
                    task_key=task_key, task_kind=kind,
                    plugin=plugin_name,
                    provider_id=provider_id,
                    model=model,
                    timestamp=time.time(),
                    usage=usage_from(getattr(response, "usage", None), response),
                    ok=result == "success",
                    images=images,
                    method=method_name,
                    session=session,
                    shape=shape,
                    result=result,
                    ttft_ms=(meta or {}).get("ttft_ms"),
                )
                self._calls.append(call)
                self._run_calls += 1
                self._append_call_log(call)
                if self._cfg("detail_history", False):
                    self._event_queue.append(call)
                    cap = max(1, min(200000, int(self._cfg("detail_max_events", 20000) or 20000)))
                    if len(self._event_queue) > cap:
                        self._event_dropped += len(self._event_queue) - cap
                        del self._event_queue[: len(self._event_queue) - cap]
                self._unsaved += 1
                self._maybe_save()
                self._trim()
            finally:
                _DEPTH.reset(token)
        except Exception:  # noqa: BLE001
            # 隔离记账异常，保留 provider 的结果或原异常
            self._record_failures += 1

    def _trim(self) -> None:
        cap = int(self._cfg("memory_cap", 20000) or 0)
        if cap > 0 and len(self._calls) > cap:
            # The cap is soft while persistence fails: never discard unsaved usage.
            if not self._save():
                self._save_failures = max(1, self._save_failures)

    def _hook_providers(self) -> list[str]:
        """从当前 provider 模块发现目标；install 通过 MARK 保持重复安装幂等。
        """
        try:
            module = importlib.import_module("astrbot.core.provider.provider")
            base = getattr(module, "Provider")
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[{PLUGIN_NAME}] 取不到 Provider 基类，本轮不挂补丁：{exc!r}")
            return []
        targets = collect_targets(base, ("text_chat", "text_chat_stream"))
        done = self._registry.install(targets, make_wrapper(self._record, capture_timing=True))
        if done:
            self._patched = sorted(set(self._patched) | set(done))
        return done

    async def _refresh_loop(self) -> None:
        interval = int(self._cfg("refresh_interval", 60) or 0)
        if interval <= 0:
            return
        while True:
            try:
                await asyncio.sleep(interval)
                self._flush_call_log()
                self._flush_event_history()
                added = self._hook_providers()
                if time.monotonic() >= self._budget_check_after:
                    self._budget_check_after = time.monotonic() + 300
                    await self._budget_alerts(log=True)
                if added:
                    logger.info(
                        f"[{PLUGIN_NAME}] 补挂 {len(added)} 处补丁：{', '.join(added)}"
                    )
            except asyncio.CancelledError:
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[{PLUGIN_NAME}] 重扫 provider 失败：{exc!r}")

    # ------------------------------------------------------------ 落盘

    def _load_history(self) -> None:
        """读回日汇总；路径初始化失败时退回内存统计。"""
        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

            self._data_file = Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME / "usage.json"
            self._call_log_path = self._data_file.parent / "calls.log"
            history = store.load_history(self._data_file)
            self._baseline = history.buckets
            self._event_checkpoint = history.checkpoint
            self._history_readonly = history.read_only_reason
            if self._history_readonly:
                logger.warning(f"[{PLUGIN_NAME}] 历史格式不兼容或不能读取；保留原件，不写入日汇总与明细。")
            if self._baseline:
                logger.info(
                    f"[{PLUGIN_NAME}] 读回历史：{len(self._baseline)} 个插件，"
                    f"{self._data_file}"
                )
        except Exception as exc:  # noqa: BLE001
            self._data_file = None
            self._call_log_path = None
            logger.warning(f"[{PLUGIN_NAME}] 读历史失败，本次只在内存里统计：{exc!r}")

    def _save(self) -> bool:
        """合并基线与待保存调用，裁剪后写盘；保存异常不向调用方抛出。"""
        if self._history_readonly:
            return False
        self._flush_event_history()
        if self._data_file is None:
            return False
        try:
            merged = store.merge(
                self._baseline, store.snapshot(fold_by_day_model(self._calls))
            )
            keep = int(self._cfg("keep_days", 60) or 0)
            pruned = store.prune(merged, time.time(), keep)
            checkpoint = self._event_checkpoint
            if self._events is not None and self._event_persistent:
                checkpoint = self._events.prepare_checkpoint(self._event_checkpoint, (call.event_id for call in self._event_queue))
            ok = store.save(self._data_file, pruned, event_checkpoint=checkpoint)
            if ok:
                self._event_checkpoint = checkpoint
                if self._events is not None and self._event_persistent:
                    self._covered_event_ids = self._events.covered_ids(checkpoint)
                # 成功后将内存基线更新为已保存的裁剪结果，保持展示与留存一致。
                # 这些调用已并入新基线，必须清空 _calls，避免下次保存重复累加。
                self._calls.clear()
                self._baseline = pruned
                self._unsaved = 0
                self._save_failures = 0
                if self._events is not None and self._event_persistent:
                    try:
                        self._events.finalize_checkpoint(checkpoint)
                        self._events.prune(keep_days=max(0, keep), max_events=max(1, min(200000, int(self._cfg("detail_max_events", 20000) or 20000))))
                    except Exception as exc:  # noqa: BLE001
                        self._event_error = "日汇总已保存，但详细历史裁剪失败，请检查存储"
                        logger.warning(f"[{PLUGIN_NAME}] 详细历史裁剪失败：{exc!r}")
            else:
                self._save_failures += 1
            return ok
        except Exception:  # noqa: BLE001
            self._save_failures += 1
            return False

    def _maybe_save(self) -> None:
        every = int(self._cfg("save_every", 50) or 0)
        if every > 0 and self._unsaved >= every:
            self._save()

    def _open_event_store(self) -> None:
        """Open detail storage and recover calls absent from the daily snapshot."""
        try:
            from .event_store import EventStore

            if self._history_readonly:
                raise OSError("日汇总已受保护，禁止修改持久化明细")
            if self._data_file is None:
                raise OSError("plugin data directory unavailable")
            self._data_file.parent.mkdir(parents=True, exist_ok=True)
            self._events = EventStore(self._data_file.parent / "events.db")
            self._event_persistent = True
            self._covered_event_ids = self._events.covered_ids(self._event_checkpoint)
            recovered = self._events.uncovered(self._event_checkpoint)
            self._calls.extend(recovered)
            self._unsaved += len(recovered)
            if recovered:
                logger.info(f"[{PLUGIN_NAME}] 恢复 {len(recovered)} 条尚未提交到日汇总的调用")
            else:
                self._events.prune(
                    keep_days=max(0, int(self._cfg("keep_days", 60) or 0)),
                    max_events=max(1, min(200000, int(self._cfg("detail_max_events", 20000) or 20000))),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[{PLUGIN_NAME}] 详细统计存储不可用：{exc!r}")
            self._event_error = ("旧明细库缺少日汇总提交证明，原库已保留；请备份并核对后迁移，当前仅显示日汇总"
                                 if getattr(exc, "requires_reconciliation", False)
                                 else "详细统计存储不可用，当前页面仅提供内存查询与日汇总")
            self._event_persistent = False
            try:
                if self._events is not None:
                    self._events.close()
                self._events = EventStore(":memory:")
            except Exception:  # noqa: BLE001
                self._events = None

    def _flush_event_history(self) -> bool:
        """Retry stable event IDs; leave daily aggregation independent of detail IO."""
        if not self._event_queue:
            return not self._event_error
        if self._events is None or not self._event_persistent:
            return False
        completed = 0
        try:
            while completed < len(self._event_queue):
                batch = self._event_queue[completed:completed + _EVENT_BATCH_SIZE]
                self._events.append_many(batch)
                completed += len(batch)
            # Do not prune uncheckpointed details; they are the crash recovery log.
            self._event_error = ""
            return True
        except Exception as exc:  # noqa: BLE001
            self._event_error = "详细统计写入失败，日汇总仍可用；未写入明细等待重试"
            logger.warning(f"[{PLUGIN_NAME}] 详细统计写入失败：{exc!r}")
            return False
        finally:
            if completed:
                del self._event_queue[:completed]

    @_page_api
    async def api_prices(self):
        """Save an authenticated, bounded manual price table."""
        from astrbot.api.web import error_response, json_response, request

        denied = self._auth_error(write=True)
        if denied is not None:
            return denied
        if self._events is None or not self._event_persistent:
            return error_response("价格存储不可用，未保存", status_code=503)
        try:
            body = await request.body()
            if len(body) > 262144:
                return error_response("价格表超过 256 KiB 上限", status_code=413)
            payload = await request.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("prices"), list):
                raise ValueError("请提供 prices 数组")
            if len(payload["prices"]) > 500:
                raise ValueError("最多保存 500 个模型价格")
            await asyncio.to_thread(self._events.save_prices, payload["prices"])
            return json_response({"saved": True})
        except (ValueError, TypeError) as exc:
            return error_response(str(exc), status_code=400)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[{PLUGIN_NAME}] 保存价格失败：{exc!r}")
            return error_response("价格保存失败，原价表保持不变", status_code=503)

    @_page_api
    async def api_price_sync(self):
        """Fetch a fixed public reference catalog without sending local model usage."""
        from astrbot.api.web import error_response, json_response, request

        denied = self._auth_error(write=True)
        if denied is not None:
            return denied
        if self._events is None or not self._event_persistent:
            return error_response("价格存储不可用，未更新公共目录", status_code=503)
        try:
            if len(await request.body()) > 4096:
                return error_response("价格同步请求超过上限", status_code=413)
            payload = await request.json()
            if not isinstance(payload, dict) or set(payload) - {"source"} or payload.get("source", "models.dev") != "models.dev":
                return error_response("只支持固定Models.dev公共价格源，不接受自定义地址", status_code=400)
        except Exception:
            return error_response("价格同步请求无效", status_code=400)
        if self._price_sync_lock.locked():
            return error_response("价格目录正在更新，请稍后刷新", status_code=409)
        async with self._price_sync_lock:
            try:
                from .price_catalog import fetch_catalog

                rows = await asyncio.to_thread(fetch_catalog)
                updated_at = time.time()
                await asyncio.to_thread(self._events.save_catalog, rows, updated_at=updated_at)
                self._price_sync_error = ""
                return json_response({"synced": True, "source": "models.dev", "rows": len(rows), "updated_at": updated_at})
            except Exception as exc:  # noqa: BLE001
                self._price_sync_error = "公共价格更新失败，已保留上次目录和手工价格。"
                logger.warning(f"[{PLUGIN_NAME}] 更新公共参考价失败：{exc!r}")
                return error_response(self._price_sync_error, status_code=502)

    def _settings_snapshot(self) -> dict:
        handle = self._config_handle
        return {
            "enabled": bool(self._cfg("enabled", False)),
            "detail_history": bool(self._cfg("detail_history", False)),
            "keep_days": int(self._cfg("keep_days", 60)),
            "detail_max_events": int(self._cfg("detail_max_events", 20000)),
            "writable": isinstance(handle, dict) and (callable(getattr(handle, "save_config_async", None)) or callable(getattr(handle, "save_config", None))),
            "revision": self._settings_revision,
            "reload_required": self._settings_reload_required,
            "runtime_error": self._settings_error,
        }

    async def _apply_settings_runtime(self) -> None:
        if self._cfg("enabled", False):
            self._hook_providers()
            if self._refresh_task is None or self._refresh_task.done():
                self._refresh_task = asyncio.create_task(self._refresh_loop())
        else:
            task, self._refresh_task = self._refresh_task, None
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            self._registry.restore()
            self._patched.clear()
        if self._data_file is not None and not self._save():
            self._settings_error = "采集设置已生效；统计数据仍等待保存，请检查存储状态。"

    @_page_api
    async def api_settings(self):
        """Persist explicit settings through the original AstrBotConfig object."""
        from astrbot.api.web import error_response, json_response, request

        denied = self._auth_error(write=True)
        if denied is not None:
            return denied
        if not self._settings_snapshot()["writable"]:
            return error_response("当前宿主未提供配置保存接口，未修改设置", status_code=501)
        try:
            if len(await request.body()) > 4096:
                return error_response("设置请求超过上限", status_code=413)
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("设置请求格式无效")
            budget_only = "budget" in payload
            if budget_only:
                if set(payload) != {"budget", "revision"}:
                    return error_response("预算需要独立提交和有效版本", status_code=400)
                try:
                    values = check_budget(payload["budget"])
                except ValueError as exc:
                    return error_response(str(exc), status_code=400)
            else:
                if set(payload) - {"settings", "revision"}:
                    raise ValueError("设置请求格式无效")
                values = payload.get("settings")
                names = {"enabled", "detail_history", "keep_days", "detail_max_events"}
                if not isinstance(values, dict) or set(values) != names:
                    raise ValueError("请提交完整的采集设置")
                for key in ("enabled", "detail_history"):
                    if type(values[key]) is not bool:
                        raise ValueError("采集开关必须为布尔值")
                for key, lower, upper in (("keep_days", 0, 3650), ("detail_max_events", 1, 200000)):
                    if type(values[key]) is not int or not lower <= values[key] <= upper:
                        raise ValueError(f"{key} 必须为 {lower} 至 {upper} 的整数")
            revision = payload.get("revision", self._settings_revision)
            if type(revision) is not int:
                raise ValueError("设置版本无效")
        except (ValueError, TypeError):
            return error_response("设置无效：保留天数为0-3650，明细上限为1-200000，开关需为布尔值", status_code=400)
        if self._settings_lock.locked():
            return error_response("设置正在保存，请稍后重试", status_code=409)
        async with self._settings_lock:
            if revision != self._settings_revision:
                return error_response("设置已被更新，请还原服务器值后重新修改", status_code=409)
            handle = self._config_handle
            original = copy.deepcopy(dict(handle))
            patch = copy.deepcopy(values)
            advanced = original.get("advanced")
            advanced_keys = set(advanced).intersection(values) if isinstance(advanced, dict) else set()
            if advanced_keys:
                patch["advanced"] = copy.deepcopy(advanced)
                patch["advanced"].update({key: values[key] for key in advanced_keys})
            try:
                saver = getattr(handle, "save_config_async", None)
                if callable(saver):
                    committed = await saver(replace_config=patch)
                    if committed is not True:
                        raise OSError("asynchronous configuration save was not confirmed")
                else:
                    committed = await asyncio.to_thread(handle.save_config, replace_config=patch)
                if committed is False:
                    raise OSError("configuration snapshot was not committed")
            except Exception as exc:  # noqa: BLE001
                for key, value in values.items():
                    if handle.get(key) == value:
                        if key in original:
                            handle[key] = original[key]
                        else:
                            handle.pop(key, None)
                current_advanced = handle.get("advanced")
                if isinstance(current_advanced, dict):
                    for key in advanced_keys:
                        if current_advanced.get(key) == values[key]:
                            current_advanced[key] = advanced[key]
                logger.warning(f"[{PLUGIN_NAME}] 保存Web设置失败：{exc!r}")
                return error_response("设置保存失败，运行中的配置保持不变", status_code=503)
            self.config = copy.deepcopy(dict(handle))
            self._settings_revision += 1
            if budget_only:
                self._budget_logged.clear()
                self._budget_check_after = 0.0
                return json_response({"saved": True, "revision": self._settings_revision, "budget": values})
            self._settings_error = ""
            self._settings_reload_required = False
            applied = True
            try:
                await self._apply_settings_runtime()
            except Exception as exc:  # noqa: BLE001
                applied = False
                self._settings_reload_required = True
                self._settings_error = "设置已保存，但运行状态未全部应用，请重载插件。"
                logger.warning(f"[{PLUGIN_NAME}] 应用Web设置失败：{exc!r}")
            return json_response({"saved": True, "applied": applied,
                "reload_required": self._settings_reload_required, "settings": self._settings_snapshot()})

    def _unregister_view(self) -> None:
        # AstrBot 4.30 keeps these bound methods after terminate(). A new instance
        # may already own the same path, so never remove entries by path alone.
        routes = getattr(self.context, "registered_web_apis", None)
        if isinstance(routes, list):
            routes[:] = [entry for entry in routes if not (
                isinstance(entry, (tuple, list)) and len(entry) >= 2
                and getattr(entry[1], "__self__", None) is self
                and str(entry[0]).startswith(f"/{PLUGIN_NAME}/")
            )]

    def _register_view(self) -> None:
        """注册 WebUI 视图的数据接口。

        视图页面在 views/usage/index.html，走官方的
        window.AstrBotPluginPage bridge（SDK 由 /api/plugin/page/bridge-sdk.js 提供），
        apiGet("stats") 就会打到这个路由。
        """
        try:
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/stats",
                self.api_stats,
                ["GET"],
                "按插件与模型的用量统计（?days=N 按天筛选）",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/reset",
                self.api_reset,
                ["POST"],
                "清空全部用量记录（落盘历史 + 本次运行）",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/prices",
                self.api_prices,
                ["POST"],
                "保存模型手工价格（USD / 百万 Token）",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/price_sync",
                self.api_price_sync,
                ["POST"],
                "更新Models.dev公共参考价格（不上传本地用量）",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/settings", self.api_settings, ["POST"], "保存并应用用量采集设置",
            )
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/host_usage", self.api_host_usage, ["GET"], "查看最近的 AstrBot 上游请求",
            )
            self.context.register_web_api(f"/{PLUGIN_NAME}/operations", self.api_operations, ["GET"], "运行分析：时间窗口及证据覆盖")
            self.context.register_web_api(f"/{PLUGIN_NAME}/insights", self.api_insights, ["GET"], "按任务、插件和线路分析成本与预算")
            self.context.register_web_api(f"/{PLUGIN_NAME}/balance", self.api_balance, ["POST"], "管理员手动查询官方渠道余额")
            self.context.register_web_api(f"/{PLUGIN_NAME}/archive", self.api_archive, ["POST"], "管理已保存的逐日线路档案")
            self.context.register_web_api(f"/{PLUGIN_NAME}/changebook", self.api_changebook, ["POST"], "管理本地变更标记及聚合快照")
            self.context.register_web_api(f"/{PLUGIN_NAME}/diagnostics", self.api_diagnostics, ["POST"], "手动预览、确认和评审核验任务")
            logger.info(f"[{PLUGIN_NAME}] 已注册视图接口 /{PLUGIN_NAME}/stats、/reset、/prices、/price_sync、/settings、/host_usage")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[{PLUGIN_NAME}] 注册视图接口失败，视图页面会取不到数：{exc!r}")

    def _auth_error(self, *, write: bool = False) -> Any:
        """Protect dashboard data, exports, pricing writes and resets with host login."""
        try:
            from astrbot.api.web import error_response, request
        except ImportError:
            raise RuntimeError("Dashboard authentication is unavailable") from None
        name = getattr(request, "username", None)
        if not name:
            return error_response("需要登录 Dashboard", status_code=401)
        if write:
            from .dashboard_access import allow_dashboard_write
            if not allow_dashboard_write(self.context, request):
                return error_response("需要非演示模式的 Dashboard 管理员登录凭证，未执行操作", status_code=403)
        return None

    @_page_api
    async def api_reset(self):
        """视图上的「重置」：清空落盘历史 + 本次运行记录。"""
        from astrbot.api.web import json_response

        denied = self._auth_error(write=True)
        if denied is not None:
            return denied
        result = self._reset_all()
        logger.info(
            f"[{PLUGIN_NAME}] 已从视图重置用量记录："
            f"历史 {result['baseline_plugins']} 个插件，内存 {result['memory_calls']} 次"
        )
        return json_response(result)

    @staticmethod
    def _operations_days(value):
        if str(value) not in {"1", "7", "30"}:
            raise ValueError("时间范围只支持 1、7 或 30 天")
        return int(value)

    async def _usage_analysis(self, days):
        from .host_usage import read_usage_analysis
        prices = await asyncio.to_thread(self._events.price_rows) if self._events is not None else ()
        return await read_usage_analysis(self.context, days, prices=prices)

    def _budget_rules(self):
        return check_budget({
            "daily_budget_usd": self._cfg("daily_budget_usd", 0.0),
            "monthly_budget_usd": self._cfg("monthly_budget_usd", 0.0),
            "budget_warn_percent": self._cfg("budget_warn_percent", 80),
        })

    def _active_budget_rules(self):
        rules = self._budget_rules()
        return rules if rules["daily_budget_usd"] or rules["monthly_budget_usd"] else None

    async def _read_costs(self, query):
        if self._events is None:
            raise RuntimeError("cost storage unavailable")
        now = time.time()
        covered = self._covered_event_ids | {call.event_id for call in self._calls}
        rules = self._budget_rules() if query.get("view") == "budget" else None
        data = await asyncio.to_thread(cost_report, self._events, self._view_days(), covered, query, now, rules)
        data["coverage"] = {"enabled": bool(self._cfg("enabled", False)),
                            "details": bool(self._cfg("detail_history", False)),
                            "persistent": self._event_persistent, "pending": len(self._event_queue),
                            "dropped": self._event_dropped, "retention_days": self._cfg("keep_days", 60)}
        return data

    async def _budget_alerts(self, *, log=False, report=None) -> tuple[list[str], dict | None]:
        """Return alerts and progress from the same opt-in, local budget report."""
        try:
            rules = self._active_budget_rules()
            if rules is None:
                return [], None
            if log or report is None or report["rules"] != rules:
                data = await self._read_costs({"view": "budget"})
                report = data["report"]
            alerts = report["alerts"]
            if log:
                date = data["scope"]["end"][:10]
                active = set()
                for item in alerts:
                    code = item["code"]
                    key = (date if code.startswith("day:") else date[:7], code)
                    active.add(key)
                    if key not in self._budget_logged:
                        logger.warning(f"[{PLUGIN_NAME}] {item['text']}（插件估算，非账单）")
                self._budget_logged = active
            progress = {key: report[key] for key in ("day", "month", "rules")}
            return [item["text"] for item in alerts], progress
        except Exception:  # Never block stats, recording or provider refresh for an alert.
            return ["无法核算预算，请检查预算设置与统计存储。"], None

    @_page_api
    async def api_insights(self):
        from astrbot.api.web import error_response, json_response, request

        denied = self._auth_error()
        if denied is not None:
            return denied
        fields = ("view", "days", "page", "order", "task_key", "select_first", "plugin", "kind")
        query = {key: request.query.get(key) for key in fields if request.query.get(key) is not None}
        try:
            revision = self._settings_revision
            self._flush_event_history()
            data = await self._read_costs(query)
            if data["view"] == "anomalies":
                from .host_usage import read_failed_attempts

                try:
                    prices = await asyncio.to_thread(self._events.price_rows)
                    data["report"]["upstream"] = await read_failed_attempts(self.context, data["scope"], prices)
                except Exception:
                    data["report"]["upstream"] = {"available": False, "reason": "error"}
            if data["view"] == "budget":
                data.update(revision=revision, writable=self._settings_snapshot()["writable"])
            response = json_response(data)
            if hasattr(response, "headers"):
                response.headers["Cache-Control"] = "no-store"
            return response
        except (ValueError, TypeError):
            return error_response("成本查询条件或预算配置无效", status_code=400)
        except Exception:
            return error_response("无法读取成本数据，请检查统计存储", status_code=503)

    @_page_api
    async def api_balance(self):
        from astrbot.api.web import error_response, json_response, request

        denied = self._auth_error(write=True)
        if denied is not None:
            return denied
        try:
            if len(await request.body()) > 1024:
                return error_response("请求超过上限", status_code=413)
            body = await request.json()
            read_only = body == {"action": "snapshot"}
            if not read_only and not (isinstance(body, dict) and set(body) == {"action", "provider_id"}
                                      and body["action"] == "refresh" and isinstance(body["provider_id"], str)
                                      and 0 < len(body["provider_id"]) <= 128):
                return error_response("请选择有效的渠道", status_code=400)
            if self._cfg("balance_monitor", False) is not True:
                if not read_only:
                    return error_response("余额查询已关闭，未请求供应商", status_code=403)
                data = {"enabled": False, "providers": []}
            else:
                if self._balance_monitor is None:
                    from .provider_balance import BalanceMonitor
                    self._balance_monitor = BalanceMonitor(self.context)
                monitor = self._balance_monitor
                data = await monitor.snapshot() if read_only else await monitor.refresh(body["provider_id"])
                data = {**data, "enabled": True}
            response = json_response(data)
            if hasattr(response, "headers"):
                response.headers["Cache-Control"] = "no-store"
            return response
        except Exception:  # Never return credential, endpoint or provider response details.
            return error_response("余额读取失败，请检查官方渠道配置", status_code=503)

    async def _reconciliation(self, window):
        from .reconciliation import read_host_totals

        host = await read_host_totals(self.context, window)
        plugin = {"available": False}
        if self._events is not None:
            try:
                covered = self._covered_event_ids | {call.event_id for call in self._calls}
                plugin = await asyncio.to_thread(self._events.reconciliation_totals, window, self._view_days(), covered)
                plugin["enabled"] = bool(self._cfg("enabled", False))
                plugin["pending"] = len(self._event_queue)
            except Exception:  # Keep the host breakdown usable if the plugin store is unavailable.
                logger.warning(f"[{PLUGIN_NAME}] 无法读取对账时段内的插件总览")
        return {"window": window, "host": host, "plugin": plugin}

    @_page_api
    async def api_operations(self):
        from astrbot.api.web import error_response, json_response, request
        from .runtime_observer import read_runtime
        if not getattr(request, "username", None):
            return error_response("需要登录 Dashboard", status_code=401)
        try:
            days = self._operations_days(request.query.get("days", "7"))
        except ValueError as exc:
            return error_response(str(exc), status_code=400)
        if request.query.get("view") == "reconcile":
            from .reconciliation import window_for

            try:
                window = window_for(request.query.get("period", "today"), days, request.query.get("date"))
            except ValueError:
                return error_response("请选择有效的核对时段，日期不能晚于服务器今天", status_code=400)
            response = json_response(await self._reconciliation(window))
            if hasattr(response, "headers"):
                response.headers["Cache-Control"] = "no-store"
            return response
        usage, runtime = await asyncio.gather(self._usage_analysis(days), read_runtime(self.context,
            enabled=self._cfg("runtime_observation", False) is True, days=days), return_exceptions=True)
        if isinstance(usage, BaseException):
            usage = {"available": False, "reason": "error"}
        if isinstance(runtime, BaseException):
            runtime = {"enabled": False, "reason": "error", "sections": {}}
        response = json_response({"scope": {"days": days}, "usage": usage, "runtime": runtime})
        if hasattr(response, "headers"):
            response.headers["Cache-Control"] = "no-store"
        return response

    async def _operations_action(self, diagnostics=False):
        from astrbot.api.web import error_response, json_response, request
        denied = self._auth_error(write=True)
        if denied is not None:
            return denied
        if self._data_file is None:
            return error_response("插件数据目录不可用", status_code=503)
        try:
            if len(await request.body()) > 16384:
                return error_response("请求超过上限", status_code=413)
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("需要 JSON 对象")
            if diagnostics:
                model_enabled = self._cfg("manual_diagnostics", False) is True
                if not model_enabled and (body.get("action") == "run" or (body.get("action") == "preview" and body.get("providers"))):
                    return error_response("模型实验默认关闭，可在插件配置中启用", status_code=403)
                from .diagnostics import Diagnostics
                if self._diagnostic_service is None:
                    self._diagnostic_service = Diagnostics(self.context, self._data_file.parent)
                body = dict(body)
                days = self._operations_days(body.pop("days", 7))
                evidence = None
                if body.get("action") == "preview" and body.get("include_evidence") is True and body.get("mode") == "explain":
                    usage = await self._usage_analysis(days)
                    current = usage.get("current", {}) if usage.get("available") else {}
                    evidence = {key: current[name] for key, name in (("calls", "calls"), ("failed", "errors"), ("tokens", "tokens")) if type(current.get(name)) is int}
                experiment = _MANUAL_EXPERIMENT.set(body.get("action") == "run")
                try:
                    payload = await self._diagnostic_service.handle(body, admin=True, evidence=evidence)
                finally:
                    _MANUAL_EXPERIMENT.reset(experiment)
                if body.get("action") == "status" and payload.get("ok"):
                    payload["model_enabled"] = model_enabled
                    if not model_enabled:
                        payload["providers"] = []
            else:
                from .changebook import Changebook
                try:
                    payload = await asyncio.to_thread(Changebook(self._data_file.parent / "changebook.sqlite3").handle, body)
                except ValueError as exc:
                    return error_response(str(exc) or "变更簿数据无效", status_code=400)
            response = json_response(payload)
            if hasattr(response, "headers"):
                response.headers["Cache-Control"] = "no-store"
            return response
        except (ValueError, TypeError):
            return error_response("无效的操作、范围或输入", status_code=400)
        except Exception:
            return error_response("操作未能完成，请检查存储、配置或模型服务", status_code=503)

    @_page_api
    async def api_archive(self):
        from astrbot.api.web import error_response, json_response, request
        from .daily_archive import handle_archive
        denied = self._auth_error(write=True)
        if denied is not None:
            return denied
        if not self._data_file:
            return error_response("本地目录不可用", status_code=503)
        try:
            if len(await request.body()) > 2048:
                return error_response("归档请求过大", status_code=413)
            body = await request.json()
            async def get_prices():
                return await asyncio.to_thread(self._events.price_rows) if self._events is not None else []
            result = await handle_archive(self._data_file.parent / "daily-paths-v1.db", body,
                                          context=self.context, get_prices=get_prices)
            response = json_response(result)
            if hasattr(response, "headers"):
                response.headers["Cache-Control"] = "no-store"
            return response
        except (ValueError, TypeError):
            return error_response("操作未完成：请核对日期、存储上限和归档范围", status_code=400)
        except Exception:
            return error_response("归档存储不可用；未覆盖已有记录", status_code=503)

    @_page_api
    async def api_changebook(self):
        return await self._operations_action()

    @_page_api
    async def api_diagnostics(self):
        return await self._operations_action(diagnostics=True)

    @_page_api
    async def api_host_usage(self):
        """只读展示 AstrBot 原生请求，不读写本插件历史。"""
        from astrbot.api.web import error_response, json_response, request

        if not getattr(request, "username", None):
            return error_response("需要登录 Dashboard", status_code=401)
        response = json_response(await read_host_usage(self.context))
        if hasattr(response, "headers"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @_page_api
    async def api_stats(self):
        """视图要的数据。?days=N 按天筛选（0 = 全部），?tail=N 取调用日志的尾部。"""
        from astrbot.api.web import error_response, json_response, request

        view = str(request.query.get("view", "") or "")
        if view in ("dashboard", "export"):
            denied = self._auth_error()
            if denied is not None:
                return denied
            self._flush_event_history()
            if self._events is None:
                return error_response("统计存储不可用，请检查插件数据目录", status_code=503)
            query = {key: request.query.get(key) for key in (
                "days", "start", "end", "plugin", "model", "provider", "result",
                "group", "page", "page_size", "speed_mode", "price_scope",
            ) if request.query.get(key) is not None}
            snapshot_time = time.time()
            aggregates = self._view_days()
            covered_ids = self._covered_event_ids | {call.event_id for call in self._calls}
            try:
                if view == "export":
                    payload = await asyncio.to_thread(self._events.export, query, aggregates, snapshot_time, covered_ids)
                else:
                    try:
                        rules = self._active_budget_rules()
                    except Exception:  # _budget_alerts reports settings failures without blocking stats.
                        rules = None
                    payload = await asyncio.to_thread(
                        self._events.dashboard, query, aggregates, snapshot_time, covered_ids, rules,
                    )
                    warnings = payload.setdefault("coverage", {}).setdefault("warnings", [])
                    if self._save_failures:
                        warnings.append("日汇总保存失败，未保存调用仍保留在内存中；内存可能超过配置上限。")
                    if self._event_queue:
                        warnings.append(f"还有 {len(self._event_queue)} 条明细等待写入；性能与明细仅覆盖已保存样本。")
                    if self._event_dropped:
                        warnings.append(f"写入队列曾达到上限，{self._event_dropped} 条明细未保留；日汇总不受此限制影响。")
                    payload["settings"] = self._settings_snapshot()
                    payload["budget_alerts"], payload["budget_progress"] = await self._budget_alerts(
                        report=payload.pop("budget_report", None),
                    )
                    payload.setdefault("pricing", {})["sync_error"] = self._price_sync_error
                    payload["collection"] = {
                        "plugin_enabled": bool(self._cfg("enabled", False)),
                        "patched_count": len(self._patched),
                        "wrapped_methods": list(self._patched),
                        "recorded_count": self._run_calls,
                        "detail_enabled": bool(self._cfg("detail_history", False)),
                        "detail_available": self._event_persistent,
                        "detail_error": self._event_error,
                        "pending": len(self._event_queue),
                        "dropped": self._event_dropped,
                    }
                return json_response(payload)
            except ValueError as exc:
                return error_response(str(exc), status_code=400)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[{PLUGIN_NAME}] 详细统计查询失败：{exc!r}")
                return error_response("统计查询失败，请稍后重试", status_code=503)

        # 日志尾部查询会先刷新缓冲，使刚记录的调用可见。
        invalid_tail, tail = parse_tail_request(
            request.query.get("tail", 0), MAX_CALL_LOG_TAIL_LINES
        )
        if invalid_tail:
            return json_response({"enabled": bool(self._cfg("call_log", False)), "path": str(self._call_log_path) if self._call_log_path else "", "lines": [], "state": "invalid_request", "returned": 0, "truncated": False, "error_code": "invalid_tail"})
        if tail > 0:
            enabled = bool(self._cfg("call_log", False))
            if not enabled:
                return json_response({"enabled": False, "path": str(self._call_log_path) if self._call_log_path else "", "lines": [], "state": "disabled", "returned": 0, "truncated": False, "error_code": ""})
            flushed = self._flush_call_log()
            return json_response(read_call_log(
                self._call_log_path, True, flushed, tail, MAX_CALL_LOG_READ_BYTES
            ))

        days = 0
        try:
            days = int(request.query.get("days", 0) or 0)
        except Exception:  # noqa: BLE001
            days = 0
        cutoff = cutoff_for_days(days)

        nested = self._view_days()

        # 下钻：点了某个插件（或某个模型）的「趋势」时前端才会带上这两个参数。
        # 模型级序列只在有人要的时候现算，常规轮询不必背这份数据。
        focus_plugin = str(request.query.get("plugin", "") or "")
        focus_model = str(request.query.get("model", "") or "")
        focus_series = (
            store.series_for(nested, focus_plugin, focus_model, cutoff)
            if focus_plugin
            else None
        )
        view, series, by_plugin = store.window_view(nested, cutoff)

        # 上一个同长周期：用同一对界圈出来，供前端算环比。范围是「全部」时没有上一周期。
        previous = None
        if days > 0:
            prev_from = day_key(time.time() - (2 * days - 1) * 86400)
            prev_view, _, _ = store.window_view(nested, prev_from, cutoff)
            previous = store.aggregate(prev_view)

        # 焦点在单个插件时算不了环比（API 不返回单插件的历史），前端会隐藏这部分

        grand = 0
        plugins: list[dict] = []
        for name, models in view.items():
            plugin_usage = Usage()
            rows: list[dict] = []
            for model_key, bucket in models.items():
                rows.append(
                    {
                        "name": tidy_model_key(model_key),
                        "total": bucket.usage.total,
                        "calls": bucket.calls,
                        "failed": bucket.failed,
                        "images": bucket.images,
                        "cache_hit": cache_hit_text(bucket.usage),
                        "input_other": bucket.usage.input_other,
                        "input_cached": bucket.usage.input_cached,
                        "output": bucket.usage.output,
                        "cache_reported": bucket.usage.cache_reported,
                    }
                )
                plugin_usage = plugin_usage + bucket.usage
            rows.sort(key=lambda r: r["total"], reverse=True)
            plugins.append(
                {
                    "name": name,
                    "total": plugin_usage.total,
                    "calls": sum(b.calls for b in models.values()),
                    "failed": sum(b.failed for b in models.values()),
                    "images": sum(b.images for b in models.values()),
                    "cache_hit": cache_hit_text(plugin_usage),
                    # 交给前端做整体汇总：比率不能相加，原始计数可以
                    "cache_reported": plugin_usage.cache_reported,
                    "output": plugin_usage.output,
                    "input_other": plugin_usage.input_other,
                    "input_cached": plugin_usage.input_cached,
                    "models": rows,
                }
            )
            grand += plugin_usage.total

        plugins.sort(key=lambda p: p["total"], reverse=True)
        return json_response(
            {
                "total_tokens": grand,
                "patched": len(self._patched),
                "recorded": self._run_calls,
                "plugins": plugins,
                "series": series,
                "series_by_plugin": by_plugin,
                "focus_series": focus_series,
                "range_days": days,
                "previous": previous,
                "generated_at": time.strftime("%H:%M:%S"),
            }
        )

    def _view_days(self) -> dict:
        """插件 -> 天 -> 模型 -> Bucket；复用保存时的基线与待保存调用合并口径。
        """
        if not self._calls:
            return store.as_buckets(self._baseline)
        merged = store.merge(
            self._baseline, store.snapshot(fold_by_day_model(self._calls))
        )
        return store.as_buckets(merged)

    def _view(self) -> dict:
        """展示用的一张表：插件 -> 模型 -> Bucket（不分天）。"""
        return store.by_plugin_model(self._view_days())

    # ------------------------------------------------------------ 指令

    @filter.command("usage", alias={"用量", "usg"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def usage_status(self, event: AstrMessageEvent, arg: str = ""):
        """按模型查看用量；用 /usage help 查看全部子命令。"""

        if not self._cfg("enabled", False):
            yield event.plain_result(
                f"模型用量统计 {VERSION}\nenabled=false —— 未安装补丁，没有数据。"
            )
            return

        scope = (arg or "").strip().lower()
        if scope in ("help", "?", "帮助"):
            yield event.plain_result(self._help_text())
            return
        if scope in ("status", "状态"):
            yield event.plain_result(self._status_text())
            return

        self._save()  # 顺手落盘：这是一条管理指令，不差这点开销
        view, label = self._usage_scope(scope)
        if scope in ("full", "详细"):
            yield event.plain_result(render_plugin_table(view, label, VERSION))
            return
        yield event.plain_result(
            render_model_table(fold_by_model_across(view), label, VERSION)
        )

    def _help_text(self) -> str:
        """子命令清单，与 _usage_scope 保持一致。"""
        return "\n".join([
            f"模型用量统计 {VERSION} · 指令",
            "",
            "/usage          一行一个模型：调用数、token、缓存命中",
            "/usage full     明细：按插件拆到模型，带失败数与图片数",
            "/usage day      今天的用量",
            "/usage week     近 7 天的用量",
            "/usage status   运行期状态：补丁数、本次运行记录、落盘情况",
            "/usage help     这份清单",
            "",
            "别名：用量 / usg。管理员指令，其他参数按「全部」处理。",
            "",
            "/usage 的数字是「落盘历史 + 本次」；/usage status 里的「本次运行记录」",
            "只算这次启动以来 —— 两者不该相等。",
        ])

    def _usage_scope(self, scope: str) -> tuple[dict, str]:
        """按子命令圈一段数据。返回 (插件 → 模型 → Bucket, 口径说明)。"""
        days = {"day": 1, "today": 1, "今天": 1, "week": 7, "7": 7, "近7天": 7}.get(
            scope, 0
        )
        label = {1: "今天", 7: "近 7 天"}.get(days, "全部")
        cutoff = cutoff_for_days(days)
        view, series, _ = store.window_view(self._view_days(), cutoff)
        span = f"{series[0]['day'][5:]} ~ {series[-1]['day'][5:]}" if series else "无记录"
        return view, f"{label} · {span}"

    def _status_text(self) -> str:
        """运行期状态。口径和用量数字不同，所以单独一条。"""
        file_name = self._data_file.name if self._data_file is not None else "不可用"
        return "\n".join([
            f"模型用量统计 {VERSION} · 运行状态",
            f"补丁 {len(self._patched)} 处 | 跳过重入 {self._skipped_reentrant} | "
            f"记账失败 {self._record_failures}",
            f"本次运行记录 {self._run_calls:,} 次 | 未落盘 {self._unsaved} 条 | "
            f"保存失败 {self._save_failures} 次",
            f"落盘文件：{file_name}",
            "",
            "「本次运行」只算这次启动以来的调用；/usage 的数字是落盘历史 + 本次。",
            "两者不该相等 —— 混在一起看会以为统计坏了。",
        ])


    @filter.command("usage_clear", alias={"用量清空", "usg_clear"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def usage_clear(self, event: AstrMessageEvent):
        """清空未保存的调用及其明细，保留已保存的日汇总。"""
        n = len(self._calls)
        event_ids = {call.event_id for call in self._calls}
        if self._events is not None:
            try:
                self._events.discard(event_ids)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[{PLUGIN_NAME}] 清理未保存明细失败：{exc!r}")
                yield event.plain_result("清理未保存明细失败，本次记录保持不变，请稍后重试。")
                return
        self._event_queue = [call for call in self._event_queue if call.event_id not in event_ids]
        self._calls.clear()
        self._unsaved = 0
        self._skipped_reentrant = 0
        self._record_failures = 0
        yield event.plain_result(
            f"模型用量统计：已清空 {n} 条内存记录。"
            f"\n落盘的历史没动 —— 要连它一起清用 /usage_reset。"
        )

    def _reset_all(self) -> dict[str, Any]:
        """清空日汇总、调用明细和待保存记录，供指令与视图共用。

        日汇总写回空结构，保留价格和文本日志；返回各存储的实际完成状态。
        """
        if self._data_file and (self._history_readonly or store.load_history(self._data_file).read_only_reason):
            return {"baseline_plugins": len(self._baseline), "memory_calls": len(self._calls), "saved": False, "details_cleared": False, "path": "", "note": "历史文件当前受保护，原件及明细均未清空。请先备份、检查格式并重载插件。"}
        old = len(self._baseline)
        calls = len(self._calls)
        self._baseline = {}
        self._calls.clear()
        self._unsaved = 0
        self._event_queue.clear()
        self._budget_logged.clear()
        self._event_dropped = 0
        detail_ok = self._events is not None and self._event_persistent
        if self._events is not None:
            try:
                self._events.clear()
                if self._event_persistent:
                    self._event_error = ""
            except Exception as exc:  # noqa: BLE001
                detail_ok = False
                self._event_error = "详细历史重置失败，请重试；旧明细可能仍然可见"
                logger.warning(f"[{PLUGIN_NAME}] 详细历史重置失败：{exc!r}")
        self._event_checkpoint = ""
        self._covered_event_ids.clear()
        ok = store.save(self._data_file, {}, event_checkpoint="") if self._data_file else False
        ok = ok and detail_ok
        if self._data_file is None:
            note = "没有可用的数据文件，只清了内存记录。"
        elif ok:
            note = "日汇总与调用明细已清空；手工价格和文本日志保留。"
        else:
            note = "重置未能全部持久化，旧日汇总或明细可能仍保留，请检查存储后重试。"
        return {
            "baseline_plugins": old,
            "memory_calls": calls,
            "saved": bool(ok),
            "details_cleared": detail_ok,
            "path": str(self._data_file) if self._data_file else "",
            "note": note,
        }

    @filter.command("usage_reset", alias={"用量重置", "usg_reset"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def usage_reset(self, event: AstrMessageEvent):
        """清空全部用量统计与调用明细，保留采集设置、价格和文本日志。"""
        result = self._reset_all()
        status = "日汇总与明细重置完成" if result["saved"] else "重置未全部持久化"
        yield event.plain_result(f"模型用量统计：{status}。\n{result['note']}")


def _looks_ok(response: Any) -> bool:
    """失败也算一次调用——失败率是排障指标。"""
    if response is None:
        return False
    role = getattr(response, "role", None)
    return role != "err"
