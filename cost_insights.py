"""Cost diagnostics on prepared, retained provider calls, never on daily residuals."""
from __future__ import annotations

import math
from bisect import insort
from heapq import merge
from itertools import groupby
from operator import itemgetter

from .task_cost import safe_task_kind

_ROUTE = itemgetter("provider", "model")
_GROUP = itemgetter("plugin", "task_kind")


class _Ranking:
    """Keep only the displayed entries, even with one distinct group per call."""

    def __init__(self, key, limit=100):
        self.key = key
        self.limit = limit
        self.rows = []
        self.omitted = 0

    def add(self, row):
        if len(self.rows) == self.limit:
            self.omitted += 1
            if self.key(row) >= self.key(self.rows[-1]):
                return
            self.rows.pop()
        insort(self.rows, row, key=self.key)


def _details(rows):
    # Sort references, not copies of event dictionaries. Never reorder the caller's snapshot.
    details, legacy = [], 0
    for row in rows:
        if row.get("legacy"):
            legacy += row["calls"]
        else:
            details.append(row)
    return details, legacy


def _sort_calls(rows, *fields):
    # Stable passes avoid allocating a compound sort key for every retained call.
    for field in reversed(fields):
        rows.sort(key=itemgetter(field))


def _by_plugin(rows, period):
    key = itemgetter("plugin")
    rows.sort(key=key)
    for plugin, group in groupby(rows, key):
        yield plugin, period, list(group)


def _usage(rows):
    usage = sum(r["tokens"] is not None for r in rows)
    priced = sum(r["estimated_cost"] is not None for r in rows)
    return {"calls": len(rows), "usage_calls": usage, "priced_calls": priced,
            "tokens": sum(r["tokens"] or 0 for r in rows) if usage else None,
            "estimated_cost": math.fsum(r["estimated_cost"] or 0 for r in rows) if priced else None}


def _spike_metrics(now, before):
    # Calls, tokens and cost each need their own positive, fully measured baseline.
    metrics = []
    for key, coverage in (("calls", "calls"), ("tokens", "usage_calls"), ("estimated_cost", "priced_calls")):
        if now[coverage] != now["calls"] or before[coverage] != before["calls"]:
            continue
        if before[key] > 0 and now[key] >= 2 * before[key]:
            metrics.append(key)
    return metrics


def anomaly_report(current, previous):
    """Compare caller-selected equal windows; rank known failed/canceled spend separately."""
    current, legacy = _details(current)
    previous, old_legacy = _details(previous or ())
    spikes = _Ranking(lambda r: (-max(r["current"][k] / r["previous"][k] for k in r["metrics"]),
                                 -r["current"]["calls"], r["plugin"]), 20)
    failures = _Ranking(lambda r: (-(r["estimated_cost"] or 0), -(r["tokens"] or 0),
                                   -r["calls"], r["plugin"]), 20)
    failed_calls = failed_usage = failed_priced = 0
    # Merge two sorted streams so the number of plugins does not dictate the number of summaries kept.
    periods = merge(_by_plugin(current, "current"), _by_plugin(previous, "previous"), key=itemgetter(0))
    for plugin, pairs in groupby(periods, itemgetter(0)):
        samples = {period: group for _, period, group in pairs}
        if "current" not in samples:
            continue
        if "previous" in samples:
            now, before = _usage(samples["current"]), _usage(samples["previous"])
            metrics = _spike_metrics(now, before)
            if metrics:
                spikes.add({"plugin": plugin, "current": now, "previous": before, "metrics": metrics})

        errors = [r for r in samples["current"] if r["result"] in ("failed", "canceled")]
        if not errors:
            continue
        totals = _usage(errors)
        failed_calls += totals["calls"]
        failed_usage += totals["usage_calls"]
        failed_priced += totals["priced_calls"]
        if totals["tokens"] or totals["estimated_cost"]:
            canceled = sum(r["result"] == "canceled" for r in errors)
            failures.add({"plugin": plugin, **totals, "failed": len(errors) - canceled, "canceled": canceled})
    return {"detail_calls": len(current), "legacy_calls": legacy,
            "previous_detail_calls": len(previous), "previous_legacy_calls": old_legacy,
            "spikes": spikes.rows, "spikes_omitted": spikes.omitted,
            "failures": failures.rows, "failures_omitted": failures.omitted,
            "failed_calls": failed_calls, "failed_usage_calls": failed_usage, "failed_priced_calls": failed_priced}


def _difference(tokens, first_rate, second_rate):
    if tokens == 0:
        return 0.0
    if first_rate is None or second_rate is None:
        return None
    return tokens * (first_rate - second_rate) / 1_000_000


def _cache_row(route, rows, price):
    calls = reads = writes = cached = incoming = written = 0
    for row in rows:
        calls += 1
        other, hit, write = row["input_other"], row["input_cached"], row.get("cache_write")
        if other is None:  # No normalized usage to support either denominator.
            continue
        if hit is not None:
            reads += 1
            cached += hit
            incoming += other + hit
        # A write counter annotates ordinary input; never count it as additional input.
        if write is not None and 0 <= write <= other:
            writes += 1
            written += write
    read = premium = net = None
    ordinary = price.get("input")
    if ordinary is not None:
        if reads:
            read = _difference(cached, ordinary, price.get("cache_read"))
        if writes:
            premium = _difference(written, price.get("cache_write"), ordinary)
    if reads == writes == calls and read is not None and premium is not None:
        net = read - premium
    return {"provider": route[0], "model": route[1], "calls": calls, "cache_calls": reads,
            "input_cached": cached if reads else None, "input_tokens": incoming if reads else None,
            "cache_hit_rate": cached / incoming if incoming else 0.0 if reads else None,
            "write_calls": writes, "cache_write": written if writes else None,
            "price_source": price.get("price_source"),
            "price_scope": "provider_model" if price.get("provider") else "model" if price else None,
            "read_savings": read, "write_premium": premium, "net_savings": net}


def _route_order(row):
    return -row["calls"], row["provider"], row["model"]


def cache_report(rows, prices):
    """USD impact versus ordinary input. An exact manual row replaces the entire model rule."""
    details, legacy = _details(rows)
    index = {(p.get("provider", ""), p["model"]): p for p in prices}
    ranking = _Ranking(_route_order)
    _sort_calls(details, "provider", "model")
    for route, samples in groupby(details, _ROUTE):
        price = index.get(route, index.get(("", route[1]), {}))
        ranking.add(_cache_row(route, samples, price))
    return {"detail_calls": len(details), "legacy_calls": legacy, "rows": ranking.rows, "omitted": ranking.omitted}


def _route_row(route, rows):
    calls = success = failed = priced = latencies = speeds = output = 0
    cost = elapsed = speed_ms = 0.0
    for row in rows:
        calls += 1
        success += row["result"] == "success"
        failed += row["result"] == "failed"
        if row["estimated_cost"] is not None:
            priced += 1
            cost += row["estimated_cost"]
        if row.get("latency_ms") is not None:
            latencies += 1
            elapsed += row["latency_ms"]
        # _prepare already applies the configured speed mode and rejects failed/zero-output samples.
        if row.get("_tps_duration"):
            speeds += 1
            speed_ms += row["_tps_duration"]
            output += row["output"]
    return {"provider": route[0], "model": route[1], "calls": calls,
            "success": success, "failed": failed, "canceled": calls - success - failed,
            "success_rate": success / (success + failed) if success + failed else None,
            "priced_calls": priced, "average_cost": cost / priced if priced else None,
            "latency_samples": latencies, "average_latency_ms": elapsed / latencies if latencies else None,
            "tps_samples": speeds, "tps": output * 1000 / speed_ms if speed_ms else None}


def _group_order(group):
    return group["routes"] < 2, -group["calls"], group["plugin"], group["kind"]


def route_report(rows, *, plugin=None, kind=None):
    """Group by observed request shape, not inferred task equivalence or model quality."""
    details, legacy = _details(rows)
    known = [r for r in details if safe_task_kind(r.get("task_kind")) is not None]
    _sort_calls(known, "plugin", "task_kind", "provider", "model")
    groups, selected = _Ranking(_group_order), None
    for (name, category), samples in groupby(known, _GROUP):
        calls = routes = 0
        for _, batch in groupby(samples, _ROUTE):
            routes += 1
            calls += sum(1 for _ in batch)
        group = {"plugin": name, "kind": category, "calls": calls, "routes": routes}
        groups.add(group)
        if (plugin is not None and name != plugin) or (kind is not None and category != kind):
            continue
        if selected is None or _group_order(group) < _group_order(selected):
            selected = group

    ranking = _Ranking(_route_order)
    if selected is not None:
        if selected not in groups.rows:  # Keep an explicitly requested group selectable beyond the cap.
            groups.rows[-1] = selected
        key = selected["plugin"], selected["kind"]
        matching = (r for r in known if _GROUP(r) == key)
        for route, samples in groupby(matching, _ROUTE):
            ranking.add(_route_row(route, samples))
    return {"detail_calls": len(details), "legacy_calls": legacy, "unknown_kind_calls": len(details) - len(known),
            "groups": groups.rows, "groups_omitted": groups.omitted, "selected": selected,
            "rows": ranking.rows, "omitted": ranking.omitted, "comparable": bool(selected and selected["routes"] >= 2)}
