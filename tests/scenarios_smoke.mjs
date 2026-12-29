/* node tests/scenarios_smoke.mjs; optionally set OPS_BROWSER to a Chromium binary. */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import vm from 'node:vm';
import { spawnSync } from 'node:child_process';
import { pathToFileURL } from 'node:url';

const read = name => fs.readFileSync(new URL('../views/usage/' + name, import.meta.url), 'utf8');
const code = read('scenarios.js');
const doc = { createElement: name => new Element(name) };
class Element {
  constructor(tag) { Object.assign(this, { tag, ownerDocument: doc, children: [], text: '', attrs: new Map(), events: new Map(), style: {} }); }
  appendChild(child) { this.children.push(child); }
  get textContent() { return this.text + this.children.map(child => child.textContent).join(' '); }
  set textContent(value) { this.text = String(value); this.children = []; }
  set innerHTML(_) { assert.fail('Archived strings must never be parsed as HTML'); }
  setAttribute(name, value) { this.attrs.set(name, value); }
  addEventListener(name, event) { this.events.set(name, event); }
  all(tag) { return [...(this.tag === tag ? [this] : []), ...this.children.flatMap(child => child.all(tag))]; }
}
const blocked = () => assert.fail('Scenario code must not request or persist');
const window = { fetch: blocked, localStorage: { setItem: blocked }, AstrBotPluginPage: { apiGet: blocked, apiPost: blocked } };
vm.runInNewContext(code, { window, fetch: blocked, localStorage: window.localStorage });
const { render } = window.UsageScenarios;
const host = new Element('section');
const change = (control, value) => { control.value = value; control.events.get('change')(); };
const when = '2026-01-10T12:00:00Z';
const injected = '<img onerror=bad()>';
const price = { source: 'manual', scope: 'provider_model', input: 2, cache_read: 1, output: 4 };
const stats = (met, missed, unknown, duration) => ({ calls: met + missed + unknown, target_met_calls: met,
  target_missed_calls: missed, target_unknown_calls: unknown, duration_calls: duration, p50_duration_ms: 1200 });
const a = { provider: 'base', model: injected, price, current: stats(22, 8, 3, 26), previous: stats(18, 2, 1, 20) };
const b = { provider: 'alternate', model: 'v2', price: { ...price, source: 'models.dev', scope: 'model', input: 4, cache_read: 2, output: 8 },
  current: stats(30, 10, 0, 35), previous: stats(18, 1, 800, 19) };
const knownA = { created_at: when, status: 'error', duration_ms: 200, input_other: 700_000, input_cached: 200_000, output: 100_000, id: 'private-id' };
const knownB = { created_at: when, status: 'completed', duration_ms: 100, input_other: 300_000, input_cached: 300_000, output: 100_000 };
const incomplete = { created_at: when, duration_ms: 10001, input_other: 100_000, input_cached: 20, output: null, body: 'private-body' };
const paths = [{ provider: a.provider, model: a.model, samples: [knownA, incomplete] },
  { provider: b.provider, model: b.model, samples: [knownB, { ...knownB, created_at:'2026-01-11T00:00:00Z' }] }];
const usage = { available: true, window: { timezone: 'UTC', previous_start: '2026-01-09', start: '2026-01-10', end: '2026-01-11' },
  route_policy: { duration_threshold_ms: 10000 }, paths, routes: [a, b, { ...a, provider:'no-cache-rate', price:{ ...price, cache_read:null } }], omitted_paths: 2 };

render(host, usage);
const [pricing, anomaly] = host.all('details');
assert.equal(pricing.open, undefined);
assert.equal(anomaly.open, undefined);
assert.match(host.textContent, /无法判断 Fallback/);
assert.match(pricing.textContent, /不是账单.*不会改变真实路由/);
assert.ok(pricing.textContent.includes('纳入 2 / 3 条归档样本'));
assert.match(pricing.textContent, /全局最多 30 条，可能截断.*另有 2 条路径未列出/);
assert.match(pricing.textContent, /未缓存输入 1,000,000 Token.*缓存读取 500,000 Token.*输出 200,000 Token/);
assert.ok(pricing.textContent.includes('全部按 A $3.30'));
assert.ok(pricing.textContent.includes('A 50% / B 50% $4.95'));
assert.match(pricing.textContent, /通用价/);
assert.match(pricing.textContent, /onerror=bad/);
assert.equal(host.all('img').length, 0);
assert.doesNotMatch(host.textContent, /private-id|private-body/);
assert.equal(pricing.all('label').length, 3);
for (const label of pricing.all('label')) assert.equal(label.children.length, 1);
const [first, second] = pricing.all('select');
assert.equal(first.all('option').length, 2);
const [share] = pricing.all('input');
change(share, '25');
assert.ok(pricing.textContent.includes('A 75% / B 25% $4.125'));
assert.ok(pricing.textContent.includes('模拟减基准 +$0.825'));
change(share, '0');
assert.ok(pricing.textContent.includes('A 100% / B 0% $3.30'));
change(share, '100');
assert.ok(pricing.textContent.includes('A 0% / B 100% $6.60'));
for (const invalid of ['', '101', '1.5', '-1']) {
  change(share, invalid);
  assert.match(pricing.textContent, /请输入 0 到 100/);
  assert.doesNotMatch(pricing.textContent, /模拟减基准/);
}
change(share, '50');
change(second, first.value);
assert.match(pricing.textContent, /请选择两条不同线路/);
assert.ok(pricing.all('div').some(node => node.attrs.get('role') === 'status' && node.attrs.get('aria-live') === 'polite'));

assert.match(anomaly.textContent, /前期和本期互不重叠，差异不是因果/);
assert.ok(anomaly.textContent.includes('本期 [2026-01-10, 2026-01-11)；前期 [2026-01-09, 2026-01-10)'));
assert.ok(anomaly.textContent.includes('本期异常 / 可判定 8 / 30 条可判定，未知 3 条'));
assert.ok(anomaly.textContent.includes('前期异常 / 可判定 2 / 20 条可判定，未知 1 条'));
assert.ok(anomaly.textContent.includes('百分点） +16.67'));
assert.match(anomaly.textContent, /可复核异常样本 2 条/);
assert.match(anomaly.textContent, /至少 5 条已知耗时的异常样本/);
assert.match(anomaly.textContent, /超过阈值 · 10,001 ms/);
change(anomaly.all('select')[0], '1');
assert.match(anomaly.textContent, /两期各至少需 20 条.*证据不足/);
assert.match(anomaly.textContent, /未知 800 条/);
assert.doesNotMatch(anomaly.textContent, /百分点/);

const extra = times => ({ provider: a.provider, model: a.model, samples: times.map(duration_ms => ({ ...incomplete, duration_ms })) });
render(host, { ...usage, paths:[...paths, extra([11000,12000]), extra([13000,14000])] });
assert.match(host.textContent, /本期归档异常样本耗时中位数 11,000 ms（6 条）.*前期线路已知耗时中位数 1,200 ms（20 条）.*不是同等人群/);
render(host, { ...usage, routes:[a, { ...b, price:{...price, input:null} }] });
assert.match(host.textContent, /少于两条已报价.*缺费率不当作免费/);
render(host, { ...usage, window: { ...usage.window, previous_start: '2026-01-10' } });
assert.match(host.textContent, /缺少相同口径的线路、阈值或不重叠 UTC 时窗/);
assert.doesNotMatch(host.textContent, /百分点/);
render(host, { ...usage, paths: [] });
assert.match(host.textContent, /没有可用于重估的完整分项负载/);
render(host, { ...usage, paths: [{ ...paths[0], samples:[{ ...knownA, input_other:0, input_cached:0, output:0 }] }] });
assert.ok(host.textContent.includes('纳入 1 / 1 条归档样本'));
assert.ok(host.textContent.includes('全部按 A $0.00'));
render(host, { available:false, reason:'row_limit' });
assert.match(host.textContent, /记录超过分析上限，请缩短时窗/);
assert.equal(host.all('select').length, 0);
console.log('Scenario smoke passed: fixed workload repricing, no writes, eligible quotes, sample cutoffs, disjoint baseline, unsafe labels.');

if (process.env.OPS_BROWSER) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'scenarios-browser-'));
  try {
    const file = path.join(dir, 'test.html');
    const safeData = JSON.stringify(usage).replaceAll('<', '\\u003c');
    fs.writeFileSync(file, '<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width, initial-scale=1"><style>' +
      read('style.css') + read('operations.css') + '</style><main id="host"></main><output id="result"></output><script>' + code +
      '</script><script>const host=document.querySelector("main");UsageScenarios.render(host,' + safeData + ');' +
      'const all=[...host.querySelectorAll("details")];all.forEach(d=>d.open=true);' +
      'const good=["light","dark"].every(t=>{document.documentElement.dataset.theme=t;return [296,720].every(w=>{host.style.width=w+"px";return host.scrollWidth<=w&&Array.from(host.querySelectorAll("select,input")).every(e=>e.getBoundingClientRect().right<=host.getBoundingClientRect().right)})});' +
      'document.querySelector("output").textContent=good?"scenario-layout-pass":"scenario-layout-fail";</script>');
    const result = spawnSync(process.env.OPS_BROWSER, ['--headless','--disable-gpu','--no-first-run','--disable-background-networking', '--user-data-dir=' + path.join(dir,'profile'), '--dump-dom', pathToFileURL(file).href], { encoding:'utf8', timeout:30000, maxBuffer:3000000 });
    assert.equal(result.status, 0, result.error?.message || result.stderr);
    assert.ok(result.stdout.includes('<output id="result">scenario-layout-pass</output>'), 'scenario layout failed');
    console.log('Chromium scenarios layout passed: 296px and 720px containers in light and dark themes.');
  } finally { fs.rmSync(dir, { recursive:true, force:true, maxRetries:4 }); }
}
