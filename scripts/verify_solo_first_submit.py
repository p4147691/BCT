"""Offline Chromium -> candidate RCC -> public prepare_solo. Requires local Playwright."""
import argparse
import asyncio
import hashlib
import json
import sys
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]
from playwright.async_api import async_playwright
from bct.core.models import Work
from bct.core.store import Store
from bct.loop_solo_origin import SoloOrigins
from bct.mcp_server import build_mcp
from test_loop_self_dispatch import snapshot

EXT = ROOT / "modules/rcc/extension"
ORIGIN = "https://chatgpt.com/"
PROMPT = "Check the alternate input."
HTML = """<!doctype html><meta charset="utf-8"><button aria-label="Temporary chat"></button>
<main></main><form onsubmit="return false">
<div role="textbox" contenteditable="true"><span contenteditable="false">BCT Control</span> Check the alternate input.</div>
<button type="button" data-testid="send-button">Send</button></form>"""
NATIVE_APP = "app://asdk_app_6ac3a06ea58c819195b90feb131b6da5"
NATIVE_HTML = f"""<!doctype html><meta charset="utf-8"><button aria-label="임시 채팅"></button>
<main></main><form onsubmit="return false"><div role="textbox" contenteditable="true" data-virtualkeyboard="true">
<span contenteditable="false" app-mention-name="bct-control" app-mention-display-name="BCT Control"
app-mention-path="{NATIVE_APP}" data-prompt-link-href="{NATIVE_APP}"><span contenteditable="false"><svg></svg></span>BCT Control</span> {PROMPT}</div>
<button type="submit" aria-label="보내기"></button></form>"""
FIXTURE = """
window.chrome = {runtime: {id: 'fixture', onMessage: {addListener: f => window.receive = f}}};
window.read = key => new Promise(resolve => receive({type:'relay:readLatestAssistant',conversationKey:key},
  {id:'fixture'}, resolve));
const main = document.querySelector('main');
function bubble() {
  const el = document.createElement('span');
  el.dataset.userMessageBubble = 'true';
  el.textContent = 'Check the alternate input.';
  return el;
}
function keyed(key, text) {
  const outer = document.createElement('div'), inner = document.createElement('div'), user = bubble();
  outer.dataset.chatgptSearchUnitKey = inner.dataset.contentSearchUnitKey = key;
  if (text) user.textContent = text;
  inner.append(user); outer.append(inner); main.append(outer);
  return outer;
}
"""
CASES = ("click", "enter", "chip_rendered", "wrong_chip", "typed_label", "synthetic_event",
         "wrong_text", "duplicate_keyed", "another_turn", "second_send", "route_change",
         "expired", "terminal", "no_bound_key", "ephemeral_duplicate", "wrong_instruction", "unknown_surface",
         "native_click", "native_enter", "native_wrong_app", "native_wrong_link", "native_second_chip",
         "native_wrong_button", "native_other_form", "native_duplicate_send",
         "native_provisional_control", "native_provisional", "native_provisional_nested", "native_provisional_unresolved",
         "native_provisional_replaced", "native_provisional_duplicate", "native_provisional_wrong_text",
         "native_provisional_changed", "native_provisional_later_turn", "native_provisional_route_change",
         "native_provisional_no_alias", "native_provisional_extra_bubble")
ALIAS_CASES = ("native_alias_only", "native_alias_replaced", "native_alias_changed",
               "native_alias_second_submit", "native_alias_two_turns", "native_alias_foreign_route")
GAP_CASES = ("match", "duplicate", "other_text", "later_turn", "second_submit", "route_change", "terminal", "expired")
UUID_GAPS = ("match", "different_key", "duplicate", "other_text")
TERMINAL_PROBES = {
    "foreign_state": None, "foreign_action": None, "hidden_action": None,
    "code_action": None, "earlier_action": None, "own_interrupted": "TERMINAL_TURN_STATE",
    "own_complete": "TERMINAL_TURN_STATE", "own_action": "TERMINAL_REPLY_ACTION",
    "semantic_action": "TERMINAL_REPLY_ACTION",
}


async def terminal_signal_during_gap(page, case, key):
    """Mount exactly one signal during the replacement, then resume the same conversation."""
    await page.evaluate("""([kind,key]) => {
        const id = kind.startsWith('foreign') ? crypto.randomUUID() : key.split(':')[0];
        const group = document.createElement('section');
        if (kind !== 'semantic_action') group.dataset.turnKey = id;
        const reply = document.createElement('div');
        reply.dataset.contentSearchUnitKey = id + ':1:assistant';
        group.append(reply);
        if (kind === 'foreign_state') {
            const stop = document.createElement('button'); stop.ariaLabel = '중지';
            group.append(stop); group.dataset.talvtTurnState = 'complete';
        } else if (kind === 'own_interrupted' || kind === 'own_complete') {
            group.dataset.talvtTurnState = kind === 'own_interrupted' ? 'interrupted' : 'complete';
        } else {
            const copy = document.createElement('button'); copy.dataset.testid = 'copy-turn-action-button';
            copy.hidden = kind === 'hidden_action';
            if (kind === 'code_action') {
                const pre = document.createElement('pre'); pre.append(copy); reply.append(pre);
            } else reply.append(copy);
            if (kind === 'earlier_action') {
                const next = document.createElement('div'); next.dataset.contentSearchUnitKey = id + ':2:assistant';
                group.append(next);
            }
        }
        main.append(group);
    }""", [case, key])
    observed = await page.evaluate("({phase:firstSubmitObservation(), reason:firstSubmitReleaseReason})")
    reason = TERMINAL_PROBES[case]
    assert observed == {"phase": "RELEASED" if reason else "AWAITING_REPLACEMENT", "reason": reason or ""}, (case, observed)
    await page.evaluate("main.replaceChildren()")


async def install_read_adapter(page):
    await page.add_script_tag(content="""
        const endpointSessionReady = Promise.resolve(), endpointSessionId = 'b'.repeat(32);
        async function loadState() {return {settings:{instanceId:'a'.repeat(32)}};}
        const browserGateway = {
          getExactTab: async () => ({windowId:3,url:location.href}), isChatTab: () => true,
          sendWithReceiver: (_,msg) => new Promise(resolve => receive(msg,{id:'fixture'},resolve))
        };""")
    await page.add_script_tag(path=EXT / "domain/tab_group_service.js")


async def check_wake_draft(page):
    # Use the shipped writer and reader on a real contenteditable. Include
    # a mixed layout with trailing inline text to catch loss of either end.
    result = await page.evaluate(r"""() => {
        const editor = getEditor(), text = 'Wake instruction\n\nContinue the same plan.';
        editor.replaceChildren();
        setEditorText(editor, text);
        const native = {nodes: [...editor.childNodes].map(n => n.nodeName), same: editorDraftText(editor) === text};
        editor.replaceChildren(...text.split('\n').map(line => {
            const p = document.createElement('p');
            p.append(line || document.createElement('br')); return p;
        }));
        const paragraphs = editorDraftText(editor) === text;
        editor.append(document.createTextNode('unexpected'));
        return {native, paragraphs, conflicting_suffix_rejected: editorDraftText(editor) !== text};
    }""")
    assert result["native"]["same"] and result["paragraphs"] and result["conflicting_suffix_rejected"], result
    return result


async def check_progress_projection(page, conversation, user_key):
    line = "BCT 시작 확인 " + uuid.uuid4().hex
    digest = hashlib.sha256(line.encode()).hexdigest()
    results = []
    for kind in ("earlier_segment", "last_segment", "before_latest_user", "user_only", "hidden", "transparent",
                 "aria_hidden", "code", "tool_details", "two_markers", "terminal", "ordinary_read"):
        await page.evaluate("""([kind,line,key]) => {
            main.replaceChildren();
            function segment(text) {
                const el=document.createElement('div');
                el.dataset.messageAuthorRole='assistant';
                const md=document.createElement('div');
                md.className='markdown';
                const p=document.createElement(kind==='code' ? 'code' : 'p');
                p.textContent=text; md.append(p); el.append(md); main.append(el);
                return p;
            }
            if(kind==='before_latest_user') segment(line);
            keyed(key,kind==='user_only' ? line : 'Check the input');
            if(kind!=='before_latest_user' && kind!=='user_only') {
                const p=segment(line);
                if(kind==='hidden') p.hidden=true;
                if(kind==='transparent') p.style.opacity='0';
                if(kind==='aria_hidden') p.setAttribute('aria-hidden','true');
                if(kind==='tool_details') {const d=document.createElement('details'); d.open=true; p.replaceWith(d);d.append(p);}
            }
            if(kind==='two_markers') segment('BCT 시작 확인 '+'f'.repeat(32));
            if(kind!=='last_segment') segment('Preparing the first plan');
            if(kind==='terminal') {
                const copy=document.createElement('button'); copy.dataset.testid='copy-turn-action-button';
                main.lastElementChild.append(copy);
            }
        }""", [kind, line, user_key])
        response = await page.evaluate("args => getLatestAssistantMessage(args)", dict(
            instanceId="a"*32, sessionId="b"*32, windowId=3, tabId=2, conversationKey=conversation,
            verifySoloProgress=kind != "ordinary_read"))
        assert response.get("ok") is True, (kind, response.get("error"))
        actual = response.get("visibleSoloProgressSha256")
        if kind == "ordinary_read":
            assert "visibleSoloProgressSha256" not in response
        else:
            assert actual == (digest if kind in ("earlier_segment", "last_segment") else ""), kind
        if kind == "earlier_segment":
            assert line not in response["responseText"] and response["responseSourceUserTurnKey"] == user_key
        results.append({"case": kind, "digest_present": bool(actual)})
    return results


async def render_replacement(page, button, case, key, text):
    if case == "different_key":
        key = str(uuid.uuid4()) + ":0:user"
    if case == "second_submit":
        await button.click()
    elif case == "route_change":
        await page.evaluate("""id => {const saved=location.pathname; history.pushState(null,'','/c/'+id);
            history.replaceState(null,'',saved);}""", str(uuid.uuid4()))
    elif case == "expired":
        await page.clock.set_fixed_time(int(time.time()*1000)+121000)
    await page.evaluate("""([key,text,kind]) => {
        const unit=keyed(key,text);
        if(kind==='duplicate') keyed(key,text);
        if(kind==='terminal') unit.dataset.talvtTurnState='complete';
    }""", [key.replace(":0:", ":1:") if case == "later_turn" else key,
           "Other source" if case == "other_text" else text, case])


async def trace_retention(page, phase):
    state = await page.evaluate("""async () => {
        if (firstSubmit) await Promise.all([...firstSubmit.pending]);
        return {attempted: firstSubmitAttempted, retained: !!firstSubmit,
                bound: !!firstSubmit?.bound, userUnits: getMessageUnits('user').length};
    }""")
    return dict(phase=phase, **state)


async def run_case(browser, name, *, verify_capture=True):
    conversation, user, temporary = [str(uuid.uuid4()) for _ in range(3)]
    key = user + ":0:user"
    context = await browser.new_context(service_workers="block")
    async def route(request):
        if request.request.url == ORIGIN and request.request.resource_type == "document":
            await request.fulfill(content_type="text/html", body=NATIVE_HTML if name.startswith("native_") else HTML)
        else:
            await request.abort()
    await context.route("**/*", route)
    try:
        page = await context.new_page()
        await page.goto(ORIGIN)
        await page.add_script_tag(content=FIXTURE)
        await page.evaluate("chrome.runtime.sendMessage = async () => ({ok:true})")
        manifest = json.loads((EXT / "manifest.json").read_bytes())
        for script in manifest["content_scripts"][0]["js"]:
            await page.add_script_tag(path=EXT / script)
        await install_read_adapter(page)
        editor = page.get_by_role("textbox")
        button = page.get_by_test_id("send-button")
        if name.startswith("native_"):
            button = page.get_by_role("button",name="보내기")
            if name == "native_wrong_app":
                await editor.locator("[app-mention-name]").evaluate("el => el.setAttribute('app-mention-name','other-app')")
            if name == "native_wrong_link":
                await editor.locator("[app-mention-name]").evaluate("el => el.setAttribute('data-prompt-link-href','app://another')")
            if name == "native_second_chip":
                await editor.locator("[app-mention-name]").evaluate("el => el.after(el.cloneNode(true))")
            if name == "native_wrong_button":
                await button.evaluate("el => el.type='button'")
            if name == "native_other_form":
                await button.evaluate("""el => {const f=document.createElement('form'); f.onsubmit=()=>false;
                    document.body.append(f); f.append(el)}""")
        if name == "unknown_surface":
            await page.get_by_label("Temporary chat").evaluate("el => el.remove()")
        if name == "wrong_chip":
            await editor.locator("span").evaluate("el => el.textContent = 'Other App'")
        if name == "typed_label":
            await editor.locator("span").evaluate("el => el.replaceWith(el.textContent)")
        if name == "synthetic_event":
            await button.evaluate("el => el.click()")
        elif name in ("enter", "native_enter"):
            await editor.press("Enter")
        else:
            await button.click()
        trace = [await trace_retention(page, "submit")]
        provisional = name.startswith("native_provisional")
        uuid_gap = name.startswith("native_uuid_gap_")
        gap = name.partition("_gap_")[2]
        rendered = "BCT Control " + PROMPT
        await page.evaluate("""([text,attach]) => {window.original = bubble(); if(text) original.textContent=text;
            if(attach) main.append(original)}""", [rendered if provisional or uuid_gap else None, name != "native_provisional_no_alias"])
        await page.evaluate("id => history.replaceState(null, '', '/c/local-chatgpt%3A'+id)", temporary)
        text = {"chip_rendered": "BCT Control " + PROMPT, "wrong_text": "A different source."}.get(name)
        initial = "local-" + temporary + ":0:user" if provisional and name != "native_provisional_control" else key
        if name == "native_provisional_later_turn":
            initial = user + ":1:user"
        await page.evaluate("""([key,text,other,move]) => {
            window.actual = keyed(key,text); original.hidden = true;
            if (move) {
                const section = document.createElement('section');
                section.dataset.turnKey = key.split(':')[0];
                section.append(actual); main.append(section);
            }
            if(other) actual.firstElementChild.dataset.contentSearchUnitKey = other;
        }""", [initial, (("Another source" if name == "native_provisional_wrong_text" else rendered)
                         if provisional or uuid_gap else text),
               "pending:0:user" if name == "native_provisional_nested" else None, uuid_gap])
        trace.append(await trace_retention(page, "initial_key_on_temporary_route"))
        if name == "no_bound_key":
            await page.evaluate("actual.remove()")
        if uuid_gap:
            await page.evaluate("id => {actual.parentElement.remove(); history.replaceState(null,'','/c/'+id)}", conversation)
        else:
            await page.evaluate("id => history.replaceState(null, '', '/c/'+id)", conversation)
        if provisional:
            trace.append(await trace_retention(page, "same_nodes_on_saved_route"))
            if name == "native_provisional_duplicate":
                await page.evaluate("([key,text]) => keyed(key,text)", [initial, rendered])
            if name == "native_provisional_extra_bubble":
                await page.evaluate("actual.firstElementChild.append(bubble())")
            if name == "native_provisional_changed":
                await page.evaluate("""() => { actual.dataset.chatgptSearchUnitKey =
                    actual.firstElementChild.dataset.contentSearchUnitKey = 'different:0:user'; }""")
            if name == "native_provisional_route_change":
                await page.evaluate("id => history.replaceState(null, '', '/c/'+id)", str(uuid.uuid4()))
                await page.evaluate("id => history.replaceState(null, '', '/c/'+id)", conversation)
            if name == "native_provisional_replaced":
                await page.evaluate("""() => {const user = actual.querySelector('[data-user-message-bubble]');
                    user.replaceWith(user.cloneNode(true));}""")
            if not gap and name != "native_provisional_unresolved":
                await page.evaluate("""key => {actual.dataset.chatgptSearchUnitKey =
                    actual.firstElementChild.dataset.contentSearchUnitKey = key;}""", key)
            trace.append(await trace_retention(page, "final_key_observation"))
            await page.evaluate("actual.remove()")
        if name == "duplicate_keyed":
            await page.evaluate("key => keyed(key)", key)
        if name == "another_turn":
            await page.evaluate("key => keyed(key)", str(uuid.uuid4()) + ":0:user")
        if name == "ephemeral_duplicate":
            await page.evaluate("key => keyed(key).remove()", key)
        if name in ("second_send", "native_duplicate_send"):
            await button.click()
        if name == "route_change":
            await page.evaluate("id => history.pushState(null, '', '/c/'+id)", str(uuid.uuid4()))
            await page.evaluate("id => history.replaceState(null, '', '/c/'+id)", conversation)
        if name == "expired":
            await page.clock.set_fixed_time(int(time.time() * 1000) + 121000)
        if name == "terminal":
            await page.evaluate("actual.dataset.talvtTurnState = 'complete'")
        if name in ALIAS_CASES:
            trace.append(await trace_retention(page, "saved_first_key"))
            await page.evaluate("actual.remove()")
            if name == "native_alias_replaced":
                await page.evaluate("original.replaceWith(original.cloneNode(true))")
            if name == "native_alias_changed":
                await page.evaluate("original.textContent = 'Another instruction.'")
            if name in ("native_alias_second_submit", "native_alias_two_turns"):
                await button.click()
                if name == "native_alias_two_turns":
                    await page.evaluate("id => {original.remove(); main.append(actual); keyed(id + ':0:user')}",
                                        str(uuid.uuid4()))
            if name == "native_alias_foreign_route":
                conversation = str(uuid.uuid4())
                await page.evaluate("id => history.replaceState(null,'','/c/'+id)", conversation)
            await page.evaluate("""id => {
                const section = document.createElement('section'), assistant = document.createElement('div');
                section.dataset.turnKey = id;
                assistant.dataset.messageAuthorRole = 'assistant';
                const prose = document.createElement('p'); prose.className = 'markdown';
                prose.textContent = 'Preparing the report'; assistant.append(prose);
                section.append(assistant); main.append(section);
            }""", user)
        else:
            await page.evaluate("main.replaceChildren()")
        if gap in TERMINAL_PROBES:
            await terminal_signal_during_gap(page, gap, key)
        trace.append(await trace_retention(page, "at_read"))
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "state.sqlite")
            work_id = "first-submit-check"
            store.create_work(Work(work_id, "fixture", (directory,), frozenset({"browser"}), "bct-mcp-local"))
            capture = Path(directory) / "solo-prepare-capture"
            capture.mkdir()
            target = dict(instance_id="a"*32, session_id="b"*32, tab_id=2, window_id=3)
            (capture / "target.json").write_text(json.dumps(dict(**target, expires_at_unix=int(time.time())+600)))
            feature = Mock()
            feature._read_target_state.return_value = (target["session_id"], [dict(conversationKey=conversation, tabId=2, windowId=3)])
            loop = asyncio.get_running_loop()
            calls = []
            async def observe(extra):
                response = await page.evaluate("args => getLatestAssistantMessage(args)", extra)
                calls.append(response["latestUserTextOccurrenceCount"])
                if gap and len(calls) == 1 and not TERMINAL_PROBES.get(gap):
                    await render_replacement(page, button, gap, key, rendered)
                return response
            def read(**request):
                assert request["command"] == "read-latest-assistant"
                assert request["extra"]["conversationKey"] == conversation
                response = asyncio.run_coroutine_threadsafe(
                    observe(request["extra"]), loop).result(10)
                return dict(response, type="host:result", requestId=request["request_id"], tabId=2, windowId=3)
            feature.client.request.side_effect = read
            ops = SimpleNamespace(capabilities=("browser",), _features={"browser": feature})
            server = build_mcp(SimpleNamespace(store=store, operations=ops),
                               status_provider=lambda: {"monitor": snapshot(owner=conversation)}, compact_catalogue=True)
            with patch("bct.persistent_loop_runtime._SOLO_REPLACEMENT_WAIT", 0.6), patch(
                    "bct.persistent_loop_runtime._SOLO_REPLACEMENT_INTERVAL", 0.03):
                result = (await server.call_tool("bct_loop_recipe", dict(action="prepare_solo", work_id=work_id,
                    instruction_text="Wrong instruction" if name == "wrong_instruction" else PROMPT))).structured_content
            receipt = json.loads((capture / (result["source_capture"]["receipt_id"] + ".json")).read_text())
            if name in ALIAS_CASES:
                if name == "native_alias_only" and receipt["outcome"] == "PREPARED":
                    assert result["source_user_turn_key"] == key
                    route = dict(**target, conversation_key=conversation)
                    work = store.get_work(work_id)
                    origins = SoloOrigins()
                    challenge = origins.issue(work, route, key, receipt["rcc"]["latestUserSha256"])
                    await page.locator(".markdown").evaluate("(el, line) => {el.textContent = line}", challenge["display_line"])
                    reply = await page.evaluate("args => getLatestAssistantMessage(args)", dict(
                        instanceId=target["instance_id"], sessionId=target["session_id"], tabId=2, windowId=3,
                        conversationKey=conversation, verifySoloProgress=True))
                    origin = origins.get(work, challenge["entry_context_id"])
                    envelope = dict(reply, type="host:result", requestId="delayed-read-" + uuid.uuid4().hex[:24])
                    assert "firstSubmitObservation" not in reply
                    receipt["visible_confirmation_witnessed"] = origin.witnessed(route, envelope)
                return dict(case=name, trace=trace, **receipt)
            if TERMINAL_PROBES.get(gap):
                assert calls == [0] and receipt["outcome"] == "LOOP_START_SOURCE_NOT_FOUND", (name, receipt)
                assert receipt["rcc"]["firstSubmitReleaseReason"] == TERMINAL_PROBES[gap]
                assert not receipt["invalid_fields"] and receipt["first_submit_proof_state"] == "ABSENT"
                return dict(case=name, trace=trace, **receipt)
            if gap or name in ("native_provisional_unresolved", "no_bound_key"):
                assert calls[0] == 0 and len(calls) > 1
                assert receipt["prior_reads"][0]["rcc"]["firstSubmitObservation"] == "AWAITING_REPLACEMENT"
                if uuid_gap:
                    assert receipt["prior_reads"][0]["rcc"]["firstSubmitRecovery"]["priorTurnKey"] == key
                expected = "LOOP_START_SOURCE_REPLACEMENT_CHANGED" if gap else "LOOP_START_SOURCE_REPLACEMENT_TIMEOUT"
                if gap == "match" or gap in TERMINAL_PROBES:
                    expected = "PREPARED"
                    assert result.get("source_user_turn_key") == key and calls[-1] == 1, (name, receipt)
                    assert receipt["submitted_hash_matches"] and receipt["rcc"]["firstSubmitObservation"] == "BOUND"
                assert receipt["outcome"] == expected, (name, receipt)
                return dict(case=name, trace=trace, **receipt)
            assert calls == [0], (name, calls)
            expected = "PREPARED" if name in ("click", "enter", "chip_rendered", "native_click", "native_enter",
                                               "native_provisional_control", "native_provisional", "native_provisional_nested") else "LOOP_START_SOURCE_NOT_FOUND"
            assert receipt["outcome"] == expected, dict(case=name, trace=trace, **receipt)
            if verify_capture:
                state = receipt["rcc"]["firstSubmitObservation"]
                end = trace[-1]
                if end["bound"]:
                    assert state == "BOUND"
                elif not end["retained"]:
                    assert state == ("RELEASED" if end["attempted"] else "UNARMED")
                regular = await page.evaluate("id => read(id)", conversation)
                assert "firstSubmitObservation" not in regular
                assert receipt["first_submit_proof_state"] == (
                    "ACCEPTED" if "firstSubmitSource" in regular else "ABSENT")
            if expected == "PREPARED":
                assert result["source_user_turn_key"] == key and receipt["first_submit_hash_matches"] is True
            elif name == "wrong_instruction":
                assert receipt["first_submit_hash_matches"] is False
            else:
                assert "firstSubmitSource" not in receipt["rcc"]
            if name == "native_click":
                receipt["progress_checks"] = await check_progress_projection(page, conversation, key)
                receipt["wake_draft_checks"] = await check_wake_draft(page)
            return dict(case=name, trace=trace, **receipt)
    finally:
        await context.close()


async def main(options):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=options.chromium, args=[
            "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND"])
        try:
            cases = (*CASES, *("native_provisional_gap_" + suffix for suffix in GAP_CASES),
                     *("native_uuid_gap_" + suffix for suffix in (*UUID_GAPS, *TERMINAL_PROBES)))
            rows = [await run_case(browser, name) for name in (*cases, *ALIAS_CASES)]
            for row in rows:
                if row["case"] in ALIAS_CASES:
                    check_alias_case(row)
            with options.receipts.open("x", encoding="utf-8") as stream:
                json.dump(dict(chromium=browser.version, cases=rows), stream, indent=2)
            print(f"{len(rows)} isolated browser and prepare_solo checks passed.")
        finally:
            await browser.close()


def check_alias_case(row):
    raw = row["rcc"]
    assert row["trace"][-2]["bound"], row["case"]
    if row["case"] == "native_alias_only":
        assert raw["latestUserTurnKey"] == "" and raw["latestUserTextOccurrenceCount"] == 1
        assert row["submitted_hash_matches"] and raw["firstSubmitObservation"] == "BOUND"
        assert row["outcome"] == "PREPARED" and row["first_submit_proof_state"] == "ACCEPTED", row
        assert raw["firstSubmitSource"]["kind"] == "BOUND_ALIAS"
        assert raw["firstSubmitSource"]["turnKey"].endswith(":0:user")
        assert raw["observationState"] == "IN_PROGRESS" and row["visible_confirmation_witnessed"]
    else:
        assert row["outcome"].startswith("LOOP_START_SOURCE_") and "firstSubmitSource" not in raw, row
        assert raw["latestUserTextOccurrenceCount"] == (2 if row["case"] == "native_alias_two_turns" else 1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chromium", required=True)
    parser.add_argument("--receipts", type=Path, required=True)
    asyncio.run(main(parser.parse_args()))
