/* Manual server-side archive. The browser sends dates, never facts or prices. */
(function () {
  "use strict";
  function mount(root, api) {
    if (!root || root.dataset.archiveMounted) return;
    root.dataset.archiveMounted = "yes";
    function el(p, tag, text, cls) {
      const n = document.createElement(tag);
      if (text !== undefined) n.textContent = text;
      if (cls) n.className = cls;
      return p.appendChild(n);
    }
    function button(p, title, fn) {
      const n = el(p, "button", title); n.type = "button"; n.addEventListener("click", fn); return n;
    }
    function field(p, caption, type) { return el(el(p, "label", caption), type); }
    function option(p, value) { el(p, "option", value).value = value; }
    const number = n => Number.isFinite(n) ? n.toLocaleString("zh-CN", {maximumFractionDigits: 9}) : "未知";
    const line = r => [r.plugin, r.provider, r.model].map(v => v || "未标注").join(" → ");
    const panel = el(root, "details"); el(panel, "summary", "逐日线路档案");
    el(panel, "p", "按已结束的 UTC 日期保存宿主仍保留的线路汇总。只在你点击保存时建档，首次保存后不再更新；没有样本不代表当天没有调用。", "ops-note");
    const a = el(panel, "div", undefined, "actions"), day = field(a, "归档日期（UTC）", "input");
    day.type = "date"; day.max = new Date(Date.now() - 86400000).toISOString().slice(0, 10); day.value = day.max;
    const status = el(panel, "p", "", "ops-note"); status.setAttribute("role", "status");
    const library = el(panel, "div"), result = el(panel, "div");
    let days = [], busy = false, loaded = false;
    function note(text) { status.textContent = text; }
    async function act(body) {
      if (busy) return;
      busy = true; panel.setAttribute("aria-busy", "true"); note("读取中…"); result.replaceChildren();
      try {
        const data = await api.apiPost("archive", body);
        if (Array.isArray(data.days)) { days = data.days; loaded = true; browse(data.limit_days); }
        if (data.archive) detail(data.archive);
        if (data.comparison) compare(data.comparison);
        note(({save:"已读取该日的冻结档案。", delete:"已删除所选日期的本地档案。", clear:"已清空本地线路档案。"})[body.action] || "");
      } catch (e) { note(e.message || "无法完成操作，请重试。"); }
      finally { busy = false; panel.removeAttribute("aria-busy"); }
    }
    button(a, "保存该日档案", () => day.value ? act({action:"save", day:day.value}) : note("请先选择归档日期。"));
    button(a, "刷新档案目录", () => act({action:"list"}));
    panel.addEventListener("toggle", () => { if (panel.open && !loaded) act({action:"list"}); });
    function browse(limit) {
      library.replaceChildren(); el(library, "h4", "已保存日期 · " + days.length + " / " + limit);
      if (!days.length) { el(library, "p", "暂无档案。选定日期保存后，即可在此核对线路。", "ops-note"); return; }
      const bar = el(library, "div", undefined, "actions"), left = field(bar, "基准日期", "select"), right = field(bar, "对照日期", "select");
      days.forEach(d => { option(left,d); option(right,d); }); left.value = days[1] || days[0]; right.value = days[0];
      button(bar, "查看对照日档案", () => act({action:"get",day:right.value}));
      const cb = button(bar, "比较两日", () => act({action:"compare",left:left.value,right:right.value}));
      const chk = () => { cb.disabled = left.value === right.value; };
      left.addEventListener("change", chk); right.addEventListener("change", chk); chk();
      el(library, "p", "删除范围仅限本地线路档案，不影响宿主请求、插件历史、价格、变更簿或日志。", "ops-note");
      const del = el(library, "div", undefined, "actions"), confirm = el(library, "div");
      function ask(text, body) {
        confirm.replaceChildren(); el(confirm, "p", text + " 此操作不可撤销。");
        button(confirm, "确认删除", () => act({...body, confirm:true})); button(confirm, "取消", () => confirm.replaceChildren()).focus();
      }
      button(del, "删除对照日档案", () => ask("仅删除 " + right.value + " 的本地线路档案。", {action:"delete", day:right.value}));
      button(del, "清空所有线路档案", () => ask("仅清空当前 " + days.length + " 个本地线路档案。", {action:"clear"}));
    }
    function table(title, headings, data) {
      const t = el(result,"table",undefined,"ops-table"); el(t,"caption",title);
      const h = el(el(t,"thead"),"tr"); headings.forEach(v => el(h,"th",v).scope = "col");
      const b = el(t,"tbody"); data.forEach(row => { const tr=el(b,"tr"); row.forEach((v,i) => { const n=el(tr,i ? "td":"th",v); if (!i) n.scope="row"; }); });
    }
    const headings = ["请求数","有用量请求","已报告 Token","已计价请求","已计价部分（USD）"];
    const values = m => [m.calls,m.usage_calls,m.tokens,m.priced_calls,m.estimated_usd].map(number);
    function detail(s) {
      el(result,"h4",s.day + " UTC · 已保存线路");
      el(result,"p","按归档时价格估算，不是请求时价格或账单。归档时间：" + s.saved_at + "；来源：" + s.source + "；口径：" + s.policy + "；价表指纹：" + s.price_fingerprint.slice(0,12),"ops-note");
      table("归档日及实际联合线路",["插件 → 提供方 → 模型", ...headings],[["全日",...values(s.metrics)], ...s.paths.map(p => [line(p),...values(p)])]);
    }
    function compare(c) {
      el(result,"h4",c.left + " → " + c.right + " · 归档对照");
      el(result,"p","差值为对照日减基准日。仅在两侧覆盖完整时比较 Token 和费用；" + (c.same_price ? "两侧归档时价表一致。" : "归档时价表不同，不比较费用。"),"ops-note");
      table("两日汇总及差值",["UTC 日", ...headings],[[c.left,...values(c.before)],[c.right,...values(c.after)],["差值",...values(c.delta)]]);
      table("联合线路差值",["插件 → 提供方 → 模型",...headings],c.paths.map(p => [line(p),...values(p.delta)]));
    }
  }
  window.UsageArchive = { mount };
})();
