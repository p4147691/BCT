importScripts("local-token.js");

const DEFAULT_ROUTES = ["f95zone.to"];
const PROTECTED = [
  "chatgpt.com","openai.com","auth.openai.com","accounts.google.com","google.com",
  "proton.me","protonvpn.com","account.protonvpn.com","localhost","127.0.0.1"
];
const PROXY_RESULT = "SOCKS5 127.0.0.1:25344; DIRECT";
const HELPER = "http://127.0.0.1:25346";
const JOB_TTL_MS = 15 * 60 * 1000;
const RELOAD_GUARD_MS = 15000;

function normalizeHost(host) {
  return String(host || "").trim().toLowerCase().replace(/^\.+|\.+$/g, "");
}
function hostMatches(host, domain) {
  host = normalizeHost(host); domain = normalizeHost(domain);
  return host === domain || host.endsWith("." + domain);
}
function isProtected(host) {
  return PROTECTED.some((domain) => hostMatches(host, domain));
}
async function getRoutes() {
  const data = await chrome.storage.local.get("routedDomains");
  const routes = Array.isArray(data.routedDomains) ? data.routedDomains : DEFAULT_ROUTES;
  return [...new Set(routes.map(normalizeHost).filter(Boolean))];
}
const DIRECT_MS = 5 * 60 * 1000;
async function temporaryUntil() {
  const {f95DirectUntil} = await chrome.storage.session.get("f95DirectUntil");
  const remaining = f95DirectUntil - Date.now();
  return Number.isSafeInteger(f95DirectUntil) && remaining > 0 && remaining <= DIRECT_MS ? f95DirectUntil : 0;
}
function buildPac(routes,until=0) {
  const encoded = JSON.stringify(routes);
  return "function FindProxyForURL(url, host) {" +
    " host=String(host||'').toLowerCase(); var routes=" + encoded + ";" +
    " if (isPlainHostName(host)||host==='localhost'||host==='127.0.0.1') return 'DIRECT';" +
    // The deadline is enforced on each resolution even with the MV3 worker asleep.
    (until ? " if ((host==='f95zone.to'||dnsDomainIs(host,'.f95zone.to'))" +
      " && Date.now()<" + until + " && Date.now()>=" + (until-DIRECT_MS) + ") return 'DIRECT';" : "") +
    " for(var i=0;i<routes.length;i++){var d=routes[i];if(host===d||dnsDomainIs(host,'.'+d)) return '" + PROXY_RESULT + "';}" +
    " return 'DIRECT';}";
}
async function helper(path, options={}) {
  const headers = Object.assign({}, options.headers || {}, {"X-CAP-Token": LOCAL_HELPER_TOKEN});
  if (options.body && !headers["Content-Type"]) headers["Content-Type"] = "application/json";
  const r = await fetch(HELPER + path, Object.assign({}, options, {headers}));
  let body = {};
  try { body = await r.json(); } catch (_) {}
  if (!r.ok) throw new Error(body.detail || body.error || ("HELPER_HTTP_" + r.status));
  return body;
}
async function helperStatus() {
  try { return await helper("/status"); }
  catch (e) { return {ok:false,state:"offline",detail:String(e)}; }
}
async function updateBadge() {
  try {
    const results = await Promise.all([chrome.proxy.settings.get({incognito:false}), helperStatus()]);
    const proxy = results[0], h = results[1];
    const controlled = proxy.levelOfControl === "controlled_by_this_extension";
    const good = controlled && h.ok && h.proxy_alive;
    await chrome.action.setBadgeText({text:good ? "A" : "!"});
    await chrome.action.setTitle({title: good ? "Chrome Auto Proxy: active" : "Chrome Auto Proxy: attention needed"});
  } catch (_) {}
}
async function applyProxy() {
  const routes = await getRoutes();
  const data = buildPac(routes,await temporaryUntil());
  await chrome.proxy.settings.set({value:{mode:"pac_script",pacScript:{data}},scope:"regular"});
  await updateBadge();
  return data;
}
async function setTemporaryDirect(enable) {
  const control = await chrome.proxy.settings.get({incognito:false});
  if (control.levelOfControl !== "controlled_by_this_extension") return {ok:false};
  const until = enable ? Date.now()+DIRECT_MS : 0;
  await chrome.storage.session.set({f95DirectUntil:until});
  try {
    const data = await applyProxy();
    const actual = await chrome.proxy.settings.get({incognito:false});
    if (actual.levelOfControl !== "controlled_by_this_extension" || actual.value?.pacScript?.data !== data) {
      throw new Error("PROXY_SETTING_NOT_CONFIRMED");
    }
    return {ok:true,until};
  } catch (e) {
    await chrome.storage.session.remove("f95DirectUntil");
    await applyProxy();
    throw e;
  }
}
async function getJob() {
  const data = await chrome.storage.local.get("protonJob");
  return data.protonJob || null;
}
async function setJob(patch) {
  const old = await getJob() || {};
  const next = Object.assign({}, old, patch, {updatedAt:Date.now()});
  await chrome.storage.local.set({protonJob:next});
  return next;
}
const PROTON_ORIGIN = "https://account.protonvpn.com";
const FREE_ID = /^[A-Z]{2}-FREE#[1-9]\d*$/;
function fresh(job) {
  return !!job?.active && Date.now() - job.startedAt < JOB_TTL_MS;
}
async function currentServer() {
  const live = await helperStatus();
  if (live.state === "needs_config" && !live.proxy_alive) return "";
  const id = String(live.config?.server || "").trim().toUpperCase();
  return FREE_ID.test(id) ? id : null;
}
async function stopSelection(detail) {
  return setJob({active:false,state:"stopped",detail});
}

// Serialize button, content-script and download events across asynchronous storage calls.
let pending = Promise.resolve();
function enqueue(fn) {
  const next = pending.then(fn);
  pending = next.catch(()=>{});
  return next;
}
async function startProtonJob() {
  const old = await getJob();
  if (fresh(old)) {
    if (old.state === "importing") return old;
    const existing = await chrome.tabs.get(old.tabId).catch(()=>null);
    if (existing?.url?.startsWith(PROTON_ORIGIN + "/") || existing?.pendingUrl?.startsWith(PROTON_ORIGIN + "/")) {
      await chrome.tabs.update(old.tabId,{active:true});
      return old;
    }
  }
  const current = await currentServer();
  const startedAt = Date.now();
  const job = {active:true,state:"opening",detail:"Proton 계정 페이지 여는 중",startedAt,
    updatedAt:startedAt,current,label:"BCT-"+startedAt.toString(36)};
  if (current === null) {
    Object.assign(job,{active:false,state:"stopped",detail:"현재 서버를 확인할 수 없어 기존 설정을 유지했습니다."});
  } else {
    const tab = await chrome.tabs.create({url:PROTON_ORIGIN + "/downloads",active:true});
    job.tabId = tab.id;
  }
  await chrome.storage.local.set({protonJob:job});
  return job;
}

async function handleProton(msg, sender) {
  const job = await getJob();
  if (!fresh(job) || !job.label || job.tabId !== sender.tab?.id ||
      sender.origin !== PROTON_ORIGIN || sender.frameId !== 0) return {active:false};
  if (msg.type === "getProtonJob") return {active:true,job};
  if (job.startedAt !== msg.startedAt || job.state === "importing") return {active:false};
  if (msg.state === "stopped") return stopSelection(msg.detail);
  if (msg.state === "creating") {
    if (job.target) return {active:false};
    if (!FREE_ID.test(msg.target) || msg.target === job.current ||
        !Number.isFinite(msg.load) || msg.load < 0 || msg.load > 100 ||
        await currentServer() !== job.current) {
      return stopSelection("서버 정보를 다시 확인해 주세요. 기존 설정을 유지했습니다.");
    }
    return setJob({state:"creating",target:msg.target,load:msg.load,detail:msg.detail});
  }
  if (msg.state === "downloading" && job.state === "creating" && job.target) {
    return setJob({state:"downloading",detail:msg.detail});
  }
  if (!job.target && ["login_required","configuring"].includes(msg.state)) {
    return setJob({state:msg.state,detail:msg.detail});
  }
  return {active:false};
}

async function learnRoute(host) {
  host = normalizeHost(host);
  if (!host || isProtected(host)) return false;
  const routes = await getRoutes();
  if (routes.some((domain) => hostMatches(host, domain) || hostMatches(domain, host))) return false;
  routes.push(host);
  await chrome.storage.local.set({routedDomains:routes});
  await applyProxy();
  return true;
}
async function canReload(host) {
  const now = Date.now();
  const data = await chrome.storage.session.get("reloadGuards");
  const guards = data.reloadGuards || {};
  const last = Number(guards[host] || 0);
  if (now - last < RELOAD_GUARD_MS) return false;
  guards[host] = now;
  await chrome.storage.session.set({reloadGuards:guards});
  return true;
}

chrome.runtime.onInstalled.addListener(() => { enqueue(applyProxy).catch(()=>{}); updateBadge().catch(()=>{}); });
chrome.runtime.onStartup.addListener(() => { enqueue(applyProxy).catch(()=>{}); updateBadge().catch(()=>{}); });
chrome.storage.onChanged.addListener((changes, area) => {
  if (area === "local" && changes.routedDomains) enqueue(applyProxy).catch(()=>{});
});

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  (async () => {
    if (msg && msg.type === "status") {
      const results = await Promise.all([
        helperStatus(), getRoutes(), getJob(), chrome.proxy.settings.get({incognito:false})
      ]);
      return {ok:true,loadSelection:true,until:await temporaryUntil(),helper:results[0],routes:results[1],job:results[2],proxyControl:results[3].levelOfControl};
    }
    if (msg?.type === "temporaryDirect" && sender.url === chrome.runtime.getURL("popup.html") &&
        typeof msg.enable === "boolean") {
      return enqueue(()=>setTemporaryDirect(msg.enable));
    }
    if (msg?.type === "startProtonDownload" && sender.url === chrome.runtime.getURL("popup.html")) {
      return enqueue(startProtonJob);
    }
    if (msg?.type === "getProtonJob" || msg?.type === "protonProgress") {
      return enqueue(()=>handleProton(msg,sender));
    }
    return {ok:false};
  })().then(sendResponse).catch((e)=>sendResponse({ok:false,error:String(e)}));
  return true;
});

// A popup loaded from updated files may still be talking to the old unpacked worker.
chrome.runtime.onInstalled.addListener(({reason})=>{
  if (reason !== "update") return;
  enqueue(async()=>{
    const {directClick} = await chrome.storage.local.get("directClick");
    if (directClick) {
      await chrome.storage.local.remove("directClick");
      const age = Date.now() - directClick;
      if (age >= 0 && age < 15000) return setTemporaryDirect(true);
    }
    const {loadSelectionClick} = await chrome.storage.local.get("loadSelectionClick");
    if (!loadSelectionClick) return;
    await chrome.storage.local.remove("loadSelectionClick");
    const age = Date.now() - loadSelectionClick;
    if (age >= 0 && age < 15000) await startProtonJob();
  }).catch(()=>{});
});

function matchesDownload(job,item) {
  if (!item || !job.target || !job.label || !/^BCT-[a-z0-9]+$/.test(job.label)) return false;
  if (!FREE_ID.test(job.target) || job.target === job.current) return false;
  const expected = job.label + "-" + job.target.replace("#","-");
  const file = String(item.filename || "").split(/[\\/]/).pop();
  return new RegExp("^" + expected + "(?: \\(\\d+\\))?\\.conf$", "i").test(file) &&
    [item.url,item.finalUrl,item.referrer].some(url=>{
      try { return new URL(url).origin === PROTON_ORIGIN; } catch { return false; }
    });
}
chrome.downloads.onChanged.addListener((delta) => {
  if (delta.state?.current !== "complete") return;
  enqueue(async () => {
    const job = await getJob();
    if (!fresh(job) || job.state !== "downloading") return;
    const [item] = await chrome.downloads.search({id:delta.id});
    if (!matchesDownload(job,item)) return;
    if (await currentServer() !== job.current) {
      return stopSelection("현재 연결이 달라져 새 설정을 적용하지 않았습니다.");
    }
    await setJob({state:"importing",detail:"다운로드한 Proton 설정을 적용하는 중"});
    try {
      await helper("/import",{method:"POST",body:JSON.stringify({path:item.filename})});
      await setJob({active:false,state:"ready",detail:"새 Proton 설정 적용 완료"});
      await updateBadge();
      if (job.tabId) chrome.tabs.remove(job.tabId).catch(()=>{});
    } catch (e) {
      await setJob({active:false,state:"error",detail:String(e)});
    }
  }).catch(()=>{});
});

chrome.webRequest.onHeadersReceived.addListener(
  (details) => {
    if (details.type !== "main_frame" || details.statusCode !== 451 || details.method !== "GET") return;
    (async () => {
      const host = normalizeHost(new URL(details.url).hostname);
      if (!host || isProtected(host)) return;
      await learnRoute(host);
      if (details.tabId >= 0 && await canReload(host)) await chrome.tabs.reload(details.tabId,{bypassCache:true});
    })().catch(()=>{});
  },
  {urls:["<all_urls>"],types:["main_frame"]},
  ["responseHeaders"]
);
chrome.proxy.onProxyError.addListener(()=>{ updateBadge().catch(()=>{}); });

enqueue(applyProxy).catch(()=>{});
updateBadge().catch(()=>{});
