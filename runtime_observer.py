"""On-demand runtime evidence. No listeners, patches, files or background writers."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from .runtime_store import EXAMPLE_LIMIT, TRACE_LIMIT, read_trace_counts

# No free-form host strings enter the response, including diagnostics.
_SECTIONS = {
    "messages": (
        "宿主消息跟踪",
        "事件按跟踪计数；命令含正则。处理器按宿主跨度计数，一条事件可进入多次处理器。",
        {
            "message": "消息事件",
            "wakeup": "程序唤醒事件",
            "other": "其他事件",
            "command": "含命令处理器的事件",
            "handler_command": "处理器 · 命令或正则",
            "handler_listener": "处理器 · 监听器",
            "handler_hook": "处理器 · 钩子",
            "handler_llm_tool": "处理器 · LLM 工具",
            "handler_other": "处理器 · 未知分类",
        },
    ),
    "tasks": (
        "调度器快照与唤醒跟踪",
        "定义为当前保留的任务，不受时窗限制，每项仅有最新状态；一次性任务可能已删除。"
        "唤醒按时窗内同一条 cron 跟踪计数，各阶段可重叠；派发不等于执行或送达。",
        {
            "job_scheduled": "定义 · 已计划",
            "job_running": "定义 · 运行中",
            "job_dispatched": "定义 · 已派发",
            "job_completed": "定义 · 已完成",
            "job_failed": "定义 · 已失败",
            "job_cancelled": "定义 · 已取消",
            "job_other": "定义 · 其他状态",
            "wake": "定时唤醒事件",
            "wake_agent": "唤醒 · 进入运行器阶段",
            "wake_running": "唤醒 · 跟踪仍开放",
            "wake_closed": "唤醒 · 管道已结束",
            "wake_interrupted": "唤醒 · 跟踪中断",
            "wake_unknown": "唤醒 · 管道状态未知",
            "wake_send": "唤醒 · 有发送标记",
        },
    ),
    "tools": (
        "宿主工具跨度",
        "按宿主记录的工具调用跨度计数；结束标记不能证明工具业务成功，开放跨度也不一定仍在执行。",
        {"closed": "正常闭合", "open": "未见闭合", "error": "异常或被宿主中断", "unknown": "未知终态"},
    ),
    "workflow": (
        "宿主运行器跨度",
        "按运行器阶段进入次数计数；外部运行器名称不能证明其内部工作流或节点已经执行。",
        {
            "astrbot": "AstrBot 内置",
            "dify": "Dify",
            "coze": "Coze",
            "deerflow": "DeerFlow",
            "dashscope": "DashScope",
            "other": "其他或未知运行器",
        },
    ),
    "delivery": (
        "宿主发送标记",
        "按事件而非消息段计数，同一跟踪的多次发送只算一次。宿主标记不证明平台接收或用户已读；"
        "无标记可能是不需要回复、采集缺失或发送未记录，不算失败。",
        {"marked": "有发送标记", "unconfirmed": "未见发送标记"},
    ),
    "load": (
        "宿主队列快照",
        "排队数是查询瞬间的消息队列深度，不含执行中任务；小时峰值以样本事件的 UTC 整点分桶。",
        {"queue": "当前消息排队数", "peak_hour": "样本内单小时最多事件"},
    ),
    "health": (
        "采集状态",
        f"仅访问现有跟踪库，不开启宿主记录。按开始时间取最近 {TRACE_LIMIT} 条保留事件；"
        f"阶段例子只取其中最近 {EXAMPLE_LIMIT} 条；同一事件的标记不能证明阶段顺序。"
        "更早记录可能过期、缺失，不推算全量覆盖率。",
        {
            "trace_on": "宿主当前开启跟踪（1 是 / 0 否）",
            "sample": "已读保留跟踪",
            "truncated": "宿主标记内容被截断的跟踪",
        },
    ),
}


async def _cron_counts(context: Any) -> dict:
    from astrbot.core.db.po import CronJob
    from sqlalchemy import case, func, select

    db = context.get_db()
    if getattr(db, "inited", None) is False:
        raise ValueError("cold database")
    statuses = ("scheduled", "running", "dispatched", "completed", "failed", "cancelled")
    bucket = case((CronJob.status.in_(statuses), CronJob.status), else_="other")
    async with db.get_db() as session:
        records = (await session.execute(select(bucket, func.count()).group_by(bucket))).all()
    return {"job_" + status: n for status, n in records if status in (*statuses, "other")}


async def read_runtime(context: Any, *, enabled: bool, days: int = 7, now: float | None = None) -> dict:
    """Return aggregate evidence for [now-days, now), plus clearly labelled live snapshots."""
    days = min(90, max(1, days)) if type(days) is int else 7
    as_of = time.time() if now is None else now
    sections = {
        k: dict(status="disabled", source=src, note=note, rows=[]) for k, (src, note, _) in _SECTIONS.items()
    }
    result = dict(
        enabled=enabled is True,
        days=days,
        as_of=as_of,
        sections=sections,
        examples=[],
        activity={"timezone": "UTC", "block_hours": 4, "cells": []},
    )
    if enabled is not True:
        return result

    counts: dict[str, dict] = {k: {} for k in sections}
    trace_ok = cron_ok = queue_ok = clipped = False
    try:
        cfg = context.get_config()
        trace_on = cfg.get("trace_enable", False)
        if type(trace_on) is bool:
            counts["health"]["trace_on"] = int(trace_on)
        path = Path(cfg.get("trace_db_path") or "logs/traces.db")
        if not path.is_absolute():
            from astrbot.core.utils.astrbot_path import get_astrbot_data_path

            path = Path(get_astrbot_data_path()) / path
        end = int(as_of * 1_000_000_000)
        data, clipped, examples, cells = await asyncio.to_thread(
            read_trace_counts, path, end - days * 86_400_000_000_000, end
        )
        for key in counts:
            counts[key].update(data[key])
        counts["health"].setdefault("sample", 0)
        result["examples"] = examples
        result["activity"]["cells"] = cells
        trace_ok = True
    except Exception:  # The DB may be absent, busy, malformed or from an incompatible host.
        pass
    try:
        counts["tasks"].update(await _cron_counts(context))
        cron_ok = True
    except Exception:
        pass
    try:
        depth = context.get_event_queue().qsize()
        if type(depth) is int and depth >= 0:
            counts["load"]["queue"] = depth
            queue_ok = True
    except Exception:
        pass

    degraded = clipped or bool(counts["health"].get("truncated"))
    for key, section in sections.items():
        availability = [trace_ok]
        if key == "load":
            availability.append(queue_ok)
        elif key == "tasks":
            availability.append(cron_ok)
        elif key == "health":
            availability.append("trace_on" in counts[key])
        labels = _SECTIONS[key][2]
        section["rows"] = [
            dict(key=k, label=label, count=counts[key][k]) for k, label in labels.items() if k in counts[key]
        ]
        if not any(availability):
            section["status"] = "unavailable"
        elif not all(availability) or degraded:
            section["status"] = "partial"
        else:
            section["status"] = "available" if section["rows"] else "empty"
        if not trace_ok:
            section["note"] += " 未能读取兼容的宿主跟踪库。"
        elif clipped:
            section["note"] += f" 已达 {TRACE_LIMIT} 条样本上限。"
        if counts["health"].get("truncated"):
            section["note"] += " 宿主标记部分跟踪被截断。"
        if trace_ok and counts["health"].get("trace_on") == 0:
            section["note"] += " 宿主当前关闭跟踪，只展示已保留记录。"
    if not cron_ok:
        sections["tasks"]["note"] += " 未能读取调度器定义快照。"
    if not queue_ok:
        sections["load"]["note"] += " 当前队列深度不可用。"
    return result
