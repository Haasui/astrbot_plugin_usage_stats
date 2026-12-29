/* Optional local scenarios on archived request evidence; never changes routing. */
(function (window) {
  "use strict";

  const fields = [["input_other", "input", "未缓存输入"], ["input_cached", "cache_read", "缓存读取"], ["output", "output", "输出"]];
  const minKnown = 20;
  const list = value => Array.isArray(value) ? value : [];
  const count = value => Number.isSafeInteger(value) && value >= 0;
  const amount = value => Number.isFinite(value) && value >= 0;
  const label = value => typeof value === "string" && value.trim();
  const digits = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });
  const price = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 8 });
  const money = value => value > 0 && value < 1e-8 ? "低于 $0.00000001" : price.format(value);
  const routeTitle = route => route.provider + " → " + route.model;

  function archivedTime(value) {
    return typeof value === "string" && value.endsWith("Z") ? Date.parse(value) : NaN;
  }

  function windowBounds(value) {
    if (value?.timezone !== "UTC") return null;
    const days = [value.previous_start, value.start, value.end];
    const times = days.map(day => archivedTime(day + "T00:00:00Z"));
    if (!times.every(Number.isFinite) || !days.every((day, i) => new Date(times[i]).toISOString().slice(0, 10) === day)) return null;
    const [previous, start, end] = times;
    if (start <= previous || end - start !== start - previous) return null;
    return { start, end, previous };
  }

  function estimate(workload, quote) {
    if (!["manual", "models.dev"].includes(quote?.source)) return null;
    let total = 0;
    for (let i = 0; i < fields.length; i++) {
      if (workload[i] === 0) continue;
      const rate = quote[fields[i][1]];
      if (!amount(rate)) return null;
      total += workload[i] / 1e6 * rate;
    }
    return amount(total) ? total : null;
  }

  function observed(metrics) {
    const { calls, target_met_calls: met, target_missed_calls: missed, target_unknown_calls: unknown } = metrics || {};
    if (![calls, met, missed, unknown].every(count) || met + missed + unknown !== calls) return null;
    return { known: met + missed, missed, unknown };
  }

  function render(root, usage) {
    if (!root) return;
    root.textContent = "";
    function el(parent, tag, text, className) {
      const node = parent.ownerDocument.createElement(tag);
      if (className) node.className = className;
      if (text !== undefined) node.textContent = text;
      parent.appendChild(node);
      return node;
    }
    function note(parent, text) { return el(parent, "p", text, "ops-note"); }
    function disclosure(parent, title) {
      const details = el(parent, "details");
      el(details, "summary", title);
      return details;
    }
    function facts(parent, values) {
      const dl = el(parent, "dl", undefined, "ops-facts");
      for (const [name, value] of values) {
        const entry = el(dl, "div");
        el(entry, "dt", name);
        el(entry, "dd", value);
      }
    }
    function live(parent) {
      const node = el(parent, "div");
      node.setAttribute("role", "status");
      node.setAttribute("aria-live", "polite");
      node.setAttribute("aria-atomic", "true");
      return node;
    }
    function select(parent, title, choices, initial) {
      const field = el(parent, "label", title);
      field.style.flex = "1 1 12rem";
      const input = el(field, "select");
      input.style.width = "100%";
      choices.forEach((choice, i) => { el(input, "option", choice).value = String(i); });
      input.value = String(initial);
      return input;
    }

    const section = el(root, "div", undefined, "ops-workbench ops-evidence");
    const pricing = disclosure(section, "分流费用模拟");
    const anomaly = disclosure(section, "异常样本与前期基线");
    note(section, "当前记录不含请求重试链或会话关联，无法判断 Fallback 是否发生，也无法还原一次会话的完整用量或交付过程。");
    if (usage?.available !== true) {
      const unavailable = usage?.reason === "row_limit" ? "记录超过分析上限，请缩短时窗。" : "未取得可用的宿主归档证据。";
      note(pricing, unavailable);
      note(anomaly, unavailable);
      return;
    }

    const routes = list(usage.routes).filter(route => label(route?.provider) && label(route?.model));
    const windows = windowBounds(usage.window);
    const threshold = usage.route_policy?.duration_threshold_ms;
    const evidence = list(usage.paths).flatMap(path => list(path?.samples)
      .filter(sample => {
        const stamp = archivedTime(sample?.created_at);
        return windows && stamp >= windows.start && stamp < windows.end;
      }).map(sample => ({ path, sample })));
    const complete = evidence.filter(({ sample }) => fields.every(([field]) => count(sample[field])));
    const workload = fields.map(([field]) => complete.reduce((sum, { sample }) => sum + sample[field], 0));
    const candidates = routes.map(route => ({ route, total: estimate(workload, route.price) })).filter(({ total }) => total !== null);

    note(pricing, "按相同负载重估：分别用保留样本的输入、缓存读取、输出用量，按同一比例换算；不模拟模型输出差异或重试。金额为 USD，不是账单，也不会改变真实路由。宿主未分离缓存写入，未缓存输入按输入单价估算。");
    note(pricing, "纳入 " + digits.format(complete.length) + " / " + digits.format(evidence.length) + " 条归档样本（仅三项用量全已知）。归档每条路径最多 3 条，全局最多 30 条，可能截断，不代表完整窗口。" + (usage.omitted_paths > 0 ? "另有 " + digits.format(usage.omitted_paths) + " 条路径未列出。" : ""));
    if (!complete.length || !workload.every(count)) {
      note(pricing, "没有可用于重估的完整分项负载。");
    } else if (candidates.length < 2) {
      note(pricing, "少于两条已报价且能覆盖这批负载各非零分项的线路，无法比较。缺费率不当作免费。");
    } else {
      facts(pricing, fields.map(([, , name], i) => [name, digits.format(workload[i]) + " Token"]));
      const controls = el(pricing, "div", undefined, "ops-controls");
      const options = candidates.map(({ route }) => routeTitle(route) + (route.price.scope === "model" ? "（通用价）" : ""));
      const first = select(controls, "线路 A（基准）", options, 0);
      const second = select(controls, "线路 B（分流）", options, 1);
      const shareLabel = el(controls, "label", "分给线路 B 的比例（%）");
      const share = el(shareLabel, "input");
      share.type = "number";
      share.min = "0";
      share.max = "100";
      share.step = "1";
      share.value = "50";
      share.style.width = "100%";
      const result = live(pricing);
      function recalculate() {
        result.textContent = "";
        const a = candidates[first.value], b = candidates[second.value], percent = Number(share.value);
        if (!a || !b || (a.route.provider === b.route.provider && a.route.model === b.route.model)) {
          note(result, "请选择两条不同线路。");
          return;
        }
        if (!share.value.trim() || !count(percent) || percent > 100) { note(result, "分流比例请输入 0 到 100 的整数。"); return; }
        const blend = a.total * (1 - percent / 100) + b.total * (percent / 100);
        if (!amount(blend)) { note(result, "估价超出可计算范围。"); return; }
        const delta = blend - a.total;
        facts(result, [
          ["基准 · 全部按 A", money(a.total)],
          ["模拟 · A " + (100 - percent) + "% / B " + percent + "%", money(blend)],
          ["模拟减基准", delta === 0 ? money(0) : (delta > 0 ? "+" : "−") + money(Math.abs(delta))],
        ]);
      }
      for (const input of [first, second, share]) input.addEventListener("change", recalculate);
      recalculate();
    }

    if (!windows || !amount(threshold) || !routes.length) {
      note(anomaly, "缺少相同口径的线路、阈值或不重叠 UTC 时窗，不能比较。");
      return;
    }
    note(anomaly, "同一线路：出错、中止或耗时超过 " + digits.format(threshold) + " ms 均记为异常；阈值判定未知的记录不入分母。前期和本期互不重叠，差异不是因果或 SLA 结论。");
    note(anomaly, "UTC 半开时窗：本期 [" + usage.window.start + ", " + usage.window.end + ")；前期 [" + usage.window.previous_start + ", " + usage.window.start + ")。");
    const routeChoice = select(el(anomaly, "div", undefined, "ops-controls"), "对照线路", routes.map(routeTitle), 0);
    const comparison = live(anomaly);
    const evidenceReview = el(anomaly, "div");
    function compare() {
      comparison.textContent = "";
      evidenceReview.textContent = "";
      const route = routes[routeChoice.value];
      if (!route) return;
      const now = observed(route.current), before = observed(route.previous);
      function report(stats) {
        return stats ? digits.format(stats.missed) + " / " + digits.format(stats.known) + " 条可判定，未知 " + digits.format(stats.unknown) + " 条" : "不可用";
      }
      const results = [["本期异常 / 可判定", report(now)], ["前期异常 / 可判定", report(before)]];
      if (now?.known >= minKnown && before?.known >= minKnown) {
        const delta = 100 * (now.missed / now.known - before.missed / before.known);
        results.push(["本期减前期（百分点）", new Intl.NumberFormat("zh-CN", { signDisplay: "exceptZero", maximumFractionDigits: 2 }).format(delta)]);
      }
      facts(comparison, results);
      if (!(now?.known >= minKnown && before?.known >= minKnown)) note(comparison, "两期各至少需 " + minKnown + " 条可判定记录才展示比例差。当前证据不足，不判断变化趋势。");
      const sampleRows = evidence.filter(({ path, sample }) => path.provider === route.provider && path.model === route.model &&
        (["error", "aborted"].includes(sample.status) || (amount(sample.duration_ms) && sample.duration_ms > threshold)));
      note(comparison, "本期可复核异常样本 " + digits.format(sampleRows.length) + " 条。归档样本可能截断，不是当期异常总量。");
      if (sampleRows.length) {
        const example = disclosure(evidenceReview, "查看归档异常样本（最多展示 5 条）");
        const durations = sampleRows.map(({ sample }) => sample.duration_ms).filter(amount).sort((a, b) => a - b);
        const priorDuration = route.previous?.duration_calls;
        const priorMedian = route.previous?.p50_duration_ms;
        if (durations.length >= 5 && count(priorDuration) && priorDuration >= minKnown && amount(priorMedian)) {
          const median = durations[Math.ceil(durations.length / 2) - 1];
          facts(example, [
            ["本期归档异常样本耗时中位数", digits.format(median) + " ms（" + durations.length + " 条）"],
            ["前期线路已知耗时中位数", digits.format(priorMedian) + " ms（" + digits.format(priorDuration) + " 条）"],
          ]);
          note(example, "本期特意选取异常样本，前期为同线路全部已知耗时；仅供核对，不是同等人群的走势或因果判断。");
        } else {
          note(example, "异常样本耗时对照需本期至少 5 条已知耗时的异常样本、前期至少 " + minKnown + " 条已知耗时；当前不作对照。");
        }
        const ul = el(example, "ul");
        for (const { sample } of sampleRows.slice(0, 5)) {
          const reason = sample.status === "error" ? "出错" : sample.status === "aborted" ? "中止" : "超过阈值";
          el(ul, "li", sample.created_at + " · " + reason + " · " + (amount(sample.duration_ms) ? digits.format(sample.duration_ms) + " ms" : "耗时未知"));
        }
      }
    }
    routeChoice.addEventListener("change", compare);
    compare();
  }

  window.UsageScenarios = { render };
})(window);
