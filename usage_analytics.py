"""Aggregate retained upstream attempts; never merge them with the plugin ledger."""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import NamedTuple

ROW_LIMIT = 20_000
GROUP_LIMIT = 100
SAMPLE_LIMIT = 30
TARGET_SECONDS = 10
EXPERIMENT_ID = "haasui/astrbot_plugin_usage_stats"


def analysis_window(days=7, end_day=None):
    """Two adjacent half-open windows, ending before a completed UTC midnight."""
    if type(days) is not int or days not in (1, 7, 30):
        raise ValueError("days must be 1, 7 or 30")
    today = datetime.now(timezone.utc).date()
    end = today if end_day is None else date.fromisoformat(end_day)
    if end > today or end.toordinal() <= 2 * days:
        raise ValueError("end_day must be a valid completed-day boundary")
    start = end - timedelta(days=days)
    return {"start": start.isoformat(), "end": end.isoformat(),
            "previous_start": (start - timedelta(days=days)).isoformat(), "days": days, "timezone": "UTC"}


def _number(value):
    return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None


def _price_index(prices):
    index = {}
    for row in prices:
        if row.get("price_source") not in ("manual", "models.dev") or not row.get("model"):
            continue
        provider = row.get("provider", "")
        index[provider, row["model"]] = {"source": row["price_source"],
            "scope": "provider_model" if provider else "model",
            **{key: _number(row.get(key)) for key in ("input", "cache_read", "output")}}
    return index


class _Attempt(NamedTuple):
    stamp: datetime | None
    status: str | None
    counts: tuple
    tokens: int | None
    cost_state: str
    parts: dict
    cost: float | None
    duration: float | None
    ttft: float | None


def valid_token(value):
    return type(value) is int and value >= 0


def _attempt(row, stamp, price):
    counts = tuple(n if valid_token(n) else None
                   for n in (row.get(k) for k in ("input_other", "input_cached", "output")))
    parts = {}
    for count, key in zip(counts, ("input", "cache_read", "output")):
        rate = price[key] if price else None
        parts[key] = (None if count is None or price is None else 0.0 if not count
                      else count * rate / 1_000_000 if rate is not None else None)
    tokens = None if None in counts else sum(counts)
    reason = ("missing_usage" if tokens is None else "missing_price" if price is None else
              "missing_rate" if None in parts.values() else "priced")
    duration, ttft = _number(row.get("duration")), _number(row.get("time_to_first_token"))
    if ttft is not None and duration is not None and ttft > duration:
        ttft = None
    status = row.get("status")
    return _Attempt(stamp, status if status in ("completed", "aborted", "error") else None, counts, tokens,
                    reason, parts, sum(parts.values()) if reason == "priced" else None, duration, ttft)


def _utc(stamp):
    return stamp.isoformat().replace("+00:00", "Z")


def _load(samples, end_day):
    stamps = sorted(s.stamp for s in samples if s.stamp is not None)
    hours, weekdays = [0] * 24, [0] * 7
    span = timedelta(minutes=5)
    left = best_count = 0
    best_start = None
    # Half-open sliding window: events exactly five minutes apart never overlap.
    for right, stamp in enumerate(stamps):
        hours[stamp.hour] += 1
        weekdays[stamp.weekday()] += 1
        while stamp - stamps[left] >= span:
            left += 1
        count = right - left + 1
        if count > best_count:
            best_count, best_start = count, stamps[left]
    peak = None
    if best_start is not None:
        midnight = datetime.fromisoformat(end_day).replace(tzinfo=timezone.utc)
        start = min(best_start, midnight - span)
        peak = {"start": _utc(start), "end": _utc(start + span), "calls": best_count}
    return {"timezone": "UTC", "timestamp_calls": len(stamps), "hourly": hours,
            "weekdays": weekdays, "peak_5m": peak}


def _route_metrics(samples):
    # The read limit bounds the full sort, so no sampling error or unbounded sketch.
    times = sorted(s.duration for s in samples if s.duration is not None)
    met = missed = 0
    for s in samples:
        if s.status in ("error", "aborted") or (s.duration is not None and s.duration > TARGET_SECONDS):
            missed += 1
        elif s.status == "completed" and s.duration is not None:
            met += 1
    def percentile(q):
        return times[math.ceil(q * len(times)) - 1] * 1000 if times else None
    return {"p50_duration_ms": percentile(.50), "p95_duration_ms": percentile(.95),
            "target_met_calls": met, "target_missed_calls": missed, "target_unknown_calls": len(samples) - met - missed}


def _evidence(sample, price):
    other, cached, output = sample.counts
    return {"created_at": _utc(sample.stamp), "status": sample.status, "input_other": other,
            "input_cached": cached, "output": output,
            "duration_ms": sample.duration * 1000 if sample.duration is not None else None,
            "estimated_usd": sample.cost, "cost_parts": sample.parts, "cost_state": sample.cost_state, "price": price}


def _metrics(samples):
    calls = len(samples)
    result = dict.fromkeys(("completed", "aborted", "errors", "unknown_status", "usage_calls", "priced_calls",
                            "missing_usage_calls", "missing_price_calls", "missing_rate_calls", "duration_calls",
                            "ttft_calls", "tps_calls"), 0)
    tokens = duration_sum = ttft_sum = tps_time = tps_tokens = 0
    usd = 0.0
    for sample in samples:
        _, status, counts, total, reason, _, cost, duration, ttft = sample
        result[{"completed": "completed", "aborted": "aborted", "error": "errors"}.get(status, "unknown_status")] += 1
        result[reason + "_calls"] += 1
        if total is not None:
            result["usage_calls"] += 1
            tokens += total
        if cost is not None:
            usd += cost
        if duration is not None:
            result["duration_calls"] += 1
            duration_sum += duration
        if ttft is not None:
            result["ttft_calls"] += 1
            ttft_sum += ttft
        if status == "completed" and duration and counts[2]:
            result["tps_calls"] += 1
            tps_tokens += counts[2]
            tps_time += duration
    return {**result, "calls": calls, "tokens": tokens if result["usage_calls"] else None,
            "estimated_usd": usd if result["priced_calls"] else None,
            "mean_duration_ms": duration_sum * 1000 / result["duration_calls"] if result["duration_calls"] else None,
            "mean_ttft_ms": ttft_sum * 1000 / result["ttft_calls"] if result["ttft_calls"] else None,
            "output_tps": tps_tokens / tps_time if tps_time else None}


def _changes(current, previous, comparable):
    def diff(key, coverage):
        if not comparable or any(m[coverage] != m["calls"] for m in (current, previous)):
            return None
        # A group absent from an otherwise observed period contributes zero.
        return (current[key] or 0) - (previous[key] or 0)
    return {"delta_calls": current["calls"] - previous["calls"] if comparable else None,
            "delta_tokens": diff("tokens", "usage_calls"), "delta_usd": diff("estimated_usd", "priced_calls")}


def failed_attempts(rows, prices=()):
    """Rank observed, independently priced upstream failures. A retry is not a plugin call."""
    index = _price_index(prices)
    ranked = []
    attempts = reported = priced = 0
    for row in rows:
        if row["plugin"] == EXPERIMENT_ID or row["status"] not in ("error", "aborted"):
            continue
        attempts += 1
        provider, model = row["provider"], row["model"]
        price = index.get((provider, model), index.get(("", model)))
        sample = _attempt(row, None, price)
        if sample.tokens is None:
            continue
        reported += 1
        priced += sample.cost is not None
        if sample.tokens:
            ranked.append({"created_at": row["created_at"], "plugin": row["plugin"], "provider": provider,
                           "model": model, "status": sample.status, "tokens": sample.tokens, "estimated_cost": sample.cost})
    ranked.sort(key=lambda r: (r["estimated_cost"] or 0, r["tokens"], r["created_at"] or ""), reverse=True)
    return {"available": True, "attempts": attempts, "usage_calls": reported, "priced_calls": priced,
            "rows": ranked[:20], "omitted": max(0, len(ranked) - 20)}


def analyze_attempts(rows, window, prices=()):
    """Compare retained rows by actual joint keys, never by joining marginal rankings."""
    index = _price_index(prices)
    experimental = {"previous": 0, "current": 0}
    periods = ([], [])  # previous, current
    daily = defaultdict(list)
    paths, routes = (defaultdict(lambda: ([], [])) for _ in range(2))
    for row in rows:
        stamp = (datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")).astimezone(timezone.utc)
                 if row.get("created_at") else None)
        day = stamp.date().isoformat() if stamp else row["day"]
        if not window["previous_start"] <= day < window["end"]:
            continue
        period = int(day >= window["start"])
        plugin, provider, model = (row.get(k) for k in ("plugin", "provider", "model"))
        if plugin == EXPERIMENT_ID:
            experimental["current" if period else "previous"] += 1
            continue
        price = index.get((provider, model), index.get(("", model)))
        sample = _attempt(row, stamp, price)
        periods[period].append(sample)
        daily[day].append(sample)
        paths[plugin, provider, model][period].append(sample)
        routes[provider, model][period].append(sample)

    previous, current = map(_metrics, periods)
    comparable = bool(previous["calls"] and current["calls"])
    def ranking(groups, labels):
        # Rank before materializing the large metric dictionaries.
        ordered = sorted(groups.items(), key=lambda item: (
            -abs(len(item[1][1]) - len(item[1][0])) if comparable else 0,
            -len(item[1][1]), -len(item[1][0]), tuple(v or "" for v in item[0])))
        result = []
        sample_budget = SAMPLE_LIMIT
        for key, pair in ordered[:GROUP_LIMIT]:
            p, c = map(_metrics, pair)
            entry = dict(zip(labels, key))
            route_price = index.get(key[-2:], index.get(("", key[-1])))
            if labels == ("provider", "model"):
                entry["price"] = route_price
                p.update(_route_metrics(pair[0]))
                c.update(_route_metrics(pair[1]))
            else:
                newest = sorted((s for s in pair[1] if s.stamp is not None), key=lambda s: s.stamp, reverse=True) if sample_budget else []
                entry["samples"] = [_evidence(s, route_price) for s in newest[:min(3, sample_budget)]]
                sample_budget -= len(entry["samples"])
            result.append({**entry, "current": c, "previous": p, **_changes(c, p, comparable)})
        return result

    days = window["days"]
    start = date.fromisoformat(window["start"])
    by_day = []
    for offset in range(days):
        day = start + timedelta(days=offset)
        before = (day - timedelta(days=days)).isoformat()
        by_day.append({"date": day.isoformat(), "previous_date": before,
                       "current": _metrics(daily[day.isoformat()]), "previous": _metrics(daily[before])})
    state = ("comparable" if comparable else "no_previous" if current["calls"] else
             "no_current" if previous["calls"] else "empty")
    return {"available": True, "reason": None, "window": window, "current": current, "previous": previous,
            "experimental": experimental, "daily": by_day, "paths": ranking(paths, ("plugin", "provider", "model")),
            "routes": ranking(routes, ("provider", "model")), "omitted_paths": max(0, len(paths) - GROUP_LIMIT),
            "omitted_routes": max(0, len(routes) - GROUP_LIMIT),
            "load": _load(periods[1], window["end"]),
            "route_policy": {"duration_threshold_ms": TARGET_SECONDS * 1000, "percentile": "nearest_rank"},
            "changes": {"state": state, "configuration_history": "not_observed", **_changes(current, previous, comparable)},
            "cost_basis": {"currency": "USD", "unit": "per_million_tokens", "kind": "current_price_estimate",
                           "row_limit": ROW_LIMIT, "cache_write": "not_separated",
                           "input_other_assumption": "priced_at_input_rate", "retention": "unknown"}}
