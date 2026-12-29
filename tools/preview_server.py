"""Serve the real usage view with synthetic, in-memory analytics only.

Run: python tools/preview_server.py --port 8766
This is a development preview, not an AstrBot server or a user-data migration.
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
from astrbot_plugin_usage_stats.event_store import EventStore
from astrbot_plugin_usage_stats.cost_report import cost_report
from astrbot_plugin_usage_stats.reconciliation import summarize, window_for
from astrbot_plugin_usage_stats.usage_analytics import analysis_window, analyze_attempts
from astrbot_plugin_usage_stats.stats import Bucket, Call, Shape, Usage, day_key, fold_by_day_model

LOCK = threading.RLock()
EVENTS = EventStore()
CALLS = []
NOW = time.time()
PREVIEW_BUDGET = {"daily_budget_usd": 0.05, "monthly_budget_usd": 1.20, "budget_warn_percent": 80}
for index in range(240):
    if index % 3 == 0:
        task_key = str(uuid4())
    stamp = NOW - 120 - (index // 3) * 10800 - (index % 3) * 6
    cached = 2500 + index * 31
    item = Call(
        plugin=("main_agent", "image_assistant", "daily_digest")[index % 3],
        provider_id=("openai", "compatible")[index % 2],
        model=("gpt-4o-mini", "claude-sonnet-5", "deepseek-chat")[index % 3],
        timestamp=stamp, usage=Usage(600 + index * 7, cached, 90 + index % 70, 1,
                                  reasoning=20 if index % 2 else None, cache_write=(0, 60, None)[index % 3], usage_reported=1),
        ok=index % 31 != 0, shape=Shape(ms=1200 + index * 10),
        result="failed" if index % 31 == 0 else "canceled" if index % 53 == 0 else "success",
        ttft_ms=150 + index,
        task_key=task_key, task_kind=("text", "image", "tools")[index % 3],
    )
    CALLS.append(item)
    EVENTS.append(item)
EVENTS.save_prices([{"model": model, "input": rate, "cache_read": rate / 5, "cache_write": rate * 1.25,
                     "output": rate * 3} for model, rate in (("gpt-4o-mini", 0.8), ("claude-sonnet-5", 3),
                                                              ("deepseek-chat", 1.2))])

def operations_sample(days):
    window = analysis_window(days)
    end = date.fromisoformat(window["end"])
    rows = []
    for offset in range(1, days * 2 + 1):
        for i in range(3 if offset <= days else 2):
            rows.append({"created_at": (end - timedelta(days=offset)).isoformat() + f"T08:0{i}:15Z",
                         "plugin": ("摘要助手", "主对话", "摘要助手")[i],
                         "provider": ("sample-east", "sample-west", "sample-east")[i],
                         "model": ("demo-small", "demo-large", "demo-small")[i],
                         "status": "error" if i == 2 else "completed", "duration": 1.2,
                         "time_to_first_token": 0.25, "input_other": 400, "input_cached": 100, "output": 50})
    prices = [{"price_source": "manual", "provider": "sample-east", "model": "demo-small",
               "input": 2, "cache_read": 0.2, "output": 8}]
    def section(status, label, count, note):
        return {"status": status, "source": "合成样本 · 非宿主记录", "note": note,
                "rows": [] if count is None else [{"label": label, "count": count}]}
    sections = {
        "messages": section("available", "进入处理", 16 * days, "仅代表入口被观察到。"),
        "tasks": section("partial", "调度触发", days, "未观测到所有结束状态。"),
        "workflow": section("unavailable", "", None, "本样本不提供工作流证据。"),
        "delivery": section("partial", "发送回调", 8 * days, "回调不等于用户已读。"),
        "tools": section("available", "工具调用", 3 * days, "不含工具实参或返回文本。"),
        "load": section("available", "当前排队", 2, "仅代表样本时刻。"),
        "health": section("partial", "已观测入口", 4, "未覆盖的阶段不计为失败。"),
    }
    return {"scope": {"days": days}, "usage": analyze_attempts(rows, window, prices),
            "runtime": {"enabled": True, "sections": sections,
                        "examples": [{"kind":"cron", "command":False, "runner":True, "tools":1,
                                      "sent":False, "state":"closed"}],
                        "activity": {"timezone":"UTC", "block_hours":4, "cells":[{"weekday":1,"hour":8,"count":4}]}}}


BRIDGE = r'''window.AstrBotPluginPage = {
 ready: async () => ({isDark:new URLSearchParams(location.search).has("dark")}),
 apiGet: async (name, params) => {
  const response=await fetch("/_api/"+name+"?"+new URLSearchParams(params||{}));
  const data=await response.json(); if(!response.ok) throw new Error(data.error||"Preview request failed"); return data;
 },
 apiPost: async (name, body) => {
  const response=await fetch("/_api/"+name,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body||{})});
  const data=await response.json(); if(!response.ok) throw new Error(data.error||"Preview request failed"); return data;
 }
};'''


class Handler(BaseHTTPRequestHandler):
    def send(self, body, content_type="application/json; charset=utf-8", status=200):
        if not isinstance(body, (str, bytes)):
            body = json.dumps(body, ensure_ascii=False, allow_nan=False)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; form-action 'none'; object-src 'none'")
        self.end_headers()
        self.wfile.write(body)
    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/_preview_info":
            return self.send({"synthetic_only": True, "name": "usage-statistics-preview"})
        if url.path == "/api/plugin/page/bridge-sdk.js":
            return self.send(BRIDGE, "text/javascript; charset=utf-8")
        if url.path == "/_api/insights":
            query = {key: values[-1] for key, values in parse_qs(url.query).items()}
            try:
                with LOCK:
                    result = cost_report(EVENTS, fold_by_day_model(CALLS), {c.event_id for c in CALLS},
                                         query, time.time(), PREVIEW_BUDGET)
                result.update(writable=False, revision=1, coverage={"enabled": True, "details": True, "persistent": True})
                if result["view"] == "anomalies":
                    result["report"]["upstream"] = {"available": True, "attempts": 2, "usage_calls": 1,
                        "priced_calls": 1, "omitted": 0, "rows": [{"created_at": datetime.fromtimestamp(NOW-120).astimezone().isoformat(),
                        "provider": "sample-east", "plugin": "image_assistant", "model": "demo-large",
                        "status": "aborted", "tokens": 1650, "estimated_cost": 0.0036}]}
                return self.send(result)
            except ValueError:
                return self.send({"error": "示例查询无效"}, status=400)
        if url.path == "/_api/operations":
            try:
                query = {key: values[-1] for key, values in parse_qs(url.query).items()}
                days = int(query.get("days", 7))
                if query.get("view") == "reconcile":
                    window = window_for(query["period"], days, query.get("date"))
                    # Synthetic sources, deliberately different. The UTC sample matches operations_sample.
                    if query["period"] == "analysis":
                        rows = [(False, False, status, 400, 100, 50)
                                for status in ("completed", "completed", "error")] * days
                    start, end = (datetime.fromisoformat(window[k]).timestamp() for k in ("start", "end"))
                    with LOCK:
                        plugin = EVENTS.reconciliation_totals(window, fold_by_day_model(CALLS),
                                                              {c.event_id for c in CALLS})
                        if query["period"] != "analysis":
                            rows = [(False, False, "completed", c.usage.input_other, c.usage.input_cached, c.usage.output)
                                    for c in CALLS if start <= c.timestamp < end]
                            rows.extend([(True, False, "completed", 2900, 0, 100), (False, False, "aborted", 90, 10, 20),
                                         (False, False, "completed", 30, None, 70), (False, True, "completed", 75, 5, 10),
                                         (False, False, "error", None, None, None)])
                    return self.send({"synthetic": True, "window": window, "host": summarize(rows), "plugin": plugin})
                return self.send(operations_sample(days))
            except ValueError:
                return self.send({"error": "请选择 1、7 或 30 天。"}, status=400)
        if url.path == "/_api/host_usage":
            return self.send({"available": False, "items": [], "reason": "synthetic_preview"})
        if url.path == "/_api/stats":
            query = {key: values[-1] for key, values in parse_qs(url.query).items()}
            if query.get("tail"):
                lines = [
                    "2026-12-28 12:13:20 daily_digest compatible|deepseek-chat text_chat in=2518 hit=2420 out=70 ok=1 no_session",
                    "2026-12-28 12:13:28 image_assistant openai|sample-large text_chat_stream in=2899 hit=151 out=118 ok=0 no_session",
                    "2026-12-28 12:13:31 main_agent openai|gpt-4o-mini text_chat in=3100 hit=2500 out=90 ok=1 no_session",
                ]
                return self.send({"enabled": True, "state": "ready", "lines": lines, "returned": len(lines),
                                  "truncated": False, "error_code": ""})
            try:
                with LOCK:
                    aggregates = fold_by_day_model(CALLS)
                    old_day = day_key(NOW - 15 * 86400)
                    if CALLS:
                        aggregates.setdefault("legacy_plugin", {})[old_day] = {"compatible|gpt-4o-mini": Bucket(calls=12, usage=Usage(18000, 40000, 800, 12, usage_reported=12))}
                    if query.get("view") == "export":
                        result = EVENTS.export(query, aggregates)
                    else:
                        result = EVENTS.dashboard(query, aggregates)
                        budget = cost_report(EVENTS, aggregates, {c.event_id for c in CALLS},
                                             {"view": "budget"}, time.time(), PREVIEW_BUDGET)["report"]
                        result["budget_progress"] = {k: budget[k] for k in ("day", "month", "rules")}
                        result["budget_alerts"] = [item["text"] for item in budget["alerts"]]
                        result["settings"] = {"enabled": True, "detail_history": True, "keep_days": 60, "detail_max_events": 20000, "writable": False, "revision": 0, "reload_required": False, "runtime_error": "开发预览没有AstrBot配置句柄，不会写入真实配置。"}
                        result["collection"] = {"plugin_enabled": True, "wrapped_methods": ["PreviewBase.text_chat", "PreviewBase.text_chat_stream", "PreviewProvider.text_chat", "PreviewProvider.text_chat_stream"], "patched_count": 4, "recorded_count": len(CALLS), "detail_enabled": True, "detail_available": True, "detail_error": "", "pending": 0, "dropped": 0}
                return self.send(result)
            except (ValueError, TypeError) as exc:
                return self.send({"error": str(exc)}, status=400)
        asset = "index.html" if url.path == "/" else url.path.lstrip("/")
        if asset not in ("index.html", "app.js", "dashboard.js", "style.css", "operations.js", "operations.css", "changebook.js", "diagnostics.js", "scenarios.js", "archive.js", "costs.js", "costs.css"):
            return self.send({"error": "Not found"}, status=404)
        types = {"html": "text/html", "js": "text/javascript", "css": "text/css"}
        body = (ROOT / "views" / "usage" / asset).read_bytes()
        if asset == "index.html":
            body = body.replace(b"</h1>", "</h1><small title='不连接宿主或模型'>合成预览 · 只读</small>".encode(), 1)
        return self.send(body, types[asset.rsplit(".", 1)[1]] + "; charset=utf-8")
    def do_POST(self):
        path = urlsplit(self.path).path
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0 or length > 262144:
                return self.send({"error": "Body exceeds limit"}, status=413)
            payload = json.loads(self.rfile.read(length) or b"{}")
            action = payload.get("action") if isinstance(payload, dict) else None
            if path == "/_api/balance" and action == "snapshot":
                return self.send({"enabled": True, "synthetic": True, "ttl_seconds": 900, "providers": [
                    {"provider_id": channel, "vendor": vendor, "status": "ok", "available": True,
                     "balances": [{"currency": unit, "amount": amount}], "updated_at": int(NOW), "retry_after": 0}
                    for channel, vendor, unit, amount in (("示例线路 A", "deepseek", "CNY", "28.60"),
                                                           ("示例线路 B", "openrouter", "USD", "10.24"))]})
            if path == "/_api/archive" and action == "list":
                return self.send({"days": [], "limit_days": 120, "scope": "合成预览，不写入本地档案"})
            if path == "/_api/changebook" and action == "list":
                return self.send({"markers": [{"id": "demo-marker", "category": "routing", "at": int(NOW),
                                               "label": "演示线路调整（合成）"}], "snapshots": []})
            if path == "/_api/diagnostics":
                if action == "status":
                    return self.send({"ok": True, "providers": [], "history": [], "cases": [
                        {"id": "demo", "title": "合成题：判读发送回调", "prompt": "发送回调能证明已读吗？",
                         "rubric": "区分回调与用户确认。"}]})
                if action == "preview":
                    return self.send({"ok": True, "prompt": "仅本地合成演示：发送回调不是已读证据。", "token": None})
            return self.send({"error": "合成数据预览为只读，不保存、不调用模型或联网同步。"}, status=403)
        except (ValueError, KeyError, TypeError) as exc:
            return self.send({"error": str(exc)}, status=400)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"Synthetic-only preview: http://127.0.0.1:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        EVENTS.close()
