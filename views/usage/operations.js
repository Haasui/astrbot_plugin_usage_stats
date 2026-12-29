/* Read-only operations explorer. All labels from observations are rendered as text. */
(function (root) {
  "use strict";
  const views = ["运行与交付", "功能与负载", "用量路径", "费用与变化"];
  const sessions = new WeakMap();
  const pageSize = 10;
  const rows = value => Array.isArray(value) ? value : [];
  const finite = Number.isFinite;
  const label = value => typeof value === "string" && value.trim() ? value : "未知";
  const num = (n, digits = 2) => finite(n) ? n.toLocaleString("zh-CN", { maximumFractionDigits: digits }) : "未知";
  const money = n => finite(n) ? "$" + (n && Math.abs(n) < .000001 ? n.toExponential(2) : num(n, 6)) : "未知";
  const signed = (n, format = num) => finite(n) ? (n > 0 ? "+" : "") + format(n) : "不可比较";
  const pathName = p => [p.plugin, p.provider, p.model].map(label).join(" → ");
  const statusNames = { completed:"完成", aborted:"中止", error:"错误" };
  const costStates = { priced:"已估价", missing_usage:"缺用量", missing_price:"缺价格", missing_rate:"缺费率" };
  const titleOf = (map, key) => Object.hasOwn(map, key) ? map[key] : "未知";
  function utc(value) {
    const date = new Date(finite(value) ? value * 1000 : typeof value === "string" ? value : NaN);
    return finite(date.getTime()) ? date.toISOString().slice(0,19).replace("T", " ") : "未知";
  }
  const routeName = p => [p.provider, p.model].map(label).join(" → ");
  const sameRoute = (a, b) => a.provider === b.provider && a.model === b.model;

  function render(host, payload = {}) {
    const startWithPaths = payload.runtime?.enabled === false && payload.usage?.available === true && rows(payload.usage.paths).length > 0;
    const state = sessions.get(host) || { view: startWithPaths ? 2 : 0, page: 0, choice: null, order: "calls" };
    // Example ordinals have meaning only in this response, never across refreshes.
    if (state.choice?.type === "example") { state.choice = null; state.trail = []; }
    sessions.set(host, state);
    const usage = payload.usage || {}, runtime = payload.runtime || {}, win = usage.window || {};
    const doc = host.ownerDocument || document;
    function el(parent, tag, text, cls) {
      const node = doc.createElement(tag);
      if (cls) node.className = cls;
      if (text !== undefined) node.textContent = text;
      return parent.appendChild(node);
    }
    function button(parent, text, action, cls) {
      const b = el(parent, "button", text, cls); b.type = "button";
      b.addEventListener("click", action); return b;
    }
    function note(parent, text) { return el(parent, "p", text, "ops-note"); }
    function facts(parent, pairs, paired = false) {
      const dl = el(parent, "dl", undefined, paired ? "ops-facts ops-status-facts" : "ops-facts");
      pairs.forEach(([key, value]) => {
        const pair = el(dl, "div"); el(pair, "dt", key); el(pair, "dd", value);
      });
    }
    function heading(parent, text) { return el(parent, "h4", text, "ops-heading"); }
    function go(view, choice = null, costOrigin = null, focusKey) {
      state.costOrigin = costOrigin; state.trail = []; state.view = view; state.choice = choice; state.page = 0; draw(true, focusKey);
    }
    function drill(parent, text, next, key, focusKey) {
      const b = button(parent, text, () => {
        (state.trail ||= []).push({ choice: state.choice, page: state.page, focus: key });
        state.choice = next; state.page = 0; draw(true, focusKey);
      }, "ops-link");
      b.setAttribute("data-ops-focus", key); return b;
    }
    function back() {
      const last = state.trail?.pop();
      if (!last) { go(2); return; }
      state.choice = last.choice; state.page = last.page; draw(true, last.focus);
    }
    function list(parent, items, paint) {
      if (!items.length) { note(parent, "此范围内无样本。"); return; }
      const pages = Math.ceil(items.length / pageSize);
      state.page = Math.max(0, Math.min(pages - 1, state.page));
      const ol = el(parent, "ol", undefined, "ops-list");
      ol.start = state.page * pageSize + 1;
      items.slice(state.page * pageSize, (state.page + 1) * pageSize).forEach(item => paint(el(ol, "li"), item));
      if (pages > 1) {
        const bar = el(parent, "div", undefined, "ops-pages");
        button(bar, "上一页", () => { state.page--; draw(true); }).disabled = state.page === 0;
        el(bar, "span", (state.page + 1) + " / " + pages + " 页 · 共 " + num(items.length) + " 项");
        button(bar, "下一页", () => { state.page++; draw(true); }).disabled = state.page + 1 >= pages;
      }
    }
    function usageReady(parent) {
      if (usage.available === true) return true;
      const reasons = { row_limit: "记录超过查询上限，请缩短时窗。" };
      note(parent, "用量分析不可用。" + (Object.hasOwn(reasons, usage.reason) ? reasons[usage.reason] : "未取得完整宿主数据。")); return false;
    }
    function compare(parent, current = {}, previous = {}) {
      const table = el(parent, "table", undefined, "ops-table");
      el(table, "caption", "相邻等长时窗");
      const header = el(el(table, "thead"), "tr");
      ["指标", "本期", "前期"].forEach(t => el(header, "th", t).scope = "col");
      const body = el(table, "tbody");
      for (const [name, key, format] of [["调用", "calls", num], ["Token", "tokens", num], ["有用量的调用", "usage_calls", num], ["已计价调用", "priced_calls", num], ["已计价部分（USD）", "estimated_usd", money]]) {
        const tr = el(body, "tr"); el(tr, "th", name).scope = "row";
        [current, previous].forEach(m => el(tr, "td", format(m[key])));
      }
    }
    function prices(parent, price = {}) {
      price ||= {};
      facts(parent, [["价格来源", price.source === "manual" ? "手动设置" : label(price.source)], ["匹配范围", titleOf({provider_model:"供应商与模型", model:"模型默认"}, price.scope)], ["输入单价", money(price.input)], ["缓存读取单价", money(price.cache_read)], ["输出单价", money(price.output)]]);
    }
    function requestSamples(parent, path) {
      const title = heading(parent, "本期请求样本"); title.tabIndex = -1; title.setAttribute("data-ops-focus", "sample-basis");
      note(parent, "仅展示保留的用量元数据，不含消息或用户标识；每条路径最多 3 条，所有路径合计最多 30 条。样本不是全部请求。");
      const samples = rows(path.samples);
      if (!samples.length) note(parent, "没有可展示的请求样本。");
      samples.forEach(s => {
        const d = el(parent, "details"), parts = s.cost_parts || {};
        el(d, "summary", utc(s.created_at) + " UTC · " + titleOf(statusNames, s.status) + " · " + titleOf(costStates, s.cost_state) + " " + money(s.estimated_usd));
        facts(d, [["耗时（ms）", num(s.duration_ms)], ["非缓存输入", num(s.input_other) + " Token · " + money(parts.input)], ["缓存读取", num(s.input_cached) + " Token · " + money(parts.cache_read)], ["输出", num(s.output) + " Token · " + money(parts.output)]]);
        note(d, "单价单位：USD / 百万 Token。未单列缓存写入，按非缓存输入估算。"); prices(d, s.price);
      });
      return title;
    }
    function pathDiagram(parent, ranked, metric) {
      const units = {calls:"调用次数", tokens:"已知 Token", estimated_usd:"已知估价（USD）"};
      if (!ranked.length || !Object.hasOwn(units, metric)) return;
      const maximum = Math.max(0,...ranked.map(p => p.current?.[metric] ?? 0));
      const fig = el(parent,"figure",undefined,"ops-flow ops-flow-unified");
      el(fig,"figcaption","本期流向 · " + units[metric]);
      note(fig,"当前 " + ranked.length + " 条候选，按权重排序；每行是实际统计到的组合，不代表任务执行顺序。" + (maximum > 0 ? "线长按最大已知值等比绘制。" : "当前没有正权重，不绘制流量长度。"));
      const head = el(fig,"div",undefined,"ops-flow-head");
      ["来源插件", "供应线路", "模型", units[metric]].forEach(text => el(head,"span",text));
      list(fig, ranked, (li,p) => {
        const value = p.current?.[metric], text = metric === "estimated_usd" ? money(value) : num(value);
        const b = drill(li,"",{type:"path",plugin:p.plugin,provider:p.provider,model:p.model},"flow:"+JSON.stringify([p.plugin,p.provider,p.model]));
        b.className = "ops-flow-row ops-path-button";
        b.setAttribute("aria-label", pathName(p) + "，" + metricsText(p));
        [p.plugin,p.provider,p.model].forEach(v => el(b,"span",label(v),"ops-flow-node"));
        el(b,"strong",text,"ops-flow-value");
        if (finite(value)) {
          const bar = el(b,"progress"); bar.max = maximum || 1; bar.value = value; bar.setAttribute("aria-hidden","true");
        }
        rankSummary(b,p);
      });
      return true;
    }
    function flow(parent) {
      if (!usageReady(parent)) return;
      const paths = rows(usage.paths), routes = rows(usage.routes);
      if (usage.omitted_paths > 0 || usage.omitted_routes > 0) note(parent, "以下为按调用变化幅度选取的子集；未列出 " + num(usage.omitted_paths) + " 条路径、" + num(usage.omitted_routes) + " 条线路。排序仅作用于已列出项，并非所有路径的费用排名。");
      if (state.costOrigin) {
        const context = el(parent,"div",undefined,"ops-cost-context");
        el(context,"span","来自费用与变化 · " + (state.costOrigin === "delta_usd" ? "估算费用变化" : "调用变化"));
        button(context,"返回费用与变化",() => go(3,null,null,"cost-" + state.costOrigin),"ops-link");
      }
      const selected = state.choice;
      const p = selected && (selected.type === "path" ? paths.find(x => sameRoute(x, selected) && x.plugin === selected.plugin) : routes.find(x => sameRoute(x, selected)));
      if (selected && !p) state.choice = null;
      if (p) {
        button(parent, "← 返回上一级", back, "ops-link");
        const isPath = selected.type === "path";
        heading(parent, (isPath ? "路径：" + pathName(p) : "线路：" + routeName(p)));
        const route = isPath && routes.find(x => sameRoute(x,p));
        let basis;
        if (state.costOrigin) {
          const current = p.current || {};
          facts(parent, [["本期已知估价", money(current.estimated_usd)], ["费用变化（USD）", signed(p.delta_usd,money)], ["本期已计价 / 调用", num(current.priced_calls) + " / " + num(current.calls)]]);
          if (route) drill(parent,"查看此线路的价格依据",{type:"route",provider:p.provider,model:p.model},"cost-route","price-basis");
          else if (!isPath) button(parent,"跳到此线路的价格依据",() => basis.focus(),"ops-link");
          else if (rows(p.samples).length) button(parent,"查看样本中的价格依据",() => basis.focus(),"ops-link");
          else note(parent,"没有匹配的线路或请求价格样本。");
        }
        compare(parent, p.current, p.previous);
        if (isPath) basis = requestSamples(parent, p);
        if (isPath && route && !state.costOrigin) {
          drill(parent, "查看此线路的性能与单价", { type: "route", provider: p.provider, model: p.model }, "route-evidence");
        } else if (!isPath) {
          const m = p.current || {}, price = p.price || {};
          const groups = el(parent,"div",undefined,"ops-detail-groups"), performance = el(groups,"section",undefined,"ops-detail-group"), pricing = el(groups,"section",undefined,"ops-detail-group");
          heading(performance, "线路表现 · 本期");
          facts(performance, [["完成",num(m.completed)], ["中止",num(m.aborted)], ["错误",num(m.errors)], ["状态未知",num(m.unknown_status)]], true);
          facts(performance, [["平均耗时（ms）", num(m.mean_duration_ms) + " · " + num(m.duration_calls) + " 样本"],
            ["P50 / P95 耗时（ms）", num(m.p50_duration_ms) + " / " + num(m.p95_duration_ms)],
            ["首 Token（ms）", num(m.mean_ttft_ms) + " · " + num(m.ttft_calls) + " 样本"],
            ["输出速度（Token/s）", num(m.output_tps) + " · " + num(m.tps_calls) + " 样本"]]);
          heading(performance, "线路耗时目标");
          note(performance, "上游完成且耗时不超过 " + num(usage.route_policy?.duration_threshold_ms) + " ms 才计为达标。不是回复送达承诺。");
          for (const [period,metric] of [["本期",m],["前期",p.previous || {}]]) {
            facts(performance, [[period+"达标",num(metric.target_met_calls)], [period+"未达标",num(metric.target_missed_calls)], [period+"未知",num(metric.target_unknown_calls)]], true);
          }
          basis = heading(pricing, "当前单价 · USD / 百万 Token"); basis.tabIndex = -1; basis.setAttribute("data-ops-focus","price-basis");
          prices(pricing, price);
          heading(parent, "经过此线路的来源路径"); list(parent, paths.filter(x => sameRoute(x, p)), pathRow);
        }
        return;
      }
      const current = usage.current || {};
      if (current.calls > 0 && (current.usage_calls !== current.calls || current.priced_calls !== current.calls)) note(parent,"本期覆盖：有用量 " + num(current.usage_calls) + " 次，已计价 " + num(current.priced_calls) + " 次，共 " + num(current.calls) + " 次调用。");
      const method = el(parent,"details",undefined,"ops-method-note"); el(method,"summary","路径与计量口径");
      note(method, "来源 → 供应商 → 模型为联合统计。调用数包括用量未知的记录；Token 与费用仅统计已知部分，未知排在零之后。变化仅在两期可比时提供。");
      const controls = el(parent, "div", undefined, "ops-controls");
      const routeMode = state.group === "route";
      [["path", "按来源路径"], ["route", "按供应线路"]].forEach(([mode, text]) => {
        const b = button(controls, text, () => { state.group = mode; state.page = 0; draw(true); });
        b.setAttribute("aria-pressed", String(mode === (routeMode ? "route" : "path")));
      });
      const orderLabel = el(parent, "label", "排序依据", "ops-order");
      const select = el(orderLabel, "select");
      [["calls", "本期调用量"], ["tokens", "本期已知 Token"], ["estimated_usd", "本期已知估价"], ["delta_calls", "调用变化幅度"], ["delta_tokens", "Token 变化幅度"], ["delta_usd", "费用变化幅度"]].forEach(([v,t]) => { const o = el(select, "option", t); o.value = v; });
      select.setAttribute("data-ops-focus", "flow-order");
      select.value = state.order; select.addEventListener("change", () => { state.order = select.value; state.page = 0; draw(true, "flow-order"); });
      const weight = x => state.order.startsWith("delta_") ? (finite(x[state.order]) ? Math.abs(x[state.order]) : -1) : (x.current?.[state.order] ?? -1);
      const ranked = [...(routeMode ? routes : paths)].sort((a,b) => weight(b) - weight(a));
      if (!routeMode && pathDiagram(parent,ranked,state.order)) return;
      list(parent, ranked, routeMode ? (li, r) => {
        rankedButton(li,r,"route");
      } : pathRow);
    }
    function pathRow(li, p) {
      rankedButton(li,p,"path");
    }
    function rankedButton(li,p,type) {
      const b = drill(li,"",{type,plugin:p.plugin,provider:p.provider,model:p.model},JSON.stringify([type,p.plugin,p.provider,p.model]));
      b.className = "ops-link ops-path-button"; el(b,"span",type === "path" ? pathName(p) : routeName(p),"ops-path-name"); rankSummary(b,p);
    }
    function metricsText(p) {
      const now = p.current || {};
      return num(now.calls) + " 次 · " + num(now.tokens) + " Token · " + (finite(now.estimated_usd) ? "已知估价 " + money(now.estimated_usd) : "估价未知");
    }
    function rankSummary(li, p) {
      el(li, "span", metricsText(p), "ops-meta");
      if (state.order.startsWith("delta_")) el(li, "span", "较前期：" + signed(p[state.order], state.order === "delta_usd" ? money : num), "ops-meta");
    }
    function costs(parent) {
      if (!usageReady(parent)) return;
      const now = usage.current || {}, prev = usage.previous || {}, change = usage.changes || {};
      note(parent, "费用按当前可用单价重估两期，仅含可计价调用，不是账单。时窗差异不代表变更导致了该差异。");
      if (["empty", "no_current", "no_previous"].includes(change.state)) note(parent, ({empty:"两期都没有用量样本。", no_current:"本期没有用量样本。", no_previous:"前期没有用量样本。"})[change.state] + "不据此推算变化。");
      compare(parent, now, prev);
      facts(parent, [["调用变化", signed(change.delta_calls)], ["Token 变化", signed(change.delta_tokens)], ["估算费用变化", signed(change.delta_usd, money)]]);
      facts(parent, [["本期缺用量",num(now.missing_usage_calls)], ["本期缺价格",num(now.missing_price_calls)], ["本期缺费率",num(now.missing_rate_calls)]], true);
      function explore(text,order) {
        const b = button(parent,text,() => { state.order = order; state.group = "path"; go(2,null,order); },"ops-link");
        b.setAttribute("data-ops-focus","cost-"+order);
      }
      explore("追查调用变化最大的路径","delta_calls");
      if (finite(change.delta_usd)) explore("按估算费用变化查看路径","delta_usd");
      const dates = rows(usage.daily);
      if (dates.length) {
        const details = el(parent, "details"); el(details, "summary", "逐日对照（" + dates.length + " 天）");
        dates.forEach(d => { heading(details, label(d.date) + " 对照 " + label(d.previous_date)); compare(details, d.current, d.previous); });
      }
    }
    const sectionNames = { messages: "消息与命令", tasks: "调度任务", tools: "工具使用", workflow: "工作流", delivery: "回复交付", load: "当前负载", health: "采集覆盖" };
    const statuses = { available: "有观测", empty: "无样本", partial: "部分覆盖", unavailable: "不可观测", disabled: "未启用" };
    function evidence(parent, keys) {
      const sections = runtime.sections || {};
      if (finite(runtime.days) && finite(runtime.as_of)) {
        const time = new Date(runtime.as_of * 1000);
        if (finite(time.getTime())) note(parent, "跟踪记录：截至 " + time.toISOString().slice(0,16).replace("T", " ") + " UTC 的最近 " + num(runtime.days) + " 天；队列与任务定义为读取时的快照。");
      }
      if (runtime.enabled === false) note(parent, "运行观测未启用；这不表示没有活动。宿主用量仍可单独查看。");
      const group = el(parent, "div", undefined, "ops-evidence");
      keys.forEach(key => {
        const part = sections[key] || {}, status = Object.hasOwn(statuses, part.status) ? part.status : (runtime.enabled === false ? "disabled" : "unavailable");
        const d = el(group, "details"); d.open = state.choice?.section === key;
        const summary = el(d, "summary"); el(summary, "strong", sectionNames[key]);
        const preview = rows(part.rows).find(r => finite(r.count));
        if (preview && (status === "available" || status === "partial")) el(summary, "span", label(preview.label) + " " + num(preview.count), "ops-preview");
        el(summary, "span", statuses[status], "ops-status");
        d.addEventListener("toggle", () => { if (d.isConnected === false) return; if (d.open) state.choice = { section: key }; else if (state.choice?.section === key) state.choice = null; });
        if (part.note) note(d, part.note);
        if (part.source) el(d, "p", "观测来源：" + part.source, "ops-meta");
        if (status === "available" || status === "partial") {
          const samples = rows(part.rows);
          if (samples.length) facts(d, samples.map(r => [label(r.label), num(r.count)]));
          else note(d, "没有可展示的计数。");
        } else if (status === "empty") note(d, "本范围没有样本，无法据此判断成功率。");
      });
    }
    const kinds = {message:"消息事件", cron:"定时唤醒", wakeup:"唤醒事件", other:"其他事件"};
    const rootStates = {running:"跟踪仍在运行", closed:"跟踪已关闭", interrupted:"跟踪已中断", unknown:"未知"};
    function exampleEvidence(parent, e, index) {
      button(parent, "← 返回跟踪样本", back, "ops-link");
      const h = heading(parent, "跟踪样本 " + (index + 1) + " · " + titleOf(kinds, e.kind));
      h.className = "ops-detail-title"; h.tabIndex = -1;
      note(parent, "以下标记属于同一条宿主跟踪，按观察阶段整理，不表示实际先后或每一步都必经。选择阶段可核对证据边界。");
      const ol = el(parent, "ol", undefined, "ops-stages");
      function stage(title, value, explanation) {
        const d = el(el(ol, "li"), "details"), summary = el(d, "summary");
        el(summary, "strong", title); el(summary, "span", value, "ops-stage-value"); note(d, explanation);
      }
      function mark(value, yes, no) { return value === true ? yes : value === false ? no : "未知"; }
      stage("触发", titleOf(kinds, e.kind), "取自宿主根跟踪的事件类型。没有任务 ID 或消息标识可跨样本追踪。");
      stage("命令", mark(e.command, "有命令标记", "未见命令标记"), "命令标记只说明宿主识别到命令，不代表命令执行完成。");
      stage("运行器", mark(e.runner, "有运行器跨度", "未见运行器跨度"), "跨度记录了运行器活动；缺少跨度不证明运行器没有执行。");
      stage("工具", Number.isInteger(e.tools) && e.tools >= 0 ? e.tools + " 个工具跨度" : "未知", "只计宿主记录的工具跨度，不显示工具名称、参数或结果。");
      stage("交付", mark(e.sent, "有宿主发送标记", "未见宿主发送标记"), "发送标记不是平台签收回执；没有标记也不能据此判定发送失败。");
      stage("根状态", titleOf(rootStates, e.state), "这是宿主最后记录的跟踪状态。跟踪关闭不等于任务成功或用户收到回复。");
    }
    function runs(parent) {
      const examples = runtime.enabled === false ? [] : rows(runtime.examples).slice(0,8);
      const selected = state.choice?.type === "example" && examples[state.choice.index];
      if (selected) { exampleEvidence(parent, selected, state.choice.index); return; }
      heading(parent, "近期跟踪样本");
      if (examples.length) {
        note(parent, "最多 8 条，按开始时间从近到远。序号只在本次查询内有效。");
        const ol = el(parent, "ol", undefined, "ops-list");
        examples.forEach((e,i) => {
          const li = el(ol, "li"); drill(li, "样本 " + (i + 1) + " · " + titleOf(kinds,e.kind), {type:"example",index:i}, "sample-"+i);
          el(li, "span", titleOf(rootStates,e.state), "ops-meta");
        });
      } else note(parent, "没有可展示的跟踪样本，无法据此判断任务结果。");
      heading(parent, "分阶段汇总");
      note(parent, "展开阶段，核对宿主实际记录了什么。各阶段独立计数，不能逐条还原同一任务，也不能把模型调用成功当作消息送达。");
      evidence(parent, ["messages", "tasks", "workflow", "delivery"]);
      button(parent, "核对采集覆盖与负载 →", () => go(1, {section: "health"}), "ops-link");
    }
    function demand(parent) {
      heading(parent, "宿主调用负载 · 本期 UTC");
      if (!usageReady(parent)) return;
      const load = usage.load || {}, peak = load.peak_5m;
      if (!finite(load.timestamp_calls)) { note(parent, "没有可用的时段负载统计。"); return; }
      if (!load.timestamp_calls) { note(parent, "本期没有带有效时间的调用样本。"); return; }
      note(parent, "按宿主调用时间统计，与当前队列深度无关。有效时间样本 " + num(load.timestamp_calls) + " 次。");
      if (peak) facts(parent, [["滚动 5 分钟峰值", num(peak.calls) + " 次"], ["峰值时段（UTC）", utc(peak.start) + " 至 " + utc(peak.end) + "（不含结束时刻）"]]);
      else note(parent, "5 分钟峰值未知。");
      function distribution(title, values, labels) {
        const d = el(parent, "details"); el(d, "summary", title);
        if (!Array.isArray(values) || values.length !== labels.length) { note(d, "没有可用的分布样本。"); return; }
        const max = Math.max(1, ...values.filter(finite));
        const dl = el(d, "dl", undefined, "ops-distribution");
        labels.forEach((text, i) => {
          const pair = el(dl, "div"); el(pair, "dt", text); const dd = el(pair, "dd");
          if (finite(values[i])) { const meter = el(dd, "meter"); meter.min = 0; meter.max = max; meter.value = values[i]; meter.setAttribute("aria-hidden", "true"); }
          el(dd, "span", num(values[i]) + " 次");
        });
      }
      distribution("按小时查看调用", load.hourly, Array.from({length:24}, (_,i) => String(i).padStart(2,"0") + ":00"));
      distribution("按星期查看调用", load.weekdays, ["周一","周二","周三","周四","周五","周六","周日"]);
    }
    function workload(parent) {
      note(parent, "工具活动、队列现状与采集可见性使用不同口径。展开各项查看来源；队列快照不是历史峰值。");
      evidence(parent, ["tools", "load", "health"]);
      const cells = rows(runtime.activity?.cells).filter(c => Number.isInteger(c.weekday) && c.weekday >= 1 && c.weekday <= 7 && [0,4,8,12,16,20].includes(c.hour) && Number.isInteger(c.count) && c.count > 0);
      const byTime = el(parent, "details"); el(byTime, "summary", "跟踪样本的活跃时段 · UTC");
      note(byTime, "仅列出有样本的四小时时段，缺格不是零流量。这是跟踪样本，不与下方模型调用次数相加。");
      if (runtime.enabled === false || !cells.length) note(byTime, "无可展示的时段样本。");
      else facts(byTime, cells.slice().sort((a,b) => a.weekday - b.weekday || a.hour - b.hour).map(c => ["周" + "一二三四五六日"[c.weekday-1] + " " + String(c.hour).padStart(2,"0") + ":00–" + String(c.hour+4).padStart(2,"0") + ":00", num(c.count) + " 条跟踪"]));
      demand(parent);
      button(parent, "查看宿主用量的来源路径 →", () => go(2), "ops-link");
    }
    function draw(moveFocus, focusKey) {
      host.textContent = "";
      const pane = el(host, "section", undefined, "ops-workbench");
      if (win.start && win.end) {
        const intro = el(pane, "header", undefined, "ops-intro");
        el(intro, "p", "宿主用量（UTC） · 本期 " + win.start + " 至 " + win.end + (win.previous_start ? "；前期 " + win.previous_start + " 至 " + win.start : "") + "（均不含结束日）", "ops-range");
        if (usage.experimental && (usage.experimental.current !== 0 || usage.experimental.previous !== 0)) note(intro, "宿主用量统计已排除本插件实验调用：本期 " + num(usage.experimental.current) + " 次，前期 " + num(usage.experimental.previous) + " 次；不计入路径、调用负载与费用。");
      }
      const layout = el(pane, "div", undefined, "ops-layout"), nav = el(layout, "nav", undefined, "ops-nav"); nav.setAttribute("aria-label", "运行分析视角");
      views.forEach((text, i) => { const b = button(nav, text, () => go(i)); if (i === state.view) b.setAttribute("aria-current", "true"); });
      const body = el(layout, "section", undefined, "ops-body");
      const title = el(body, "h3", views[state.view]); title.tabIndex = -1;
      [runs, workload, flow, costs][state.view](body);
      if (moveFocus) {
        const target = focusKey && Array.from(body.querySelectorAll("[data-ops-focus]")).find(b => b.getAttribute("data-ops-focus") === focusKey);
        (target || (state.choice?.type === "example" && body.querySelector(".ops-detail-title")) || title).focus();
      }
    }
    draw(false);
  }
  function renderReconciliation(host, {host: data, plugin}) {
    const doc = host.ownerDocument || document;
    function add(parent, tag, text, cls) {
      const node = doc.createElement(tag);
      if (text !== undefined) node.textContent = text;
      if (cls) node.className = cls;
      return parent.appendChild(node);
    }
    function note(parent, text) { add(parent, "p", text, "ops-note"); }
    function total(parent, title, value) {
      const heading = add(parent, "h3");
      add(heading, "span", title);
      add(heading, "strong", finite(value) ? num(value) + " Token" : "暂无用量");
    }
    host.textContent = "";
    const home = add(host, "div"), local = add(host, "div");
    if (data.available) {
      total(home, "首页口径", data.home_tokens);
      const table = add(home, "table", undefined, "ops-table");
      const gap = data.gap_tokens;
      const caption = !finite(gap) ? "没有完整的非实验请求，无法与运行分析比较。" :
        gap === 0 ? "同一时段内，首页与运行分析的可计用量相同。" :
        `同一时段内，首页比运行分析${gap > 0 ? "多" : "少"} ${num(Math.abs(gap))} Token。`;
      add(table, "caption", caption);
      const head = add(add(table, "thead"), "tr");
      ["来源", "条数", "Token"].forEach(t => add(head, "th", t).setAttribute("scope", "col"));
      const body = add(table, "tbody");
      for (const [title, item] of [["运行分析可计", data.complete], ["旧版内部轮次", data.legacy],
                                   ["缺项或异常", data.partial], ["本插件实验", data.experiment]]) {
        const row = add(body, "tr");
        add(row, "th", title).setAttribute("scope", "row");
        add(row, "td", num(item.calls));
        add(row, "td", item.calls ? num(item.tokens) : "—");
      }
      if (data.interrupted.calls) note(home, `运行分析可计用量中，${num(data.interrupted.calls)} 次失败或中止的请求已上报 ${num(data.interrupted.tokens)} Token，已计入上表。`);
      if (data.absent) note(home, `另有 ${num(data.absent)} 次请求完全未上报用量。首页按 0 相加，实际消耗未知。`);
      if (data.partial.calls) note(home, "缺项或异常行仅按首页规则相加，不计入运行分析。");
      if (!(data.absent + data.complete.calls + data.legacy.calls + data.partial.calls + data.experiment.calls)) note(home, "该时段没有宿主记录，不能据此认定没有消耗。");
    } else {
      add(home, "h3", "首页与运行分析");
      note(home, data.reason === "row_limit" ? `超过 ${num(data.limit)} 条记录，未展示部分合计。请改选单日。` :
        data.reason === "unsupported" ? "当前宿主未提供兼容的用量表。" : "宿主用量读取失败，请稍后重新核对。");
    }
    if (plugin.available) {
      total(local, "插件总览", plugin.tokens);
      note(local, `已记录 ${num(plugin.calls)} 次调用，按完成时间统计，不套用总览筛选。`);
      const facts = add(local, "dl", undefined, "ops-facts");
      for (const [title, count] of [["成功", plugin.success], ["失败", plugin.failed], ["取消", plugin.canceled]]) {
        const row = add(facts, "div");
        add(row, "dt", title); add(row, "dd", num(count) + " 次");
      }
      if (plugin.enabled === false) note(local, "采集开关当前关闭。这里仅显示此前已记录的调用。");
      if (plugin.excluded) note(local, `有 ${num(plugin.excluded)} 次调用只保留了 UTC+8 日汇总。核对时段未覆盖整天，这些调用已排除。`);
      if (plugin.incomplete) note(local, "部分调用没有上报用量，合计只包含已知值。");
      if (plugin.pending) note(local, `当前还有 ${num(plugin.pending)} 条明细等待写入，请稍后重新核对。`);
    } else {
      add(local, "h3", "插件总览");
      note(local, "暂时无法读取插件记录，请检查统计存储后重试。");
    }
    note(local, "宿主按请求发起时间记录。一次调用可能发起多次请求，跨日或延迟写入也会产生差异。两边不能相加，差值不代表漏记量。");
  }

  root.UsageOperations = { render, renderReconciliation };
})(typeof window === "undefined" ? globalThis : window);
