"""Read only fixed operational metadata from an existing AstrBot v4.30 trace DB."""

from __future__ import annotations

import sqlite3
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

TRACE_LIMIT = 200
EXAMPLE_LIMIT = 8
# The same indexed cohort is used by all projections inside one read transaction.
_COHORT = """WITH cohort AS (
    SELECT trace_id, start_ns FROM traces
    WHERE start_ns >= :start AND start_ns < :end
    ORDER BY start_ns DESC, trace_id DESC LIMIT :limit
) """


def read_trace_counts(path: Path, start: int, end: int) -> tuple[dict, bool, list, list]:
    """Query immutable-field projections; never return trace IDs, text or raw JSON.

    Range bounds are Unix nanoseconds. States are the latest persisted snapshots,
    not a reconstruction of the state at the end of an earlier interval.
    """
    counts = {k: Counter() for k in ("messages", "tasks", "tools", "workflow", "delivery", "load", "health")}
    params = {"start": start, "end": end, "limit": TRACE_LIMIT}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        deadline = time.monotonic() + 2
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        db.execute("BEGIN")
        if db.execute("PRAGMA application_id").fetchone() != (0x41535452,) or db.execute(
            "SELECT version FROM trace_meta LIMIT 1"
        ).fetchone() != (1,):
            raise ValueError("unsupported trace schema")
        extra = db.execute(
            "SELECT 1 FROM traces WHERE start_ns >= :start AND start_ns < :end "
            "ORDER BY start_ns DESC, trace_id DESC LIMIT 1 OFFSET :limit",
            params,
        ).fetchone()
        hours = Counter()
        slots = Counter()
        examples = []
        # Only booleans and allowlisted enums cross SQLite's projection boundary.
        roots = db.execute(
            _COHORT
            + """
            SELECT cohort.start_ns,
                CASE json_extract(data,'$.attributes."astrbot.kind"')
                    WHEN 'message' THEN 'message' WHEN 'agent_wakeup' THEN 'wakeup' ELSE 'other' END,
                CASE json_extract(data,'$.attributes."astrbot.source"') WHEN 'cron' THEN 1 ELSE 0 END,
                json_extract(data,'$.has_commands') IS 1, json_extract(data,'$.truncated') IS 1,
                CASE state WHEN 'running' THEN 'running' WHEN 'completed' THEN 'closed'
                    WHEN 'interrupted' THEN 'interrupted' ELSE 'unknown' END,
                EXISTS(SELECT 1 FROM events WHERE events.trace_id=cohort.trace_id
                    AND json_extract(events.data,'$.name')='response_sent'),
                EXISTS(SELECT 1 FROM spans WHERE spans.trace_id=cohort.trace_id
                    AND json_extract(spans.data,'$.attributes."astrbot.kind"')='agent'),
                (SELECT COUNT(*) FROM spans WHERE spans.trace_id=cohort.trace_id
                    AND json_extract(spans.data,'$.attributes."astrbot.kind"')='tool')
            FROM cohort JOIN traces t ON t.trace_id=cohort.trace_id
            ORDER BY cohort.start_ns DESC, cohort.trace_id DESC""",
            params,
        )
        for stamp, kind, cron, command, truncated, state, sent, agent, tools in roots:
            if len(examples) < EXAMPLE_LIMIT:
                examples.append(
                    dict(
                        kind="cron" if kind == "wakeup" and cron else kind,
                        command=bool(command),
                        runner=bool(agent),
                        tools=tools,
                        sent=bool(sent),
                        state=state,
                    )
                )
            utc = datetime.fromtimestamp(stamp // 1_000_000_000, tz=timezone.utc)
            slots[utc.isoweekday(), utc.hour // 4 * 4] += 1
            counts["health"]["sample"] += 1
            counts["health"]["truncated"] += truncated
            counts["messages"][kind] += 1
            counts["messages"]["command"] += command
            counts["delivery"]["marked" if sent else "unconfirmed"] += 1
            hours[stamp // 3_600_000_000_000] += 1
            if kind == "wakeup" and cron:
                counts["tasks"]["wake"] += 1
                counts["tasks"]["wake_" + state] += 1
                counts["tasks"]["wake_agent"] += agent
                counts["tasks"]["wake_send"] += sent
        if hours:
            counts["load"]["peak_hour"] = max(hours.values())
        groups = db.execute(
            _COHORT
            + """
            SELECT CASE json_extract(s.data,'$.attributes."astrbot.kind"')
                       WHEN 'agent' THEN 'agent' WHEN 'tool' THEN 'tool'
                       WHEN 'plugin_handler' THEN CASE json_extract(s.data,'$.attributes."astrbot.handler_category"')
                           WHEN 'command' THEN 'handler_command' WHEN 'listener' THEN 'handler_listener'
                           WHEN 'hook' THEN 'handler_hook' WHEN 'llm_tool' THEN 'handler_llm_tool'
                           ELSE 'handler_other' END END AS kind,
                CASE json_extract(s.data,'$.attributes."astrbot.runner_type"')
                    WHEN 'astrbot' THEN 'astrbot' WHEN 'dify' THEN 'dify' WHEN 'coze' THEN 'coze'
                    WHEN 'deerflow' THEN 'deerflow' WHEN 'dashscope' THEN 'dashscope' ELSE 'other' END,
                CASE WHEN json_extract(s.data,'$.end_time_unix_nano') IS NULL THEN 'open'
                    WHEN json_extract(s.data,'$.status.code')=2 THEN 'error'
                    WHEN json_extract(s.data,'$.status.code')=1 THEN 'closed' ELSE 'unknown' END,
                COUNT(*) FROM cohort JOIN spans s ON cohort.trace_id=s.trace_id
                GROUP BY 1,2,3""",
            params,
        )
        for kind, runner, state, total in groups:
            if kind == "tool":
                counts["tools"][state] += total
            elif kind == "agent":
                counts["workflow"][runner] += total
            elif kind is not None:
                counts["messages"][kind] += total
    cells = [dict(weekday=weekday, hour=hour, count=n) for (weekday, hour), n in sorted(slots.items())]
    return counts, bool(extra), examples, cells
