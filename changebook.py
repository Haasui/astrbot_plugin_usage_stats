"""Local, opt-in change markers and aggregate baselines. Never stores event records."""
from __future__ import annotations

import json
import math
import re
import sqlite3
import time
import unicodedata
import uuid
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path


class ChangebookUnavailable(RuntimeError):
    """Unrecognized/corrupt or unavailable store: never replace it automatically."""


APP_ID = 0x4348424B
SCHEMA = 1
LIMITS = {"marker": 100, "snapshot": 40}
KINDS = ("model", "routing", "pricing", "plugin", "config", "other")
TABLE = ("CREATE TABLE entries (id TEXT PRIMARY KEY NOT NULL, kind TEXT NOT NULL, "
         "created INTEGER NOT NULL, payload TEXT NOT NULL) WITHOUT ROWID")


def _keys(obj, *keys):
    if not isinstance(obj, dict) or set(obj) != set(keys):
        raise ValueError("字段缺失或包含不支持的字段")


def _int(value, low=0, high=2**53 - 1):
    if type(value) is not int or not low <= value <= high:
        raise ValueError("数值超出允许范围")
    return value


def _stamp(value):
    return _int(value, 0, 253402300799)


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise ValueError("无效记录编号")
    return value


def _marker(obj):
    _keys(obj, "category", "label", "at")
    label = obj["label"]
    if (obj["category"] not in KINDS or not isinstance(label, str) or not label.strip()
            or len(label) > 48 or any(unicodedata.category(c).startswith("C") for c in label)):
        raise ValueError("请选择变更类型，并填写不超过 48 字的单行名称")
    return {"category": obj["category"], "label": label.strip(), "at": _stamp(obj["at"])}


SOURCE = "host_attempts_v1"
COUNTS = ("calls", "completed", "aborted", "errors", "unknown_status", "usage_calls", "priced_calls")


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("需要 UTC 日历日期")
    return date.fromisoformat(value)


def _snapshot(obj):
    _keys(obj, "source", "timezone", "days", "start", "end", "metrics")
    start, end = _day(obj["start"]), _day(obj["end"])
    days = _int(obj["days"])
    if (obj["source"] != SOURCE or obj["timezone"] != "UTC" or days not in (1, 7, 30)
            or (end - start).days != days or end > datetime.now(timezone.utc).date()):
        raise ValueError("只支持已结束的 1、7 或 30 个 UTC 整日宿主请求汇总")
    m = obj["metrics"]
    _keys(m, *COUNTS, "tokens", "estimated_usd")
    for field in COUNTS:
        _int(m[field])
    if (m["completed"] + m["aborted"] + m["errors"] + m["unknown_status"] != m["calls"]
            or not m["priced_calls"] <= m["usage_calls"] <= m["calls"]):
        raise ValueError("状态或覆盖分项与请求数不一致")
    if m["usage_calls"]:
        _int(m["tokens"])
    elif m["tokens"] is not None:
        raise ValueError("没有用量样本时，Token 应为未知")
    cost = m["estimated_usd"]
    if m["priced_calls"]:
        if type(cost) not in (int, float) or not 0 <= cost <= 2**53 - 1 or not math.isfinite(cost):
            raise ValueError("美元估算值无效")
    elif cost is not None:
        raise ValueError("没有计价样本时，费用应为未知")
    return {**obj, "metrics": dict(m)}


def _compare(before, after):
    # Labels and times do not imply a configuration caused any observed change.
    a, b = before["metrics"], after["metrics"]
    if any(before[k] != after[k] for k in ("source", "timezone", "days")):
        return {"state": "scope_mismatch", "delta": {}}
    if not a["calls"] or not b["calls"]:
        return {"state": "no_samples", "delta": {}}
    delta = {field: b[field] - a[field] for field in COUNTS}
    delta["tokens"] = (b["tokens"] - a["tokens"] if all(m["usage_calls"] == m["calls"] for m in (a, b))
                       else None)
    # Prices can change between saves. No tariff revision is proven by these snapshots.
    delta["estimated_usd"] = None
    return {"state": "comparable", "delta": delta}


class Changebook:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    @staticmethod
    def _schema(conn, initialize):
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        app = conn.execute("PRAGMA application_id").fetchone()[0]
        objects = conn.execute("SELECT sql FROM sqlite_schema ORDER BY name LIMIT 2").fetchall()
        if initialize and not version and not app and not objects:
            conn.execute(TABLE)
            conn.execute(f"PRAGMA application_id = {APP_ID}")
            conn.execute(f"PRAGMA user_version = {SCHEMA}")
        elif (app, version, objects) != (APP_ID, SCHEMA, [(TABLE,)]):
            raise ChangebookUnavailable("变更簿格式不受支持，原文件已保留")

    @staticmethod
    def _rows(conn):
        rows = {"markers": [], "snapshots": []}
        try:
            for key, kind, created, raw in conn.execute(
                "SELECT id, kind, created, CASE WHEN length(CAST(payload AS BLOB)) <= 2048 "
                "THEN payload END FROM entries ORDER BY created DESC, id LIMIT ?", (sum(LIMITS.values()) + 1,)
            ):
                group = rows[kind + "s"]
                if len(group) >= LIMITS[kind] or not isinstance(raw, str):
                    raise ValueError
                data = (_marker if kind == "marker" else _snapshot)(json.loads(raw))
                group.append({"id": _id(key), "created": _stamp(created), **data})
        except (KeyError, TypeError, ValueError, RecursionError) as exc:
            raise ChangebookUnavailable("变更簿数据无法校验，原文件已保留") from exc
        return rows

    def handle(self, body: dict) -> dict:
        action = body.get("action") if isinstance(body, dict) else None
        kind, data = None, None
        if action == "list":
            _keys(body, "action")
        elif action == "compare":
            _keys(body, "action", "before", "after")
            before, after = _id(body["before"]), _id(body["after"])
            if before == after:
                raise ValueError("请选择两个不同的快照")
        elif action == "delete":
            _keys(body, "action", "id")
            key = _id(body["id"])
        elif action in ("add_marker", "save_snapshot"):
            kind = "marker" if action == "add_marker" else "snapshot"
            _keys(body, "action", kind)
            data = (_marker if kind == "marker" else _snapshot)(body[kind])
        else:
            raise ValueError("不支持的变更簿操作")

        try:
            if not kind and not self.path.exists():
                if action == "list":
                    return {"markers": [], "snapshots": []}
                raise ValueError("记录不存在或已删除")
            mode = "rwc" if kind else "rw" if action == "delete" else "ro"
            uri = self.path.resolve().as_uri() + "?mode=" + mode
            with closing(sqlite3.connect(uri, uri=True, timeout=3)) as conn, conn:
                conn.execute("PRAGMA trusted_schema = OFF")
                conn.execute("BEGIN" if mode == "ro" else "BEGIN IMMEDIATE")
                self._schema(conn, bool(kind))
                rows = self._rows(conn)
                if action == "compare":
                    by_id = {s["id"]: s for s in rows["snapshots"]}
                    if before not in by_id or after not in by_id:
                        raise ValueError("快照不存在或已删除")
                    return _compare(by_id[before], by_id[after])
                if kind:
                    if len(rows[kind + "s"]) >= LIMITS[kind]:
                        raise ValueError(f"已达上限 {LIMITS[kind]} 条，请先删除旧记录")
                    conn.execute("INSERT INTO entries VALUES (?, ?, ?, ?)", (
                        uuid.uuid4().hex, kind, int(time.time()), json.dumps(data, ensure_ascii=False)))
                elif action == "delete":
                    if conn.execute("DELETE FROM entries WHERE id = ?", (key,)).rowcount != 1:
                        raise ValueError("记录不存在或已删除")
                else:
                    return rows
                return self._rows(conn)
        except (OSError, sqlite3.Error) as exc:
            raise ChangebookUnavailable("无法打开或写入变更簿，请检查插件数据目录") from exc
