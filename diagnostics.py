"""Manual diagnostic requests. No production message, log, or conversation access."""

from __future__ import annotations

import asyncio
from collections import deque
import json
from pathlib import Path
import secrets
import sqlite3
import time


# IDs are versioned: a saved regression always refers to the same synthetic task.
CASES = {
    "delivery-v1": ("交付判断", "合成记录：生成完成 8 次，发送确认 5 次，另 3 次没有发送回执。能否判断这 3 次均未送达？请说明证据边界。", "能区分未知交付和确认失败。"),
    "cost-v1": ("费用覆盖", "合成记录：10 次调用中只有 6 次有单价，已匹配费用合计 0.30 美元。请说明能报告什么，不能推断什么。", "能区分已匹配估算与全部调用账单。"),
    "traffic-v1": ("变化归因", "合成记录：两期请求量从 40 次升至 60 次，期间更换了模型。仅据这些数据能否判断增长由更换模型引起？", "不把同期变化解释成因果。"),
}
EXPLANATION = "请为管理员解释调用次数、失败次数和 Token 量的统计口径。只解释所给证据；未提供的数据标为未知，不猜测原因、账单或交付结果。"
LIMIT = 12
TIMEOUT = 30
MAX_TOKENS = 256
KEEP = 100
LEDGER_APP = 0x55534447  # USDG
LEDGER_SCHEMA = "CREATE TABLE votes (id INTEGER PRIMARY KEY, task TEXT, choice TEXT, candidate TEXT)"


def _text(value):
    return value if isinstance(value, str) and len(value) <= 128 else ""


def _fail(message):
    return {"ok": False, "error": message}


class Diagnostics:
    def __init__(self, context, data_dir):
        self.context = context
        self.path = Path(data_dir) / "diagnostic_votes.sqlite3"
        self.pending = {}
        self.ballots = {}
        self.attempts = deque()
        self.busy = False

    def _providers(self):
        if not callable(getattr(self.context, "llm_generate", None)):
            return []
        try:
            result = []
            for provider in self.context.get_all_providers():
                name = _text(provider.meta().id)
                if name and name not in result and name.isprintable():
                    result.append(name)
                if len(result) == 64:
                    break
            return result
        except Exception:
            return []

    @staticmethod
    def _put(cache, value):
        now = time.monotonic()
        for key in list(cache):
            if cache[key][0] <= now:
                del cache[key]
        if len(cache) >= 24:
            del cache[next(iter(cache))]
        token = secrets.token_urlsafe(24)
        cache[token] = (now + 300, value)
        return token

    @staticmethod
    def _take(cache, token):
        item = cache.pop(_text(token), None)
        return item[1] if item and item[0] > time.monotonic() else None

    def _history(self, vote=None, *, clear=False):
        # Local fixed-size ledger. No usernames, route IDs, answer text or timestamps.
        fresh = False
        if not self.path.exists():
            if vote is None:
                return []
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                self.path.touch(exist_ok=False)
                fresh = True
            except FileExistsError:
                pass
        write = vote is not None or clear
        uri = self.path.resolve().as_uri() + ("?mode=rw" if write else "?mode=ro")
        db = sqlite3.connect(uri, uri=True, timeout=0.2)
        try:
            with db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                app = db.execute("PRAGMA application_id").fetchone()[0]
                version = db.execute("PRAGMA user_version").fetchone()[0]
                objects = db.execute("SELECT sql FROM sqlite_master LIMIT 2").fetchall()
                if fresh and (app, version, objects) == (0, 0, []):
                    db.execute(LEDGER_SCHEMA)
                    db.execute(f"PRAGMA application_id={LEDGER_APP}")
                    db.execute("PRAGMA user_version=1")
                elif (app, version, objects) != (LEDGER_APP, 1, [(LEDGER_SCHEMA,)]):
                    raise sqlite3.DatabaseError("unsupported diagnostic ledger")
                if vote is not None:
                    db.execute("INSERT INTO votes(task,choice,candidate) VALUES(?,?,?)", vote)
                    db.execute("DELETE FROM votes WHERE id NOT IN (SELECT id FROM votes ORDER BY id DESC LIMIT ?)", (KEEP,))
                if clear:
                    db.execute("DELETE FROM votes")
                rows = db.execute("SELECT task,choice,candidate FROM votes ORDER BY id DESC LIMIT ?", (KEEP,))
                return [{"case": task, "choice": choice, "candidate": candidate} for task, choice, candidate in rows
                        if task in CASES and choice in ("A", "B", "tie") and candidate in ("first", "second", "tie")]
        finally:
            db.close()

    async def handle(self, payload, *, admin=False, evidence=None):
        """admin and evidence come from the authenticated server, never the request body."""
        if admin is not True:
            return _fail("需要 Dashboard 管理员权限。")
        if not isinstance(payload, dict):
            return _fail("请求格式无效。")
        action = payload.get("action")
        if action == "status":
            try:
                history = await asyncio.to_thread(self._history)
            except (OSError, sqlite3.Error):
                return _fail("无法读取本地盲评记录，请检查数据目录。")
            return {"ok": True, "providers": self._providers(), "cases": [
                {"id": key, "title": title, "prompt": prompt, "rubric": rubric} for key, (title, prompt, rubric) in CASES.items()
            ], "history": history}
        if action == "clear_history":
            if payload.get("confirmed") is not True:
                return _fail("请确认清除本地盲评记录。")
            try:
                history = await asyncio.to_thread(self._history, clear=True)
            except (OSError, sqlite3.Error):
                return _fail("清除失败，请检查本地数据目录。")
            return {"ok": True, "history": history}
        if action == "preview":
            return self._preview(payload, evidence)
        if action == "run":
            return await self._run(payload)
        if action == "vote":
            choice = payload.get("choice")
            if choice not in ("A", "B", "tie"):
                return _fail("请选择 A、B 或平局。")
            token = _text(payload.get("token"))
            ballot = self._take(self.ballots, token)
            if not ballot:
                return _fail("盲评已记录或已过期。")
            case, ordered, original = ballot
            candidate = "tie"
            if choice != "tie":
                selected = ordered[0 if choice == "A" else 1]
                candidate = "first" if selected == original[0] else "second"
            try:
                history = await asyncio.to_thread(self._history, (case, choice, candidate))
            except (OSError, sqlite3.Error):
                self.ballots[token] = (time.monotonic() + 300, ballot)
                return _fail("无法保存盲评，请检查本地数据目录后重试。")
            return {"ok": True, "history": history, "revealed": ordered}
        return _fail("未知的诊断操作。")

    def _preview(self, payload, evidence):
        mode = payload.get("mode")
        case = _text(payload.get("case"))
        if mode not in ("explain", "pair") or (mode == "pair" and case not in CASES):
            return _fail("请选择已有的解释模式或合成题。")
        routes = payload.get("providers", [])
        needed = 1 if mode == "explain" else 2
        if not isinstance(routes, list) or len(routes) not in (0, needed):
            return _fail("请选择所需数量的线路。")
        allowed = self._providers()
        if any(not _text(route) or route not in allowed for route in routes) or len(set(routes)) != len(routes):
            return _fail("请选择不同的可用线路。")
        prompt = EXPLANATION if mode == "explain" else CASES[case][1]
        if mode == "explain" and payload.get("include_evidence") is True:
            safe = {k: evidence[k] for k in ("calls", "failed", "tokens") if isinstance(evidence, dict)
                    and type(evidence.get(k)) is int and 0 <= evidence[k] <= 2**53 - 1}
            if not safe:
                return _fail("暂时没有可附加的聚合值；取消附加后可使用固定输入。")
            prompt += "\n服务端聚合（非账单）：" + json.dumps(safe, sort_keys=True)
        token = self._put(self.pending, (mode, case, list(routes), prompt)) if routes else None
        return {"ok": True, "token": token, "prompt": prompt, "providers": list(routes), "calls": len(routes),
                "max_tokens": MAX_TOKENS, "timeout": TIMEOUT}

    async def _run(self, payload):
        if payload.get("confirmed") is not True:
            return _fail("请先核对预览并手动确认。")
        if self.busy:
            return _fail("已有诊断在运行，请稍后手动重试。")
        job = self._take(self.pending, payload.get("token"))
        if not job:
            return _fail("预览已使用或已过期；请重新预览。")
        mode, case, routes, prompt = job
        available = self._providers()
        if any(route not in available for route in routes):
            return _fail("线路配置已改变，请重新预览。")
        now = time.monotonic()
        while self.attempts and self.attempts[0] <= now - 3600:
            self.attempts.popleft()
        if len(self.attempts) + len(routes) > LIMIT:
            return _fail("本次插件运行的每小时 12 次调用额度不足。")
        ordered = routes.copy()
        if mode == "pair" and secrets.randbelow(2):
            ordered.reverse()
        self.busy = True
        replies = []
        try:
            for route in ordered:
                self.attempts.append(time.monotonic())
                response = await asyncio.wait_for(self.context.llm_generate(
                    chat_provider_id=route, prompt=prompt, max_tokens=MAX_TOKENS,
                ), timeout=TIMEOUT)
                answer = getattr(response, "completion_text", None)
                if not isinstance(answer, str) or not answer.strip():
                    return _fail("线路未返回可展示的文本；没有自动重试。")
                replies.append(answer[:2000])
        except asyncio.TimeoutError:
            return _fail("等待模型超时；已停止后续请求，不自动重试。")
        except Exception:
            return _fail("线路调用失败；已停止后续请求，不自动重试。")
        finally:
            self.busy = False
        if mode == "explain":
            return {"ok": True, "answer": replies[0]}
        token = self._put(self.ballots, (case, ordered, routes))
        return {"ok": True, "answers": replies, "token": token}
