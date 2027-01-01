/* Plugin-ledger cost diagnostics. Never combine these amounts with host totals or balances. */
(function (root) {
  "use strict";
  const $ = id => document.getElementById(id);
  const kinds = { text: "文本", tools: "含工具", image: "含图片", audio: "含音频", mixed: "混合" };
  const label = (dict, key) => Object.hasOwn(dict, key) ? dict[key] : "未知";
  const fmt = (v, digits = 0) => Number.isFinite(v) ? v.toLocaleString("zh-CN", {maximumFractionDigits: digits}) : "—";
  const pct = v => Number.isFinite(v) ? v.toLocaleString("en-US", {style:"percent", maximumFractionDigits:1}) : "—";
  const usd = v => Number.isFinite(v) ? (v < 0 ? "−" : "") + "$" +
    (v && Math.abs(v) < 0.000001 ? Math.abs(v).toExponential(2) : fmt(Math.abs(v), 6)) : "—";
  const name = value => value === "main_agent" ? "主对话" : value || "未标明";
  const ts = n => Number.isFinite(n) && n > 0 ? new Date((n + 28800) * 1000).toISOString().slice(0,19).replace("T", " ") : "—";
  const dateTime = value => value.slice(0,16).replace("T", " ");
  const route = item => `${item.provider || "未知提供方"} / ${item.model || "未知模型"}`;
  const coverage = row => `${fmt(row.priced_calls)} / ${fmt(row.calls)}`;
  function el(parent, tag, text, cls) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (cls) node.className = cls;
    if (parent) parent.appendChild(node);
    return node;
  }
  const note = (host, text) => el(host, "p", text, "cost-meta");
  function btn(host, text, action, cls) {
    const b = el(host, "button", text, cls); b.type = "button"; b.addEventListener("click", action); return b;
  }
  function select(host, title, entries, selected, fn) {
    const s = el(el(host, "label", title), "select");
    for (const [value, text] of entries) el(s, "option", text).value = value;
    s.value = String(selected); s.addEventListener("change", () => fn(s.value)); return s;
  }
  function heading(host, text) {
    const h = el(host, "h3", text); h.tabIndex = -1; return h;
  }
  function table(host, title, cols, matrix) {
    const t = el(host, "table", undefined, "cost-table");
    el(t, "caption", title);
    const tr = el(el(t, "thead"), "tr");
    cols.forEach(col => { el(tr, "th", col).scope = "col"; });
    const body = el(t, "tbody");
    for (const cells of matrix) {
      const row = el(body, "tr");
      cells.forEach((value, index) => {
        const cell = el(row, index ? "td" : "th");
        if (!index) cell.scope = "row";
        cell.dataset.label = cols[index];
        if (typeof value === "function") value(cell); else cell.textContent = value;
      });
    }
  }
  const bill = v => !Number.isFinite(v) ? "未计价" : v > 0 && v < 0.000001 ? usd(v) :
    "$" + v.toLocaleString("zh-CN", {minimumFractionDigits:6, maximumFractionDigits:6});
  const tokens = v => Number.isFinite(v) ? `${fmt(v)} Token` : "未上报用量";
  const shortTime = n => ts(n).slice(5) || "—";
  const results = {success:"成功", failed:"失败", canceled:"取消"};
  function badge(host, text, result) {
    el(host, "span", text, "cost-state result-badge " + (Object.hasOwn(results, result) ? result : ""));
  }
  function taskState(host, item) {
    const issues = [];
    if (item.failed) issues.push(`失败 ${fmt(item.failed)}`);
    if (item.canceled) issues.push(`取消 ${fmt(item.canceled)}`);
    const ok = item.calls > 0 && item.failed === 0 && item.canceled === 0;
    badge(host, issues.join(" · ") || (ok ? "全部成功" : "结果未知"),
      item.failed ? "failed" : item.canceled ? "canceled" : ok ? "success" : null);
  }
  function comparisonGap(item) {
    const rows = item.items;
    if (item.truncated || rows.length !== item.calls)
      return `仅列前 ${fmt(rows.length)} 条明细，合计包含时段内全部 ${fmt(item.calls)} 次关联调用。`;
    if (item.usage_calls !== item.calls || !Number.isSafeInteger(item.tokens) ||
        rows.some(r => !Number.isSafeInteger(r.tokens) || r.tokens < 0))
      return "用量上报不全。只汇总已知值，未上报不代表没有消耗。";
    if (item.priced_calls !== item.calls || !Number.isFinite(item.estimated_cost) ||
        rows.some(r => !Number.isFinite(r.estimated_cost) || r.estimated_cost < 0))
      return "计价不全。金额只含已计价调用，未计价不代表免费。";
    if (rows.some(r => !r.plugin?.trim())) return "有调用未标明来源。";
    // Detail rows arrive in completion order; floating-point summation order may differ.
    const amount = rows.reduce((sum, r) => sum + r.estimated_cost, 0);
    if (rows.reduce((sum, r) => sum + r.tokens, 0) !== item.tokens ||
        Math.abs(amount - item.estimated_cost) > Number.EPSILON * rows.length * amount * 2)
      return "明细与合计不一致，请刷新后再核对。";
    if (!item.tokens || !amount) return `${!item.tokens ? "Token 合计" : "估算费用"}为 0。`;
    return "";
  }
  function sourceShares(item, colorIndex) {
    const sources = new Map();
    for (const r of item.items) {
      const group = sources.get(r.plugin) || {plugin:r.plugin, title:name(r.plugin), cost:0, usage:0};
      group.cost += r.estimated_cost / item.estimated_cost;
      group.usage += r.tokens / item.tokens;
      sources.set(r.plugin, group);
    }
    const groups = Array.from(sources.values());
    if (groups.length > 6) {
      groups.sort((a,b) => Math.max(b.cost,b.usage) - Math.max(a.cost,a.usage));
      const rest = groups.splice(5);
      groups.push({title:`其余 ${rest.length} 个来源`, cost:rest.reduce((sum,r) => sum+r.cost, 0),
        usage:rest.reduce((sum,r) => sum+r.usage, 0)});
    }
    // Reserve overview colors before giving an unranked source the next free swatch.
    const free = new Set([0,1,2,3,4,5]);
    for (const group of groups) {
      const idx = group.plugin ? colorIndex?.(group.plugin) : undefined;
      if (free.delete(idx)) group.index = idx;
    }
    for (const group of groups) {
      group.index ??= free.values().next().value;
      free.delete(group.index);
    }
    return groups;
  }
  function composition(host, item, colorIndex, observeLabel) {
    const section = el(host, "div", undefined, "cost-composition");
    const gap = comparisonGap(item);
    if (gap) { note(section, gap + "暂不比较来源占比。"); return; }
    const groups = sourceShares(item, colorIndex);
    if (groups.length === 1) { note(section, `全部关联调用均来自${groups[0].title}，没有其他来源可比较。`); return; }
    const legend = el(section, "div", undefined, "cost-legend");
    for (const group of groups) {
      const key = el(legend, "span");
      key.dataset.series = group.index + 1;
      el(key, "span", group.title);
      group.key = key;
    }
    for (const [field, title] of [["cost","费用"],["usage","Token"]]) {
      const band = el(section, "div", undefined, "cost-band-row");
      band.setAttribute("aria-hidden", "true");
      el(band, "span", title);
      const track = el(band, "div", undefined, "cost-track");
      for (const group of groups) {
        const piece = el(track, "div");
        piece.dataset.series = group.index + 1;
        piece.style.width = (100 * group[field]) + "%";
        piece.title = `${group.title} · ${title} ${pct(group[field])}`;
        el(piece, "span", pct(group[field]));
        observeLabel(piece, el(group.key, "small", `${title} ${pct(group[field])}`, "sr-only"));
      }
    }
    // At the displayed precision, break equal gaps in favor of the higher cost share.
    const delta = g => Math.round((g.cost - g.usage) * 1000) / 10;
    const peak = groups.sort((a,b) => Math.abs(delta(b)) - Math.abs(delta(a)) || delta(b) - delta(a))[0];
    const points = Math.abs(delta(peak));
    const reason = el(section, "p", undefined, "cost-reason");
    if (points < 0.1) { reason.textContent = "各来源的费用与 Token 占比相差不到 0.1 个百分点。"; return; }
    el(reason, "strong", peak.title);
    el(reason, "span", ` 的费用占比为 ${pct(peak.cost)}，比 Token 占比 ${pct(peak.usage)}` +
      `${delta(peak) > 0 ? " 高" : " 低"} ${fmt(points,1)} 个百分点。`);
  }
  function receipt(host, item, colorIndex, observeLabel) {
    const header = el(host, "div", undefined, "cost-receipt-head");
    const title = el(header, "div");
    const h = heading(title, `${label(kinds, item.task_kind)}任务　#${item.task_key.slice(0,6)}`);
    const range = item.first_at === item.last_at ? ts(item.last_at) : `${shortTime(item.first_at)} 至 ${shortTime(item.last_at)}`;
    el(title, "small", `${range} 完成`);
    taskState(header, item);
    const total = el(host, "div", undefined, "cost-amount");
    el(total, "strong", bill(item.estimated_cost));
    const part = item.priced_calls > 0 && item.priced_calls < item.calls;
    el(total, "span", `${part ? "部分" : ""}估算 USD · 已计价 ${coverage(item)}`);
    el(total, "span", `${tokens(item.tokens)} · 用量上报 ${fmt(item.usage_calls)} / ${fmt(item.calls)}`);
    composition(host, item, colorIndex, observeLabel);
    const head = el(host, "div", undefined, "cost-call-head");
    el(head, "h4", "调用明细");
    el(head, "small", `${fmt(item.calls)} 次 · 按完成时间排序`);
    const list = el(host, "ol", undefined, "cost-calls");
    item.items.forEach((r, i) => {
      const line = el(list, "li", undefined, "cost-call");
      el(line, "span", String(i+1), "cost-index").setAttribute("aria-hidden", "true");
      const source = el(line, "div", undefined, "cost-call-source");
      el(source, "strong", name(r.plugin));
      el(source, "small", `${route(r)} · ${label(kinds, r.task_kind)}`);
      const qty = el(line, "div", tokens(r.tokens), "cost-call-qty");
      el(qty, "small", `${fmt(r.latency_ms,1)} ms`);
      const price = el(line, "div", undefined, "cost-call-price");
      el(price, "strong", bill(r.estimated_cost));
      el(price, "small", shortTime(r.timestamp)).title = ts(r.timestamp);
      let status = label(results, r.result);
      if (r.result !== "success") status += r.tokens > 0 ? " · 有用量" : r.tokens === 0 ? " · 0 Token" : " · 未上报";
      badge(line, status, r.result);
    });
    return h;
  }
  function create(io) {
    const host = $("cost-results"), status = $("cost-status"), days = $("cost-days");
    let view = "tasks", seq = 0, page = 1, order = "recent", taskKey = null, group = null;
    let detailOpen = false, fromOverview = false, listY = null;
    let budgetDraft = null, saving = false, timer = 0, active = false;
    const narrow = () => host.clientWidth > 0 && host.clientWidth <= 760;
    // The container rule hides only labels that do not fit. Expose just those
    // values in the legend, including after a resize or theme/font change.
    const hints = new WeakMap();
    const segments = root.ResizeObserver && new root.ResizeObserver(entries => {
      for (const {target} of entries) {
        hints.get(target).className = target.querySelector("span").getClientRects().length ? "sr-only" : "";
      }
    });
    function observeLabel(piece, hint) {
      hints.set(piece, hint); segments?.observe(piece);
    }
    function resetTasks(nextPage = 1) {
      page = nextPage; taskKey = null; detailOpen = false; listY = null;
    }
    function overviewBack() {
      if (fromOverview && io.overview) btn(host, "返回总览", () => io.overview(), "text-button cost-overview-back");
    }
    function loadTasks(d, focus, listTop) {
      overviewBack();
      const item = taskKey && d.detail?.task_key === taskKey ? d.detail : null;
      if (taskKey && !item) {
        note(host, "所选任务已不在保留范围，已返回任务列表。");
        resetTasks(page);
      }
      const split = el(host, "div", undefined, "cost-tasks");
      split.dataset.detail = String(detailOpen);
      const inbox = el(split, "section", undefined, "cost-inbox");
      const tools = el(inbox, "div", undefined, "cost-task-tools");
      const title = heading(tools, "任务列表");
      el(title, "small", `${fmt(d.total)} 个任务`);
      const sort = select(tools, "排序", [["recent","最近完成"],["cost","费用从高到低"]], order, v => {
        order = v; resetTasks(); return load("order");
      });
      sort.id = "cost-order";
      const list = el(inbox, "div", undefined, "cost-task-list");
      let selected;
      for (const r of d.items) {
        const b = btn(list, undefined, () => {
          taskKey = r.task_key; detailOpen = true; listY = window.scrollY;
          return load("task");
        }, "cost-task");
        b.dataset.task = r.task_key;
        b.setAttribute("aria-current", String(r.task_key === taskKey));
        if (r.task_key === taskKey) selected = b;
        const clock = el(b, "strong", shortTime(r.last_at));
        clock.title = `${ts(r.last_at)} 完成　#${r.task_key.slice(0,6)}`;
        el(clock, "span", `，任务 ${r.task_key.slice(0,6)}`, "sr-only");
        el(b, "span", bill(r.estimated_cost), "cost-list-price");
        el(b, "small", `${label(kinds,r.task_kind)}任务 · ${fmt(r.calls)} 次调用`);
        taskState(b, r);
        const partial = r.priced_calls < r.calls || r.usage_calls < r.calls;
        const detail = el(b, "small", `${tokens(r.tokens)} · 已计价 ${coverage(r)}`, partial ? "cost-coverage" : "sr-only");
        if (r.usage_calls < r.calls && Number.isFinite(r.tokens)) detail.textContent += " · 缺量";
      }
      if (!d.items.length) note(inbox, d.total ? "这一页已没有任务，请返回上一页。" :
        "没有可关联的明细。开启采集并保存明细后，发送一条新消息再刷新。旧记录不按会话或时间猜测归属。");
      if (d.total_pages > 1 || page > 1) {
        const nav = el(inbox, "div", undefined, "cost-pager");
        btn(nav, "上一页", () => { resetTasks(Math.max(1, Math.min(page-1, d.total_pages))); return load(true); }).disabled = page <= 1;
        el(nav, "span", `${page} / ${d.total_pages}`);
        btn(nav, "下一页", () => { resetTasks(page+1); return load(true); }).disabled = page >= d.total_pages;
      }
      let back, detailTitle;
      if (item || d.items.length) {
        const panel = el(split, "article", undefined, "cost-receipt");
        if (item) {
          back = btn(panel, "返回任务列表", () => {
            detailOpen = false; split.dataset.detail = "false";
            const dest = selected || title;
            dest.focus({preventScroll:true});
            if (listY !== null && selected) window.scrollTo(0, listY);
            else dest.scrollIntoView({block:"nearest"});
          }, "text-button cost-task-back");
          if (!selected) note(panel, "所选任务不在列表当前页，以下仍为该任务的明细。");
          detailTitle = receipt(panel, item, io.colorIndex, observeLabel);
        } else note(panel, "选择一个任务，核对费用和调用明细。");
      }
      note(host, `同一条消息触发的调用归为一个任务。本期关联 ${fmt(d.linked_calls)} 次调用。` +
        `未关联明细 ${fmt(d.unlinked_calls)} 次，仅日汇总 ${fmt(d.legacy_calls)} 次，均不分配给任务。金额仅含已计价部分，不代表账单。`);
      list.scrollTop = listTop;
      if (focus === "order") sort.focus();
      else if (focus === "task" && item) {
        (narrow() ? back : selected || detailTitle).focus({preventScroll:true});
        if (narrow()) window.scrollTo(0,0);
      } else if (focus === "overview" && item) {
        detailTitle.focus({preventScroll:true});
        window.scrollTo(0,0);
        selected?.scrollIntoView({block:"nearest"});
      } else if (focus) title.focus();
    }
    function anomalies(d) {
      heading(host, "消耗突增");
      note(host, `本期 ${fmt(d.detail_calls)} 次明细，前期 ${fmt(d.previous_detail_calls)} 次。调用量、Token 或费用达到正基线的 2 倍即列出。仅对已保留的数据判断，采集中断或历史被清理也会影响排行。`);
      const pair = (r, field, format) => `${format(r.previous[field])} → ${format(r.current[field])}`;
      if (d.spikes.length) table(host, "前期 → 本期 · 仅基于保留明细", ["来源", "达到阈值", "调用次数", "Token", "估算 USD", "两期计价覆盖"],
        d.spikes.map(r => [name(r.plugin), r.metrics.map(k => label({calls:"调用", tokens:"Token", estimated_cost:"费用"}, k)).join("、"),
          pair(r,"calls",fmt), pair(r,"tokens",fmt), pair(r,"estimated_cost",usd), coverage(r.previous)+" → "+coverage(r.current)]));
      else note(host, d.previous_detail_calls ? "没有满足条件的突增项。" : "没有前期明细，无法判断突增。");
      if (d.spikes_omitted) note(host, `另有 ${fmt(d.spikes_omitted)} 个来源未列出。`);
      heading(host, "失败与取消的消耗");
      note(host, `失败或取消 ${fmt(d.failed_calls)} 次，其中 ${fmt(d.failed_usage_calls)} 次有用量，${fmt(d.failed_priced_calls)} 次有估价。没有上报不代表没有扣费。`);
      if (d.failures.length) table(host, "有正用量或正费用的来源，按已知费用排列", ["来源", "失败", "取消", "有用量", "Token", "已计价 / 调用", "估算 USD"],
        d.failures.map(r => [name(r.plugin),fmt(r.failed),fmt(r.canceled),fmt(r.usage_calls),fmt(r.tokens),coverage(r),usd(r.estimated_cost)]));
      else note(host, "没有可确认的失败或取消消耗。");
      if (d.failures_omitted) note(host, `另有 ${fmt(d.failures_omitted)} 个来源未列出。`);
      const upstream = d.upstream;
      heading(host, "宿主记录的失败与中止请求");
      if (!upstream?.available) {
        note(host, upstream?.reason === "row_limit" ? "宿主记录超过读取上限，请缩短统计范围。" : "没有可读取的宿主请求表。插件榜单仍可单独使用。");
        return;
      }
      note(host, `共 ${fmt(upstream.attempts)} 次，${fmt(upstream.usage_calls)} 次用量完整，${fmt(upstream.priced_calls)} 次可计价。按发起时间统计，包含重试，不与上方插件调用相加。`);
      if (upstream.rows.length) table(host, "仅列已报告正用量的请求，按已知估价排列。宿主没有单列缓存写入，按普通输入估算。",
        ["发起时间 · UTC+8", "来源", "提供方 / 模型", "状态", "Token", "估算 USD"],
        upstream.rows.map(r => [ts(Date.parse(r.created_at)/1000), r.plugin ? name(r.plugin) : "未标明", route(r),
          r.status === "aborted" ? "中止" : "失败", fmt(r.tokens), usd(r.estimated_cost)]));
      if (upstream.omitted) note(host, `另有 ${fmt(upstream.omitted)} 次请求未列出。`);
    }
    function cache(d) {
      heading(host, "缓存读写的成本影响");
      note(host, "以全部输入按普通价计费为基准。读取节省减去写入溢价得到净节省，负数表示成本增加。读写覆盖不足或缺价时不推算净额。");
      if (!d.rows.length) { note(host, "当前时段没有缓存分析明细。"); return; }
      table(host, "命中率按已报告缓存信息的输入 Token 加权，金额单位 USD",
        ["提供方 / 模型", "读 / 写上报 / 调用", "命中 / 输入 Token", "命中率", "读取节省", "写入溢价", "净节省", "价格来源"],
        d.rows.map(r => [route(r), `${fmt(r.cache_calls)} / ${fmt(r.write_calls)} / ${fmt(r.calls)}`,
          `${fmt(r.input_cached)} / ${fmt(r.input_tokens)}`, pct(r.cache_hit_rate), usd(r.read_savings), usd(r.write_premium), usd(r.net_savings),
          r.price_source === "manual" ? (r.price_scope === "provider_model" ? "线路手工价" : "通用手工价") : r.price_source || "未匹配"]));
      if (d.omitted) note(host, `另有 ${fmt(d.omitted)} 条线路未列出。`);
      btn(host,"查看价格统计",io.prices,"text-button");
    }
    function routes(d) {
      const bar = el(host,"div",undefined,"cost-tools");
      heading(bar, "同来源、同类调用对比");
      if (d.groups.length) {
        const index = d.groups.findIndex(r => r.plugin === d.selected?.plugin && r.kind === d.selected?.kind);
        const choices = d.groups.map((r,i) => [i, `${name(r.plugin)} · ${label(kinds,r.kind)} · ${r.routes} 条线路`]);
        if (index < 0) choices.unshift([-1, "重新选择分组"]);
        select(bar,"来源与调用类型",choices,index,v => { group = d.groups[Number(v)] || null; load(true); });
      }
      note(host, `按请求是否含工具、图片或音频分组，不判断语义或回复质量。成功率不计取消。缺少类型的明细 ${fmt(d.unknown_kind_calls)} 次。`);
      if (!d.comparable) note(host, d.rows.length ? "本组只有一条线路，不能横向比较。" : "当前没有可比较的调用。请记录带类型的新明细后再试。");
      if (d.rows.length) table(host,"均费只使用已计价调用，速度依据有效样本的总输出与总耗时计算",
        ["提供方 / 模型", "调用", "失败 / 取消", "成功率", "已计价 / 调用", "单次均费 USD", "平均耗时 ms · 样本", "Token/s · 样本"],
        d.rows.map(r => [route(r),fmt(r.calls),`${fmt(r.failed)} / ${fmt(r.canceled)}`,pct(r.success_rate), coverage(r),usd(r.average_cost),
          `${fmt(r.average_latency_ms,1)} · ${fmt(r.latency_samples)}`,`${fmt(r.tps,1)} · ${fmt(r.tps_samples)}`]));
      if (d.groups_omitted || d.omitted) note(host, `未列出 ${fmt(d.groups_omitted)} 个分组和本组 ${fmt(d.omitted)} 条线路。`);
    }
    function budget(d, data) {
      heading(host, "预算与月末预测");
      for (const a of d.alerts) el(host, "p", a.text, "cost-warning");
      const bands = el(host,"div",undefined,"cost-bands");
      for (const [title,item] of [["今日",d.day],["本月",d.month]]) {
        const band = el(bands,"section",undefined,"cost-band");
        const line = el(band,"div",undefined,"cost-tools");
        el(line,"h4",title + "已计价");
        el(line,"span",label({off:"未设预算",unknown:"暂无估价",partial:"部分计价",normal:"未达预警线",warning:"接近预算",exceeded:"已达预算"},item.status));
        el(band,"strong",usd(item.spent));
        if (item.limit) el(band,"span",` / ${usd(item.limit)} · ${pct(item.ratio)}`);
        if (Number.isFinite(item.ratio)) {
          const meter = el(band,"progress"); meter.max = 1; meter.value = Math.min(1,item.ratio);
          meter.setAttribute("aria-label",title + "预算进度"); meter.dataset.level = item.status;
        }
        note(band, `计价 ${coverage(item)} 次` + (item.remaining === null ? "" : item.remaining < 0 ? " · 超出 "+usd(-item.remaining) : " · 剩余 "+usd(item.remaining)));
      }
      const forecast = el(bands,"section",undefined,"cost-band");
      el(forecast,"h4","预计月末累计"); el(forecast,"strong",usd(d.forecast));
      note(forecast, d.forecast === null ? "本月需至少有一天已结束且有记录，所有保留调用都能计价。" :
        `本月已计价费用 + 此前 ${fmt(d.prior_days)} 天中有记录的 ${fmt(d.forecast_days)} 天日均费用 × 本月剩余天数。`);
      note(host, "仅估算保留记录，不补齐未采集或已清理的天数。使用当前价表，不代表供应商账单。提醒不会拦截调用。");
      const form = el(host,"form",undefined,"cost-budget-form");
      const inputs = {};
      const values = budgetDraft ? budgetDraft.values : d.rules;
      const rev = budgetDraft ? budgetDraft.revision : data.revision;
      for (const [key,title,threshold] of [["daily_budget_usd","日预算 USD"],["monthly_budget_usd","月预算 USD"],["budget_warn_percent","提醒比例 %",true]]) {
        const input = inputs[key] = el(el(form,"label",title),"input");
        input.type="number"; input.required=true; input.min=threshold ? 1 : 0; input.max=threshold ? 100 : 1000000000;
        input.step=threshold ? 1 : "any"; input.inputMode=threshold ? "numeric" : "decimal";
        input.value=values[key]; input.disabled=!data.writable || saving;
      }
      const save = el(form,"button","保存预算","primary"); save.type="submit"; save.disabled=!data.writable || saving;
      const reset = btn(form,"还原",()=>{ budgetDraft=null; load(true); }); reset.disabled=saving;
      const message = el(host,"p",undefined,"cost-meta"); message.setAttribute("role","status");
      message.textContent = !data.writable ? "当前环境为只读，无法保存预算。" : budgetDraft ? "已保留未保存的预算。若设置已更新，请先还原。" : "预算填 0 停用该项；提醒比例为 1 至 100 的整数。";
      const fields = () => Object.fromEntries(Object.entries(inputs).map(([key,input])=>[key,input.value]));
      form.addEventListener("input", () => { budgetDraft = {revision:rev, values:fields()}; message.textContent="预算修改尚未保存。"; });
      form.addEventListener("submit", async event => {
        event.preventDefault();
        if (!data.writable || saving || !form.reportValidity()) return;
        const budget = Object.fromEntries(Object.entries(fields()).map(([k,v])=>[k,Number(v)]));
        if ([budget.daily_budget_usd,budget.monthly_budget_usd].some(n=>n>0 && n<0.000001)) { message.textContent="非零预算至少为 0.000001 美元。"; return; }
        saving = true; message.textContent="正在保存预算…";
        for (const f of form.elements) f.disabled=true;
        try {
          const result=await io.save({budget,revision:rev});
          if (!result?.saved || !Number.isSafeInteger(result.revision)) throw Error();
          budgetDraft=null; io.saved();
          saving=false;
          if (active && view === "budget") await load(true,"预算已保存。");
        } catch (_) {
          const reason="保存失败。请检查管理员权限，或还原最新设置后再修改。";
          message.textContent=reason;
          if (active && view === "budget" && host.querySelector("form") !== form) {
            saving=false; await load(false,reason);
          }
        } finally {
          saving=false; for (const f of form.elements) f.disabled=false;
        }
      });
    }
    function balances(data) {
      heading(host,"供应商余额");
      if (!data.enabled) {
        note(host,"余额查询默认关闭。请在 AstrBot 的插件配置中开启「允许管理员查询官方渠道余额」并重载，再手动查询。无需在此输入密钥。"); return;
      }
      note(host, "仅手动查询所选官方渠道，使用当前密钥。DeepSeek 总余额含赠金；OpenRouter 显示账户购买额度余额，不含单列赠金，也不是单个密钥的限额。共享账户不合计。");
      if (data.error) el(host,"p",data.error,"cost-warning");
      if (!data.providers.length) note(host,"未找到受支持的官方渠道。请检查已加载的 DeepSeek 或 OpenRouter 提供方。第三方代理地址不参与查询。");
      const list = el(host,"div",undefined,"cost-balances"), ticks=[];
      const loaded = Date.now();
      for (const item of data.providers) {
        const line = el(list,"div",undefined,"cost-account");
        const id = el(line,"div"); el(id,"strong",item.provider_id);
        note(id,item.vendor === "deepseek" ? "DeepSeek" : "OpenRouter");
        const money = el(line,"div");
        el(money,"strong",item.balances.map(b=>`${b.amount} ${b.currency}`).join(" · ") || "—");
        const stamp = note(money, "");
        if (item.available === false) note(money,"供应商报告账户当前不可用");
        if (item.error) el(money,"p",item.error,"cost-warning");
        const refresh = btn(line,"查询余额",()=>load(false,"",item.provider_id));
        refresh.setAttribute("aria-label",`查询 ${item.provider_id} 余额`);
        ticks.push(()=>{
          const passed = Math.floor((Date.now()-loaded)/1000), wait = Math.max(0,item.retry_after-passed);
          const stale = item.stale || (item.updated_at && Date.now()/1000-item.updated_at >= data.ttl_seconds);
          stamp.textContent = item.updated_at ? `${item.status === "error" ? "上次成功 · " : ""}${ts(item.updated_at)} UTC+8${stale ? " · 已过期" : ""}` : "暂无成功读数";
          refresh.disabled = !!wait || item.status === "refreshing" || !!data.synthetic;
          refresh.textContent = data.synthetic ? "只读示例" : item.status === "refreshing" ? "查询中" : wait ? `${wait} 秒后可查` : "查询余额";
        });
      }
      if (data.truncated) note(host,"仅展示前 50 个支持的渠道。");
      if (ticks.length) { const tick=()=>ticks.forEach(fn=>fn()); tick(); timer=setInterval(tick,1000); }
    }
    function coverageNote(d, meta) {
      const alerts = [];
      if (!meta.enabled) alerts.push("用量采集已关闭");
      if (!meta.details && view !== "budget") alerts.push("未开启明细保存");
      if (!meta.persistent) alerts.push("明细存储不可用");
      if (meta.dropped) alerts.push(`曾有 ${fmt(meta.dropped)} 条明细未写入`);
      if (meta.pending) alerts.push(`${fmt(meta.pending)} 条明细待写入`);
      if (alerts.length) {
        const warning = el(host,"div",undefined,"cost-warning");
        el(warning,"span",alerts.join("；")+"。仅展示现有记录。 ");
        btn(warning,"查看采集设置",io.settings,"text-button");
      }
      if (d.legacy_calls && view !== "tasks") note(host, `本期另有 ${fmt(d.legacy_calls)} 次调用只有日汇总，不参与明细分析。`);
    }
    async function load(focus, announcement="", provider=null) {
      const current=++seq, requested=view;
      clearInterval(timer); segments?.disconnect();
      const priorList = requested === "tasks" && taskKey && host.querySelector(".cost-task-list");
      const listTop = priorList ? priorList.scrollTop : 0;
      if (!priorList) host.textContent = "";
      host.setAttribute("aria-busy","true");
      status.textContent=provider ? "正在查询所选渠道余额…" : "正在读取…";
      try {
        if (requested === "balance") {
          const data = await io.balance(provider ? {action:"refresh",provider_id:provider} : {action:"snapshot"});
          if (seq !== current) return;
          balances(data);
          status.textContent = data.synthetic ? "合成示例，未连接供应商。" : provider ? (data.ok ? "查询成功。" : "未取得新读数。") : "仅显示本次加载以来的缓存，未访问供应商。";
        } else {
          const query = {view:requested,days:days.value};
          if (requested === "tasks") {
            Object.assign(query,{order,page});
            if (taskKey) query.task_key=taskKey;
            else if (!narrow()) query.select_first="1";
          }
          if (requested === "routes" && group) Object.assign(query,{plugin:group.plugin,kind:group.kind});
          let data = await io.get(query);
          if (seq !== current) return;
          if (query.select_first && data.report?.items[0]?.task_key) {
            taskKey = data.report.items[0].task_key;
            // Older backends ignore select_first and require a separate receipt request.
            if (data.report.detail?.task_key !== taskKey) {
              delete query.select_first;
              data = await io.get({...query, task_key:taskKey});
              if (seq !== current) return;
            }
          }
          if (priorList) host.textContent = "";
          if (data.view !== requested || !data.report) throw Error();
          const s = data.scope, prior = s.previous_start ? ` · 对比 ${dateTime(s.previous_start)} 至 ${dateTime(s.previous_end)}` : "";
          status.textContent = `${announcement}${dateTime(s.start)} 至 ${dateTime(s.end)}${prior} · UTC+8 · 插件记录，按当前价表估算`;
          coverageNote(data.report,data.coverage);
          if (requested === "tasks") return loadTasks(data.report, focus, listTop);
          ({anomalies,cache,routes,budget})[requested](data.report,data);
        }
        if (focus) host.querySelector("h3")?.focus();
      } catch (_) {
        if (seq !== current) return;
        host.textContent="";
        status.textContent=requested === "balance" ? "无法读取余额，请检查管理员登录和渠道权限。" : "无法读取成本数据，请检查存储及插件版本后重试。";
        if (requested === "tasks") overviewBack();
        btn(host,"重新读取",()=>load(true));
      } finally { if (seq === current) host.setAttribute("aria-busy","false"); }
    }
    function show(target, options) {
      if (target && (target !== view || !active || options)) {
        view = target; resetTasks(); fromOverview = false;
        if (view === "tasks" && options) {
          if (["1","7","30"].includes(String(options.days))) days.value = String(options.days);
          fromOverview = !!options.fromOverview;
          if (options.task_key) {
            taskKey = options.task_key; order = "cost"; detailOpen = true;
          }
        }
      }
      active = true;
      host.dataset.view = view;
      $("cost-period").hidden = view === "budget" || view === "balance";
      return load(options?.task_key ? "overview" : false);
    }
    days.addEventListener("change", () => { resetTasks(); group = null; return load(false); });
    return {show,hide() {
      active=false; ++seq; clearInterval(timer); segments?.disconnect();
      host.textContent=""; host.setAttribute("aria-busy","false");
    }};
  }
  root.UsageCosts = {create};
})(window);
