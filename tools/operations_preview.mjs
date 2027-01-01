// Node 22+, Python, Edge (override with PYTHON and EDGE_EXE). No npm dependencies.
// node tools/operations_preview.mjs: launches an ephemeral read-only local server and profile.
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {mkdir,mkdtemp,rm,writeFile} from 'node:fs/promises';
import path from 'node:path';
import {tmpdir} from 'node:os';
import {fileURLToPath} from 'node:url';

const root=fileURLToPath(new URL('../',import.meta.url)), children=[];
const base=path.join(root,'.test-tmp','operations-preview');
await mkdir(base,{recursive:true});
const out=await mkdtemp(path.join(base,'run-')), profile=await mkdtemp(path.join(tmpdir(),'ops-preview-'));
const report={syntheticOnly:true,modes:[]};
function launch(exe,args,pattern) {
  const c=spawn(exe,args,{cwd:root,windowsHide:true,stdio:['ignore','pipe','pipe']});
  children.push({c,closed:new Promise(ok=>c.once('close',ok))});
  return new Promise((ok,fail)=>{
    let log=''; const timer=setTimeout(()=>fail(Error('Startup timeout: '+log)),20000);
    for(const stream of [c.stdout,c.stderr]) stream.on('data',s=>{
      log=(log+s).slice(-4000); const m=log.match(pattern); if(m){clearTimeout(timer);ok(m[1]);}
    });
    c.once('error',e=>{clearTimeout(timer);fail(e);});
    c.once('exit',code=>{clearTimeout(timer);fail(Error('Startup exit '+code+': '+log));});
  });
}
async function connect(url,observe=()=>{}) {
  const ws=new WebSocket(url),pending=new Map(); let seq=0;
  await new Promise((ok,fail)=>{ws.onopen=ok;ws.onerror=fail;});
  ws.onmessage=({data})=>{const m=JSON.parse(data); if(m.id) pending.get(m.id)?.(m); else observe(m);};
  return {close:()=>ws.close(), send(method,params={}){return new Promise((ok,fail)=>{
    const id=++seq, timer=setTimeout(()=>{pending.delete(id);fail(Error('CDP timeout: '+method));},10000);
    pending.set(id,m=>{clearTimeout(timer);pending.delete(id);m.error?fail(Error(m.error.message)):ok(m.result);});
    ws.send(JSON.stringify({id,method,params}));
  });}};
}
// Runs inside the actual page, not against a mocked DOM.
async function exercise(phase) {
  const q=s=>document.querySelector(s), all=s=>[...document.querySelectorAll(s)];
  const check=(v,s)=>{if(!v) throw Error(s);};
  async function until(fn,msg) {
    for(let i=0;i<200;i++){if(fn()) return; await new Promise(r=>setTimeout(r,25));} throw Error(msg);
  }
  function click(text,area='#ops-root') {
    const b=all(area+' button').find(e=>e.textContent.includes(text)&&e.getClientRects().length);
    check(b,'Missing button '+text); b.click();
  }
  const overflow=()=>check(document.documentElement.scrollWidth<=innerWidth+1,'Horizontal overflow');
  const go=route=>{
    const b=q(`[data-route="${route}"]`);check(b,"Missing route "+route);
    const group=q(`#tabs [data-section="${b.dataset.section}"]`);
    if(group.getAttribute("aria-pressed")!=="true") group.click();
    check(!b.hidden,"Not in selected group: "+route);
    if(b.getAttribute("aria-selected")!=="true") b.click();
    check(!q("#"+b.getAttribute("aria-controls")).hidden && b.getAttribute("aria-selected")==="true","Wrong selection: "+route);
    overflow();
  };
  const statsReady=()=>q("#dashboard")?.getAttribute("aria-busy")==="false" && q("#kpi-calls")?.textContent.match(/[0-9]/);
  const tasksReady=()=>q("#cost-results").getAttribute("aria-busy")==="false" && q(".cost-task");
  if(phase==="overview"){
    await until(()=>q("#tabs [aria-pressed=true]") && statsReady(),"Overview not populated");
    const resources=performance.getEntriesByType("resource").map(r=>new URL(r.name).pathname.split("/").pop());
    check(!resources.some(file=>["operations.js","scenarios.js","archive.js","changebook.js","diagnostics.js",
      "costs.js","operations.css","costs.css"].includes(file)),"Non-overview modules loaded on first paint");
    q("#tab-stats-btn").click();
    check(all("#tabs button").length===5 && all("#subtabs [role=tab]").length===19,"Navigation count");
    const range=q("#range");range.value="7";range.dispatchEvent(new Event("change"));
    await until(()=>statsReady() && all(".chart-bar").length===7,"Missing daily roll-up");
    check(q("#trend-total").textContent.startsWith("$") && q("#source-shares li"),"Missing fee projection");
    check(all("#budget-progress .limit").length===2 && all(".task-jump").length===3,"Missing budget or task data");
    q("[data-measure=tokens]").click();check(!q("#trend-total").textContent.startsWith("$"),"Token switch failed");
    q("#chart-density").click();check(all(".chart-bar").length>24,"Cannot inspect hours");
    q("#chart-density").click();q("[data-measure=estimated_cost]").click();
    const total=q("#trend-total").textContent, bar=all(".chart-bar")[2];
    bar.dispatchEvent(new KeyboardEvent("keydown",{key:"Enter",bubbles:true}));
    await until(()=>statsReady() && !q("#tab-events").hidden && q(".event-link"),"Time drill failed");
    q("#bucket-back").click();await until(()=>statsReady() && q("#trend-total").textContent===total,"Did not restore applied filters");
    check(q("#range").value==="7" && q("#tab-stats").hidden===false,"Lost range");
    q("#tab-stats-btn").focus();window.scrollTo(0,0);overflow();return total;
  }
  if(phase==="jump"){
    const origin=q(".task-jump"), short=origin.querySelector("small").textContent.slice(1); origin.click();
    await until(()=>tasksReady() && q(".cost-receipt .cost-call"),"High-cost task receipt missing");
    check(q(".cost-task[aria-current=true]")?.dataset.task.startsWith(short),"Wrong high-cost task");
    check(q("#cost-days").value==="7" && q("#cost-order").value==="cost","Lost high-cost scope");
    check(all(".cost-track").length===2,"Missing cost / usage comparison");
    overflow();return short;
  }
  if(phase==="ledger"){
    const origin=q(".task-jump");q(".cost-overview-back").click();
    check(document.activeElement===origin && !q("#tab-stats").hidden,"Lost overview focus");
    go("events");await until(()=>q(".event-link"),"No retained calls");
    const btn=q(".event-link"), pos=q("#page-note").textContent; btn.click();
    check(!q("#event-receipt").hidden && q("#receipt-data").children.length===16,"Incomplete receipt");
    q("#receipt-back").click();check(document.activeElement===btn && q("#page-note").textContent===pos,"Lost row");
    q("#filter-toggle").click();q("#filter-result").value="failed";q("#filter-result").dispatchEvent(new Event("change"));
    await until(()=>statsReady() && q("#event-totals").textContent.includes("估算"),"Missing filtered totals");
    check(all("#events-body .failed").length>0 && !q("#events-body .success"),"Filter leakage");
    window.scrollTo(0,0);overflow();return q("#event-totals").innerText;
  }
  if(phase==="prices"){
    q("#clear-filters").click(); await until(statsReady,"Clear filters failed");q("#filter-toggle").click();
    go("prices"); overflow();return q("#price-summary").innerText;
  }
  if(phase==="ranking"){
    go("analysis");q("#sort-estimated_cost").click();
    check(q("#th-estimated_cost").getAttribute("aria-sort")==="descending","No cost sort");
    check(q("#tbody td:last-child").innerText.includes("$"),"Price missing on rank");overflow();return q("#table-note").innerText;
  }
  if(phase==="logs"){
    go("log");await until(()=>q(".log-entry .is-unsuccessful"),"Failed log not rendered");
    q(".log-entry summary").click();overflow();return q("#log-status").textContent;
  }
  if(phase==="navigate") {
    const tabs=["analysis","models","providers","events","prices","log","tasks","manage","operations"];
    for(const route of tabs){go(route);check(all("[role=tabpanel]").filter(p=>!p.hidden).length===1,"Multiple panes");}
    await until(()=>q('.ops-evidence summary'),'No runtime evidence');
    q('.ops-evidence summary').click(); check(q('.ops-evidence details[open]').innerText.includes('合成样本'),'No sample evidence'); overflow();return tabs;
  }
  if(phase.startsWith("cost-")) {
    const section=phase.slice(5), body=q("#cost-results");
    const ready=()=>body.getAttribute("aria-busy")==="false" && body.querySelector("h3");
    if (section==="detail") {
      const first=body.querySelector(".cost-task"); check(first, "missing task rows"); first.click();
    } else go(section);
    await until(ready,"Cost view missing: "+section+" "+q("#cost-status").textContent);
    const expected={tasks:"个任务",detail:"调用明细",anomalies:"失败与取消",cache:"读取节省",routes:"单次均费",budget:"保存预算",balance:"28.60 CNY"};
    check(body.innerText.includes(expected[section]),"Wrong content: "+section);
    if(section==="tasks"){
      const sort=body.querySelector("select");sort.value="cost";sort.dispatchEvent(new Event("change"));
      await until(ready,"Task order");check(body.querySelector("select").value==="cost","Lost order");
      click("下一页","#cost-results");await until(ready,"Task next page");
      check(body.querySelector(".cost-pager").innerText.includes("2 /"),"Wrong page");
      click("上一页","#cost-results");await until(ready,"Task previous page");
      const restore=body.querySelector("select");restore.value="recent";restore.dispatchEvent(new Event("change"));
      await until(ready,"Restore recent order");
    }
    if(section==="detail"){
      check(all(".cost-track").length===2 && all(".cost-call").length===3, "Incomplete task breakdown");
      if(q(".cost-task-back").getClientRects().length){
        q(".cost-task-back").click();check(document.activeElement===q(".cost-task[aria-current=true]"),"Mobile task focus lost");
        document.activeElement.click();await until(ready,"Mobile task reopen");
      }
    }
    if(section==="anomalies") check(body.innerText.includes("1,650") && body.innerText.includes("中止"),"Isolated upstream missing");
    if(section==="cache"){
      const net=all("#cost-results tbody tr").map(r=>r.cells[6].textContent);
      check(net.some(v=>v.startsWith("$")) && net.includes("—"),"Expected known and unreported cache writes");
    }
    if(section==="routes"){
      const select=body.querySelector("select"); check(select.options.length>=2,"Missing route groups");
      select.selectedIndex=1; select.dispatchEvent(new Event("change")); await until(ready,"Switch route");
      check(body.querySelector("select").selectedIndex===1,"Selection dropped");
    }
    if(section==="budget") check(body.querySelector("button[type=submit]").disabled,"Preview must be read-only");
    if(section==="balance") check(!body.querySelector("button:not(:disabled)"),"Preview allows balance query");
    overflow();return body.innerText.slice(0,100);
  }
  if(phase==='reconcile') {
    const report=q('#reconcile-report'), period=q('#reconcile-period'), date=q('#reconcile-date');
    const change=(field,value)=>{field.value=value;field.dispatchEvent(new Event('change'));};
    go("reconcile");
    await until(()=>report.innerText.includes('多 3,190 Token'),'Home total missing');
    check(report.innerText.includes('120 Token')&&report.innerText.includes('实际消耗未知'),'Missing aborted or unknown usage');
    change(period,'analysis');
    await until(()=>report.innerText.includes('11,550 Token'),'Analysis window mismatch');
    change(period,'date');check(!report.textContent && date.getClientRects().length,'Stale report after period change');
    change(date,'2025-02-07');
    await until(()=>q('#reconcile-status').innerText.includes('2025-02-07'),'Wrong date');
    change(period,'yesterday');
    await until(()=>report.innerText.includes('多 3,190 Token'),'Yesterday missing');
    check(q('#reconcile-status').innerText.includes('合成示例'),'Preview not labeled');
    overflow();return {height:Math.ceil(q('#ops-reconcile').getBoundingClientRect().bottom+scrollY+12),text:report.innerText.slice(0,120)};
  }
  if(phase==='flow') {
    click('用量路径');
    const first=all('.ops-body button').find(b=>b.getClientRects().length && b.textContent.includes('sample-east') && b.textContent.includes('demo-small'));
    check(first,'Missing accessible joint-path row');
    const box=first.getBoundingClientRect(), rowTop=Math.round(box.top+scrollY), rowBottom=Math.round(box.bottom+scrollY);
    if(innerWidth<=390) check(rowBottom<=innerHeight,'First complete path below the first screen: '+rowBottom);
    overflow();return {rowTop,rowBottom};
  }
  if(phase==='drill') {
    click('费用与变化');check(q('.ops-body table caption'),'Missing period comparison');
    click('追查调用变化');click('sample-east','.ops-body');check(q('.ops-body').innerText.includes('路径'),'Missing path');
    click('此线路');check(q('.ops-body').innerText.includes('当前单价')&&q('.ops-body').innerText.includes('sample-east'),'Missing matched route');
    check(q('.ops-cost-context') && q('[data-ops-focus="price-basis"]'),'Cost drill lost its context or price evidence');overflow();return q('.ops-body').innerText.slice(0,220);
  }
  click('返回上一级');check(q('.ops-body h4').textContent.includes('路径'),'Back failed');
  go("scenarios");check(q("#ops-scenarios").innerText.includes("分流"),"Routing simulator missing");overflow();
  go("archive");await until(()=>q("#ops-archive").innerText.includes("暂无档案"),"Daily archive not reachable");overflow();
  go('changebook');await until(()=>q('#ops-changebook').innerText.includes('演示线路调整'),'Missing read-only marker');
  go('diagnostics');click('查看题库','#ops-diagnostics');
  await until(()=>q('#ops-diagnostics').innerText.includes('无可用模型线路'),'No diagnostic status');
  const cb=q('#ops-diagnostics input[type=checkbox]'), label=cb.closest('label'), text=[...label.childNodes].find(n=>n!==cb && n.textContent.trim());
  check(text,'Missing attached-data label');const r=document.createRange();r.selectNodeContents(text);
  const tr=r.getClientRects()[0], cr=cb.getBoundingClientRect();check(tr && tr.top<cr.bottom && cr.top<tr.bottom,'Detached consent checkbox label');
  click('预览发送内容','#ops-diagnostics');await until(()=>q('#ops-diagnostics').innerText.includes('不会发送'),'No local preview');
  check(!all('#ops-diagnostics button').some(b=>b.textContent.includes('确认发送')),'Unexpected model execution button');overflow();return 'Read-only marker and local prompt.';
}
let browser;
try {
  const url=await launch(process.env.PYTHON||'python',['tools/preview_server.py','--port','0'],/(http:\/\/127\.0\.0\.1:\d+)\s/);
  assert.equal((await (await fetch(url+'/_preview_info')).json()).synthetic_only,true);
  const endpoint=await launch(process.env.EDGE_EXE||'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',['--headless=new','--disable-gpu','--no-first-run','--no-default-browser-check','--disable-background-networking','--disable-component-update','--remote-debugging-port=0','--remote-debugging-address=127.0.0.1','--user-data-dir='+profile,'about:blank'],/DevTools listening on (ws:\/\/[^\s]+)\s/);
  browser=await connect(endpoint);report.browser=(await browser.send('Browser.getVersion')).product;
  for(const [name,width,height] of [['desktop',1440,1000],['mobile',390,844],['desktop-dark',1440,900],['mobile-dark',390,844],['tablet',820,1080],['compact-dark',360,800]]) {
    const mode={name,width,height,requests:[],errors:[],images:[]};report.modes.push(mode);
    const target=await (await fetch('http://127.0.0.1:'+new URL(endpoint).port+'/json/new?about:blank',{method:'PUT'})).json();
    const c=await connect(target.webSocketDebuggerUrl,({method,params:p})=>{
      if(method==='Runtime.exceptionThrown') mode.errors.push(p.exceptionDetails.text);
      if(method==='Network.requestWillBeSent'){const r=p.request,u=new URL(r.url);
        if(u.origin!==url && !u.href.startsWith('data:image/')) mode.errors.push('Unexpected resource: '+u.protocol+' '+u.origin);
        if(u.pathname.startsWith('/_api/')) mode.requests.push([r.method,u.pathname,r.postData?JSON.parse(r.postData).action:null]);}
      if(method==='Network.responseReceived'&&p.response.status>=400&&!p.response.url.endsWith('/favicon.ico')) mode.errors.push(p.response.status+': '+p.response.url);
    });
    try {
      for(const domain of ['Page','Runtime','Network']) await c.send(domain+'.enable');
      await c.send('Emulation.setDeviceMetricsOverride',{width,height,deviceScaleFactor:1,mobile:width<=390});
      await c.send('Page.navigate',{url:name.endsWith('-dark') ? url+'/?dark=1' : url});
      for(const phase of ['overview','jump','ledger','prices','ranking','logs','navigate','flow','drill','auxiliary','reconcile','cost-tasks','cost-detail','cost-anomalies','cost-cache','cost-routes','cost-budget','cost-balance']) {
        const r=await c.send('Runtime.evaluate',{expression:'('+exercise+')('+JSON.stringify(phase)+')',awaitPromise:true,returnByValue:true});
        if(r.exceptionDetails) throw Error(r.exceptionDetails.exception?.description||r.exceptionDetails.text);mode[phase]=r.result.value;
        if(['overview','jump','ledger','prices','navigate'].includes(phase)) assert.equal(mode.requests.filter(([m])=>m!=='GET').length,0);
        const {cssContentSize}=await c.send('Page.getLayoutMetrics');
        const shotHeight=phase==='reconcile'?mode[phase].height:Math.ceil(cssContentSize.height);
        const shot=await c.send('Page.captureScreenshot',{format:'png',captureBeyondViewport:true,clip:{x:0,y:0,width,height:shotHeight,scale:1}});
        const file=name+'-'+phase+'.png';await writeFile(path.join(out,file),Buffer.from(shot.data,'base64'));mode.images.push(file);
      }
      assert.deepEqual(mode.requests.filter(([m])=>m!=='GET'),[['POST','/_api/archive','list'],['POST','/_api/changebook','list'],['POST','/_api/diagnostics','status'],['POST','/_api/diagnostics','preview'],['POST','/_api/balance','snapshot']]);assert.deepEqual(mode.errors,[]);
      await c.send('Runtime.evaluate',{expression:'document.getElementById("tab-stats-btn").click()'});
    } finally {c.close(); await browser.send('Target.closeTarget',{targetId:target.id});}
  }
  for(const [route,action] of [['changebook','save_snapshot'],['diagnostics','run'],['price_sync',null],['reset',null]])
    assert.equal((await fetch(url+'/_api/'+route,{method:'POST',body:JSON.stringify({action})})).status,403);
  report.passed=true;
} catch(err){report.error=String(err.stack||err);process.exitCode=1;}
finally {
  if(browser){await browser.send('Browser.close').catch(()=>{});browser.close();}
  for(const {c,closed} of children.reverse()){if(c.exitCode===null)c.kill();await closed;}
  await rm(profile,{recursive:true,force:true,maxRetries:8,retryDelay:250});
  await writeFile(path.join(out,'report.json'),JSON.stringify(report,null,2));console.log(JSON.stringify({out,passed:!!report.passed,error:report.error}));
}
