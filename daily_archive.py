"""Explicit, first-write-wins daily snapshots of retained host path aggregates."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import sqlite3
import threading
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .host_usage import read_usage_analysis
from .usage_analytics import _price_index

SOURCE = "host_chat_request_attempts"
POLICY = "retained-utc-path-v1"
LIMIT_DAYS, LIMIT_PATHS, LIMIT_BYTES = 120, 100, 256_000
APP_ID, SCHEMA = 0x44504154, 1
TABLE = "CREATE TABLE days (day TEXT PRIMARY KEY, payload TEXT NOT NULL) WITHOUT ROWID"
SCOPE = "仅本插件的逐日线路档案；不影响宿主请求、插件用量历史、变更簿、价格及日志。"


def _day(text):
    if not isinstance(text, str) or len(text) != 10:
        raise ValueError("请选择 YYYY-MM-DD 格式的 UTC 日期")
    day = date.fromisoformat(text)
    if day.isoformat() != text or day >= datetime.now(timezone.utc).date() or day.toordinal() < 3:
        raise ValueError("只能归档已结束的 UTC 日")
    return day


def _count(n):
    if type(n) is not int or not 0 <= n <= 2**53 - 1:
        raise ValueError("汇总计数缺失或超出范围")
    return n


def _metrics(raw):
    counts = {k: _count(raw[k]) for k in ("calls", "usage_calls", "priced_calls")}
    tokens, cost = raw["tokens"], raw["estimated_usd"]
    if not counts["priced_calls"] <= counts["usage_calls"] <= counts["calls"]:
        raise ValueError("汇总覆盖数无效")
    if counts["usage_calls"]:
        _count(tokens)
    elif tokens is not None:
        raise ValueError("缺少用量样本时不能归档 Token 数")
    if counts["priced_calls"]:
        if type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0:
            raise ValueError("归档估价无效")
    elif cost is not None:
        raise ValueError("缺少计价样本时不能归档费用")
    return {**counts, "tokens": tokens, "estimated_usd": cost}


def _freeze(day, data, prices):
    w = data.get("window", {})
    if (data.get("available") is not True or w.get("timezone") != "UTC" or w.get("days") != 1
            or w.get("start") != day or w.get("end") != (_day(day) + timedelta(days=1)).isoformat()
            or data.get("omitted_paths") != 0 or not isinstance(data.get("paths"), list)
            or len(data["paths"]) > LIMIT_PATHS):
        raise ValueError("宿主查询不可用、时窗不符或线路已截断，未归档")
    total = _metrics(data["current"])
    if not total["calls"]:
        raise ValueError("无宿主保留样本，无法区分零调用与历史已清理；未归档")
    paths, keys = [], set()
    for row in data["paths"]:
        m = _metrics(row["current"])
        if not m["calls"]:
            continue  # Previous-period-only groups are not part of this archive.
        key = tuple(row[k] for k in ("plugin", "provider", "model"))
        if any(v is not None and (not isinstance(v, str) or len(v) > 256 or not v.isprintable()) for v in key):
            raise ValueError("线路标签无效或超长，未归档")
        if key in keys:
            raise ValueError("重复线路，未归档")
        keys.add(key)
        paths.append(dict(zip(("plugin", "provider", "model"), key), **m))
    for k in ("calls", "usage_calls", "priced_calls", "tokens", "estimated_usd"):
        amount = sum(p[k] or 0 for p in paths)
        good = math.isclose(amount, total[k] or 0, rel_tol=1e-12, abs_tol=0) if k == "estimated_usd" else amount == (total[k] or 0)
        if not good:
            raise ValueError("线路与当日总量不能对账，未归档")
    # Hash the effective tariffs actually understood by the pricing implementation.
    tariffs = sorted((p, m, r) for (p, m), r in _price_index(prices).items())
    fingerprint = hashlib.sha256(json.dumps(tariffs, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    return {"day": day, "source": SOURCE, "policy": POLICY, "timezone": "UTC", "currency": "USD",
            "saved_at": datetime.now(timezone.utc).isoformat(), "price_fingerprint": fingerprint,
            "metrics": total, "paths": paths}


def _compare(left, right):
    if any(left[k] != right[k] for k in ("source", "policy", "timezone", "currency")):
        raise ValueError("档案来源或统计口径不一致，不能比较")
    same_price = left["price_fingerprint"] == right["price_fingerprint"]
    empty = {"calls": 0, "usage_calls": 0, "priced_calls": 0, "tokens": None, "estimated_usd": None}

    def delta(a, b):
        out = {k: b[k] - a[k] for k in ("calls", "usage_calls", "priced_calls")}
        for k, coverage in (("tokens", "usage_calls"), ("estimated_usd", "priced_calls")):
            full = all(m[coverage] == m["calls"] for m in (a, b))
            out[k] = ((b[k] or 0) - (a[k] or 0)) if full and (k == "tokens" or same_price) else None
        return out

    a, b = ({tuple(row[k] for k in ("plugin", "provider", "model")): row for row in s["paths"]} for s in (left, right))
    paths = [{"plugin": k[0], "provider": k[1], "model": k[2], "delta": delta(a.get(k, empty), b.get(k, empty))}
             for k in a.keys() | b.keys()]
    paths.sort(key=lambda p: (-abs(p["delta"]["calls"]), tuple((p[k] or "") for k in ("plugin", "provider", "model"))))
    return {"left": left["day"], "right": right["day"], "same_price": same_price,
            "before": left["metrics"], "after": right["metrics"],
            "delta": delta(left["metrics"], right["metrics"]), "paths": paths}


_FILE_LOCK = threading.Lock()


def _store(path, action, day=None, right=None, snapshot=None):
    # A reader must not inspect the zero-byte file between creation and schema commit.
    with _FILE_LOCK:
        return _transaction(Path(path), action, day, right, snapshot)


def _transaction(path, action, day, right, snapshot):
    info = {"scope": SCOPE, "limit_days": LIMIT_DAYS}
    if not path.exists() and action != "save":
        if action in ("list", "clear", "lookup"):
            return {**info, "days": [], "archive": None}
        raise ValueError("所选日期没有档案")
    mode = "rwc" if action == "save" else "rw" if action in ("clear", "delete") else "ro"
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode, uri=True, timeout=3)) as db, db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN" if mode == "ro" else "BEGIN IMMEDIATE")
            app, version = (db.execute("PRAGMA " + k).fetchone()[0] for k in ("application_id", "user_version"))
            tables = db.execute("SELECT sql FROM sqlite_schema LIMIT 2").fetchall()
            if action == "save" and (app, version, tables) == (0, 0, []):
                db.execute(TABLE)
                db.execute(f"PRAGMA application_id={APP_ID}")
                db.execute(f"PRAGMA user_version={SCHEMA}")
            elif (app, version, tables) != (APP_ID, SCHEMA, [(TABLE,)]):
                raise ValueError("档案格式未知，原文件未修改")
            days = [row[0] for row in db.execute("SELECT day FROM days ORDER BY day DESC LIMIT ?", (LIMIT_DAYS + 1,))]
            if len(days) > LIMIT_DAYS:
                raise ValueError("档案异常超限，原文件未修改")
            def fetch(d):
                raw = db.execute("SELECT CASE WHEN length(CAST(payload AS BLOB)) <= ? THEN payload END FROM days WHERE day=?", (LIMIT_BYTES, d)).fetchone()
                if not raw or not isinstance(raw[0], str):
                    raise ValueError("档案不存在或内容超限")
                record = json.loads(raw[0])
                try:
                    if (set(record) != {"day", "source", "policy", "timezone", "currency", "saved_at", "price_fingerprint", "metrics", "paths"}
                            or record["day"] != d or not isinstance(record["paths"], list)
                            or len(record["paths"]) > LIMIT_PATHS or not isinstance(record["price_fingerprint"], str)
                            or len(record["price_fingerprint"]) != 64):
                        raise ValueError
                    if set(record["metrics"]) != set(_metrics(record["metrics"])):
                        raise ValueError
                    for row in record["paths"]:
                        if (set(row) != {"plugin", "provider", "model", *_metrics(row)}
                                or any(row[k] is not None and not isinstance(row[k], str) for k in ("plugin", "provider", "model"))):
                            raise ValueError
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError("本地档案内容无法校验") from exc
                return record
            if action == "save" and day not in days:
                if len(days) == LIMIT_DAYS:
                    raise ValueError("档案日数已达上限，请先删除不需要的日期")
                raw = json.dumps(snapshot, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
                if len(raw.encode()) > LIMIT_BYTES:
                    raise ValueError("单日档案超过容量，未保存")
                db.execute("INSERT INTO days VALUES (?,?)", (day, raw))
                days = sorted([*days, day], reverse=True)
            elif action == "compare":
                return {**info, "comparison": _compare(fetch(day), fetch(right))}
            elif action == "delete":
                if day not in days:
                    raise ValueError("所选日期没有档案")
                db.execute("DELETE FROM days WHERE day=?", (day,))
                days.remove(day)
            elif action == "clear":
                db.execute("DELETE FROM days")
                days = []
            archive = fetch(day) if action in ("save", "get") or action == "lookup" and day in days else None
            return {**info, "days": days, "archive": archive}
    except sqlite3.Error as exc:
        raise OSError("档案数据库不可用，未完成操作") from exc


async def handle_archive(path, body, *, context, get_prices):
    """Accept only explicit intents; query trusted host aggregates on first save."""
    action = body.get("action") if isinstance(body, dict) else None
    fields = {"list": (), "get": ("day",), "save": ("day",), "delete": ("day", "confirm"),
              "clear": ("confirm",), "compare": ("left", "right")}
    if not isinstance(action, str) or action not in fields or set(body) != {"action", *fields[action]}:
        raise ValueError("档案操作或字段无效")
    if action in ("clear", "delete") and body["confirm"] is not True:
        raise ValueError("请确认仅删除本地线路档案")
    day = body.get("day", body.get("left"))
    if "day" in body or action == "compare":
        start = _day(day)
    if action == "compare":
        _day(body["right"])
        if day == body["right"]:
            raise ValueError("请选择两个不同的归档日期")
    if action == "save":
        existing = await asyncio.to_thread(_store, path, "lookup", day)
        if existing["archive"] is not None:
            return existing
        if len(existing["days"]) == LIMIT_DAYS:
            raise ValueError("档案日数已达上限，请先删除不需要的日期")
        prices = tuple(await get_prices())
        data = await read_usage_analysis(context, 1, end_day=(start + timedelta(days=1)).isoformat(), prices=prices)
        snapshot = _freeze(day, data, prices)
        return await asyncio.to_thread(_store, path, action, day, snapshot=snapshot)
    return await asyncio.to_thread(_store, path, action, day, body.get("right"))
