"""按需读取 AstrBot 的上游请求记录，不参与插件自身记账。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


def _utc_iso(value: Any) -> str | None:
    if not isinstance(value, datetime):
        return None
    # AstrBot writes UTC; its timezone=False SQLite column can return naive values.
    utc = value.replace(tzinfo=timezone.utc) if value.utcoffset() is None else value.astimezone(timezone.utc)
    return utc.isoformat().replace("+00:00", "Z")


def _label(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _token_count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


async def read_host_usage(context: Any) -> dict:
    unsupported = {"available": False, "rows": [], "reason": "unsupported"}
    failed = {"available": False, "rows": [], "reason": "error"}
    try:
        from astrbot.core.db.po import ChatRequestStat
        from sqlalchemy import select

        # Select only the projection needed by the view, not ORM entities or the
        # host's historical usage union, which also includes session identifiers.
        statement = select(
            ChatRequestStat.created_at,
            ChatRequestStat.provider_id,
            ChatRequestStat.provider_model,
            ChatRequestStat.plugin_id,
            ChatRequestStat.status,
            ChatRequestStat.token_input_other,
            ChatRequestStat.token_input_cached,
            ChatRequestStat.token_output,
        ).order_by(ChatRequestStat.id.desc()).limit(50)
    except (ImportError, AttributeError):
        return unsupported
    except Exception:  # noqa: BLE001
        return failed

    try:
        get_database = getattr(context, "get_db", None)
        if not callable(get_database):
            return unsupported
        database = get_database()
        # get_db() may initialize or migrate a cold database. Leave that to AstrBot.
        if getattr(database, "inited", None) is False:
            return unsupported
        get_session = getattr(database, "get_db", None)
        if not callable(get_session):
            return unsupported
        async with get_session() as session:
            execute = getattr(session, "execute", None)
            if not callable(execute):
                return unsupported
            records = (await execute(statement)).all()
        rows = [
            {
                "created_at": _utc_iso(created_at),
                "provider_id": _label(provider),
                "model": _label(model),
                "plugin_id": _label(plugin),
                "status": status if status in ("completed", "aborted", "error") else None,
                "input_other": _token_count(other),
                "input_cached": _token_count(cached),
                "output": _token_count(output),
            }
            for created_at, provider, model, plugin, status, other, cached, output in records
        ]
    except Exception:  # noqa: BLE001
        return failed
    return {"available": True, "rows": rows}


async def read_usage_analysis(context: Any, days=7, *, end_day=None, prices=()) -> dict:
    """Analyze retained UTC days independently of the recent-50 view and plugin store."""
    from .usage_analytics import analysis_window

    return await _read_attempts(context, analysis_window(days, end_day), prices, failures_only=False)


async def read_failed_attempts(context, scope, prices=()):
    """Project only failed/aborted requests for the local report interval, never join calls."""
    window = {k: datetime.fromisoformat(scope[k]).astimezone(timezone.utc).replace(tzinfo=None).isoformat()
              for k in ("start", "end")}
    return await _read_attempts(context, window, prices, failures_only=True)


async def _read_attempts(context, window, prices, *, failures_only):
    import asyncio
    from .usage_analytics import ROW_LIMIT, analyze_attempts, failed_attempts

    def unavailable(reason):
        return {"available": False, "reason": reason, "window": window, "row_limit": ROW_LIMIT}

    try:
        from astrbot.core.db.po import ChatRequestStat as stat
        from sqlalchemy import select

        # AstrBot persists naive UTC in this indexed timestamp column.
        statement = select(stat.created_at, stat.plugin_id, stat.provider_id, stat.provider_model,
                           stat.status, stat.token_input_other, stat.token_input_cached, stat.token_output,
                           stat.duration, stat.time_to_first_token).where(
            stat.created_at >= datetime.fromisoformat(window["start" if failures_only else "previous_start"]),
            stat.created_at < datetime.fromisoformat(window["end"]),
        )
        if failures_only:
            statement = statement.where(stat.status.in_(("error", "aborted")))
        statement = statement.limit(ROW_LIMIT + 1)
    except (ImportError, AttributeError):
        return unavailable("unsupported")
    except Exception:  # noqa: BLE001
        return unavailable("error")
    try:
        get_database = getattr(context, "get_db", None)
        database = get_database() if callable(get_database) else None
        get_session = getattr(database, "get_db", None)
        if not callable(get_session) or getattr(database, "inited", None) is False:
            return unavailable("unsupported")
        async with get_session() as session:
            execute = getattr(session, "execute", None)
            if not callable(execute):
                return unavailable("unsupported")
            records = (await execute(statement)).all()
        if len(records) > ROW_LIMIT:
            return unavailable("row_limit")

        def summarize():
            rows = ({"created_at": _utc_iso(stamp), "plugin": _label(plugin), "provider": _label(provider),
                     "model": _label(model), "status": status, "input_other": other, "input_cached": cached,
                     "output": output, "duration": duration, "time_to_first_token": ttft}
                    for stamp, plugin, provider, model, status, other, cached, output, duration, ttft in records)
            if failures_only:
                return failed_attempts(rows, prices)
            return analyze_attempts(rows, window, prices)

        return await asyncio.to_thread(summarize)
    except Exception:  # noqa: BLE001 - host exceptions may contain identifiers
        return unavailable("error")
