const $ = (id) => document.getElementById(id);
async function call(msg){ return await chrome.runtime.sendMessage(msg); }
function jobText(job){
  if(!job) return "현재 설정 사용 중";
  const map={
    opening:"Proton 페이지 여는 중",
    navigating:"설정 화면 찾는 중",
    login_required:"Proton 로그인 필요",
    configuring:"WireGuard 설정 입력 중",
    creating:"설정 생성 중",
    downloading:"설정 다운로드 중",
    importing:"다운로드 파일 적용 중",
    ready:"새 설정 적용 완료",
    error:"설정 적용 실패",
    manual_required:"자동 처리 확인 필요"
  };
  return (map[job.state]||job.state||"처리 중") + (job.detail ? " · "+job.detail : "");
}
const JOB_TTL_MS = 15 * 60 * 1000;

function showJob(job) {
  const now = Date.now();
  const time = Number(job?.updatedAt || job?.startedAt);
  const ongoing = job?.active && now - Number(job.startedAt) < JOB_TTL_MS;
  $("jobHeading").textContent = ongoing ? "Proton 설정 진행 중" : "마지막 Proton 설정 기록";
  $("jobTime").textContent = time > 0 && Number.isFinite(new Date(time).getTime())
    ? new Date(time).toLocaleString("ko-KR", {hour12:false}) : "";
  $("job").className = "";
  if (!job) {
    $("job").textContent = "아직 설정 기록이 없습니다.";
    return;
  }
  if (ongoing) {
    $("job").textContent = jobText(job);
    return;
  }
  if (job.state === "stopped") {
    $("job").textContent = job.detail;
    return;
  }
  if (job.state === "error") {
    const code = /['"]?http['"]?\s*:\s*([1-5]\d\d)\b/.exec(job.detail || "");
    const reason = code ? " (HTTP " + code[1] + ")" : "";
    $("job").textContent = "이전 설정 적용 실패" + reason + " · 현재 상태는 위에서 확인하세요.";
    return;
  }
  $("job").textContent = job.state === "ready" ?
    "설정 적용 완료" + (job.target ? " · " + job.target + " (선택 당시 " + job.load + "%)" : "") :
    job.active ? "설정 대기 시간 만료" : "설정 작업 종료";
}

function showConnection(s) {
  const helper = s.helper || {};
  const controlled = s.proxyControl === "controlled_by_this_extension";
  const good = controlled && helper.ok && helper.proxy_alive;
  $("state").textContent = good ? "● 자동 우회 활성" : "● 확인 필요";
  $("state").className = good ? "ok" : "bad";
  const server = helper.config?.server;
  $("helper").textContent = !controlled ? "이 확장이 Chrome 프록시를 제어하지 않습니다." :
    !helper.proxy_alive ? "로컬 프록시 연결을 확인할 수 없습니다." :
    !helper.ok ? "프록시 실행 중 · 연결 점검 필요" :
    server ? "Proton · " + server : "로컬 프록시 정상";
}

async function render(){
  const s=await call({type:"status"});
  if (!s?.ok) throw new Error("STATUS_UNAVAILABLE");
  showConnection(s);
  showJob(s.job);
  $("proton").disabled = false;
  const list=$("routes"); list.textContent="";
  for(const d of (s.routes||[])){
    const li=document.createElement("li");
    li.textContent=d;
    list.appendChild(li);
  }
}
$("proton").addEventListener("click",async()=>{
  $("proton").disabled = true;
  try {
    const status = await call({type:"status"});
    if (!status?.ok) throw new Error();
    if (!status.loadSelection) {
      await chrome.storage.local.set({loadSelectionClick:Date.now()});
      chrome.runtime.reload();
      return;
    }
    const job = await call({type:"startProtonDownload"});
    if (job?.active) return window.close();
    if (job?.state !== "stopped") throw new Error();
    showJob(job);
  } catch {
    $("job").textContent = "자동 받기를 시작하지 못했습니다.";
  }
  $("proton").disabled = false;
});
$("reset").addEventListener("click",async()=>{
  await chrome.storage.local.set({routedDomains:["f95zone.to"]});
  await render();
});
render().catch(e=>{
  $("state").textContent="상태 확인 실패";
  $("state").className="bad";
  console.error(e);
});
