"""Exercise pane ownership through a real Chromium RCC read and the public prepare_solo handler."""
import argparse
import asyncio
import json
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from verify_solo_first_submit import (EXT, FIXTURE, NATIVE_HTML, ORIGIN, PROMPT, Store, Work,
                                      async_playwright, build_mcp, install_read_adapter, snapshot)

# The second column is the number of separate, trusted submissions in the current pane.
CASES = {
    "single": 1, "no_main": 1, "hidden_first": 1, "hidden_last": 1, "aria_main": 1,
    "mirror_removed": 1, "current_empty": 1, "bound_gap": 1, "swap": 1, "swap_to_empty": 1,
    "same_key_mirror": 1, "split_submissions": 2,
    "two_visible_turns": 2, "two_collapsed": 2, "two_offscreen": 2, "two_with_mirror": 2,
    "both_panes_shown": 1, "all_panes_hidden": 1, "unowned_copy": 1, "changed_during_read": 1,
}
BLOCKED_PANES = {"both_panes_shown", "all_panes_hidden", "unowned_copy", "split_submissions"}

LAYOUT = """({name, room, keys, label, text, path}) => {
  const editor = getEditor(), form = editor.closest('form');
  const submit = form.querySelector('button'), active = document.querySelector('main');
  const original = document.createElement('div');
  original.dataset.userMessageBubble = 'true';
  const link = document.createElement('a'), chip = document.createElement('span');
  link.href = '/plugins/plugin_' + path.slice('app://'.length);
  chip.dataset.promptLinkHref = path; chip.textContent = label;
  link.append(chip); original.append(link, ' ' + text);
  const originalDraft = editor.cloneNode(true);
  window.restoreFixtureDraft = () => editor.replaceChildren(...originalDraft.cloneNode(true).childNodes);
  window.trustedSubmits = 0;
  submit.addEventListener('click', event => {
    if (!event.isTrusted || editor.textContent.trim() !== label + ' ' + text) return;
    const id = keys[trustedSubmits++];
    history.replaceState({}, '', '/c/' + room);
    const section = document.createElement('section'), outer = document.createElement('div');
    const inner = document.createElement('div');
    section.dataset.turnKey = id; section.setAttribute('data-virtualized-turn', '');
    outer.dataset.chatgptSearchUnitKey = inner.dataset.contentSearchUnitKey = id + ':0:user';
    inner.append(original.cloneNode(true)); outer.append(inner); section.append(outer);
    if (name !== 'current_empty') active.append(section);
    editor.replaceChildren();
  });
  window.finishPaneLayout = () => {
    const addReply = (parent, id) => {
      const reply = document.createElement('section'), unit = document.createElement('div');
      reply.dataset.turnKey = id; unit.dataset.chatgptSearchUnitKey = id + ':1:assistant';
      const prose = document.createElement('div'); prose.className = 'markdown';
      prose.textContent = id; unit.append(prose); reply.append(unit); parent.append(reply);
    };
    if (name === 'current_empty' || name === 'bound_gap') active.replaceChildren();
    else addReply(active, keys[trustedSubmits - 1]);
    if (name === 'no_main') active.replaceWith(...active.childNodes);
    if (name === 'two_collapsed') active.firstElementChild.style.display = 'none';
    if (name === 'two_offscreen') active.firstElementChild.style.transform = 'translateY(-5000px)';
    const stop = document.createElement('button'); stop.dataset.testid = 'stop-button'; form.append(stop);
    if (['no_main', 'single', 'two_visible_turns', 'two_collapsed', 'two_offscreen'].includes(name)) return;
    const shell = document.createElement('div'), stale = document.createElement(name === 'aria_main' ? 'section' : 'main');
    if (name === 'aria_main') stale.setAttribute('role', 'main');
    shell.style.display = name === 'both_panes_shown' ? 'block' : 'none';
    let parent = shell;
    for (let n = 0; n < 18; n++) {const div = document.createElement('div'); parent.append(div); parent = div;}
    parent.append(stale);
    if (name === 'split_submissions') stale.append(active.firstElementChild);
    else if (name === 'same_key_mirror') stale.append(active.firstElementChild.cloneNode(true));
    else if (name !== 'swap_to_empty') stale.append(original.cloneNode(true));
    if (name !== 'swap_to_empty') addReply(stale, keys[2]);
    if (name === 'hidden_last') active.after(shell); else active.before(shell);
    if (name === 'mirror_removed') window.removeMirror = () => stale.replaceChildren();
    if (name === 'all_panes_hidden') active.style.display = 'none';
    if (name === 'unowned_copy') document.body.append(original.cloneNode(true));
    if (['swap', 'swap_to_empty', 'changed_during_read'].includes(name)) window.swapPanes = () => {
      active.style.display = 'none'; shell.style.display = 'block';
    };
  };
}"""


async def probe(browser, name, submits, directory):
    room = str(uuid.uuid4())
    keys = [str(uuid.uuid4()) for _ in range(3)]
    route = dict(instance_id="a" * 32, session_id="b" * 32, tab_id=2, window_id=3)
    context = await browser.new_context(service_workers="block")
    try:
        async def offline(request):
            if request.request.url == ORIGIN and request.request.resource_type == "document":
                await request.fulfill(content_type="text/html", body=NATIVE_HTML)
            else:
                await request.abort()
        await context.route("**/*", offline)
        page = await context.new_page()
        await page.goto(ORIGIN)
        await page.add_script_tag(content=FIXTURE)
        await page.evaluate("chrome.runtime.sendMessage = async () => ({ok:true})")
        manifest = json.loads((EXT / "manifest.json").read_bytes())
        for script in manifest["content_scripts"][0]["js"]:
            await page.add_script_tag(path=EXT / script)
        await install_read_adapter(page)
        path = await page.locator('[app-mention-path]').get_attribute('app-mention-path')
        await page.evaluate(LAYOUT, dict(name=name, room=room, keys=keys, text=PROMPT, label="BCT Control", path=path))
        for n in range(submits):
            if n:
                await page.evaluate("restoreFixtureDraft()")
            await page.get_by_role("button", name="보내기").click()
        await page.evaluate("finishPaneLayout()")
        target = dict(instanceId=route["instance_id"], sessionId=route["session_id"], tabId=2,
                      windowId=3, conversationKey=room, captureFirstSubmit=True)
        if name in ("mirror_removed", "swap", "swap_to_empty"):
            first = await page.evaluate("args => getLatestAssistantMessage(args)", target)
            await page.evaluate("typeof removeMirror === 'function' ? removeMirror() : swapPanes()")
        else:
            first = None
        if name == "changed_during_read":
            # Switch panes on the first asynchronous content-read digest, preserving its real result.
            await page.evaluate("""() => {
                const digest = crypto.subtle.digest.bind(crypto.subtle);
                crypto.subtle.digest = (...args) => {
                    delete crypto.subtle.digest;
                    const result = digest(...args);
                    result.then(swapPanes);
                    return result;
                };
            }""")
        store = Store(directory / "state.sqlite")
        work = Work("pane-source", "fixture", (str(directory),), frozenset({"browser"}), "bct-mcp-local")
        store.create_work(work)
        capture = directory / "solo-prepare-capture"
        capture.mkdir()
        (capture / "target.json").write_text(json.dumps(dict(**route, expires_at_unix=int(time.time()) + 300)))
        feature = Mock()
        feature._read_target_state.return_value = (route["session_id"], [dict(conversationKey=room, tabId=2, windowId=3)])
        loop = asyncio.get_running_loop()
        reads = []

        def read(**call):
            assert call["command"] == "read-latest-assistant" and call["extra"]["conversationKey"] == room
            reply = asyncio.run_coroutine_threadsafe(page.evaluate(
                "args => getLatestAssistantMessage(args)", call["extra"]), loop).result(12)
            envelope = dict(reply, type="host:result", requestId=call["request_id"], tabId=2, windowId=3)
            reads.append({k: v for k, v in envelope.items() if k != "responseText"})
            return envelope

        feature.client.request.side_effect = read
        server = build_mcp(SimpleNamespace(store=store, operations=SimpleNamespace(
            capabilities=("browser",), _features={"browser": feature})),
            status_provider=lambda: {"monitor": snapshot(owner=room)}, compact_catalogue=True)
        result = (await server.call_tool("bct_loop_recipe", dict(action="prepare_solo", work_id="pane-source",
                                                                 instruction_text=PROMPT))).structured_content
        receipt = json.loads((capture / (result["source_capture"]["receipt_id"] + ".json")).read_bytes())
        row = dict(case=name, trusted_submits=await page.evaluate("trustedSubmits"), source_key=keys[submits - 1] + ":0:user",
                   reads=reads, prepare=receipt, bound_app=await page.evaluate("!!sessionStorage.getItem(soloAppBindingKey)"))
        if first is not None:
            row["before_transition"] = {k: first.get(k) for k in ("ok", "latestUserTurnKey", "latestUserTextOccurrenceCount")}
        return row
    finally:
        await context.close()


def passed(row):
    name, reply = row["case"], row["reads"][-1]
    if row["trusted_submits"] != CASES[name]:
        return False
    outcome = row["prepare"]["outcome"]
    if name in BLOCKED_PANES:
        return (not reply["ok"] and reply.get("error") == "READ_LATEST_ASSISTANT_PANE_UNVERIFIED"
                and outcome == "LOOP_START_SOURCE_UNAVAILABLE" and not row["bound_app"]
                and row["prepare"]["candidate_read_errors"][0]["code"] == reply["error"])
    if name == "changed_during_read":
        return (not reply["ok"] and reply.get("error") == "READ_LATEST_ASSISTANT_PANE_CHANGED"
                and outcome == "LOOP_START_SOURCE_UNAVAILABLE"
                and row["prepare"]["candidate_read_errors"][0]["code"] == reply["error"])
    count = reply.get("latestUserTextOccurrenceCount")
    if name in ("mirror_removed", "swap", "swap_to_empty"):
        before = row["before_transition"]
        if before != dict(ok=True, latestUserTurnKey=row["source_key"], latestUserTextOccurrenceCount=1):
            return False
    if name == "bound_gap":
        proof = reply.get("firstSubmitSource") or {}
        return count == 0 and proof.get("turnKey") == row["source_key"] and outcome == "PREPARED"
    if name in ("current_empty", "swap_to_empty"):
        return count == 0 and not reply.get("responseTurnCount") and outcome != "PREPARED"
    if name == "swap":
        return (not reply["ok"] and reply.get("error") == "READ_LATEST_ASSISTANT_PANE_UNVERIFIED"
                and outcome == "LOOP_START_SOURCE_UNAVAILABLE")
    if (count != CASES[name] or reply.get("latestUserTurnKey") != row["source_key"]
            or reply.get("responseSourceUserTurnKey") != row["source_key"]
            or reply.get("responseSourceUserTextOccurrenceCount") != count
            or reply.get("responseTurnCount") != 1
            or reply.get("responseTurnKey") != row["source_key"].split(":")[0]):
        return False
    if count == 2:
        return outcome == "LOOP_START_SOURCE_NOT_UNIQUE" and not row["bound_app"]
    return outcome == "PREPARED" and row["bound_app"]


async def main(opts):
    with tempfile.TemporaryDirectory() as tmp:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(executable_path=opts.chromium,
                args=["--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND"])
            try:
                rows = {}
                for name, submits in CASES.items():
                    directory = Path(tmp) / name
                    directory.mkdir()
                    row = await probe(browser, name, submits, directory)
                    rows[name] = dict(passed=passed(row), **row)
                report = dict(chromium=browser.version, cases=rows)
            finally:
                await browser.close()
    with opts.receipts.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2)
    failures = [name for name, row in rows.items() if not row["passed"]]
    print(f"{len(rows)-len(failures)}/{len(rows)} pane source checks passed. Failures: {failures}")
    return bool(failures)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chromium", required=True)
    parser.add_argument("--receipts", type=Path, required=True)
    raise SystemExit(asyncio.run(main(parser.parse_args())))
