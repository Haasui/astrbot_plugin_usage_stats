"""Read retained AstrBot counts for one interval without joining them to plugin calls."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone

from .usage_analytics import EXPERIMENT_ID, ROW_LIMIT, analysis_window, valid_token


def window_for(period, days, day=None, *, now=None):
    """Use server-local midnight for the home page, completed UTC days for analysis."""
    now = now or datetime.now(timezone.utc)
    if period == "analysis":
        bounds = analysis_window(days, now.astimezone(timezone.utc).date().isoformat())
        start, end = (datetime.fromisoformat(bounds[key]).replace(tzinfo=timezone.utc) for key in ("start", "end"))
    else:
        today = now.astimezone().date()
        if period in ("today", "yesterday"):
            selected = today - timedelta(days=int(period == "yesterday"))
        elif period == "date" and isinstance(day, str):
            selected = date.fromisoformat(day)
            if selected.isoformat() != day or selected.year < 2000 or selected > today:
                raise ValueError("invalid server date")
        else:
            raise ValueError("invalid period")
        # The two midnights can have different offsets across DST transitions.
        midnight = datetime.combine(selected, datetime.min.time())
        start, end = midnight.astimezone(), (midnight + timedelta(days=1)).astimezone()
    return {"start": start.isoformat(), "end": end.isoformat(), "ongoing": now < end}


def summarize(rows):
    """Reproduce the home-page sum. Interrupted attempts are a subset, not an addend."""
    totals = {key: {"calls": 0, "tokens": 0} for key in
              ("legacy", "experiment", "complete", "partial", "interrupted")}
    absent = 0
    for legacy, experiment, status, other, cached, output in rows:
        counts = (other, cached, output)
        if any(n is not None and type(n) is not int for n in counts):
            raise ValueError("unsupported token type")
        amount = sum(n for n in counts if n is not None)
        if legacy:
            group = "legacy"
        elif experiment:
            group = "experiment"
        elif all(n is None for n in counts):
            absent += 1
            continue
        elif all(valid_token(n) for n in counts):
            group = "complete"
            if status in ("aborted", "error"):
                totals["interrupted"]["calls"] += 1
                totals["interrupted"]["tokens"] += amount
        else:
            group = "partial"
        totals[group]["calls"] += 1
        totals[group]["tokens"] += amount
    home = sum(totals[key]["tokens"] for key in ("legacy", "experiment", "complete", "partial"))
    if not totals["complete"]["calls"]:
        totals["complete"]["tokens"] = None
    gap = home - totals["complete"]["tokens"] if totals["complete"]["calls"] else None
    return {"available": True, "home_tokens": home, "gap_tokens": gap, "absent": absent, **totals}


async def read_host_totals(context, window):
    """One bounded projection of both host tables. No names or session IDs leave SQL."""
    unsupported = {"available": False, "reason": "unsupported"}
    try:
        from astrbot.core.db.po import ChatRequestStat, ProviderStat
        from sqlalchemy import literal, select, union_all

        start, end = (datetime.fromisoformat(window[k]).astimezone(timezone.utc).replace(tzinfo=None)
                      for k in ("start", "end"))

        def projection(model, legacy):
            return select(literal(legacy), literal(False) if legacy else model.plugin_id == EXPERIMENT_ID,
                          model.status, model.token_input_other, model.token_input_cached, model.token_output
                          ).where(model.created_at >= start, model.created_at < end)

        old = projection(ProviderStat, True).where(ProviderStat.agent_type == "internal")
        statement = union_all(projection(ChatRequestStat, False), old).limit(ROW_LIMIT + 1)
        database = context.get_db()
        if getattr(database, "inited", None) is False or not callable(getattr(database, "get_db", None)):
            return unsupported
        async with database.get_db() as session:
            rows = (await session.execute(statement)).all()
        if len(rows) > ROW_LIMIT:
            return {"available": False, "reason": "row_limit", "limit": ROW_LIMIT}
        return await asyncio.to_thread(summarize, rows)
    except (ImportError, AttributeError):
        return unsupported
    except Exception:  # Host error strings may include identifiers.
        return {"available": False, "reason": "error"}
