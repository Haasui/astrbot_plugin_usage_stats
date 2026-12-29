/* node tests/operations_smoke.mjs; optionally set OPS_BROWSER to a Chromium binary. */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import vm from 'node:vm';
import { spawnSync } from 'node:child_process';
import { pathToFileURL } from 'node:url';
const read = name => fs.readFileSync(new URL('../views/usage/' + name, import.meta.url), 'utf8');
const js = read('operations.js');
const doc = { createElement: tag => new Element(tag) };
class Element {
  constructor(tag) { this.tag = tag; this.ownerDocument = doc; this.children = []; this.text = ''; this.attrs = new Map(); this.events = new Map(); }
  appendChild(c) { this.children.push(c); return c; }
  get textContent() { return this.text + this.children.map(c => c.textContent).join(''); }
  set textContent(x) { this.text = String(x); this.children = []; }
  set innerHTML(x) { throw new Error('HTML injection: ' + x); }
  setAttribute(k,v) { this.attrs.set(k,String(v)); }
  getAttribute(k) { return this.attrs.get(k); }
  addEventListener(k,fn) { this.events.set(k,fn); }
  focus() { doc.activeElement = this; }
  flat() { return [this,...this.children.flatMap(c => c.flat())]; }
  querySelector(s) { assert.equal(s,".ops-detail-title"); return this.flat().find(n=>n.className==="ops-detail-title"); }
  querySelectorAll(s) { assert.equal(s,'[data-ops-focus]'); return this.flat().filter(c => c.attrs.has('data-ops-focus')); }
}
const context = vm.createContext({document:doc}); vm.runInContext(js,context);
const report = new Element("div"), compare = context.UsageOperations.renderReconciliation;
const sample = {available:true,home_tokens:4000,gap_tokens:3000,absent:108,complete:{calls:1,tokens:1000},legacy:{calls:1,tokens:3000},
  interrupted:{calls:1,tokens:1000},partial:{calls:0,tokens:0},experiment:{calls:0,tokens:0},secret:"NEVER_RENDER"};
compare(report,{host:sample,plugin:{available:true,tokens:0,calls:1,success:0,failed:0,canceled:1,enabled:false,excluded:3,incomplete:true}});
assert.match(report.textContent,/首页比运行分析多 3,000 Token/);assert.match(report.textContent,/取消1 次/);
assert.match(report.textContent,/采集开关当前关闭/);
assert.match(report.textContent,/4,000 Token/);assert.match(report.textContent,/108 次请求完全未上报/);
assert.match(report.textContent,/已上报 1,000 Token/);assert.match(report.textContent,/插件总览0 Token/);
assert.match(report.textContent,/3 次调用只保留/);assert.doesNotMatch(report.textContent,/NEVER_RENDER/);
compare(report,{host:{available:false,reason:"row_limit",limit:20000},plugin:{available:true,tokens:null,calls:1,incomplete:true}});
assert.match(report.textContent,/超过 20,000/);assert.match(report.textContent,/暂无用量/);assert.doesNotMatch(report.textContent,/4,000/);
compare(report,{host:{available:false,reason:"unsupported"},plugin:{available:false}});
assert.match(report.textContent,/兼容的用量表/);assert.match(report.textContent,/暂时无法读取插件记录/);
const render = context.UsageOperations.render, host = new Element('main');
const button = name => { const b = host.flat().find(n => n.tag === 'button' && (n.textContent === name || n.getAttribute("aria-label")?.startsWith(name+"，") || n.children.some(c=>c.className==="ops-path-name" && c.textContent===name))); assert.ok(b, name); return b; };
const click = name => { const b = button(name); assert.ok(!b.disabled); b.events.get('click')(); };
const current = {calls:1, tokens:0, estimated_usd:0, usage_calls:1, priced_calls:1, duration_calls:0, mean_duration_ms:null, p95_duration_ms:null,target_unknown_calls:1};
const previous = {calls:0,tokens:null,estimated_usd:null};
const ident = '<img onerror=alert(1)>';
const route = {provider:'__proto__',model:'m',current,previous,price:{source:'manual',input:0,output:null}};
const paths = Array.from({length:11},(_,i)=>({...route,plugin:i === 10 ? ident : 'p'+i,delta_calls:i}));
paths[10].samples = [{created_at:'2026-10-01T01:02:03Z',status:'completed',cost_state:'priced',input_other:0,input_cached:0,output:0,estimated_usd:0,cost_parts:{input:0,cache_read:0,output:0},price:route.price,request_id:'SECRET_ID',error_text:'SECRET_ERR'}];
const load = {timestamp_calls:3,hourly:Array(24).fill(0),weekdays:Array(7).fill(0),peak_5m:{calls:3,start:'2026-10-01T01:00:00Z',end:'2026-10-01T01:05:00Z'}};
load.hourly[1] = load.weekdays[3] = 3;
const samples = Array.from({length:9},(_,i)=>({kind:i===0?'cron':'message', command:i===0, runner:false, tools:0, sent:false, state:'closed',id:'NEVER_RENDER',body:'NEVER_RENDER'}));
const activity = {timezone:'UTC',block_hours:4,cells:[{weekday:3,hour:20,count:2},{weekday:1,hour:0,count:1}]};
const payload = {scope:{}, runtime:{enabled:true,examples:samples,activity,sections:{
  messages:{status:'partial',source:'宿主消息跟踪',note:'仅已跟踪样本',rows:[{label:'已观察',count:0}],body:'NEVER_RENDER'},
  tasks:{status:'empty',rows:[]}, health:{status:'available',rows:[{label:'状态样本',count:2}]}}},
  usage:{available:true,load,experimental:{current:0,previous:3},route_policy:{duration_threshold_ms:10000},window:{start:'2026-10-01',end:'2026-10-08'},current,previous,paths,routes:[route],daily:[],omitted_paths:3,omitted_routes:0,changes:{state:'no_previous',delta_usd:null}}};
render(host,payload);
assert.match(host.textContent,/排除本插件实验调用：本期 0 次，前期 3 次/);assert.match(host.textContent,/部分覆盖/);assert.match(host.textContent,/已观察0/);assert.doesNotMatch(host.textContent,/NEVER_RENDER/);
assert.match(host.textContent,/无样本/);assert.match(host.textContent,/不可观测/);
assert.ok(!host.textContent.includes('样本 9 ·'));
click('样本 1 · 定时唤醒');assert.equal(doc.activeElement.textContent,'跟踪样本 1 · 定时唤醒');
assert.match(host.textContent,/未见宿主发送标记/);assert.match(host.textContent,/0 个工具跨度/);assert.doesNotMatch(host.textContent,/NEVER_RENDER/);
assert.equal(host.flat().filter(n=>n.tag==='summary').length,6);
click('← 返回跟踪样本');assert.equal(doc.activeElement.textContent,'样本 1 · 定时唤醒');
click('样本 1 · 定时唤醒');render(host,payload);assert.ok(!host.textContent.includes('← 返回跟踪样本')); // ordinal is response-local
click('核对采集覆盖与负载 →');assert.ok(host.flat().some(n=>n.tag==='details' && n.open && n.textContent.includes('采集覆盖')));
assert.match(host.textContent,/周一 00:00–04:001 条跟踪/);assert.match(host.textContent,/周三 20:00–24:002 条跟踪/);assert.doesNotMatch(host.textContent,/周日 00:00–04:00/);
assert.match(host.textContent,/滚动 5 分钟峰值3 次/);assert.match(host.textContent,/周四3 次/);assert.match(host.textContent,/01:003 次/);
click('查看宿主用量的来源路径 →'); assert.equal(host.flat().filter(n=>n.tag==='li').length,10);
assert.match(host.textContent,/未列出 3 条路径/);click('下一页');
const attack = ident+' → __proto__ → m';click(attack);assert.equal(host.flat().some(n=>n.tag==='img'),false);
assert.match(host.textContent,/路径：<img/);assert.match(host.textContent,/已估价 \$0/);assert.doesNotMatch(host.textContent,/SECRET_ID|SECRET_ERR/);click('查看此线路的性能与单价');
assert.match(host.textContent,/未知 · 0 样本/);assert.ok(host.textContent.includes("输入单价$0"));assert.ok(host.textContent.includes("P50 / P95"));assert.match(host.textContent,/10,000 ms/);
click('← 返回上一级'); assert.equal(doc.activeElement.textContent,'查看此线路的性能与单价');
click('← 返回上一级'); assert.ok(doc.activeElement.getAttribute("aria-label").startsWith(attack));assert.ok(host.textContent.includes("2 / 2 页"));
click('费用与变化'); assert.match(host.textContent,/前期没有用量样本/); assert.match(host.textContent,/估算费用变化不可比较/);
click('追查调用变化最大的路径');assert.ok(host.flat().find(n=>n.tag==='li').children[0].textContent.startsWith(attack));
click(attack);assert.match(host.textContent,/来自费用与变化 · 调用变化/);assert.ok(host.textContent.includes("本期已计价 / 调用1 / 1"));
click('查看此线路的价格依据');assert.equal(doc.activeElement.getAttribute('data-ops-focus'),'price-basis');assert.match(host.textContent,/当前单价/);
click('跳到此线路的价格依据');assert.equal(doc.activeElement.getAttribute('data-ops-focus'),'price-basis');
const paired = host.flat().filter(n=>n.className==='ops-facts ops-status-facts');assert.deepEqual(paired.map(n=>n.children.length),[4,3,3]);
click('← 返回上一级');assert.equal(doc.activeElement.textContent,'查看此线路的价格依据');click('返回费用与变化');assert.equal(doc.activeElement.textContent,'追查调用变化最大的路径');
click('用量路径');assert.doesNotMatch(host.textContent,/来自费用与变化/);
click('按供应线路');click('__proto__ → m');assert.match(host.textContent,/线路表现/);
render(host,{usage:{available:false,reason:'row_limit'}});assert.match(host.textContent,/缩短时窗/);
click('运行与交付');render(host,{runtime:{enabled:false}});assert.match(host.textContent,/未启用/);
render(host,{usage:{available:true,paths:[]}});click('用量路径');assert.match(host.textContent,/无样本/);
const ranked = new Element('main');
render(ranked,{usage:{available:true,paths:[{...route,plugin:'unknown',current:{calls:99}}, {...route,plugin:'free',current:{calls:1,tokens:3,estimated_usd:0}}, {...route,plugin:'billed',current:{calls:2,tokens:0,estimated_usd:4}}]}});
ranked.flat().find(n=>n.tag==='button' && n.textContent==='用量路径').events.get('click')();
for(const [key,first] of [['calls','unknown'],['tokens','free'],['estimated_usd','billed']]) {
  const select=ranked.flat().find(n=>n.tag==='select'); select.value=key;select.events.get('change')();assert.ok(ranked.flat().find(n=>n.tag==='li').textContent.startsWith(first));
}
const plot = () => ranked.flat().find(n=>n.tag==='figure');
assert.match(plot().textContent,/当前 3 条候选/);
const bands=plot().flat().filter(n=>n.className==='ops-flow-row ops-path-button');
assert.match(bands[2].textContent,/估价未知/);assert.doesNotMatch(ranked.textContent,/已知估价 未知/);
assert.equal(bands.length,3);assert.deepEqual(bands.map(n=>n.children[3].textContent),['$4','$0','未知']);
assert.deepEqual(bands.map(n=>n.children.find(x=>x.tag==='progress')?.value),[4,0,undefined]);
assert.equal(bands[0].children.find(n=>n.tag==="progress").max,4);
assert.equal(bands[0].getAttribute('aria-label'),'billed → __proto__ → m，2 次 · 0 Token · 已知估价 $4');
bands[0].events.get('click')();assert.match(ranked.textContent,/路径：billed/);
ranked.flat().find(n=>n.tag==='button' && n.textContent==='← 返回上一级').events.get('click')();assert.equal(doc.activeElement.getAttribute('aria-label'),bands[0].getAttribute('aria-label'));
const firstVisit = new Element('main'), offWithUsage = {...payload,runtime:{enabled:false}};
render(firstVisit,offWithUsage);assert.equal(firstVisit.flat().find(n=>n.tag==='h3').textContent,'用量路径');
assert.equal(firstVisit.flat().filter(n=>n.className==='ops-flow-row ops-path-button').length,10); // one visual representation/action per row
assert.equal(firstVisit.flat().filter(n=>n.tag==='li').length,10);
render(firstVisit,{...offWithUsage,usage:{...payload.usage,current:{calls:2,usage_calls:1,priced_calls:0},experimental:{current:0,previous:0}}});
assert.doesNotMatch(firstVisit.textContent,/排除本插件实验调用/);assert.match(firstVisit.textContent,/已计价 0 次，共 2 次调用/);assert.match(firstVisit.textContent,/2026-10-01/);
firstVisit.flat().find(n=>n.tag==='button' && n.textContent==='费用与变化').events.get('click')();render(firstVisit,offWithUsage);
assert.equal(firstVisit.flat().find(n=>n.tag==='h3').textContent,'费用与变化');
console.log('Operations smoke passed: evidence states, isolated drill-down, paging, return focus, unknown/zero, ranking, unsafe labels.');

// Opt-in real layout check. The document embeds local assets only; no server or dependency.
if (process.env.OPS_BROWSER) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(),'operations-browser-'));
  try {
    const file = path.join(dir,'test.html');
    fs.writeFileSync(file,'<!doctype html><meta charset=utf-8><style>'+read('style.css')+read('operations.css')+'</style><main id="host"></main><output id="result"></output><script>'+js+'</script><script>'+
      'const host=document.querySelector("main");UsageOperations.render(host,'+JSON.stringify(payload).replaceAll('<','\\u003c')+');'+
      'function tap(s){Array.from(host.querySelectorAll("button")).find(b=>b.textContent===s || b.querySelector(".ops-path-name")?.textContent===s).click()}'+
      'const ok=[320,900].every(w=>{host.style.width=w+"px";tap("运行与交付");tap("样本 1 · 定时唤醒");const s=host.querySelector(".ops-stages summary");s.click();if(!s.parentElement.open||host.scrollWidth>w)return false;tap("← 返回跟踪样本");if(document.activeElement.textContent!=="样本 1 · 定时唤醒")return false;tap("用量路径");tap("按来源路径");const order=host.querySelector(".ops-order select");order.value="calls";order.dispatchEvent(new Event("change"));const diagram=host.querySelector(".ops-flow"),mobile=w===320;const row=diagram?.querySelector(".ops-flow-row"),head=diagram?.querySelector(".ops-flow-head");if(!row||!row.getClientRects().length||(getComputedStyle(head).display==="none")!==mobile||!row.querySelector(".ops-meta").getClientRects().length||host.scrollWidth>w)return false;row.click();tap("← 返回上一级");if(!document.activeElement.matches(".ops-flow-row"))return false;const grid=getComputedStyle(host.querySelector(".ops-layout")).display;tap("费用与变化");tap("追查调用变化最大的路径");host.querySelector(".ops-list button").click();tap("查看此线路的价格依据");if(document.activeElement.dataset.opsFocus!=="price-basis"||host.querySelectorAll(".ops-status-facts").length!==3)return false;tap("返回费用与变化");if(document.activeElement.dataset.opsFocus!=="cost-delta_calls")return false;tap("用量路径");tap("按供应线路");tap("__proto__ → m");return host.scrollWidth<=w && grid===(w===320?"block":"grid")});document.querySelector("output").textContent=ok?"layout-pass":"layout-fail";'+
      '</script>');
    const result = spawnSync(process.env.OPS_BROWSER,['--headless','--disable-gpu','--no-first-run','--user-data-dir='+path.join(dir,'profile'),'--dump-dom',pathToFileURL(file).href],{encoding:'utf8',timeout:30000,maxBuffer:3000000});
    assert.equal(result.status,0,result.error?.message || result.stderr);assert.ok(result.stdout.includes('<output id="result">layout-pass</output>'), "browser layout failed");
    console.log('Real browser passed: 320px/900px single path rows, visible metrics, cost-to-price focus, paired status groups and focus return without overflow.');
  } finally { fs.rmSync(dir,{recursive:true,force:true,maxRetries:4}); }
}
