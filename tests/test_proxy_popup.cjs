const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const vm = require("node:vm");
const {join} = require("node:path");
const dir = join(__dirname, "../modules/proxy/extension");
const html = readFileSync(join(dir, "popup.html"), "utf8");
const src = readFileSync(join(dir, "popup.js"), "utf8");

async function render(helper, job, controlled = true, ok = true) {
  const nodes = {};
  for (const [,id] of html.matchAll(/id="([^"]+)"/g)) {
    nodes[id] = {addEventListener(){}, appendChild(){}};
  }
  const document = { getElementById:id => nodes[id], createElement:() => ({}) };
  const proxyControl = controlled ? "controlled_by_this_extension" : "controlled_by_other_extensions";
  const chrome = {runtime:{sendMessage: async () => ({ok, helper, job, proxyControl, routes:["example.org"]})}};
  await vm.runInNewContext(src, {chrome,document,console:{error(){}}});
  return nodes;
}

(async () => {
  const live = {ok:true,proxy_alive:true,config:{server:"NL-FREE#79"}};
  const old = {state:"error",updatedAt:Date.now()-3600000,detail:"RuntimeError:PROXY_PROBE_FAILED:{'http': 403}"};
  const p = await render(live,old);
  assert.equal(p.state.className,"ok");
  assert.match(p.helper.textContent,/#79/);
  assert.match(p.job.textContent,/이전 설정 적용 실패.*HTTP 403/);
  assert.ok(p.jobTime.textContent);
  assert.doesNotMatch(p.job.textContent,/RuntimeError/);
  assert.match(p.jobHeading.textContent,/마지막/);
  assert.equal((await render({...live,proxy_alive:false},{state:"ready"})).state.className,"bad");
  assert.equal((await render(live,null,false)).state.className,"bad");
  assert.equal((await render({...live,ok:false},old)).state.className,"bad");
  assert.match((await render(live,null)).job.textContent,/없습니다/);
  assert.match((await render(live,{state:"ready"})).job.textContent,/완료/);
  const task = {active:true,startedAt:Date.now(),state:"importing"};
  assert.match((await render(live,task)).jobHeading.textContent,/진행 중/);
  assert.match((await render(live,{...task,startedAt:Date.now()-960000})).job.textContent,/만료/);
  assert.match((await render(live,old,true,false)).state.textContent,/실패/);
  console.log("popup: 9 scenarios passed");
})().catch(e => {console.error(e);process.exitCode=1});
