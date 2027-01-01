"""Group retained provider calls by message object, never by user or session."""
from __future__ import annotations

import re
import threading
import weakref
from heapq import nsmallest
from typing import TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from .stats import Shape

_UUID4 = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_TASK_KINDS = ("text", "tools", "image", "audio", "mixed")
_PAGE_SIZE = 10
_DETAIL_LIMIT = 100
_DETAIL_FIELDS = ("timestamp", "plugin", "provider", "model", "result", "tokens", "estimated_cost", "latency_ms")
_keys: dict[int, tuple[weakref.ReferenceType, str]] = {}
_lock = threading.RLock()


def current_task_key() -> str | None:
    """Return an opaque key only while the host identifies a live message event."""
    try:
        from astrbot.core.platform.astr_message_event import current_message_event

        event = current_message_event.get()
        if event is None or getattr(event, "event_kind", "message") != "message":
            return None
        # A background task can inherit a context past the end of event_context().
        if getattr(event, "_execution_active", True) is False:
            return None
    except Exception:  # Older hosts may lack the context; do not interrupt accounting.
        return None

    # A WeakKeyDictionary would merge distinct objects that compare equal. The
    # identity is process-local and never returned; guard against its reuse.
    identity = id(event)

    def release(ref):
        with _lock:
            entry = _keys.get(identity)
            if entry and entry[0] is ref:
                del _keys[identity]

    with _lock:
        entry = _keys.get(identity)
        if entry and entry[0]() is event:
            return entry[1]
        try:
            ref = weakref.ref(event, release)
        except TypeError:
            return None  # Never retain the event itself as a fallback.
        key = str(uuid4())
        _keys[identity] = (ref, key)
        return key


def task_kind(shape: Shape | None) -> str:
    """Describe the request shape, not the content or the tools actually executed."""
    if shape is None:
        return "text"
    kinds = []
    if shape.tool_count or shape.tools:
        kinds.append("tools")
    if shape.images:
        kinds.append("image")
    if shape.audio:
        kinds.append("audio")
    if len(kinds) > 1:
        return "mixed"
    return kinds[0] if kinds else "text"


def safe_task_key(value) -> str | None:
    return value if isinstance(value, str) and _UUID4.fullmatch(value) else None


def safe_task_kind(value) -> str | None:
    return value if isinstance(value, str) and value in _TASK_KINDS else None


def _add_call(task, row):
    kind = safe_task_kind(row.get("task_kind"))
    if kind and kind != task["task_kind"]:
        task["task_kind"] = "mixed" if task["task_kind"] else kind
    task["first_at"] = min(task["first_at"], row["timestamp"])
    task["last_at"] = max(task["last_at"], row["timestamp"])
    task["calls"] += 1
    task["failed"] += row["result"] == "failed"
    task["canceled"] += row["result"] == "canceled"
    task["usage_calls"] += row["usage_reported"]
    task["priced_calls"] += row["_priced_calls"]
    for field in ("tokens", "estimated_cost"):
        if row[field] is not None:
            task[field] = (task[field] or 0) + row[field]


def task_report(rows: list[dict], *, page=1, order="recent", task_key=None, select_first=False) -> dict:
    """Summarize linked details in the selected window, not whole conversations.

    Unlinked details and daily residuals are disjoint. Neither contributes to
    task counts or prices. A missing price or token count is not a known zero.
    """
    if isinstance(page, str) and page.isascii() and page.isdecimal():
        page = int(page)
    if type(page) is not int or page < 1:
        raise ValueError("page must be a positive integer")
    if order not in ("recent", "cost"):
        raise ValueError("order must be recent or cost")
    if task_key is not None and not safe_task_key(task_key):
        raise ValueError("invalid task key")

    tasks = {}
    linked = unlinked = legacy = priced = 0
    for row in rows:
        if row.get("legacy"):
            legacy += row["calls"]
            continue
        key = safe_task_key(row.get("task_key"))
        if not key or row["calls"] != 1:
            unlinked += row["calls"]
            continue
        if key not in tasks:
            tasks[key] = {
                "task_key": key, "task_kind": None, "first_at": row["timestamp"], "last_at": row["timestamp"],
                "calls": 0, "failed": 0, "canceled": 0, "tokens": None, "estimated_cost": None,
                "priced_calls": 0, "usage_calls": 0,
            }
        _add_call(tasks[key], row)
        linked += 1
        priced += row["_priced_calls"]

    def rank(task):
        recent = (-task["last_at"], task["task_key"])
        cost = task["estimated_cost"]
        return recent if order == "recent" else (cost is None, -(cost or 0), *recent)

    offset = (page - 1) * _PAGE_SIZE
    if not offset:  # The overview and initial task list need only the first page.
        page_items = nsmallest(_PAGE_SIZE, tasks.values(), key=rank)
    else:
        page_items = sorted(tasks.values(), key=rank)[offset:offset + _PAGE_SIZE]
    if select_first and task_key is None and page_items:
        task_key = page_items[0]["task_key"]
    detail = None
    if task_key in tasks:
        selected = [row for row in rows if row.get("task_key") == task_key
                    and not row.get("legacy") and row["calls"] == 1]
        selected.sort(key=lambda row: (row["timestamp"], row["id"]))
        items = [{**{field: row[field] for field in _DETAIL_FIELDS},
                  "task_kind": safe_task_kind(row.get("task_kind"))} for row in selected[:_DETAIL_LIMIT]]
        detail = {**tasks[task_key], "items": items, "truncated": len(selected) > _DETAIL_LIMIT}
    return {
        "items": page_items, "page": page, "page_size": _PAGE_SIZE,
        "total": len(tasks), "total_pages": (len(tasks) + _PAGE_SIZE - 1) // _PAGE_SIZE, "order": order,
        "linked_calls": linked, "unlinked_calls": unlinked, "legacy_calls": legacy,
        "priced_calls": priced, "detail": detail,
    }
