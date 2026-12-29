/* Manual, local baselines; never post the operations response or its detail rows. */
(function () {
  "use strict";
  var categories = { model: "模型", routing: "线路", pricing: "价格", plugin: "插件", config: "配置", other: "其他" };
  var metrics = { calls: "宿主保留请求", completed: "完成", aborted: "中止", errors: "错误", unknown_status: "状态未知",
    usage_calls: "有用量的请求", tokens: "已报告 Token", priced_calls: "已计价请求", estimated_usd: "估算费用（美元）" };

  function node(parent, tag, text, cls) {
    var n = document.createElement(tag);
    if (text !== undefined) n.textContent = text;
    if (cls) n.className = cls;
    parent.appendChild(n); return n;
  }
  function button(parent, text, fn) {
    var n = node(parent, "button", text); n.type = "button"; n.addEventListener("click", fn); return n;
  }
  function field(parent, caption, tag) { return node(node(parent, "label", caption), tag); }
  function option(select, text, value) { node(select, "option", text).value = value; }
  function timeText(stamp) { return new Date(stamp * 1000).toLocaleString(); }
  function val(number, key) {
    if (typeof number !== "number" || !Number.isFinite(number)) return "—";
    return number.toLocaleString(undefined, { maximumFractionDigits: key === "estimated_usd" ? 9 : 0 });
  }
  function snapshot(data) {
    var u = data && data.usage, w = u && u.window;
    if (!u || u.available !== true || !u.current || !w || w.timezone !== "UTC" || !data.scope || data.scope.days !== w.days)
      throw new Error("当前没有可保存的完整宿主时间窗，请先读取运行分析。");
    if (![1, 7, 30].includes(w.days) || ![w.start, w.end].every(function (d) { return typeof d === "string" && /^\d{4}-\d{2}-\d{2}$/.test(d); }))
      throw new Error("宿主时间窗无效，请重新读取运行分析。");
    var m = {};
    Object.keys(metrics).forEach(function (k) {
      var v = u.current[k], nullable = k === "tokens" || k === "estimated_usd";
      if (!(v === null && nullable) && (!Number.isFinite(v) || v < 0 || (k !== "estimated_usd" && !Number.isSafeInteger(v))))
        throw new Error("汇总字段不完整，请重新读取运行分析。");
      m[k] = v;
    });
    return { source: "host_attempts_v1", timezone: w.timezone, start: w.start, end: w.end, days: w.days, metrics: m };
  }
  function name(s) { return s.start + " 起 " + s.days + " 日 · " + timeText(s.created) + " · " + s.id.slice(0, 4); }
  function mount(root, api, getSnapshot) {
    if (!root || root.dataset.changebook === "mounted") return;
    root.dataset.changebook = "mounted";
    var book = node(root, "details"); node(book, "summary", "变更标记与历史快照");
    node(book, "p", "标记只记录你注明的变更。快照只保存在本机，不自动保存，也不包含请求正文、明细或模型名称。", "muted");
    var status = node(book, "p"); status.setAttribute("role", "status"); status.tabIndex = -1;
    var loaded = false, busy = false, rows = { markers: [], snapshots: [] };
    function trouble(e) { status.textContent = (e && e.message) || "读取或写入失败，请检查插件连接后重试。"; status.focus(); }
    async function act(body, done) {
      if (busy) return;
      busy = true; book.setAttribute("aria-busy", "true"); status.textContent = "处理中…";
      try {
        if (!api || !api.apiPost) throw new Error("当前页面不支持插件请求。");
        var result = await api.apiPost("changebook", body);
        if (body.action !== "compare") {
          if (!result || !Array.isArray(result.markers) || !Array.isArray(result.snapshots)) throw new Error("返回格式无效，请刷新变更簿。");
          rows = result; loaded = true; render();
        }
        status.textContent = ""; if (done) done(result);
      } catch (e) { trouble(e); } finally { busy = false; book.removeAttribute("aria-busy"); }
    }
    button(book, "刷新变更簿", function () { act({ action: "list" }, function () { status.textContent = "已刷新变更簿。"; }); });
    book.addEventListener("toggle", function () { if (book.open && !loaded) act({ action: "list" }); });
    node(book, "h3", "变更标记");
    var form = node(book, "form", undefined, "actions");
    var kind = field(form, "类型", "select");
    Object.keys(categories).forEach(function (k) { option(kind, categories[k], k); });
    var label = field(form, "变更简名（不填密钥或正文）", "input"); label.maxLength = 48; label.required = true;
    var at = field(form, "生效时间（本地，可留空取现在）", "input"); at.type = "datetime-local";
    var add = node(form, "button", "添加标记"); add.type = "submit";
    form.addEventListener("submit", function (e) {
      e.preventDefault(); var stamp = at.value ? new Date(at.value).getTime() : Date.now();
      if (!label.value.trim() || !Number.isFinite(stamp)) { trouble(new Error("请填写变更简名并检查生效时间。")); return; }
      act({ action: "add_marker", marker: { category: kind.value, label: label.value.trim(), at: Math.floor(stamp / 1000) } },
        function () { label.value = ""; status.textContent = "已添加变更标记。"; });
    });
    var markers = node(book, "div");
    node(book, "h3", "宿主请求快照");
    node(book, "p", "保存当前完整 UTC 整日的请求数、Token、估算费用及覆盖数。宿主保留范围未知，费用不是账单。", "muted");
    button(book, "保存当前汇总快照", function () {
      try { act({ action: "save_snapshot", snapshot: snapshot(getSnapshot()) }, function () { status.textContent = "已保存宿主请求快照。"; }); }
      catch (e) { trouble(e); }
    });
    var history = node(book, "div");
    function remove(parent, id, description) {
      var del = button(parent, "删除", function () { del.hidden = true; confirm.hidden = false; cancel.hidden = false; cancel.focus(); });
      del.setAttribute("aria-label", "删除" + description);
      var confirm = button(parent, "确认删除", function () {
        act({ action: "delete", id: id }, function () { status.textContent = "已删除" + description + "。"; status.focus(); });
      });
      var cancel = button(parent, "取消", function () { del.hidden = false; confirm.hidden = cancel.hidden = true; del.focus(); });
      confirm.hidden = cancel.hidden = true;
    }
    function chooser(parent, title, items, titleOf) {
      var s = field(parent, title, "select"); items.forEach(function (v) { option(s, titleOf(v), v.id); }); return s;
    }
    function render() {
      markers.textContent = ""; history.textContent = "";
      var ordered = rows.markers.slice().sort(function (a, b) { return b.at - a.at; });
      if (!ordered.length) node(markers, "p", "尚未添加变更标记。", "muted");
      else {
        var marker = chooser(markers, "已记录标记（按生效时间）", ordered, function (v) {
          return timeText(v.at) + " · " + categories[v.category] + " · " + v.label;
        });
        var tools = node(markers, "div", undefined, "actions");
        function drawMarker() { tools.textContent = ""; remove(tools, marker.value, "标记"); }
        drawMarker(); marker.addEventListener("change", drawMarker);
      }
      var items = rows.snapshots;
      if (!items.length) { node(history, "p", "尚未保存快照。", "muted"); return; }
      var base = chooser(history, "查看快照 / 对照基线", items, name), view = node(history, "div");
      function drawSnapshot() {
        view.textContent = "";
        var a = items.find(function (s) { return s.id === base.value; }); if (!a) return;
        node(view, "p", a.start + " 至 " + a.end + "（UTC，结束日不含）");
        var list = node(view, "dl", undefined, "metrics");
        Object.keys(metrics).forEach(function (k) { node(list, "dt", metrics[k]); node(list, "dd", val(a.metrics[k], k)); });
        remove(view, a.id, "快照");
        if (items.length < 2) { node(view, "p", "保存另一份快照后可进行对照。", "muted"); return; }
        var targets = items.filter(function (s) { return s.id !== a.id; });
        var dest = chooser(view, "与哪份快照对照", targets, name);
        var report = document.createElement("div"); report.setAttribute("aria-live", "polite");
        dest.addEventListener("change", function () { report.textContent = ""; });
        button(view, "对照两个快照", function () {
          var id = dest.value, b = targets.find(function (s) { return s.id === id; });
          act({ action: "compare", before: a.id, after: id }, function (r) {
            if (dest.value !== id || base.value !== a.id) return;
            report.textContent = "";
            if (r.state !== "comparable") { node(report, "p", r.state === "no_samples" ? "至少一侧没有保留的请求样本，不计算差异。" : "统计口径不同，不计算差异。"); return; }
            node(report, "h4", "对照结果（目标减基线）");
            var dl = node(report, "dl", undefined, "metrics");
            Object.keys(metrics).forEach(function (k) {
              node(dl, "dt", metrics[k]); node(dl, "dd", val(a.metrics[k], k) + " → " + val(b.metrics[k], k) + "；差值 " + val(r.delta[k], k));
            });
            node(report, "p", "任一侧用量覆盖不全时不计算 Token 差；未记录价表版本，不计算费用差。时间上的变化不能证明由标记的变更导致。", "muted");
          });
        }); view.appendChild(report);
      }
      drawSnapshot(); base.addEventListener("change", drawSnapshot);
    }
  }
  window.UsageChangebook = { mount: mount };
})();
