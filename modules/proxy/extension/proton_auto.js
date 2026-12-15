(() => {
  const sleep = ms => new Promise(resolve=>setTimeout(resolve,ms));
  const visible = el => !!el?.getClientRects().length && getComputedStyle(el).visibility !== "hidden";
  const text = el => (el?.innerText || "").replace(/\s+/g," ").trim();
  const label = input => Array.from(input.labels || [],text).join(" ");
  const send = msg => chrome.runtime.sendMessage(msg);
  const button = (root,re) => [...root.querySelectorAll("button,a,[role=button]")].find(el=>
    visible(el) && !el.matches(":disabled,[aria-disabled=true]") && re.test(text(el)));

  function lowestLoad(rows,current) {
    let best = null;
    for (const row of rows) {
      if (!visible(row)) continue;
      const line = text(row);
      const match = /^([A-Z]{2}-FREE#[1-9]\d*)\s+(\d{1,3}(?:\.\d+)?)\s*%/i.exec(line);
      if (!match || /maintenance|offline|unavailable|점검|오프라인|사용 불가/i.test(line)) continue;
      const target = match[1].toUpperCase(), load = Number(match[2]);
      if (target === current || load > 100 || (best && best.load <= load)) continue;
      const create = button(row,/^(생성|Create)$/i);
      if (create) best = {target,load,create};
    }
    return best;
  }

  function downloadFor(job) {
    for (const card of document.querySelectorAll("details,[role=dialog]")) {
      const summary = card.querySelector("summary");
      const heading = text(summary || card).split(" ");
      if (!heading.includes(job.label)) continue;
      if (summary && !card.open) {
        if (visible(summary)) summary.click();
        return null;
      }
      if (!text(card).split(/[^a-z0-9#-]+/i).includes(job.target)) continue;
      return button(card,/^(다운로드|Download)$/i);
    }
    return null;
  }

  async function run() {
    let startedAt, emptyRounds = 0, stable = "", lastState = "";
    async function progress(state,detail,extra={}) {
      lastState = state;
      const result = await send({type:"protonProgress",startedAt,state,detail,...extra});
      return result?.active && result.state === state;
    }
    const stop = detail=>progress("stopped",detail);
    try {
      for (let round=0; round<160; round++) {
        if (round) await sleep(800);
        const gate = await send({type:"getProtonJob"});
        const job = gate?.job;
        if (!gate?.active || !job?.label || (startedAt && startedAt !== job.startedAt)) return;
        startedAt = job.startedAt;
        if (["downloading","importing"].includes(job.state)) return;
        if (job.target) {
          const download = downloadFor(job);
          if (!download) continue;
          if (await progress("downloading",job.target + " · " + job.load + "%")) download.click();
          return;
        }
        if (document.querySelector('input[type="password"]')) {
          if (lastState !== "login_required") await progress("login_required","로그인 후 자동으로 계속됩니다");
          continue;
        }
        const input = [...document.querySelectorAll('input[type="text"],input:not([type])')].find(i=>
          visible(i) && /기기|증명서|인증서|device|certificate/i.test(label(i)+" "+i.placeholder));
        if (!input) {
          const downloads = button(document,/^(다운로드|Downloads)$/i);
          if (location.pathname === "/" && downloads?.tagName === "A") downloads.click();
          continue;
        }
        if (lastState !== "configuring" && !(await progress("configuring","다른 무료 서버의 부하를 비교하는 중"))) return;
        if (input.value !== job.label) {
          Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"value").set.call(input,job.label);
          input.dispatchEvent(new Event("input",{bubbles:true}));
          input.dispatchEvent(new Event("change",{bubbles:true}));
          continue;
        }
        // The OpenVPN form below WireGuard has a second set of radios and Download rows.
        const radios = [...document.querySelectorAll('input[type="radio"]')];
        const win = radios.find(r=>/^Windows$/i.test(label(r)));
        const free = radios.find(r=>/^(무료 서버 구성|Free server configuration)/i.test(label(r)));
        const unchecked = [win,free].find(r=>r && !r.checked && !r.disabled);
        if (unchecked) { unchecked.click(); continue; }
        const pick = lowestLoad(document.querySelectorAll("tr,[role=row]"),job.current);
        if (!pick) {
          stable = "";
          if (++emptyRounds >= 10) return stop("부하를 확인할 수 있는 다른 무료 서버가 없어 기존 설정을 유지했습니다.");
          continue;
        }
        emptyRounds = 0;
        if (stable !== pick.target) { stable = pick.target; continue; }
        const {target,load} = pick;
        if (!(await progress("creating",target + " · " + load + "%",{target,load}))) return;
        if (!visible(pick.create) || input.value !== job.label) return stop("목록이 바뀌어 서버 선택을 중단했습니다.");
        pick.create.click();
      }
      return stop("Proton 설정을 확인하지 못했습니다. 기존 설정을 유지했습니다.");
    } catch {
      if (startedAt) await stop("자동 설정 중 오류가 발생했습니다.").catch(()=>{});
    }
  }

  return run();
})();
