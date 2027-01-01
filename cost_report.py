"""Cost diagnostics for retained plugin calls, never the upstream request ledger."""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

TZ = timezone(timedelta(hours=8))
_LIMITS = ("daily_budget_usd", "monthly_budget_usd")


def check_budget(values):
    """An explicit zero disables that limit. Reject booleans, non-finite and unsafe amounts."""
    if not isinstance(values, dict) or set(values) != {*_LIMITS, "budget_warn_percent"}:
        raise ValueError("请提交完整的预算设置")
    for key in _LIMITS:
        value = values[key]
        if type(value) not in (int, float) or not (value == 0 or 0.000001 <= value <= 1_000_000_000):
            raise ValueError("预算为 0（停用），或 0.000001 至 10 亿美元")
    threshold = values["budget_warn_percent"]
    if type(threshold) is not int or not 1 <= threshold <= 100:
        raise ValueError("提醒比例必须为 1 至 100 的整数")
    return {key: float(values[key]) for key in _LIMITS} | {"budget_warn_percent": threshold}


def _amount(rows, limit, threshold):
    calls = sum(r["calls"] for r in rows)
    priced = sum(r["_priced_calls"] for r in rows)
    spent = math.fsum(r["estimated_cost"] for r in rows if r["estimated_cost"] is not None) if priced else None
    ratio = spent / limit if limit and spent is not None else None
    if not limit:
        status = "off"
    elif ratio is None:
        status = "unknown"
    elif ratio >= 1:
        status = "exceeded"
    elif ratio >= threshold / 100:
        status = "warning"
    elif priced < calls:
        status = "partial"
    else:
        status = "normal"
    return {"calls": calls, "priced_calls": priced, "spent": spent, "limit": limit, "ratio": ratio,
            "remaining": limit - spent if ratio is not None and priced == calls else None, "status": status}


def budget_summary(month_rows, now, rules):
    """Estimate only the remaining time, using recorded prior days rather than assuming gaps are free."""
    today = datetime.fromtimestamp(now, TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    next_month = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
    midnight = today.timestamp()
    current = [r for r in month_rows if r["timestamp"] >= midnight]
    previous = [r for r in month_rows if r["timestamp"] < midnight]
    observed = len({datetime.fromtimestamp(r["timestamp"], TZ).date() for r in previous if r["calls"]})
    day = _amount(current, rules["daily_budget_usd"], rules["budget_warn_percent"])
    month = _amount(month_rows, rules["monthly_budget_usd"], rules["budget_warn_percent"])
    forecast = None
    if observed and month["priced_calls"] == month["calls"] and month["spent"] is not None:
        per_day = math.fsum(r["estimated_cost"] for r in previous if r["estimated_cost"] is not None) / observed
        forecast = month["spent"] + per_day * (next_month.timestamp() - now) / 86400
    alerts = []
    for key, label, item in (("day", "今日", day), ("month", "本月", month)):
        status = item["status"]
        if status in ("exceeded", "warning"):
            title = "已达预算" if status == "exceeded" else "接近预算"
            text = f"{label}{title}：已计价 ${item['spent']:,.6f} / ${item['limit']:,.6f}"
            alerts.append({"code": f"{key}:{status}", "text": text})
    if month["limit"] and forecast is not None and forecast >= month["limit"] and month["status"] != "exceeded":
        alerts.append({"code": "month:forecast", "text": f"按当前用量预计月末达到预算，预计 ${forecast:,.6f}"})
    return {"day": day, "month": month, "forecast": forecast, "forecast_days": observed,
            "prior_days": today.day - 1, "alerts": alerts, "rules": rules}


def cost_report(store, aggregates, covered_ids, query, now, rules):
    """Select just once so both periods use the same details, daily residuals and price table."""
    view = query.get("view", "tasks")
    days = str(query.get("days", "7"))
    if view not in ("tasks", "anomalies", "cache", "routes", "budget") or days not in ("1", "7", "30"):
        raise ValueError("invalid report or period")
    end = datetime.fromtimestamp(now, TZ)
    midnight = end.replace(hour=0, minute=0, second=0, microsecond=0)
    start = midnight.replace(day=1) if view == "budget" else midnight - timedelta(days=int(days) - 1)
    lower = start - timedelta(days=int(days)) if view == "anomalies" else start
    if lower == end:
        rows, prices = [], []  # A legitimate empty interval at local midnight.
    else:
        rows, prices = store.insight_rows({"start": lower.isoformat()}, aggregates, now, covered_ids)
    scope = {"start": start.isoformat(), "end": end.isoformat(), "timezone": "UTC+8"}
    if view == "budget":
        report = budget_summary(rows, now, rules)
    elif view == "tasks":
        from .task_cost import task_report
        report = task_report(rows, page=query.get("page", 1), order=query.get("order", "recent"),
                             task_key=query.get("task_key") or None, select_first=query.get("select_first") == "1")
    else:
        from .cost_insights import anomaly_report, cache_report, route_report
        if view == "anomalies":
            # Compare like-for-like clock hours: e.g. today to noon vs yesterday to noon.
            previous_end = end - timedelta(days=int(days))
            scope.update(previous_start=lower.isoformat(), previous_end=previous_end.isoformat(timespec="seconds"))
            boundary, cutoff = start.timestamp(), previous_end.timestamp()
            current, previous = [], []
            for row in rows:
                if row["timestamp"] >= boundary:
                    current.append(row)
                elif row["timestamp"] < cutoff:
                    previous.append(row)
            report = anomaly_report(current, previous)
        elif view == "cache":
            report = cache_report(rows, prices)
        else:
            report = route_report(rows, plugin=query.get("plugin") or None, kind=query.get("kind") or None)
    return {"view": view, "scope": scope, "report": report}
