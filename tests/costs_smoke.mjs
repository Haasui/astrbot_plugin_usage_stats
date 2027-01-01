/* Standalone controller checks. No browser profile, provider credentials or network. */
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";

class Node {
  constructor(tag) { this.tag=tag; this.dataset={}; this.style={}; this.scrollTop=0; this.children=[]; this.handlers={}; this.value=""; this.text=""; }
  appendChild(c) { this.children.push(c); return c; }
  set innerHTML(v) { throw Error("Unsafe markup"); }
  get textContent() { return this.text+this.children.map(c=>c.textContent).join(""); }
  set textContent(v) { this.text=String(v); this.children=[]; }
  setAttribute(k,v) { this[k]=String(v); }
  addEventListener(k,fn) { this.handlers[k]=fn; }
  all() { return [this,...this.children.flatMap(c=>c.all())]; }
  querySelectorAll(tag) { return this.all().filter(c=>tag.startsWith(".") ? c.className?.split(" ").includes(tag.slice(1)) : c.tag===tag); }
  querySelector(tag) { return this.querySelectorAll(tag)[0]; }
  get elements() { return this.all().filter(c=>["input","button"].includes(c.tag)); }
  reportValidity() { return true; }
  focus() { ctx.document.activeElement=this; }
  scrollIntoView() { this.revealed=true; }
}
const ids=Object.fromEntries(["cost-days","cost-status","cost-results","cost-period"].map(id=>[id,new Node("div")]));
ids["cost-days"].value="7";
const ctx={window:{scrollY:0,scrollTo(x,y){this.scrollY=y;}},
  document:{getElementById:id=>ids[id],createElement:tag=>new Node(tag)},setInterval:()=>1,clearInterval(){}};
vm.runInNewContext(readFileSync(new URL("../views/usage/costs.js",import.meta.url),"utf8"),ctx);
// Mirror the chart container rule: a narrow segment hides just its own percentage.
let resize;
ctx.window.ResizeObserver=class {
  constructor(fn) { resize=this; this.fn=fn; this.targets=[]; }
  observe(target) { this.targets.push(target); }
  disconnect() { this.targets=[]; }
  fit(width) {
    for (const target of this.targets) {
      const fits=parseFloat(target.style.width)*width/100>44;
      target.querySelector("span").getClientRects=()=>fits?[{}]:[];
    }
    this.fn(this.targets.map(target=>({target})));
  }
};
const host=ids["cost-results"], flush=()=>new Promise(resolve=>setImmediate(resolve));
const item={spent:0,limit:2,ratio:0,remaining:2,calls:1,priced_calls:1,status:"normal"};
const rules={daily_budget_usd:2,monthly_budget_usd:30,budget_warn_percent:80};
const payload={view:"budget",revision:13,writable:true,scope:{start:"2026-11-01T00:00:00+08:00",end:"2026-11-02T12:00:00+08:00"},
  coverage:{details:true,persistent:true,enabled:true},report:{alerts:[],day:item,month:item,forecast:null,rules}};
const actions=[], saves=[]; let submitDone,oldQuery,saved=0;
const io={get:q=>q.view==="budget"?Promise.resolve(payload):new Promise(resolve=>{oldQuery=resolve;}),
  balance:async body=>{actions.push({...body}); return {enabled:true,providers:[{provider_id:"<b>渠道</b>",vendor:"deepseek",balances:[{amount:"0.00",currency:"USD"}],
    updated_at:1,stale:true,retry_after:body.action==="refresh"?60:0,status:"ok"}],ttl_seconds:900};},
  save:body=>{saves.push(JSON.parse(JSON.stringify(body)));return new Promise(resolve=>{submitDone=resolve;});},saved:()=>{saved++;}};
const panel=ctx.window.UsageCosts.create(io);
const pending=panel.show("tasks");
await panel.show("budget");
oldQuery({view:"tasks",report:{},scope:{}}); await pending;
assert.match(host.textContent,/预算与月末预测/);assert.equal(actions.length,0);
let form=host.querySelector("form"); form.querySelector("input").value="1.25"; form.handlers.input();
await panel.show("balance");
assert.deepEqual(actions,[{action:"snapshot"}]);
assert.equal(host.querySelectorAll("b").length,0);assert.match(host.textContent,/0.00 USD/);assert.match(host.textContent,/已过期/);
await host.querySelector("button").handlers.click();
assert.deepEqual(actions[1],{action:"refresh",provider_id:"<b>渠道</b>"});
assert.equal(host.querySelector("button").disabled,true);
await panel.show("budget");form=host.querySelector("form");assert.equal(form.querySelector("input").value,"1.25");
const submit=()=>form.handlers.submit({preventDefault(){}});
const save=submit(); await submit();assert.equal(saves.length,1);
assert.deepEqual(saves[0],{budget:{...rules,daily_budget_usd:1.25},revision:13});
rules.daily_budget_usd=1.25;payload.revision++;submitDone({saved:true,revision:14});await save;
assert.equal(saved,1);assert.match(ids["cost-status"].textContent,/预算已保存/);
form=host.querySelector("form");form.querySelector("input").value="5";form.handlers.input();
io.save=async()=>{throw Error("PRIVATE ERROR");};await submit();await flush();
assert.match(host.textContent,/保存失败/);assert.doesNotMatch(host.textContent,/PRIVATE ERROR/);
assert.equal(form.querySelector("input").disabled,false);
panel.hide();assert.equal(host.textContent,"");
console.log("Cost controller passed: stale response, draft, double-submit, rollback, manual balances and safe text");

// The API returns one ten-task page and, only on request, one receipt.
const q = selector => host.querySelector(selector), all = selector => host.querySelectorAll(selector);
const click = name => all("button").find(b=>b.textContent===name).handlers.click();
const change = (select,value) => { select.value=value; return select.handlers.change(); };
const current = () => all(".cost-task").find(b=>b["aria-current"]==="true");
const key = n => String(n).padStart(6,"0") + "ff-0000-4000-8000-000000000000";
const base = {plugin:"main_agent", provider:"route", model:"m", task_kind:"text", timestamp:1800000000,
  latency_ms:1250, result:"success", tokens:200, estimated_cost:0.001};
const rows = [base, {...base,plugin:"<b>图片</b>",model:"other",tokens:500,estimated_cost:0.008,
  task_kind:"image",result:"failed",timestamp:base.timestamp+5},
  {...base,tokens:300,timestamp:base.timestamp+6}];
function task(id, items, extra={}) {
  const sum = field => items.filter(r=>Number.isFinite(r[field])).reduce((s,r) => s+r[field],null);
  return {task_key:key(id),task_kind:"mixed",calls:items.length,first_at:items[0].timestamp,last_at:items.at(-1).timestamp,
    tokens:sum("tokens"),estimated_cost:sum("estimated_cost"),priced_calls:items.filter(r=>r.estimated_cost!=null).length,
    usage_calls:items.filter(r=>r.tokens!=null).length,failed:items.filter(r=>r.result==="failed").length,
    canceled:items.filter(r=>r.result==="canceled").length,items,truncated:false,...extra};
}
const complete=task(1,rows), zero=task(2,[{...base,result:"canceled",tokens:0,estimated_cost:0}]);
const tasks = [complete,zero,task(3,[{...base,tokens:null,estimated_cost:null,result:"failed"}]),
  task(4,[base,{...base,estimated_cost:null}]),task(5,[base,{...base,tokens:null,estimated_cost:null}]),
  task(6,Array(100).fill(base),{truncated:true,calls:101,priced_calls:101,usage_calls:101,estimated_cost:0.101,tokens:20200}),
  task(7,rows,{tokens:1002}),task(8,[{...base,plugin:""}]),task(9,[{...base,estimated_cost:0}]),
  task(10,[{...base,estimated_cost:1e-9}]),task(11,Array.from({length:8},(_,i)=>({...base,plugin:`s${i}`}))),
  task(12,[{...base,plugin:"s0",estimated_cost:0},{...base,plugin:"s1"}])];
const queries=[]; let returned=0;
const response=(view,report) => ({view,scope:payload.scope,coverage:payload.coverage,report});
const report = ({page,order,task_key,select_first}) => response("tasks", {page,order,total_pages:2,total:tasks.length,
  linked_calls:119,unlinked_calls:2,legacy_calls:5,items:tasks.slice((page-1)*10,page*10).map(({items,...s})=>s),
  detail:tasks.find(t=>t.task_key===task_key) || (select_first === "1" ? tasks[(page-1)*10] : null)});
io.get=async query=>{queries.push({...query}); return report(query);};
io.overview=()=>returned++;
io.colorIndex=plugin=>plugin==="<b>图片</b>" ? 0 : plugin.startsWith("s") ? 3 : undefined;
host.clientWidth=1060;
await panel.show("tasks");
assert.equal(queries.length,1);assert.equal(queries[0].select_first,"1");
assert.equal(q(".cost-task-list").children.length,10);assert.equal(current().dataset.task,key(1));
assert.equal(q(".cost-amount").children[0].textContent,"$0.010000");
assert.match(q(".cost-amount").textContent,/1,000 Token · 用量上报 3 \/ 3/);
assert.match(host.textContent,/未关联明细 2 次，仅日汇总 5 次/);
assert.equal(all("b").length,0);assert.match(q(".cost-reason").textContent,/<b>图片<\/b>.*80%.*50% 高 30 个百分点/);
assert.deepEqual(all(".cost-call").map(c=>c.querySelector("strong").textContent),["主对话","<b>图片</b>","主对话"]);
assert.match(all(".cost-call")[1].textContent,/route \/ other.*失败 · 有用量/);
const tracks=all(".cost-track");
assert.deepEqual(tracks.map(t=>t.children.map(c=>c.dataset.series)),[[2,1],[2,1]]);
assert.deepEqual(tracks.map(t=>t.children.map(c=>Math.round(parseFloat(c.style.width)))),[[20,80],[50,50]]);
const visibleHints=()=>q(".cost-legend").querySelectorAll("small").filter(e=>e.className!=="sr-only").map(e=>e.textContent);
assert.equal(resize?.targets.length,4);
resize.fit(282); assert.deepEqual(visibleHints(),[]);
resize.fit(195); assert.deepEqual(visibleHints(),["费用 20%"]);
resize.fit(282); assert.deepEqual(visibleHints(),[]);
q(".cost-task-list").scrollTop=90;
await all(".cost-task")[1].handlers.click();
assert.equal(current(),ctx.document.activeElement);assert.equal(q(".cost-task-list").scrollTop,90);
assert.match(q(".cost-receipt").textContent,/\$0\.000000.*0 Token.*取消 · 0 Token/);
assert.equal(all(".cost-track").length,0);
for (const [id,pattern] of [[3,/未计价.*未上报用量.*失败 · 未上报/],[4,/部分估算.*已计价 1 \/ 2.*计价不全/],
    [5,/用量上报 1 \/ 2.*用量上报不全/],[6,/前 100 条明细.*全部 101 次/],[7,/明细与合计不一致/],
    [8,/未标明来源/],[9,/估算费用为 0/],[10,/\$1\.00e-9.*没有其他来源/]]) {
  await all(".cost-task")[id-1].handlers.click();
  const receipt=q(".cost-receipt").textContent;
  assert.match(receipt,pattern);assert.equal(all(".cost-track").length,0);
  if (id===3) assert.doesNotMatch(receipt,/\$0|\b0 Token/);
}
const beforePage=queries.length;
await click("下一页");
assert.equal(queries.length,beforePage+1);assert.equal(queries.at(-1).select_first,"1");
assert.equal(current().dataset.task,key(11));assert.equal(q(".cost-track").children.length,6);
assert.equal(new Set(q(".cost-track").children.map(c=>c.dataset.series)).size,6);
assert.match(q(".cost-legend").textContent,/其余 3 个来源/);
// Older servers ignore the query flag; request the receipt by key only on fallback.
io.get=async query=>{queries.push({...query});return report({...query,select_first:undefined});};
await click("上一页");assert.equal(current().dataset.task,key(1));
assert.equal(queries.length,beforePage+3);assert.equal(queries.at(-1).task_key,key(1));
assert.ok(!("select_first" in queries.at(-1)));
io.get=async query=>{queries.push({...query}); return report(query);};

// Enter from the global overview or from a small screen list. Going back
// must not fetch a new page, lose focus, or scroll to a different task.
host.clientWidth=320;
await panel.show("tasks",{task_key:key(1),days:1,fromOverview:true});
assert.deepEqual(queries.at(-1),{view:"tasks",order:"cost",days:"1",page:1,task_key:key(1)});
assert.equal(q(".cost-tasks").dataset.detail,"true");
assert.equal(ctx.document.activeElement,q(".cost-receipt").querySelector("h3"));
await click("返回总览");assert.equal(returned,1);
const before=queries.length;
await panel.show("tasks",{days:30});
assert.equal(queries.length,before+1);assert.equal(queries.at(-1).days,"30");
assert.ok(!("select_first" in queries.at(-1)));
assert.equal(q(".cost-tasks").dataset.detail,"false");assert.ok(!q(".cost-overview-back"));
await change(q("select"),"recent");assert.equal(ctx.document.activeElement,q("select"));
await click("下一页");ctx.window.scrollY=304;
await all(".cost-task")[1].handlers.click();
assert.deepEqual(queries.at(-1),{view:"tasks",days:"30",page:2,order:"recent",task_key:key(12)});
assert.equal(ctx.window.scrollY,0);assert.equal(q(".cost-task-back"),ctx.document.activeElement);
assert.equal(q(".cost-track").children[0].style.width,"0%");
resize.fit(282);assert.deepEqual(visibleHints(),["费用 0%"]);
await panel.show();assert.equal(q(".cost-tasks").dataset.detail,"true");
const count=queries.length;await click("返回任务列表");
assert.equal(queries.length,count);assert.equal(q(".cost-tasks").dataset.detail,"false");
assert.equal(ctx.window.scrollY,304);assert.equal(current(),ctx.document.activeElement);
assert.equal(current().dataset.task,key(12));assert.equal(q("select").value,"recent");
assert.match(q(".cost-pager").textContent,/2 \/ 2/);
await change(ids["cost-days"],"7");
assert.deepEqual(queries.at(-1),{view:"tasks",days:"7",page:1,order:"recent"});
await panel.show("tasks",{days:7,task_key:key(99),fromOverview:true});
assert.match(host.textContent,/已不在保留范围/);assert.equal(q(".cost-tasks").dataset.detail,"false");
await click("返回总览");assert.equal(returned,2);

// The other cost perspectives are still routable, without any local sub-navigation.
const groups=[{plugin:"a",kind:"text",routes:2},{plugin:"b",kind:"tools",routes:1}];
io.get=async query=>{
  queries.push({...query});
  return response(query.view,{anomalies:{spikes:[],failures:[]},cache:{rows:[]},
    routes:{groups,rows:[],selected:groups.find(g=>g.plugin===query.plugin)||groups[0]}}[query.view]);
};
await panel.show("anomalies");assert.match(host.textContent,/失败与取消的消耗/);
await panel.show("cache");assert.match(host.textContent,/没有缓存分析明细/);
await panel.show("routes");await change(q("select"),"1");await flush();
assert.deepEqual(queries.at(-1),{view:"routes",days:"7",plugin:"b",kind:"tools"});
assert.equal(q("select").value,"1");assert.equal(actions.length,2);
panel.hide();
console.log("Task explorer passed: split view, source evidence and gaps, mobile return, overview, routing");
