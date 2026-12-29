/* Manual diagnostics. Only the confirmed send button dispatches a model run. */
(function () {
  "use strict";
  function node(tag, text) {
    var n = document.createElement(tag);
    if (text !== undefined) n.textContent = String(text);
    return n;
  }
  function button(text, action) {
    var b = node("button", text); b.type = "button"; b.addEventListener("click", action); return b;
  }
  function select(label, options) {
    var field = node("label", label + " "), input = node("select");
    options.forEach(function (item) { var opt = node("option", item[1]); opt.value = item[0]; input.append(opt); });
    field.append(input); return [field, input];
  }
  function paragraph(value) {
    var p = node("p", value); p.style.whiteSpace = "pre-wrap"; p.style.overflowWrap = "anywhere"; return p;
  }
  function mount(root, api) {
    if (!root || root.dataset.diagnosticMounted) return;
    root.dataset.diagnosticMounted = "1";
    var status = node("p"), body = node("fieldset"), entry = node("details"), loaded = false, pending = false;
    status.setAttribute("role", "status"); body.style.minWidth = "0"; body.hidden = true;
    entry.append(node("summary", "模型解释与成对盲测"), paragraph("日常统计不需要模型。这里可查看固定题目；只有确认发送才会请求模型，可能产生费用。"));
    root.append(entry);
    async function request(data, wait, done) {
      if (pending) return;
      pending = true; body.disabled = true; open.disabled = true; status.textContent = wait;
      try {
        var r = await api.post(data);
        if (!r || r.ok !== true) { status.textContent = r && r.error || "操作未完成，请检查插件设置后重试。"; return; }
        status.textContent = ""; done(r);
      } catch (_) { status.textContent = "请求未完成。请核对管理员权限和插件设置；不会自动重试。"; }
      finally { pending = false; body.disabled = false; open.disabled = false; }
    }
    var open = button("查看题库与线路", function () { request({action: "status"}, "正在读取本地题库与线路…", setup); });
    entry.append(open, status, body);
    function setup(data) {
      if (loaded) return;
      loaded = true; open.hidden = true; body.hidden = false;
      var providers = data.providers || [], cases = data.cases || [];
      var mode = select("用途", [["explain", "解释统计口径"], ["pair", "对两条线路做盲测"]]);
      var question = select("回归题", cases.map(function (c) { return [c.id, c.title]; }));
      var options = [["", "仅本地预览"]].concat(providers.map(function (id) { return [id, id]; }));
      var first = select("线路一", options), second = select("线路二", options);
      var attach = node("label"), check = node("input"); check.type = "checkbox";
      attach.className = "diagnostic-attach";
      attach.append(check, node("span", "附加服务端汇总（仅调用数、失败数、Token 数）"));
      var history = node("details"), rows = node("ol"), clearBox = node("div");
      history.append(node("summary", "本地回归记录"), rows, clearBox);
      function clearControl() {
        clearBox.replaceChildren(button("清除全部盲评记录", function () {
          clearBox.replaceChildren(paragraph("清除后无法恢复人工选择。固定合成题不受影响。"),
            button("取消清除", clearControl), button("确认清除本地记录", function () {
              request({action: "clear_history", confirmed: true}, "正在清除本地记录…", function (r) {
                showHistory(r.history); status.textContent = "已清除全部本地盲评记录。";
              });
            }));
        }));
      }
      function showHistory(records) {
        rows.replaceChildren(); history.hidden = !records.length; clearControl();
        records.forEach(function (v) {
          var c = cases.find(function (item) { return item.id === v.case; });
          if (!c) return;
          var li = node("li", c.title + "：" + (v.choice === "tie" ? "平局" : "选择 " + v.choice) + " ");
          li.append(button("重看此题", function () {
            mode[1].value = "pair"; question[1].value = c.id; reset(); question[1].focus();
          })); rows.append(li);
        });
      }
      var hint = paragraph(""), out = node("div");
      function reset() {
        var pair = mode[1].value === "pair", c = cases.find(function (item) { return item.id === question[1].value; });
        second[0].hidden = question[0].hidden = !pair; attach.hidden = pair;
        hint.textContent = pair && c ? c.prompt + "\n评审依据：" + c.rubric : "调用成功不等于消息送达；未观测不等于失败。Token 用量不是费用账单。";
        out.replaceChildren(); status.textContent = "";
      }
      var preview = button("预览发送内容", function () {
        out.replaceChildren();
        var pair = mode[1].value === "pair", a = first[1].value, b = second[1].value;
        if (pair && (a || b) && (!a || !b || a === b)) { status.textContent = "成对盲测需要两条不同线路；均不选择可只看题目。"; return; }
        request({action: "preview", mode: mode[1].value, case: question[1].value,
          providers: a ? (pair ? [a, b] : [a]) : [], include_evidence: !pair && check.checked}, "正在生成预览，不联系模型…", function (r) {
          out.append(node("h4", "发送前预览"), paragraph(r.prompt));
          if (!r.token) { out.append(paragraph("仅本地预览，未选择模型，不会发送。")); return; }
          out.append(paragraph("接收线路：" + r.providers.join("、") + "。共 " + r.calls + " 次请求，每次向线路申请不超过 " + r.max_tokens + " 个输出 Token（提供方可能忽略，非费用上限），等待 " + r.timeout + " 秒。本插件不自动重试或切线；上游重试和实际扣费以提供方为准。"));
          var send = button("确认发送 " + r.calls + " 次请求（可能计费）", function () {
            send.disabled = true;
            request({action: "run", token: r.token, confirmed: true}, "正在等待模型；请勿重复提交…", function (result) {
              out.replaceChildren();
              if (!pair) { out.append(node("h4", "模型解释（请核对）"), paragraph(result.answer)); return; }
              out.append(node("h4", "按评审依据选择回答"));
              result.answers.forEach(function (s, i) { out.append(node("h5", i ? "回答 B" : "回答 A"), paragraph(s)); });
              out.append(paragraph("保存后揭晓线路；本地只保留最近 100 条选择和对应合成题，不保存回答或管理员身份。"));
              var ballot = node("div"); out.append(ballot);
              [["A", "选择 A"], ["B", "选择 B"], ["tie", "平局"]].forEach(function (item) {
                ballot.append(button(item[1], function () {
                  request({action: "vote", token: result.token, choice: item[0]}, "正在保存本地选择…", function (vote) {
                    ballot.replaceChildren(paragraph("已保存：" + item[1] + "。A：" + vote.revealed[0] + "；B：" + vote.revealed[1] + "。未更改线路。"));
                    showHistory(vote.history);
                  });
                }));
              });
            });
          }); out.append(send); send.focus();
        });
      });
      body.append(node("legend", "本次诊断"), mode[0], question[0], hint, first[0], second[0], attach);
      if (data.model_enabled === false) body.append(paragraph("模型实验默认关闭。需要实际发送时，请先在插件配置中启用手动模型诊断。题库和历史无需启用。"));
      else if (!providers.length) body.append(paragraph("无可用模型线路。仍可查看统计口径、合成题和已有回归记录。"));
      body.append(preview, out, history); body.addEventListener("change", reset); reset(); showHistory(data.history || []);
    }
  }
  window.UsageDiagnostics = {mount: mount};
}());
