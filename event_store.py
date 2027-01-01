"""SQLite detail history and manual USD prices, independent of AstrBot.

Daily Bucket objects retain totals; detail rows replace their own contributions,
leaving daily legacy history. No sessions, messages, credentials or exception text
are persisted.
"""
from __future__ import annotations

import csv
import io
import json
from uuid import uuid4
import math
import re
import sqlite3
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Mapping

from .task_cost import safe_task_key, safe_task_kind, task_report

if TYPE_CHECKING:
    from .stats import Call

_UTC_OFFSET = 8 * 3600
_TZ = timezone(timedelta(seconds=_UTC_OFFSET))
_VERSION = 4
_PRICE_FIELDS = ("input", "cache_read", "cache_write", "output")
_TOKEN_FIELDS = ("input_other", "input_cached", "output", "reasoning", "cache_write")
_USAGE_COUNTERS = (*_TOKEN_FIELDS, "cache_reported", "usage_reported")
_CELL_TOTALS = {"calls": 0, "tokens": None, "estimated_cost": None, "priced_calls": 0}
_EVENT_FIELDS = ("id", "timestamp", "plugin", "provider", "model", "result",
                 "input_other", "input_cached", "output", "reasoning", "cache_write",
                 "tokens", "latency_ms", "ttft_ms", "tps", "estimated_cost")
_TOP_TASK_FIELDS = ("task_key", "last_at", "calls", "failed", "canceled", "tokens",
                    "usage_calls", "estimated_cost", "priced_calls")
_RFC3339 = re.compile(r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})$")


def _number(value, name: str, *, integer: bool = False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a nonnegative finite number")
    try:
        finite = math.isfinite(value)
    except OverflowError as exc:
        raise ValueError(f"{name} is out of range") from exc
    if not finite or value < 0 or (integer and int(value) != value):
        raise ValueError(f"{name} must be a nonnegative finite number")
    return int(value) if integer else float(value)


def _nullable(value, name: str, *, integer: bool = False):
    return None if value is None else _number(value, name, integer=integer)


def _epoch(value, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite epoch timestamp")
    try:
        datetime.fromtimestamp(value, _TZ)
    except (ValueError, OverflowError, OSError) as exc:
        raise ValueError(f"invalid {name}") from exc
    return float(value)


def _midnight(epoch: float) -> float:
    # Fixed UTC+8, like stats.day_key; a subsecond just before midnight stays on the prior day.
    return float((math.floor(epoch) + _UTC_OFFSET) // 86400 * 86400 - _UTC_OFFSET)


def _parse_time(value, name: str) -> float:
    if not isinstance(value, str) or not _RFC3339.fullmatch(value):
        raise ValueError(f"{name} must be RFC3339 with a timezone")
    if value[-1:].upper() != "Z" and (int(value[-5:-3]) > 23 or int(value[-2:]) > 59):
        raise ValueError(f"invalid {name} timezone offset")
    try:
        parsed = datetime.fromisoformat(value.upper().replace("Z", "+00:00"))
        return _epoch(parsed.timestamp(), name)
    except (ValueError, OverflowError, OSError) as exc:
        raise ValueError(f"invalid {name}") from exc


def _positive_int(value, name: str) -> int:
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        value = int(value)
    value = _number(value, name, integer=True)
    if value < 1:
        raise ValueError(f"{name} must be positive")
    return value


def _query(query: Mapping, now: float):
    if not isinstance(query, Mapping):
        raise ValueError("query must be a mapping")
    days, result = query.get("days", "30"), query.get("result", "all")
    group, speed = query.get("group", "model"), query.get("speed_mode", "total")
    if days not in ("1", "7", "30", "0"):
        raise ValueError("days must be 1, 7, 30 or 0")
    if result not in ("all", "success", "failed", "canceled"):
        raise ValueError("invalid result")
    if group not in ("model", "plugin") or speed not in ("total", "ttft"):
        raise ValueError("invalid group or speed_mode")
    explicit_start, explicit_end = query.get("start") is not None, query.get("end") is not None
    start = (_parse_time(query["start"], "start") if explicit_start else
             None if days == "0" else _midnight(now) - (int(days) - 1) * 86400)
    end = _parse_time(query["end"], "end") if explicit_end else now
    if start is not None and (start > end or (start == end and (explicit_start or explicit_end))):
        raise ValueError("start must precede end")
    out = {"days": days, "result": result, "group": group,
           "page": _positive_int(query.get("page", 1), "page"),
           "page_size": min(200, _positive_int(query.get("page_size", 50), "page_size")),
           "speed_mode": speed}
    for name in ("plugin", "provider", "model"):
        text = query.get(name, "")
        if not isinstance(text, str):
            raise ValueError(f"{name} must be a string")
        out[name] = text
    # Omitted bounds stay omitted: inferred times echoed as explicit would
    # exclude daily legacy history on a subsequent otherwise identical request.
    if explicit_start:
        out["start"] = datetime.fromtimestamp(start, _TZ).isoformat()
    if explicit_end:
        out["end"] = datetime.fromtimestamp(end, _TZ).isoformat()
    return out, start, end, explicit_start, explicit_end


def _matches(row: dict, query: dict) -> bool:
    return ((not query["plugin"] or row["plugin"] == query["plugin"])
            and (not query["provider"] or row["provider"] == query["provider"])
            and (not query["model"] or row["model"] == query["model"]))


def _sum_known(rows, key: str):
    values = [row[key] for row in rows if row.get(key) is not None]
    return sum(values) if values else None


def _add_totals(cell: dict, row: dict) -> None:
    cell["calls"] += row["calls"]
    cell["priced_calls"] += row["_priced_calls"]
    for key in ("tokens", "estimated_cost"):
        if row[key] is not None:
            cell[key] = (cell[key] or 0) + row[key]


def _unfiltered_window(query: dict) -> bool:
    return query["result"] == "all" and not any(
        query.get(key) for key in ("start", "end", "plugin", "model", "provider")
    )


def _top_tasks(rows: list[dict], query: dict) -> dict | None:
    # Only offer drill-down for windows the task report can reproduce.
    if query["days"] not in ("1", "7", "30") or not _unfiltered_window(query):
        return None
    report = task_report(rows, order="cost")
    fields = ("total", "linked_calls", "unlinked_calls", "legacy_calls", "priced_calls")
    items = [item for item in report["items"] if item["estimated_cost"] is not None][:3]
    return {**{key: report[key] for key in fields},
            "items": [{key: item[key] for key in _TOP_TASK_FIELDS} for item in items]}


def _tps(row: dict, mode: str):
    duration = row.get("latency_ms")
    if row.get("result") != "success" or not row.get("output") or duration is None or duration <= 0:
        return None, None
    if mode == "ttft":
        first = row.get("ttft_ms")
        if first is None or first <= 0 or first >= duration or duration - first < 100:
            return None, None
        duration -= first
    return row["output"] * 1000 / duration, duration


def _cost(row: dict, prices: dict):
    price = prices.get((row["provider"], row["model"]))
    if price is None:
        price = prices.get(("", row["model"]))
    if price is None or not row.get("usage_reported"):
        return None
    total = 0.0
    writes = row.get("cache_write") or 0
    for count, field in ((max(0, row["input_other"] - writes), "input"), (row["input_cached"], "cache_read"),
                         (writes, "cache_write"), (row["output"], "output")):
        if count:
            rate = price[field]
            if rate is None:
                return None
            total += count * rate / 1_000_000
    return total


class ReconciliationRequired(ValueError):
    requires_reconciliation = True


class EventStore:
    """Short, locked transactions; errors deliberately reach the caller.

    clear() preserves prices. keep_days=0 disables age pruning; max_events=0
    removes all details. Caller-owned daily aggregates are never modified.
    """

    def __init__(self, path: Path | str = ":memory:"):
        if not isinstance(path, (Path, str)) or not str(path):
            raise ValueError("path must name a database or :memory:")
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._closed = False
        try:
            self._db.execute("PRAGMA busy_timeout=5000")
            self._db.execute("PRAGMA temp_store=MEMORY")
            self._migrate()
        except BaseException:
            self._db.close()
            raise

    def _migrate(self):
        self._db.execute("BEGIN IMMEDIATE")
        try:
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            if version > _VERSION:
                raise ValueError("event history schema is newer than this plugin")
            if version == 1 and self._db.execute("SELECT COUNT(*) FROM events").fetchone()[0]:
                raise ReconciliationRequired("Existing v1 detail records have no daily inclusion proof; preserve and reconcile the database before importing details")
            if version == 0:
                existing = self._db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
                if existing:
                    raise ValueError("unversioned event history schema is not recognized")
                self._db.execute("""CREATE TABLE events (
                    event_id TEXT PRIMARY KEY NOT NULL, timestamp REAL NOT NULL,
                    plugin TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
                    result TEXT NOT NULL CHECK(result IN ('success','failed','canceled')),
                    input_other INTEGER NOT NULL, input_cached INTEGER NOT NULL,
                    output INTEGER NOT NULL, reasoning INTEGER, cache_write INTEGER,
                    cache_reported INTEGER NOT NULL, usage_reported INTEGER NOT NULL,
                    latency_ms REAL, ttft_ms REAL)""")
                self._db.execute("CREATE INDEX events_time ON events(timestamp DESC,event_id DESC)")
                self._db.execute("""CREATE TABLE prices (
                    provider TEXT NOT NULL, model TEXT NOT NULL,
                    input REAL, cache_read REAL, cache_write REAL, output REAL,
                    PRIMARY KEY(provider,model))""")
            if version < 2:
                self._db.execute("CREATE TABLE IF NOT EXISTS event_checkpoints (token TEXT PRIMARY KEY NOT NULL, event_ids TEXT NOT NULL)")
            if version < 3:
                self._db.execute("CREATE TABLE IF NOT EXISTS catalog_prices (model TEXT PRIMARY KEY NOT NULL, input REAL, cache_read REAL, cache_write REAL, output REAL, source_provider TEXT NOT NULL)")
                self._db.execute("CREATE TABLE IF NOT EXISTS catalog_state (id INTEGER PRIMARY KEY CHECK(id=1), source TEXT NOT NULL, updated_at REAL NOT NULL)")
            if version < 4:
                # Existing details have no reliable link to a message. Leave them NULL.
                columns = {row[1] for row in self._db.execute("PRAGMA table_info(events)")}
                for name in ("task_key", "task_kind"):
                    if name not in columns:
                        self._db.execute(f"ALTER TABLE events ADD COLUMN {name} TEXT")
                self._db.execute(f"PRAGMA user_version={_VERSION}")
            catalog_columns = {row[1] for row in self._db.execute("PRAGMA table_info(catalog_prices)")}
            state_columns = {row[1] for row in self._db.execute("PRAGMA table_info(catalog_state)")}
            if not {"model", "source_provider", *_PRICE_FIELDS} <= catalog_columns or not {"id", "source", "updated_at"} <= state_columns:
                raise ValueError("invalid price catalog schema")
            checkpoint_columns = {row[1] for row in self._db.execute("PRAGMA table_info(event_checkpoints)")}
            if not {"token", "event_ids"} <= checkpoint_columns:
                raise ValueError("invalid event checkpoint schema")
            columns = {row[1] for row in self._db.execute("PRAGMA table_info(events)")}
            required = {"event_id", "timestamp", "plugin", "provider", "model", "result",
                        "input_other", "input_cached", "output", "reasoning", "cache_write",
                        "cache_reported", "usage_reported", "latency_ms", "ttft_ms", "task_key", "task_kind"}
            price_columns = {row[1] for row in self._db.execute("PRAGMA table_info(prices)")}
            if not required <= columns or not {"provider", "model", *_PRICE_FIELDS} <= price_columns:
                raise ValueError("invalid event history schema")
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def _mutate(self, operation):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                operation()
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    @staticmethod
    def _event_values(call: Call) -> tuple:
        event_id = getattr(call, "event_id", None)
        if not isinstance(event_id, str) or not event_id:
            raise ValueError("call.event_id must be a stable nonempty string")
        result = getattr(call, "result", None) or ("success" if call.ok else "failed")
        if result not in ("success", "failed", "canceled"):
            raise ValueError("invalid call result")
        usage = call.usage
        counts = [_number(getattr(usage, name), name, integer=True)
                  for name in ("input_other", "input_cached", "output")]
        optional = [_nullable(getattr(usage, name, None), name, integer=True)
                    for name in ("reasoning", "cache_write")]
        latency = _nullable(getattr(call.shape, "ms", None), "latency_ms")
        first = _nullable(getattr(call, "ttft_ms", None), "ttft_ms")
        text = [call.plugin, call.provider_id, call.model]
        if not all(isinstance(value, str) for value in text):
            raise ValueError("plugin, provider and model must be strings")
        return (event_id, _epoch(call.timestamp, "timestamp"), *text, result,
                *counts, *optional, int(bool(usage.cache_reported)),
                int(bool(getattr(usage, "usage_reported", True))), latency, first,
                safe_task_key(getattr(call, "task_key", None)), safe_task_kind(getattr(call, "task_kind", None)))

    def append(self, call: Call) -> None:
        self.append_many([call])

    def append_many(self, calls: list[Call]) -> None:
        """Validate first, then commit the entire batch or leave it safe to retry."""
        if not calls:
            return
        values = [self._event_values(call) for call in calls]
        self._mutate(lambda: self._db.executemany(
            "INSERT INTO events (event_id,timestamp,plugin,provider,model,result,input_other,input_cached,output,"
            "reasoning,cache_write,cache_reported,usage_reported,latency_ms,ttft_ms,task_key,task_kind) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(event_id) DO NOTHING", values))

    def prune(self, keep_days: int = 60, max_events: int = 20000, now: float | None = None) -> None:
        keep_days = _number(keep_days, "keep_days", integer=True)
        max_events = _number(max_events, "max_events", integer=True)
        now = _epoch(time.time() if now is None else now, "now")

        def operation():
            if keep_days:
                cutoff = _midnight(now) - (keep_days - 1) * 86400
                self._db.execute("DELETE FROM events WHERE timestamp < ?", (cutoff,))
            self._db.execute("DELETE FROM events WHERE event_id IN "
                             "(SELECT event_id FROM events ORDER BY timestamp DESC,event_id DESC LIMIT -1 OFFSET ?)",
                             (max_events,))
        self._mutate(operation)

    def covered_ids(self, token: str) -> set[str]:
        """Resolve the exact detail batch atomically named by the JSON snapshot."""
        if not token:
            return set()
        with self._lock:
            row = self._db.execute("SELECT event_ids FROM event_checkpoints WHERE token = ?", (token,)).fetchone()
        if row is None:
            raise ValueError("daily history references an unavailable event checkpoint")
        values = json.loads(row[0])
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
            raise ValueError("invalid event checkpoint contents")
        return set(values)

    def prepare_checkpoint(self, protected_token: str = "", included_ids=()) -> str:
        """Persist inclusion proof before the caller atomically publishes its JSON."""
        token = str(uuid4())
        included = set(included_ids)
        if any(not isinstance(value, str) or not value for value in included):
            raise ValueError("included event IDs must be nonempty strings")
        def operation():
            ids = sorted(included | {row[0] for row in self._db.execute("SELECT event_id FROM events")})
            self._db.execute("DELETE FROM event_checkpoints WHERE token != ?", (protected_token,))
            self._db.execute("INSERT INTO event_checkpoints VALUES (?,?)", (token, json.dumps(ids)))
        self._mutate(operation)
        return token

    def finalize_checkpoint(self, token: str) -> None:
        """Release superseded proofs only after the JSON publish succeeds."""
        self._mutate(lambda: self._db.execute("DELETE FROM event_checkpoints WHERE token != ?", (token,)))

    def uncovered(self, token: str):
        """Recover committed details absent from the last durable daily snapshot."""
        from .stats import Call, Shape, Usage
        covered = self.covered_ids(token)
        with self._lock:
            # A clean shutdown needs only an index scan of IDs, not all detail and price columns.
            if covered and all(row[0] in covered for row in self._db.execute("SELECT event_id FROM events")):
                return []
            events = [row for row in self._db.execute("SELECT * FROM events ORDER BY timestamp DESC,event_id DESC")
                      if row["event_id"] not in covered]
        return [Call(
            plugin=row["plugin"], provider_id=row["provider"], model=row["model"],
            timestamp=row["timestamp"], usage=Usage(
                row["input_other"], row["input_cached"], row["output"], row["cache_reported"],
                reasoning=row["reasoning"], cache_write=row["cache_write"], usage_reported=row["usage_reported"]),
            ok=row["result"] == "success", result=row["result"], event_id=row["event_id"],
            ttft_ms=row["ttft_ms"], shape=Shape(ms=row["latency_ms"]) if row["latency_ms"] is not None else None,
            task_key=safe_task_key(row["task_key"]), task_kind=safe_task_kind(row["task_kind"]),
        ) for row in events]

    def discard(self, event_ids) -> None:
        """Remove a selected unsaved batch without touching retained history or prices."""
        ids = list(event_ids)
        if any(not isinstance(value, str) or not value for value in ids):
            raise ValueError("event IDs must be nonempty strings")
        if ids:
            self._mutate(lambda: self._db.executemany(
                "DELETE FROM events WHERE event_id = ?", ((value,) for value in ids)))

    def clear(self) -> None:
        self._mutate(lambda: self._db.execute("DELETE FROM events"))

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._db.close()
                self._closed = True

    def save_prices(self, rows: list[dict]) -> None:
        if not isinstance(rows, list):
            raise ValueError("prices must be a list")
        clean, seen = [], set()
        for row in rows:
            if not isinstance(row, dict) or set(row) - {"model", "provider", *_PRICE_FIELDS}:
                raise ValueError("invalid price row fields")
            model, provider = row.get("model"), row.get("provider", "")
            if not isinstance(model, str) or not model or not isinstance(provider, str):
                raise ValueError("price model/provider must be strings; model cannot be empty")
            if (provider, model) in seen:
                raise ValueError("duplicate price model/provider")
            seen.add((provider, model))
            clean.append((provider, model, *[_nullable(row.get(key), key) for key in _PRICE_FIELDS]))

        def operation():
            self._db.execute("DELETE FROM prices")
            self._db.executemany("INSERT INTO prices VALUES (?,?,?,?,?,?)", clean)
        self._mutate(operation)

    def save_catalog(self, rows: list[dict], updated_at: float | None = None) -> None:
        """Atomically replace public reference prices without changing manual overrides."""
        if not isinstance(rows, list) or not rows or len(rows) > 20000:
            raise ValueError("price catalog must contain 1 through 20000 rows")
        stamp = _epoch(time.time() if updated_at is None else updated_at, "updated_at")
        clean, seen = [], set()
        allowed = {"model", "provider", "source_provider", *_PRICE_FIELDS}
        for row in rows:
            if not isinstance(row, dict) or set(row) - allowed:
                raise ValueError("invalid catalog fields")
            model, origin = row.get("model"), row.get("source_provider")
            if not isinstance(model, str) or not model.strip() or len(model) > 512 or row.get("provider", "") != "":
                raise ValueError("invalid reference model identity")
            if not isinstance(origin, str) or not origin.strip() or len(origin) > 512 or model in seen:
                raise ValueError("invalid or duplicate catalog model")
            seen.add(model)
            values = {key: _nullable(row.get(key), key) for key in _PRICE_FIELDS}
            if values["input"] is None or values["output"] is None:
                raise ValueError("reference input and output rates are required")
            clean.append((model, *[values[key] for key in _PRICE_FIELDS], origin))
        def operation():
            self._db.execute("DELETE FROM catalog_prices")
            self._db.executemany("INSERT INTO catalog_prices VALUES (?,?,?,?,?,?)", clean)
            self._db.execute("INSERT INTO catalog_state VALUES (1,?,?) ON CONFLICT(id) DO UPDATE SET source=excluded.source,updated_at=excluded.updated_at", ("models.dev", stamp))
        self._mutate(operation)

    @staticmethod
    def _pricing(rows: list[dict], prices: list[dict], overview: dict, catalog_info: dict, query: dict,
                 *, used_only: bool = False) -> dict:
        price_map = {(price["provider"], price["model"]): price for price in prices}
        grouped = {}
        for row in rows:
            identity = (row["provider"], row["model"])
            if identity not in grouped:
                grouped[identity] = {"provider": identity[0], "model": identity[1],
                                     **_CELL_TOTALS, "unpriced_calls": 0}
            target = grouped[identity]
            _add_totals(target, row)
            target["unpriced_calls"] += row["calls"] - row["_priced_calls"]
        used_models = {model for _, model in grouped}
        deferred = False
        for identity, price in price_map.items():
            if query["model"] and identity[1] != query["model"]:
                continue
            if query["provider"] and identity[0] not in ("", query["provider"]):
                continue
            if identity in grouped or (identity[0] == "" and identity[1] in used_models):
                continue
            # Keep all manual overrides for editing. Only omit unused public catalog entries.
            if used_only and price["price_source"] == "models.dev":
                deferred = True
                continue
            grouped[identity] = {"provider": identity[0], "model": identity[1], "calls": 0, "tokens": 0,
                "estimated_cost": 0, "priced_calls": 0, "unpriced_calls": 0}
        for identity, row in grouped.items():
            price = price_map.get(identity)
            if price is None:
                price = price_map.get(("", row["model"]))
            row["price"] = {key: price[key] for key in _PRICE_FIELDS} if price is not None else None
            row["price_source"] = price["price_source"] if price is not None else None
            row["source_provider"] = price.get("source_provider") if price is not None else None
        result = sorted(grouped.values(), key=lambda row: (-row["calls"], row["model"], row["provider"]))
        pricing = {
            "total_cost": overview["estimated_cost"] if overview["calls"] else 0,
            "priced_calls": overview["priced_calls"], "unpriced_calls": overview["unpriced_calls"],
            "available_prices": len({price["model"] for price in prices if any(price[key] is not None for key in _PRICE_FIELDS)}),
            "updated_at": catalog_info["updated_at"], "source": "models.dev", "rows": result,
        }
        if deferred:
            pricing["catalog_deferred"] = True
        return pricing

    def _price_rows(self):
        manual = self._db.execute("SELECT * FROM prices ORDER BY provider,model")
        catalog = self._db.execute("SELECT * FROM catalog_prices ORDER BY model")
        effective = {("", row["model"]): {**dict(row), "provider": "", "price_source": "models.dev"} for row in catalog}
        for row in manual:
            effective[(row["provider"], row["model"])] = {**dict(row), "price_source": "manual", "source_provider": None}
        return list(effective.values())

    def price_rows(self):
        """Return current pricing rules without loading the plugin event history."""
        with self._lock:
            return self._price_rows()

    def _snapshot(self, start: float | None, end: float):
        # Separate predicates keep both the finite and all-history scans indexable.
        sql = "SELECT * FROM events WHERE timestamp < ?"
        params = [end]
        if start is not None:
            sql += " AND timestamp >= ?"
            params.append(start)
        sql += " ORDER BY timestamp DESC,event_id DESC"
        with self._lock:
            self._db.execute("BEGIN")
            try:
                detail_start = self._db.execute("SELECT MIN(timestamp) FROM events").fetchone()[0]
                cursor = self._db.execute(sql, params)
                cursor.row_factory = None
                columns = tuple(field[0] for field in cursor.description)
                events = [dict(zip(columns, row)) for row in cursor]
                prices = self._price_rows()
                state = self._db.execute("SELECT source,updated_at FROM catalog_state WHERE id=1").fetchone()
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        catalog = {"source": "models.dev", "updated_at": state["updated_at"] if state else None}
        return events, prices, catalog, detail_start

    @staticmethod
    def _merge(events: list[dict], aggregates: dict, warnings: set[str], covered_ids, start, end):
        contributions = defaultdict(lambda: defaultdict(int))
        for row in events:
            if covered_ids is not None and row["event_id"] not in covered_ids:
                continue
            day = _midnight(row["timestamp"])
            cell = contributions[(row["plugin"], day, row["provider"], row["model"])]
            cell["calls"] += 1
            cell["failed"] += row["result"] == "failed"
            cell["canceled"] += row["result"] == "canceled"
            for name in _USAGE_COUNTERS:
                cell[name] += row[name] or 0
        legacy, visited = [], set()
        midnights = {}
        for plugin, days in aggregates.items():
            for day, models in days.items():
                if day not in midnights:
                    try:
                        midnights[day] = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=_TZ).timestamp()
                    except (TypeError, ValueError) as exc:
                        raise ValueError("invalid aggregate day") from exc
                stamp = midnights[day]
                if (start is not None and stamp < start) or stamp >= end:
                    continue
                for model_key, bucket in models.items():
                    provider, sep, model = model_key.partition("|")
                    key = (plugin, stamp, provider, model if sep else "")
                    visited.add(key)
                    detail = contributions[key]
                    usage = bucket.usage  # Actual Bucket objects, never raw JSON.
                    raw = {"calls": bucket.calls, "failed": bucket.failed,
                           "canceled": getattr(bucket, "canceled", 0),
                           "input_other": usage.input_other, "input_cached": usage.input_cached,
                           "output": usage.output, "reasoning": getattr(usage, "reasoning", None),
                           "cache_write": getattr(usage, "cache_write", None),
                           "cache_reported": usage.cache_reported,
                           "usage_reported": getattr(usage, "usage_reported", bucket.calls)}
                    residual = {}
                    for name, value in raw.items():
                        if value is None:
                            residual[name] = None
                        else:
                            difference = value - detail[name]
                            if difference < 0:
                                warnings.add("Daily aggregates and detail contributions differ; negative residuals were clamped.")
                            residual[name] = max(0, difference)
                    if not residual["calls"]:
                        if any(residual[name] for name in ("input_other", "input_cached", "output", "reasoning", "cache_write")):
                            warnings.add("Daily aggregates contain token residuals without calls; totals retain those residuals.")
                        else:
                            continue
                    residual.update(plugin=plugin, provider=key[2], model=key[3],
                                    timestamp=stamp, legacy=True)
                    residual["success"] = max(0, residual["calls"] - residual["failed"] - residual["canceled"])
                    legacy.append(residual)
        if any(key not in visited for key in contributions):
            warnings.add("Some details have no matching daily aggregate; their contributions are included once.")
        return legacy

    @staticmethod
    def _prepare(row: dict, price_map: dict, mode: str) -> dict:
        # Both detail and residual dictionaries belong to this selection alone.
        # Old JSON has no usage_reported counter. Positive retained counters are
        # still known history; do not hide them when details are pruned/restarted.
        if row.get("legacy") and not row["usage_reported"] and any(row[key] for key in ("input_other", "input_cached", "output")):
            row["usage_reported"] = 1
        if not row.get("legacy"):
            row["id"] = row.pop("event_id")
            row["calls"] = 1
            for result in ("success", "failed", "canceled"):
                row[result] = int(row["result"] == result)
        # Follow Usage.total: reasoning is contained in output and cache writes
        # annotate the existing uncached-input column, not additional tokens.
        row["tokens"] = (row["input_other"] + row["input_cached"] + row["output"]
                         if row["usage_reported"] else None)
        row["_write_exceeds_input"] = (row["cache_write"] or 0) > row["input_other"]
        row["estimated_cost"] = None if row["_write_exceeds_input"] else _cost(row, price_map)
        # Daily buckets may mix reported calls with calls that have no usage.
        row["_priced_calls"] = (min(row["calls"], row["usage_reported"])
                                if row["estimated_cost"] is not None else 0)
        if not row["usage_reported"]:
            for key in ("input_other", "input_cached", "output"):
                row[key] = None
        elif not row["cache_reported"]:
            row["input_cached"] = None
        row["tps"], row["_tps_duration"] = _tps(row, mode)
        return row

    def _select(self, query: Mapping, aggregates: dict, now: float | None, covered_ids=None):
        now = _epoch(time.time() if now is None else now, "now")
        normalized, start, end, explicit_start, explicit_end = _query(query, now)
        # Reconcile complete local days before applying exact, half-open filters.
        # Otherwise a detail just outside the requested hours becomes a false legacy call.
        lower = _midnight(start) if start is not None else None
        upper = _midnight(end)
        if upper < end:
            upper += 86400
        events, prices, catalog_info, detail_start = self._snapshot(lower, upper)
        warnings: set[str] = set()
        legacy = self._merge(events, aggregates, warnings, covered_ids, lower, upper)
        price_map = {(row["provider"], row["model"]): row for row in prices}
        options = {name + "s": set() for name in ("plugin", "model", "provider")}
        selected, details, excluded = [], [], 0
        for raw in events:
            if not ((start is None or raw["timestamp"] >= start) and raw["timestamp"] < end):
                continue
            for name in ("plugin", "model", "provider"):
                options[name + "s"].add(raw[name])
            if _matches(raw, normalized) and (normalized["result"] == "all" or raw["result"] == normalized["result"]):
                row = self._prepare(raw, price_map, normalized["speed_mode"])
                selected.append(row)
                details.append(row)
        for raw in legacy:
            day_start, day_end = raw["timestamp"], raw["timestamp"] + 86400
            for name in ("plugin", "model", "provider"):
                options[name + "s"].add(raw[name])
            if not _matches(raw, normalized):
                continue
            partial = ((explicit_start and start is not None and start > day_start) or
                       (explicit_end and end < day_end))
            if normalized["result"] != "all" or partial:
                excluded += raw["calls"]
                continue
            selected.append(self._prepare(raw, price_map, normalized["speed_mode"]))
        if excluded:
            warnings.add("Legacy daily calls excluded: result or partial-day filters cannot recover their exact tokens or times.")
        legacy_calls = sum(row["calls"] for row in selected if row.get("legacy"))
        if legacy_calls:
            warnings.add("Legacy history has daily granularity; latency, TTFT and TPS use detail samples only.")
        if any(row["_write_exceeds_input"] for row in selected):
            warnings.add("Cache-write metadata exceeds normalized input; totals retain Usage.total and affected calls are not priced.")
        if any(row["usage_reported"] < row["calls"] for row in selected):
            warnings.add("Some calls did not report usage; token and price sums cover reported samples only.")
        if any(row.get("input_cached") is None for row in selected):
            warnings.add("Some calls did not report cache usage; cache ratios use reported samples only.")
        return normalized, start, end, selected, details, prices, options, {
            "legacy_calls": legacy_calls, "detail_calls": len(details), "excluded_legacy_calls": excluded,
            "detail_start": detail_start, "warnings": warnings}, catalog_info

    def insight_rows(self, query: Mapping, aggregates: dict, now: float | None = None, covered_ids=None):
        """Return all selected rows and effective prices from one snapshot, before paging."""
        _, _, _, rows, _, prices, _, _, _ = self._select(query, aggregates, now, covered_ids)
        return rows, prices

    def reconciliation_totals(self, window, aggregates, covered_ids):
        """Use the unfiltered overview selection, excluding non-recoverable partial days."""
        query = {k: window[k] for k in ("start", "end")}
        _, _, _, rows, _, _, _, coverage, _ = self._select(query, aggregates, None, covered_ids)
        counts = {key: sum(row[key] for row in rows) for key in ("calls", "success", "failed", "canceled")}
        return {"available": True, **counts,
                "tokens": _sum_known(rows, "tokens"), "excluded": coverage["excluded_legacy_calls"],
                "incomplete": any(row["usage_reported"] < row["calls"] for row in rows)}

    def dashboard(self, query: Mapping, aggregates: dict, now: float | None = None, covered_ids=None,
                  budget_rules=None) -> dict:
        used_only = isinstance(query, Mapping) and query.get("price_scope") == "used"
        query, start, end, rows, details, prices, options, coverage, catalog_info = self._select(query, aggregates, now, covered_ids)
        counts = {key: sum(row[key] for row in rows) for key in ("calls", "success", "failed", "canceled")}
        overview = {**counts, **{key: _sum_known(rows, key) for key in ("tokens", *_TOKEN_FIELDS)}}
        if not rows:
            overview.update(tokens=0, input_other=0, input_cached=0, output=0)
        cache_rows = [row for row in rows if row.get("cache_reported") and row.get("usage_reported")
                      and (not row.get("legacy") or row["cache_reported"] == row["calls"])]
        if any(row.get("legacy") and 0 < row["cache_reported"] < row["calls"] for row in rows):
            coverage["warnings"].add("Partially cache-reported legacy buckets cannot supply exact cache-ratio denominators; ratios use detail or fully reported daily samples only.")
        cache = sum(row["input_cached"] for row in cache_rows)
        incoming = sum(row["input_other"] + row["input_cached"] for row in cache_rows)
        composition = sum(row["tokens"] for row in cache_rows)
        valid_speed = [row for row in details if row["_tps_duration"] is not None]
        latencies = [row["latency_ms"] for row in details if row["latency_ms"] is not None]
        priced = [row for row in rows if row["estimated_cost"] is not None]
        priced_calls = sum(row["_priced_calls"] for row in priced)
        window_start = start if start is not None else min((row["timestamp"] for row in rows), default=None)
        overview.update(
            cache_hit_rate=min(1.0, cache / incoming) if incoming else 0.0 if cache_rows else None,
            cache_share=min(1.0, cache / composition) if composition else 0.0 if cache_rows else None,
            success_rate=counts["success"] / (counts["success"] + counts["failed"]) if counts["success"] + counts["failed"] else None,
            tps=sum(row["output"] for row in valid_speed) * 1000 / sum(row["_tps_duration"] for row in valid_speed) if valid_speed else None,
            tps_samples=len(valid_speed), rpm=counts["calls"] / max(1.0, (end - window_start) / 60) if window_start is not None and end > window_start else None,
            average_latency_ms=sum(latencies) / len(latencies) if latencies else None,
            latency_samples=len(latencies), estimated_cost=sum(row["estimated_cost"] for row in priced) if priced else None,
            priced_calls=priced_calls, unpriced_calls=counts["calls"] - priced_calls)
        analysis = {}
        for name in ("plugin", "model", "provider"):
            cells = {}
            for row in rows:
                key = row[name]
                if key not in cells:
                    cells[key] = {"key": key, "label": key, **_CELL_TOTALS, "failed": 0}
                cell = cells[key]
                _add_totals(cell, row)
                cell["failed"] += row["failed"]
            analysis[name + "s"] = sorted(cells.values(), key=lambda cell: (-(cell["tokens"] or 0), cell["key"]))
        timeline, granularity = self._timeline(rows, start, end, coverage["warnings"])
        summary = {
            "tokens": _sum_known(details, "tokens"),
            "usage_calls": sum(row["usage_reported"] for row in details),
            "estimated_cost": _sum_known(details, "estimated_cost"),
            "priced_calls": sum(row["_priced_calls"] for row in details),
            "failed": sum(row["failed"] for row in details),
        }
        total, offset = len(details), (query["page"] - 1) * query["page_size"]
        items = [{key: row[key] for key in _EVENT_FIELDS} for row in details[offset:offset + query["page_size"]]]
        coverage["warnings"] = sorted(coverage["warnings"])
        payload = {"overview": overview, "timeline": timeline, "granularity": granularity,
                   "top_tasks": _top_tasks(rows, query),
                   "analysis": analysis, "events": {"items": items, "summary": summary, "page": query["page"],
                   "page_size": query["page_size"], "total": total, "total_pages": math.ceil(total / query["page_size"])},
                   "options": {key: sorted(values) for key, values in options.items()},
                   "prices": [{key: row[key] for key in ("model", "provider", *_PRICE_FIELDS)} for row in prices if row["price_source"] == "manual"],
                   "pricing": self._pricing(rows, prices, overview, catalog_info, query, used_only=used_only),
                   "coverage": coverage, "query": query}
        if budget_rules and _unfiltered_window(query):
            try:
                from .cost_report import budget_summary

                month = datetime.fromtimestamp(end, _TZ).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
                month_start = month.timestamp()
                if start is None or start <= month_start:
                    current = [row for row in rows if row["timestamp"] >= month_start]
                    payload["budget_report"] = budget_summary(current, end, budget_rules)
            except Exception:  # Fall back to the isolated budget read, never fail the dashboard.
                pass
        return payload

    @staticmethod
    def _timeline(rows: list[dict], start: float | None, end: float, warnings: set[str]):
        if start is None:
            start = min((row["timestamp"] for row in rows), default=end)
        span = max(0, end - start)
        if any(row.get("legacy") for row in rows) or span > 7 * 86400:
            granularity, step = "day", 86400
        elif span > 86400:
            granularity, step = "hour", 3600
        else:
            granularity, step = "30m", 1800
        lower = math.floor((start + _UTC_OFFSET) / step) * step - _UTC_OFFSET
        points = max(0, math.ceil((end - lower) / step))
        if points > 366:
            factor = math.ceil(points / 366)
            step *= factor
            warnings.add(f"Trend coarsened to {factor} {granularity} intervals per point (maximum 366 points).")
            points = math.ceil((end - lower) / step)
        bins = {lower + i * step: {"timestamp": lower + i * step,
                "label": datetime.fromtimestamp(lower + i * step, _TZ).strftime("%Y-%m-%d" if granularity == "day" else "%m-%d %H:%M"),
                **_CELL_TOTALS, "models": {}, "plugins": {}}
                for i in range(points)}
        for row in rows:
            stamp = lower + math.floor((row["timestamp"] - lower) / step) * step
            if stamp not in bins:
                continue
            cell = bins[stamp]
            _add_totals(cell, row)
            for name, group in (("model", "models"), ("plugin", "plugins")):
                key = row[name]
                children = cell[group]
                if key not in children:
                    children[key] = {"key": key, "label": key, **_CELL_TOTALS}
                _add_totals(children[key], row)
        for cell in bins.values():
            if not cell["models"]:  # Only empty intervals are zero-filled; unknown samples stay null.
                cell["tokens"] = cell["estimated_cost"] = 0
            for name in ("models", "plugins"):
                cell[name] = sorted(cell[name].values(), key=lambda child: (-(child["tokens"] or 0), child["key"]))
        return list(bins.values()), granularity

    def export(self, query: Mapping, aggregates: dict, now: float | None = None, covered_ids=None) -> dict:
        # _select fixes now once and reads rows/prices in one SQLite snapshot.
        _, _, _, _, details, _, _, _, _ = self._select(query, aggregates, now, covered_ids)
        stream = io.StringIO(newline="")
        stream.write("\ufeff")
        writer = csv.writer(stream)
        writer.writerow(_EVENT_FIELDS)
        for row in details[:5000]:
            values = []
            for key in _EVENT_FIELDS:
                value = row[key]
                if isinstance(value, str) and (value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n"))):
                    value = "'" + value
                values.append("" if value is None else value)
            writer.writerow(values)
        return {"csv": stream.getvalue(), "returned": min(5000, len(details)),
                "total": len(details), "truncated": len(details) > 5000}
