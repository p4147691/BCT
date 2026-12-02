"""Check native app selection and the one-click solo wake in a disposable Chromium."""
import argparse
import json
import uuid
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1] / "modules/rcc/extension"
ORIGINAL = "Read the weekly report."
APP = "BCT Solo Plan Isolated"
APP_ID = "asdk_app_" + "b" * 32
WAKE = "Open the status.\nCompare totals."
HOME = """<main><h1>What can I help with?</h1><button>New chat</button></main>
<form><div data-virtualkeyboard="true" role="textbox" contenteditable="true"></div>
<button type="button" data-testid="send-button">Send</button></form>"""
SETUP = """
({key, origin, operation, original, app, id, kind}) => {
  const ed = getEditor(), main = document.querySelector('main'), send = document.querySelector('[data-testid="send-button"]');
  const path = 'app://' + id;
  const chip = (targetId, label) => {
    const tag = document.createElement('span');
    tag.contentEditable = 'false';
    tag.setAttribute('app-mention-path', 'app://' + targetId);
    tag.setAttribute('data-prompt-link-href', 'app://' + targetId);
    tag.setAttribute('app-mention-name', 'bct-solo-plan-isolated');
    tag.textContent = label;
    return tag;
  };
  const bubble = (key, message, targetId, label) => {
    const unit = document.createElement('article'), b = document.createElement('div');
    unit.setAttribute('data-content-search-unit-key',key);
    b.setAttribute('data-user-message-bubble','true');
    if (targetId) {
      const link=document.createElement('a'), span=document.createElement('span');
      link.setAttribute('href','/plugins/plugin_'+targetId);
      span.setAttribute('data-prompt-link-href','app://'+targetId);span.textContent=label;
      link.append(span);b.append(link, ' ');
    }
    b.append(document.createTextNode(message));unit.append(b);main.append(unit);return unit;
  };
  ed.append(...(kind==='plain' ? [] : [chip(id,app)]), document.createTextNode(' '+original));
  Object.assign(window,{activations:0, originalClicks:0, pickerClicks:0, verifiedId:null});
  send.onclick=()=>{
    if (!window.originalClicks++) {
      const initial = kind==='key-before-route' ? '/c/local-chatgpt%3A'+key : '/c/'+key;
      history.replaceState({},'',initial);ed.replaceChildren();
      const renderedId = kind==='plain' ? null : kind==='wrong-source-app' ? 'asdk_app_'+'a'.repeat(32) : id;
      const unit = bubble(origin,kind==='wrong-source-text' ? 'Another report' : original,renderedId,app);
      if (['late-key','expired-before-key','left-before-key','late-source-poll','wrong-room-poll','expired-source-poll'].includes(kind)) {
        unit.removeAttribute('data-content-search-unit-key');
        window.publishFirstTurnKey=()=>unit.setAttribute('data-content-search-unit-key',origin);
      }
      return;
    }
    ++window.activations;
    const selected=soloEditorApp(ed);window.verifiedId=selected?.id;
    bubble('22222222-2222-4222-8222-222222222222:0:user', 'Open the status.\\nCompare totals.',selected?.id,app);
    ed.replaceChildren();
  };
  ed.addEventListener('input',()=>{
    if (ed.textContent!=='@'+app || document.querySelector('.composer-home-top-menu')) return;
    const menu=document.createElement('div');menu.className='composer-home-top-menu';
    menu.setAttribute('data-mention-list-scroll-area','');
    const section=document.createElement('div');section.setAttribute('data-mention-section-items','');menu.append(section);
    for(let i=0;i<(kind==='ambiguous'?2:1);++i){
      const opt=document.createElement('button'), name=document.createElement('span');
      opt.type='button';opt.setAttribute('data-list-navigation-item','');opt.setAttribute('data-plugin-impression-id',id);
      name.textContent=app;opt.append(name,' description');section.append(opt);
      opt.onclick=()=>{++window.pickerClicks;ed.replaceChildren(chip(kind==='wrong-option'?'asdk_app_'+ 'a'.repeat(32):id,app),document.createTextNode(' '));menu.remove();ed.focus()};
    }
    document.body.append(menu);
  });
  if (kind==='removed-at-click') {
    const focus=ed.focus.bind(ed);
    ed.focus=()=>{focus();if(ed.textContent.includes('Open the status.')&&ed.dataset.armed)ed.querySelector('[app-mention-path]')?.remove();else if(ed.textContent.includes('Open the status.'))ed.dataset.armed='1'};
  }
  window.duplicateOriginal=()=>bubble('33333333-3333-4333-8333-333333333333:0:user',original,id,app);
  installFirstSubmitObserver();
}
"""


# Use the candidate background handler with a tab-scoped storage fake. Only
# browser identity and storage are supplied by the fixture. The trusted input,
# extraction, hashes, route binding and wake are produced by the RCC itself.
INTAKE_CASES = ("nested-intake", "copied-intake", "changed-intake", "duplicate-intake", "reloaded-intake")
INTAKE_SETUP = """
() => {
  const kv = new Map();
  window.stateRepository = {
    getSession: async key => ({[key]: kv.get(key)}),
    setSession: async patch => Object.entries(patch).forEach(([key,v])=>kv.set(key,v)),
    removeSession: async key => kv.delete(key)
  };
  window.tabIdentity = 31;
  chrome.runtime = {sendMessage: (msg) =>
    soloSubmissionMessage(msg, {url:location.href,tab:{id:window.tabIdentity,windowId:7,url:location.href}})};
}
"""


def run(browser, case):
    context = browser.new_context()
    try:
        page = context.new_page()
        page.route("https://chatgpt.com/**", lambda r: r.fulfill(body=HOME, content_type="text/html"))
        page.goto("https://chatgpt.com/")
        if case in {"approval-wait", "expired-before-key", "late-source-poll", "wrong-room-poll", "expired-source-poll"}:
            page.clock.install()
        for file in ("relay_core.js", "content/conversation_dom.js", "content/simple_relay_executor.js"):
            page.add_script_tag(path=ROOT / file)
        key = str(uuid.uuid4())
        origin = str(uuid.uuid4()) + ":0:user"
        operation = "loop-send-" + uuid.uuid4().hex
        if case in INTAKE_CASES:
            page.add_script_tag(path=ROOT / "domain/runtime_message_service.js")
            page.evaluate(INTAKE_SETUP)
        page.evaluate(SETUP, dict(key=key, origin=origin, operation=operation, original=ORIGINAL,
                                  app=APP, id=APP_ID, kind=case))
        if case in INTAKE_CASES:
            page.evaluate("""() => {
              const m=document.querySelector('main'), inner=document.createElement('main');
              m.append(inner); const form=document.querySelector('form'); inner.append(form);
              const b=form.querySelector('button');
              b.removeAttribute('data-testid'); b.type='submit'; b.setAttribute('aria-label','보내기');
              form.onsubmit=e=>e.preventDefault();
              b.addEventListener('click',()=>{m.after(form);inner.remove()},{once:true});
            }""")
            assert page.evaluate("conversationMessageRoot() === null && soloBlankEditor() === getEditor()")
            page.get_by_role("button", name="보내기").click()
            # Restore the post-navigation send affordance in the fixture.
            page.evaluate("document.querySelector('form button').dataset.testid='send-button'")
        else:
            page.locator("[data-testid=send-button]").click()
        binding = "() => sessionStorage.getItem('rcc.soloAppBinding.v1') !== null"
        if case == "key-before-route":
            assert not page.evaluate(binding)
            page.evaluate("p=>history.replaceState({},'',p)", "/c/" + key)
        if case in {"late-source-poll", "wrong-room-poll", "expired-source-poll"}:
            page.evaluate("window.chrome.runtime = {id:'local',onMessage:{addListener(fn){window.readRcc=fn}}}")
            page.add_script_tag(path=ROOT / "content/content_router.js")
            page.evaluate("""async chat => {
                const stop = document.createElement('button');
                stop.setAttribute('data-testid','stop-button'); document.querySelector('form').append(stop);
                const read = await new Promise(resolve => readRcc({type:'relay:readLatestAssistant',
                    conversationKey:chat, captureFirstSubmit:true, verifySoloProgress:true}, {id:'local'}, resolve));
                if (chat === currentConversationKey() && (!read.ok || read.terminal)) throw Error(read.error || 'source read failed');
                stop.remove();
            }""", str(uuid.uuid4()) if case == "wrong-room-poll" else key)
            page.clock.fast_forward(600_001 if case == "expired-source-poll" else 244_345)
        if case in {"late-key", "expired-before-key", "left-before-key", "late-source-poll", "wrong-room-poll", "expired-source-poll"}:
            assert not page.evaluate(binding)
            if case == "expired-before-key":
                page.clock.fast_forward(121_000)
            if case == "left-before-key":
                page.evaluate("p=>history.pushState({},'',p)", "/c/" + str(uuid.uuid4()))
                page.evaluate("p=>history.pushState({},'',p)", "/c/" + key)
            page.evaluate("publishFirstTurnKey()")
        if case not in INTAKE_CASES and case not in {"plain", "wrong-room-poll", "expired-source-poll", "expired-before-key", "left-before-key", "wrong-source-app", "wrong-source-text"}:
            page.wait_for_function(binding, timeout=3000)
        if case == "approval-wait":
            # No command or test helper binds the app during the consent wait.
            page.clock.fast_forward(795_000)
        if case == "duplicate":
            page.evaluate("duplicateOriginal()")
        if case == "changed-draft":
            page.get_by_role("textbox").fill("Draft from the user")
        digest = page.evaluate("s=>newChatTextSha256(s)", ORIGINAL)
        args = dict(type="relay:soloAppWake", text=WAKE, conversationKey=key,
                    relayId=operation, sendButtonWaitMs=300,
                    soloWakeOrigin=dict(turnKey=origin, sha256=digest))
        if case in INTAKE_CASES:
            first = page.evaluate("k=>soloOriginalIntake(k)", key)
            assert first["status"] == "BOUND" and first["sha256"] == digest, (case, first)
            args["soloWakeOrigin"].update(appId=first["appId"], captureId=first["captureId"])
            if case == "reloaded-intake":
                page.evaluate("resetPendingSoloApp(); sessionStorage.clear()")
            if case == "copied-intake":
                page.evaluate("window.tabIdentity=32")
            if case == "changed-intake":
                page.evaluate("p=>history.replaceState({},'',p)", "/c/" + str(uuid.uuid4()))
                page.evaluate("k=>soloOriginalIntake(k)", str(uuid.uuid4()))
                page.evaluate("p=>history.replaceState({},'',p)", "/c/" + key)
            if case == "duplicate-intake":
                page.evaluate("duplicateOriginal()")
        if case == "other-room":
            args["conversationKey"] = str(uuid.uuid4())
        if case == "other-turn":
            args["soloWakeOrigin"]["turnKey"] = str(uuid.uuid4()) + ":0:user"
        if case == "wrong-hash":
            args["soloWakeOrigin"]["sha256"] = "f" * 64
        reply = page.evaluate("a=>executeSimpleRelayV0(a)", args)
        should_send = case in {"ok", "late-source-poll", "approval-wait", "late-key", "key-before-route", "nested-intake", "reloaded-intake"}
        if should_send:
            again = page.evaluate("a=>executeSimpleRelayV0(a)", args)
            assert again.get("replayed") and again.get("submitted"), again
        observed = page.evaluate("()=>({clicks:activations,picker:pickerClicks,id:verifiedId})")
        assert observed["clicks"] == (1 if should_send else 0), (case, reply, observed)
        if should_send:
            assert reply.get("submitted") is True and observed["id"] == APP_ID, (reply, observed)
        else:
            assert reply["effectState"] == "NOT_APPLIED", (case, reply, observed)
        return dict(case=case, activation_count=observed["clicks"], option_clicks=observed["picker"],
                    effect=reply.get("effectState", "SUBMITTED"), code=reply.get("error"))
    finally:
        context.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chromium", required=True)
    parser.add_argument("--receipts", type=Path, required=True)
    opts = parser.parse_args()
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=opts.chromium, headless=True)
        try:
            rows = [run(browser, case) for case in ("ok", "approval-wait", "late-key", "key-before-route",
                    "late-source-poll", "wrong-room-poll", "expired-source-poll",
                    "expired-before-key", "left-before-key", "wrong-source-app", "wrong-source-text", "plain",
                    "wrong-option", "ambiguous", "duplicate", "other-room", "other-turn",
                    "wrong-hash", "changed-draft", "removed-at-click", *INTAKE_CASES)]
        finally:
            browser.close()
    with opts.receipts.open("x", encoding="utf-8") as stream:
        json.dump(rows, stream, indent=2)
    print(f"{len(rows)} Chromium checks passed.")
