const assert = require("node:assert/strict");
const vm = require("node:vm");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const dir = process.argv[2] || join(__dirname, "../modules/proxy/extension");
const read = file => readFileSync(join(dir,file),"utf8");
const origin = "https://account.protonvpn.com";
const popup = "chrome-extension://test/popup.html";
const sender = {origin,tab:{id:7},frameId:0};
const sink = {addListener(){}};
const handler = () => ({addListener(fn){this.emit=fn}});
const runtime = {onInstalled:handler(),onStartup:sink,onMessage:handler(),getURL:()=>popup};
const data = {}, imports = [], clicks = [];
let server = "NL-FREE#102", item, opened = 0, reloads = 0, created;
const local = {
  async get(k){return {[k]:data[k]}},
  async set(p){Object.assign(data,p)},
  async remove(k){delete data[k]}
};
let applied;
const chrome = {
  runtime, storage:{local,session:local,onChanged:sink},webRequest:{onHeadersReceived:sink},
  action:{async setBadgeText(){},async setTitle(){}},
  proxy:{settings:{async get(){return {levelOfControl:"controlled_by_this_extension",value:applied}},async set({value}){applied=value}},onProxyError:sink},
  tabs:{async create(){opened++;return {id:7}}, async get(){return {url:origin+"/downloads"}},async update(){},async remove(){}},
  downloads:{onChanged:handler(),async search(){return [item]}}
};
const bg = vm.createContext({chrome, URL, importScripts(){}, LOCAL_HELPER_TOKEN:"test",
  async fetch(url,options){
    if(url.endsWith("/import")) imports.push(JSON.parse(options.body).path);
    return {ok:true,json:async()=>({ok:true,proxy_alive:true,config:{server}})};
  }
});
vm.runInContext(read("background.js"),bg);
const drain = ()=>vm.runInContext("pending",bg);
const send = (msg,who=sender)=>new Promise(resolve=>runtime.onMessage.emit(msg,who,resolve));
const start = ()=>send({type:"startProtonDownload"},{url:popup});
const state = ()=>data.protonJob;
const complete = async filename=>{
  item={url:"blob:"+origin+"/fixture",filename};
  chrome.downloads.onChanged.emit({id:1,state:{current:"complete"}});
  await drain();
};

function element(innerText="",extra={}) {
  return {innerText,getClientRects:()=>[1],matches:()=>false,querySelectorAll:()=>[],...extra};
}
function row(line,enabled=true,hidden=false) {
  const action = line.split(" ").pop();
  const create = element(action,{matches:()=>!enabled,click(){clicks.push(line);created=state().label}});
  return element(line,{getClientRects:()=>hidden?[]:[1],querySelectorAll:()=>[create]});
}
async function runPage(rows) {
  class Input {
    get value(){return this.v}
    set value(v){this.v=v}
    dispatchEvent(){}
  }
  const input = Object.assign(new Input(),element(),{placeholder:"인증서 파일을 생성하려면 이름을 선택하세요"});
  const card = name=>element(name+" "+state().target+" 에 연결할 구성",{
    open:true,querySelector:()=>element(name+" Dec 16"),querySelectorAll:()=>[
      element("다운로드",{click(){clicks.push(name)}})
    ]
  });
  const document = {querySelector:()=>null,querySelectorAll(q){
    if(q.startsWith("input[type=\"text")) return [input];
    if(q.startsWith("tr")) return rows;
    if(q.startsWith("details")) return [card("old"),card(created)];
    return [];
  }};
  await vm.runInNewContext(read("proton_auto.js"),{
    chrome:{runtime:{sendMessage:send}},document,HTMLInputElement:Input,Event:class {},
    getComputedStyle:()=>({visibility:"visible"}),setTimeout:f=>f()
  });
}
async function popupClick(legacy,action="proton") {
  const nodes={};
  for (const [,id] of read("popup.html").matchAll(/id="([^"]+)"/g)) {
    nodes[id]={addEventListener(_,fn){this.click=fn},appendChild(){}};
  }
  await vm.runInNewContext(read("popup.js"),{
    setTimeout:()=>1,clearTimeout(){},
    chrome:{storage:{local},runtime:{sendMessage:async m=>legacy?{ok:true,proxyControl:"controlled_by_this_extension"}:send(m,{url:popup}),reload(){reloads++}}},
    document:{getElementById:id=>nodes[id],createElement:()=>({})},window:{close(){}}
  });
  await nodes[action].click();
  return nodes;
}
(async()=>{
  await popupClick(true);
  assert.equal(reloads,1);
  runtime.onInstalled.emit({reason:"update"});
  await drain();
  assert.equal(opened,1);
  assert.equal(data.loadSelectionClick,undefined);
  await start();
  assert.equal(opened,1);
  assert.equal((await send({type:"getProtonJob"},{...sender,tab:{id:8}})).active,false);
  const job=state();
  assert.equal(job.current,server);
  const rows=[
    row("NL-FREE#79 72% IPv6 생성"), row("NL-FREE#102 0% 생성"),
    row("NL-FREE#10 60% 생성"),row("US#40 1% Create"),row("US-FREE#5 생성"),
    row("US-FREE#8 5% Create",false),row("US-FREE#9 7% Create",true,true),
    row("CH-FREE#2 4% 다운로드"),row("JP-FREE#4 6% maintenance Create"),
    row("JP-FREE#6 101% Create"),row("MX-FREE#7 11% Create"),row("JP-FREE#33 11% 생성")
  ];
  await runPage(rows);
  assert.equal(state().state,"downloading");
  assert.equal(state().load,11);
  assert.equal(state().target,"MX-FREE#7");
  assert.deepEqual(clicks,["MX-FREE#7 11% Create",job.label]);
  await complete("other.conf");
  await complete(job.label+"-NL-FREE-102.conf");
  await complete("old-MX-FREE-7.conf");
  assert.equal(imports.length,0);
  const file="D:\\test\\"+job.label+"-MX-FREE-7 (1).conf";
  await complete(file);
  await complete(file);
  assert.deepEqual(imports,[file]);
  assert.equal(state().state,"ready");
  server="MX-FREE#7";
  await popupClick(false);
  await runPage(rows);
  assert.equal(state().target,"NL-FREE#102");
  server="NL-FREE#79";
  await complete(state().label+"-NL-FREE-102.conf");
  assert.equal(state().state,"stopped");
  assert.equal(imports.length,1);
  await start();
  await runPage([rows[0],rows[3],rows[4],rows[5]]);
  assert.equal(state().state,"stopped");
  assert.equal(state().target,undefined);
  server=null;
  assert.match((await popupClick(false)).job.textContent,/현재 서버/);
  assert.equal(opened,3);
  console.log("PASS: popup update, tab ownership, duplicate click, ranking, exclusions, download matching, server change, empty and unknown states");
  data.routedDomains = ["f95zone.to","other.example"];
  await popupClick(true,"direct");
  runtime.onInstalled.emit({reason:"update"});
  await drain();
  assert.equal(data.directClick,undefined);
  assert.equal(opened,3);
  const until=data.f95DirectUntil;
  assert.ok(until>Date.now() && until<=Date.now()+300000);
  const proxy="SOCKS5 127.0.0.1:25344; DIRECT";
  function resolveAt(host,now) {
    return vm.runInNewContext(applied.pacScript.data+"; FindProxyForURL('',host)",{
      host,Date:{now:()=>now},isPlainHostName:h=>!h.includes("."),dnsDomainIs:(h,d)=>h.endsWith(d)
    });
  }
  assert.equal(resolveAt("f95zone.to",until-300000),"DIRECT");
  assert.equal(resolveAt("WWW.F95ZONE.TO",until-1),"DIRECT");
  assert.equal(resolveAt("f95zone.to",until),proxy);
  assert.equal(resolveAt("f95zone.to",until-300001),proxy);
  assert.equal(resolveAt("other.example",until-1),proxy);
  assert.equal(resolveAt("unrelated.example",until-1),"DIRECT");
  assert.equal((await send({type:"temporaryDirect",enable:false})).ok,false);
  assert.equal(data.f95DirectUntil,until);
  await popupClick(false,"direct");
  assert.equal(resolveAt("f95zone.to",until-1),proxy);
  assert.deepEqual(data.routedDomains,["f95zone.to","other.example"]);
  await popupClick(false,"direct");
  assert.equal(resolveAt("f95zone.to",Date.now()),"DIRECT");
  await popupClick(false,"direct");
  console.log("PASS: user-click start, scope, deadline, early restore, learned routes unchanged");
  if(process.argv[3]){
    server="NL-FREE#102";
    const records=JSON.parse(readFileSync(process.argv[3],"utf8").replace(/^\uFEFF/,""));
    await start();
    await runPage(records.map(([line,enabled])=>row(line,enabled)));
    const expected=records.filter(([s,ok])=>ok&&!s.startsWith(server+" "))
      .map(([s])=>s.split(" ")).sort((a,b)=>parseFloat(a[1])-parseFloat(b[1]))[0];
    assert.equal(state().target,expected[0]);
    assert.equal(state().load,parseFloat(expected[1]));
    assert.equal(state().state,"downloading");
    console.log("PASS: snapshot",records.length,server,"=>",state().target,state().load+"%");
  }
})().catch(e=>{console.error(e);process.exitCode=1});
