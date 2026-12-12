function setEditorText(editor, text) {


  editor.focus();


  if (editor.tagName === 'TEXTAREA') {


    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')?.set;


    if (setter) setter.call(editor, text);


    else editor.value = text;


    editor.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: text }));


    focusEditorAtEnd(editor);
    return;


  }


  const selection = window.getSelection();


  const range = document.createRange();


  range.selectNodeContents(editor);


  selection.removeAllRanges();


  selection.addRange(range);


  document.execCommand('delete', false);


  document.execCommand('insertText', false, text);


  editor.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: text }));
  focusEditorAtEnd(editor);


}

function focusEditorAtEnd(editor) {
  if (!editor || editor.isConnected === false) return false;
  editor.focus();
  const focused = document.activeElement === editor || editor.contains?.(document.activeElement);
  if (!focused) return false;
  if (editor.tagName === 'TEXTAREA') {
    const end = String(editor.value || '').length;
    try { editor.setSelectionRange(end, end); } catch (_) { return false; }
    return editor.selectionStart === end && editor.selectionEnd === end;
  }
  const selection = window.getSelection();
  const range = document.createRange();
  range.selectNodeContents(editor);
  range.collapse(false);
  selection.removeAllRanges();
  selection.addRange(range);
  return selection.rangeCount === 1
    && selection.getRangeAt(0).collapsed
    && editor.contains(selection.getRangeAt(0).endContainer);
}

async function ensureCurrentEditorFocusAtEnd(expectedText = null, retries = 5) {
  // React may defer the existing-chat ProseMirror focus/caret commit across
  // multiple tasks. Do not click or type to recover focus: reacquire the
  // current editor and keep the exact draft+caret fence on each bounded poll.
  const expected = expectedText === null
    ? null : RelayCore.normalizeMessageText(expectedText);
  const attempts = Math.max(1, Math.min(6, Number(retries) + 1));
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    const current = getEditor();
    try {
      if (current && current.isConnected !== false
          && (expected === null || editorDraftText(current) === expected)
          && focusEditorAtEnd(current)) return current;
    } catch (_) {
      // A transient detached selection is not a permit to submit.
    }
    if (attempt + 1 < attempts) {
      await new Promise(resolve => setTimeout(resolve, 40));
    }
  }
  return null;
}

function wakeEditorWithTrailingSpace(editor, expectedText = null) {
  if (!focusEditorAtEnd(editor)) return false;
  const originalText = expectedText === null
    ? editorDraftText(editor) : RelayCore.normalizeMessageText(expectedText);
  if (editor.tagName === 'TEXTAREA') {
    const value = String(editor.value || '') + ' ';
    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')?.set;
    if (setter) setter.call(editor, value);
    else editor.value = value;
    editor.dispatchEvent(new InputEvent('input', {
      bubbles: true, inputType: 'insertText', data: ' ',
    }));
    setEditorText(editor, originalText);
    return editorDraftText(editor) === originalText && focusEditorAtEnd(editor);
  }
  const inserted = document.execCommand('insertText', false, ' ');
  if (!inserted) return false;
  editor.dispatchEvent(new InputEvent('input', {
    bubbles: true, inputType: 'insertText', data: ' ',
  }));
  // The trailing space is only a bounded React/composer wake pulse. Leaving it
  // in the draft makes the following exact-text fence reject our own change
  // and can turn a proven pre-submit failure into DRAFT_CLEAR_UNPROVEN.
  setEditorText(editor, originalText);
  return editorDraftText(editor) === originalText && focusEditorAtEnd(editor);
}


function findReadySendButton(editor = null, options = {}) {
  // Only accept controls that explicitly identify themselves as ChatGPT send
  // controls. A page-wide form[type=submit] fallback can hit the new-chat
  // navigation form and turn "기깃" into ?prompt-textarea=기깃 without sending.
  const selectors = [
    'button[data-testid="send-button"]',
    'button[data-testid*="send-button"]',
    'button[aria-label="Send prompt"]',
    'button[aria-label="Send message"]',
    'button[aria-label="Send"]',
    'button[aria-label="메시지 보내기"]',
    'button[aria-label="프롬프트 보내기"]',
    'button[aria-label="보내기"]'
  ];

  const scopes = [];
  const form = editor?.closest?.('form');
  if (form) scopes.push(form);
  const composer = editor?.closest?.('[data-testid*="composer"], [data-testid="composer"]');
  if (composer && !scopes.includes(composer)) scopes.push(composer);
  if (options?.allowDocumentFallback !== false) scopes.push(document);

  for (const scope of scopes) {
    for (const selector of selectors) {
      const button = scope.querySelector(selector);
      if (button && button.isConnected !== false && !button.disabled &&
          button.getAttribute?.('aria-disabled') !== 'true' && button.getClientRects().length > 0) return button;
    }
  }
  return null;
}

function waitForReadySendButton(editor = null, timeoutMs = 8000, options = {}) {
  const findVerified = () => {
    if (typeof options?.expectedText === 'string') {
      // ChatGPT can replace the ProseMirror root after the input event. The
      // current editor is still safe to use only when it contains the exact
      // normalized draft we inserted; object identity is not an effect proof.
      const liveEditor = getEditor();
      if (!liveEditor ||
          editorDraftText(liveEditor) !== RelayCore.normalizeMessageText(options.expectedText)) return null;
      return findReadySendButton(liveEditor, options);
    }
    if (getEditor() !== editor) return null;
    return findReadySendButton(editor, options);
  };
  const existing = findVerified();
  if (existing) return Promise.resolve(existing);

  return new Promise((resolve) => {
    let observer = null;
    let timer = null;
    let settled = false;

    const finish = (button = null) => {
      if (settled) return;
      settled = true;
      try { observer?.disconnect(); } catch (_) {}
      if (timer) clearTimeout(timer);
      resolve(button);
    };

    const check = () => {
      const button = findVerified();
      if (button) finish(button);
    };

    observer = new MutationObserver(check);
    observer.observe(document.documentElement, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ['disabled','class','aria-disabled','data-testid','aria-label']
    });
    timer = setTimeout(() => finish(null), timeoutMs);
    check();
  });
}

async function submitEditor(editor, options = {}) {
  const allowKeyboardFallback = options?.allowKeyboardFallback !== false;
  const submissionState = options?.submissionState && typeof options.submissionState === 'object'
    ? options.submissionState : null;
  const markActivation = method => {
    if (!submissionState) return;
    submissionState.activationAttempted = true;
    submissionState.method = method;
  };
  const waitMs = Math.max(0, Math.min(8000, Number(options?.waitMs ?? 8000)));
  const expected = typeof options?.expectedText === 'string'
    ? RelayCore.normalizeMessageText(options.expectedText) : null;
  const currentVerifiedEditor = () => {
    const liveEditor = getEditor();
    if (expected === null) return liveEditor === editor ? editor : null;
    return liveEditor && editorDraftText(liveEditor) === expected ? liveEditor : null;
  };
  if (isGenerating()) throw new Error('RELAY_TARGET_GENERATING');
  let liveEditor = await ensureCurrentEditorFocusAtEnd(expected);
  if (!liveEditor) {
    throw new Error('RELAY_EDITOR_FOCUS_OR_CARET_INVALID');
  }
  if (currentVerifiedEditor() && !findReadySendButton(liveEditor, options)
      && options?.composerWakeMode === 'trailing_space_once') {
    if (!wakeEditorWithTrailingSpace(liveEditor, expected)) {
      throw new Error('RELAY_EDITOR_WAKE_FAILED');
    }
    liveEditor = currentVerifiedEditor();
    if (!liveEditor) throw new Error('RELAY_EDITOR_TEXT_MISMATCH');
  }
  // execCommand and ChatGPT's controlled ProseMirror update do not always
  // settle in the same task.  The draft can be transiently unreadable here
  // and become the exact expected paragraphs before the send button is ready.
  // Keep the exact-text fence, but let the existing bounded observer wait for
  // both the settled draft and the enabled button instead of failing early.
  // Wait for ChatGPT to swap its empty-composer voice control for the enabled send arrow.
  const button = await waitForReadySendButton(editor, waitMs, options);
  if (button) {
    if (isGenerating()) throw new Error('RELAY_TARGET_GENERATING');
    liveEditor = currentVerifiedEditor();
    if (!liveEditor) throw new Error('RELAY_EDITOR_TEXT_MISMATCH');
    // A React render may replace or disable the button after the observer resolved.
    if (findReadySendButton(liveEditor, options) !== button) throw new Error('RELAY_SEND_BUTTON_CHANGED');
    const bindingAttestation = typeof options?.beforeSubmit === 'function'
      ? await options.beforeSubmit() : null;
    if (isGenerating()) throw new Error('RELAY_TARGET_GENERATING');
    liveEditor = currentVerifiedEditor();
    if (!liveEditor) throw new Error('RELAY_EDITOR_TEXT_MISMATCH');
    if (findReadySendButton(liveEditor, options) !== button) throw new Error('RELAY_SEND_BUTTON_CHANGED');
    const activationAttestation = typeof options?.beforeActivation === 'function'
      ? (await options.beforeActivation(bindingAttestation)) || bindingAttestation
      : bindingAttestation;
    if (isGenerating()) throw new Error('RELAY_TARGET_GENERATING');
    liveEditor = await ensureCurrentEditorFocusAtEnd(expected);
    if (!liveEditor) {
      throw new Error('RELAY_EDITOR_FOCUS_OR_CARET_INVALID');
    }
    if (findReadySendButton(liveEditor, options) !== button) throw new Error('RELAY_SEND_BUTTON_CHANGED');
    options.verifyAtClick?.();
    const readyAt = Date.now();
    markActivation('send-button');
    button.click();
    return { ok: true, method: 'send-button', readyAt, clickedAt: Date.now(),
      bindingAttestation: activationAttestation };
  }
  liveEditor = currentVerifiedEditor();
  if (!liveEditor) throw new Error('RELAY_EDITOR_TEXT_MISMATCH');

  if (!allowKeyboardFallback) {
    throw new Error('RELAY_SEND_BUTTON_NOT_READY');
  }

  // Existing-conversation relay keeps a bounded keyboard fallback. Provider
  // bootstrap must disable it because synthetic Enter on ChatGPT's new-chat
  // route can become ?prompt-textarea=... instead of sending a user turn.
  const bindingAttestation = typeof options?.beforeSubmit === 'function'
    ? await options.beforeSubmit() : null;
  liveEditor = currentVerifiedEditor();
  if (!liveEditor) throw new Error('RELAY_EDITOR_TEXT_MISMATCH');
  const activationAttestation = typeof options?.beforeActivation === 'function'
    ? (await options.beforeActivation(bindingAttestation)) || bindingAttestation
    : bindingAttestation;
  if (isGenerating()) throw new Error('RELAY_TARGET_GENERATING');
  liveEditor = await ensureCurrentEditorFocusAtEnd(expected);
  if (!liveEditor) {
    throw new Error('RELAY_EDITOR_FOCUS_OR_CARET_INVALID');
  }
  markActivation('enter-fallback');
  for (const type of ['keydown', 'keypress', 'keyup']) {
    liveEditor.dispatchEvent(new KeyboardEvent(type, {
      key: 'Enter', code: 'Enter', keyCode: 13, which: 13,
      bubbles: true, cancelable: true
    }));
  }
  return { ok: true, method: 'enter-fallback',
    bindingAttestation: activationAttestation };
}


async function waitForReply(beforeCount, beforeText, inactivityTimeoutMs = 360000, submittedAt = Date.now()) {

  return new Promise((resolve, reject) => {

    let sawNewAssistant = false;

    let sawGeneration = false;

    let lastText = beforeText || '';

    let stableSince = Date.now();

    let observer = null;

    let inactivityTimer = null;

    let stableTimer = null;

    let settled = false;

    let activityDeadline = Date.now() + inactivityTimeoutMs;

    let connectionRecoveryPromise = null;

    const requiredStableMs = 15000;


    const finish = (error, value) => {

      if (settled) return;

      settled = true;

      try { observer?.disconnect(); } catch (_) {}

      if (inactivityTimer) clearTimeout(inactivityTimer);

      if (stableTimer) clearTimeout(stableTimer);

      error ? reject(error) : resolve(value);

    };


    const armInactivity = (delayMs = inactivityTimeoutMs, resetDeadline = true) => {

      if (inactivityTimer) clearTimeout(inactivityTimer);
      if (resetDeadline) activityDeadline = Date.now() + inactivityTimeoutMs;

      inactivityTimer = setTimeout(() => {

        const phase = sawNewAssistant ? (sawGeneration ? 'generation observed' : 'new assistant turn observed') : 'no new assistant turn';

        finish(new Error('Timed out waiting for markerless ChatGPT completion (' + phase + '); delivery ambiguous'));

      }, Math.max(1, delayMs));

    };


    const evaluate = () => {

      if (settled) return;

      const problem = connectionProblem();
      if (problem.disconnected) {
        if (!connectionRecoveryPromise) {
          const outageStarted = Date.now();
          const remainingMs = Math.max(1, activityDeadline - outageStarted);
          if (inactivityTimer) { clearTimeout(inactivityTimer); inactivityTimer = null; }
          connectionRecoveryPromise = waitForConnectionRecovery().then(() => {
            const outageMs = Date.now() - outageStarted;
            activityDeadline += outageMs;
            stableSince = Date.now();
            connectionRecoveryPromise = null;
            armInactivity(remainingMs, false);
            evaluate();
          }).catch((error) => finish(error));
        }
        return;
      }

      const nodes = getAssistantNodes();

      const text = lastAssistantText();

      const generating = isGenerating();


      if (nodes.length > beforeCount) sawNewAssistant = true;

      if (generating) sawGeneration = true;


      if (text !== lastText) {

        lastText = text;

        stableSince = Date.now();

        armInactivity();

        if (stableTimer) { clearTimeout(stableTimer); stableTimer = null; }

      } else if (generating) {

        armInactivity();

      }


      if (generating) {

        if (stableTimer) { clearTimeout(stableTimer); stableTimer = null; }

        return;

      }

      if (!sawNewAssistant || !text || text === beforeText) return;


      const stableForMs = Date.now() - stableSince;

      if (stableForMs < requiredStableMs) {

        if (stableTimer) clearTimeout(stableTimer);

        stableTimer = setTimeout(() => { stableTimer = null; evaluate(); }, requiredStableMs - stableForMs);

        return;

      }


      const completionUiReady = hasCompletionAction();

      const generationStartedAt = Number(telemetry?.generationStartedAt || 0);

      const generationFinishedAt = Number(telemetry?.generationFinishedAt || 0);

      const generationLifecycleComplete = !!(!generating && typeof telemetry === 'object' &&

        telemetry?.generationState === 'IDLE' && telemetry?.readiness === 'READY' &&

        generationStartedAt >= (Number(submittedAt) - 1000) && generationFinishedAt >= generationStartedAt);


      if (RelayCore.shouldPromoteReply({

        sawNewAssistant,

        sawGeneration,

        generating,

        completionUiReady,

        generationLifecycleComplete,

        textChanged: text !== beforeText,

        stableForMs

      })) finish(null, text.trim());

    };


    const root = conversationObserveRoot();

    if (!root) {

      finish(new Error('ChatGPT conversation root not found'));

      return;

    }

    observer = new MutationObserver(evaluate);

    observer.observe(root, {

      childList: true,

      subtree: true,

      characterData: true,

      attributes: true,

      attributeFilter: ['class','data-message-status','data-testid','aria-label','data-talvt-turn-state','data-content-search-unit-key']

    });

    armInactivity();

    evaluate();

  });

}


async function waitForEditor(timeoutMs = 15000) {
  const existing = getEditor();
  if (existing) return existing;

  return new Promise((resolve, reject) => {
    let observer = null;
    let timer = null;
    let settled = false;

    const finish = (error, editor = null) => {
      if (settled) return;
      settled = true;
      try { observer?.disconnect(); } catch (_) {}
      if (timer) clearTimeout(timer);
      error ? reject(error) : resolve(editor);
    };

    const check = () => {
      const editor = getEditor();
      if (editor) finish(null, editor);
    };

    observer = new MutationObserver(check);
    observer.observe(document.documentElement, { childList: true, subtree: true });
    timer = setTimeout(() => finish(new Error('ChatGPT input box not found after 15s')), timeoutMs);
    check();
  });
}


// The actual user turn and the operation-fenced network-start signal are two
// independent affirmative proofs. Neither needs to wait for the other's timeout.
function editorDraftText(editor) {
  if (!editor) return '';
  let raw = '';
  if (editor.tagName === 'TEXTAREA') raw = editor.value;
  else {
    // ProseMirror renders inserted newlines as adjacent paragraphs.  A blank
    // paragraph is <p><br></p>; its innerText is a layout newline even though
    // its logical text is empty.  Join direct block textContent so one blank
    // paragraph reconstructs exactly one blank source line instead of adding
    // an extra browser-layout newline at the pre-submit fence.
    // Chromium can leave the first line as a direct text node followed by
    // block lines. Include it in the exact-draft comparison before sending.
    const children = Array.from(editor.childNodes || editor.children || []);
    const paragraphDraft = editor.children?.length > 0
      && children.every((node, index) => (index === 0 && node.nodeType === 3)
        || ['P', 'DIV'].includes(String(node.tagName || '').toUpperCase()));
    raw = paragraphDraft
      ? children.map((node) => node.textContent || '').join('\n')
      : (editor.innerText || editor.textContent || '');
  }
  return RelayCore.normalizeMessageText(raw);
}

function waitForExactUserSubmission(record, timeoutMs = 8000) {
  return new Promise((resolve, reject) => {
    let settled = false;
    let observer = null;
    let timer = null;
    const finish = (error, turnKey = '') => {
      if (settled) return;
      settled = true;
      try { observer?.disconnect(); } catch (_) {}
      if (timer) clearTimeout(timer);
      error ? reject(error) : resolve(turnKey);
    };
    const check = () => {
      const routed = resolveRoutedTurn(record);
      if (routed.ok && routed.turnKey) finish(null, routed.turnKey);
      else if (routed.terminal) finish(new Error(routed.reason || 'RELAY_EXACT_USER_TURN_REJECTED'));
    };
    observer = new MutationObserver(check);
    observer.observe(conversationObserveRoot() || document.body, { childList: true, subtree: true, characterData: true });
    timer = setTimeout(() => finish(new Error('RELAY_EXACT_USER_TURN_NOT_CONFIRMED')), timeoutMs);
    check();
  });
}


// Only a trusted first submit can supply an app. The durable record contains
// just the conversation/turn, the input digest and the native app identity.
const soloAppBindingKey = 'rcc.soloAppBinding.v1';
const soloAppLink = /^app:\/\/(asdk_app_[a-f0-9]{32})$/;
let pendingSoloComposerApp = null;

function resetPendingSoloApp() {
  if (pendingSoloComposerApp) {
    pendingSoloComposerApp.observer.disconnect();
    clearTimeout(pendingSoloComposerApp.timer);
  }
  pendingSoloComposerApp = null;
}

function soloSubmissionChannel() {
  return typeof chrome !== 'undefined' && typeof chrome.runtime?.sendMessage === 'function';
}

function soloSubmissionRequest(action, fields = {}) {
  return chrome.runtime.sendMessage({type: 'relay:soloSubmission', action, ...fields}).then(reply => {
    if (!reply?.ok) throw new Error('SOLO_WAKE_INTAKE_STORAGE_UNAVAILABLE');
    return reply.record;
  });
}

function soloBlankEditor() {
  if (location.pathname !== '/') return null;
  const editors = [...document.querySelectorAll('[contenteditable="true"]')].filter(isUsableEditor);
  if (editors.length !== 1 || editors[0] !== getEditor()) return null;
  const editor = editors[0];
  let root = conversationMessageRoot();
  if (!root) {
    // Chat/Work can nest two visible main landmarks around the same blank
    // form. Only a single chain containing the composer qualifies.
    const shown = [...document.querySelectorAll('main,[role="main"]')].filter(isVisible);
    if (!shown.length || shown.some(p => !p.contains(editor))) return null;
    root = shown.find(p => shown.every(other => p.contains(other)));
  }
  if (!root || getMessageUnits('user', root).length || getMessageUnits('assistant', root).length) return null;
  return editor;
}

function soloDraftIdentity(editor) {
  const clone = editor.cloneNode(true);
  const app = soloEditorApp(clone);
  if (!app) return null;
  const surface = observeConversationSurface();
  if (surface.kind !== 'CHAT') return null;
  app.chip.remove();
  const body = RelayCore.normalizeMessageText(logicalUserCloneText(clone));
  return body && body.length <= 12000 ? {id:app.id, name:app.name, digest:newChatTextSha256(body)} : null;
}

function onTrustedSoloComposerSubmit(event) {
  const editor = getEditor();
  const form = editor?.closest('form');
  const fromComposer = editor && (event.type === 'keydown' ? editor.contains(event.target)
    : form && event.target.closest('button')?.form === form);
  if (!fromComposer) return;
  if (location.pathname === '/' && editor === soloBlankEditor()) {
    rememberSoloComposerApp(editor);
    return;
  }
  if (currentConversationKey() && editor.textContent.trim() && soloSubmissionChannel())
    soloSubmissionRequest('invalidate').catch(() => {});
  resetPendingSoloApp();
  const key = currentConversationKey();
  if (!key) return;
  try {
    const saved = JSON.parse(sessionStorage.getItem(soloAppBindingKey));
    if (saved?.key !== key) return;
    const editor = getEditor();
    if (!editor?.textContent.trim()) return;
    const form = editor.closest('form');
    const fromComposer = event.type === 'keydown' ? editor.contains(event.target)
      : form && (form.contains(event.target) || event.target.closest('button')?.form === form);
    // A second manual submission supersedes the sole original. RCC's own wake
    // click is not a trusted user submission and never enters this handler.
    if (fromComposer) sessionStorage.removeItem(soloAppBindingKey);
  } catch (_) {}
}

// The first Core read can come after the user has spent minutes on approval.
// Bind while the trusted submit and the rendered first turn can still be compared.
async function samplePendingSoloApp() {
  const app = pendingSoloComposerApp;
  if (!app?.key) return;
  if (Date.now() >= app.expires) return resetPendingSoloApp();
  if (app.checking) {
    app.recheck = true;
    return;
  }
  app.checking = true;
  try {
    do {
      app.recheck = false;
      const root = conversationMessageRoot();
      if (root && currentConversationKey() === app.key) {
        await bindSoloComposerApp(app.key, getMessageUnits('user', root));
      }
    } while (app === pendingSoloComposerApp && app.recheck);
  } catch (_) {
    // Leave unverified input pending for the next render within the same deadline.
  } finally {
    app.checking = false;
  }
}

function observeSoloAppRoute() {
  const app = pendingSoloComposerApp;
  if (!app) return;
  const route = firstSubmitRoute.exec(location.pathname)?.[1];
  if (Date.now() > app.expires || (app.key && app.key !== route)
      || (!route && !firstSubmitTemporary.test(location.pathname))) {
    resetPendingSoloApp();
  } else if (route) {
    app.key = route;
    void samplePendingSoloApp();
  }
}

// Keep the existing trusted-submit capture only while the exact bound chat is
// actively checking its source. Repeated reads cannot renew the absolute cap.
function retainSoloAppForSourceCheck(key) {
  const app = pendingSoloComposerApp;
  if (!app || !key || app.key !== key || currentConversationKey() !== key
      || Date.now() >= app.expires || app.expires === app.sourceDeadline) return;
  app.expires = app.sourceDeadline;
  clearTimeout(app.timer);
  app.timer = setTimeout(() => {
    if (pendingSoloComposerApp === app) resetPendingSoloApp();
  }, Math.max(0, app.expires - Date.now()));
}

function soloEditorApp(editor) {
  const chips = editor?.querySelectorAll('[app-mention-path],[data-prompt-link-href]') || [];
  if (chips.length !== 1) return null;
  const chip = chips[0];
  const path = chip.getAttribute('app-mention-path');
  const id = soloAppLink.exec(path || '')?.[1];
  const name = chip.textContent.trim();
  if (!id || !name || name.length > 100 || /[\r\n@]/.test(name)
      || chip.getAttribute('contenteditable') !== 'false'
      || chip.getAttribute('data-prompt-link-href') !== path) return null;
  return {chip, id, name};
}

function rememberSoloComposerApp(editor) {
  resetPendingSoloApp();
  const app = soloDraftIdentity(editor);
  if (!app) return;
  if (soloSubmissionChannel()) {
    const captureId = crypto.randomUUID().replaceAll('-', '');
    const begun = soloSubmissionRequest('begin', {captureId, appId:app.id, name:app.name});
    Promise.all([begun, app.digest]).then(([,sha256]) =>
      soloSubmissionRequest('hash', {captureId, sha256})).catch(() => {});
  }
  const observer = new MutationObserver(changes => {
    if (!pendingSoloComposerApp?.key) return;
    const affectsUser = changes.some(change => {
      const target = change.target instanceof Element ? change.target : change.target.parentElement;
      if (target?.closest(submitUserSelector)) return true;
      if (change.type === 'attributes') return !!target?.querySelector(submitUserSelector);
      return [...change.addedNodes, ...change.removedNodes].some(node => node instanceof Element
        && (node.matches(submitUserSelector) || node.querySelector(submitUserSelector)));
    });
    if (affectsUser) void samplePendingSoloApp();
  });
  const lifetime = 120000;
  const pending = {id: app.id, name: app.name, digest: app.digest,
    expires: Date.now() + lifetime, sourceDeadline: Date.now() + 600000, observer};
  pendingSoloComposerApp = pending;
  pending.timer = setTimeout(() => {
    if (pendingSoloComposerApp === pending) resetPendingSoloApp();
  }, lifetime);
  observer.observe(document.documentElement, {subtree: true, childList: true, characterData: true,
    attributes: true, attributeFilter: ['data-content-search-unit-key', 'data-chatgpt-search-unit-key',
      'data-user-message-bubble', 'data-message-author-role', 'data-prompt-link-href', 'href',
      'hidden', 'aria-hidden', 'class', 'style']});
}

function soloWakeRenderedBody(turn, app) {
  const bubble = turn?.matches('[data-user-message-bubble="true"]') ? turn
    : turn?.querySelector('[data-user-message-bubble="true"]');
  if (!bubble) return '';
  const clone = bubble.cloneNode(true);
  const refs = clone.querySelectorAll('[data-prompt-link-href]');
  if (refs.length !== 1 || refs[0].getAttribute('data-prompt-link-href') !== 'app://' + app.id
      || refs[0].textContent.trim() !== app.name) return '';
  const link = refs[0].closest('a');
  if (!link || link.getAttribute('href') !== '/plugins/plugin_' + app.id) return '';
  link.remove();
  return messageUnitText(clone, 'user');
}

async function bindSoloComposerApp(key, users) {
  const app = pendingSoloComposerApp;
  if (!app || !key || (app.key && app.key !== key) || users.length !== 1 || Date.now() > app.expires) return;
  const unit = users[0];
  const turnKey = messageUnitIdentity(unit);
  if (!firstSubmitKey.test(turnKey)) return;
  const body = soloWakeRenderedBody(unit, app);
  if (!body) return;
  const renderedText = messageUnitText(unit, 'user');
  const [sha256, rendered, draft] = await Promise.all([
    newChatTextSha256(body), newChatTextSha256(renderedText), app.digest]);
  if (app !== pendingSoloComposerApp || Date.now() >= app.expires || sha256 !== draft
      || currentConversationKey() !== key) return;
  const root = conversationMessageRoot();
  const current = root && getMessageUnits('user', root);
  if (!current || current.length !== 1 || current[0] !== unit || conflictingPaneSource(root, unit)
      || messageUnitIdentity(unit) !== turnKey || soloWakeRenderedBody(unit, app) !== body
      || messageUnitText(unit, 'user') !== renderedText) return;
  try {
    sessionStorage.setItem(soloAppBindingKey, JSON.stringify({
      key, turnKey, sha256, rendered, id: app.id, name: app.name}));
    resetPendingSoloApp();
  } catch (_) {}
}

// This witness comes from Chrome's actual sender tab. Re-evaluate the
// original rendered chip and body on every read, including the second wake.
async function soloOriginalIntake(key) {
  const fail = reason => ({schema:1, status:reason});
  if (!soloSubmissionChannel()) return fail('STORAGE_UNAVAILABLE');
  let row;
  try { row = await soloSubmissionRequest('read'); } catch (_) { return fail('STORAGE_UNAVAILABLE'); }
  if (!row) return fail('RECEIPT_MISSING');
  const evidence = {schema:1, captureId:row.captureId, appId:row.appId, sha256:row.sha256,
    submittedAt:row.at, tabId:row.tabId, windowId:row.windowId, conversationKey:row.key};
  const status = value => ({...evidence, status:value});
  if (row.error) return status(row.error);
  if (!row.sha256) return status('DRAFT_HASH_PENDING');
  if (!row.boundTurn && Date.now() - row.at >= 600000) return status('EXPIRED');
  if (row.key !== key || currentConversationKey() !== key) return status('CONVERSATION_CHANGED');
  const root = conversationMessageRoot();
  if (!root) return status('PANE_UNVERIFIED');
  const users = getMessageUnits('user',root);
  if (!users.length) return status('ORIGINAL_NOT_VISIBLE');
  const unit = users[0];
  if (conflictingPaneSource(root,unit)) return status('PANE_CONFLICT');
  const turnKey = messageUnitIdentity(unit);
  if (!firstSubmitKey.test(turnKey)) return status('ORIGINAL_KEY_PENDING');
  if (row.boundTurn && row.boundTurn !== turnKey) return status('ORIGINAL_KEY_CHANGED');
  const app = {id:row.appId,name:row.name};
  const bubble = unit.matches('[data-user-message-bubble="true"]') ? unit : unit.querySelector('[data-user-message-bubble="true"]');
  const refs = bubble?.querySelectorAll('[data-prompt-link-href]');
  if (refs?.length !== 1) return status('RENDERED_APP_LINK_COUNT');
  if (refs[0].getAttribute('data-prompt-link-href') !== 'app://'+app.id) return status('RENDERED_APP_ID_MISMATCH');
  if (refs[0].textContent.trim() !== app.name) return status('RENDERED_APP_NAME_MISMATCH');
  if (refs[0].closest('a')?.getAttribute('href') !== '/plugins/plugin_'+app.id) return status('RENDERED_APP_HREF_MISMATCH');
  const body = soloWakeRenderedBody(unit, app);
  if (!body || await newChatTextSha256(body) !== row.sha256) return status('ORIGINAL_HASH_MISMATCH');
  const matches = users.filter(u => soloWakeRenderedBody(u,app) === body || messageUnitText(u,'user') === body);
  if (matches.length !== 1 || (!row.boundTurn && users.length !== 1)) return status('MULTIPLE_ORIGINALS');
  if (currentConversationKey() !== key || conversationMessageRoot() !== root
      || getMessageUnits('user',root)[0] !== unit || messageUnitIdentity(unit) !== turnKey
      || soloWakeRenderedBody(unit, app) !== body) return status('ORIGINAL_CHANGED_DURING_READ');
  if (!row.boundTurn) {
    let bound;
    try { bound = await soloSubmissionRequest('bind', {captureId:row.captureId, key, turnKey}); }
    catch (_) { return status('BIND_FAILED'); }
    if (!bound || bound.error || bound.boundTurn !== turnKey) return status(bound?.error || 'BIND_FAILED');
  }
  return {...evidence, status:'BOUND', turnKey, name:app.name};
}

async function verifiedSoloWakeApp(origin, key) {
  if (origin?.captureId || origin?.appId) {
    const proof = await soloOriginalIntake(key);
    if (proof.status !== 'BOUND') throw new Error('SOLO_WAKE_INTAKE_'+proof.status);
    if (proof.captureId !== origin.captureId) throw new Error('SOLO_WAKE_INTAKE_RECEIPT_CHANGED');
    if (proof.appId !== origin.appId) throw new Error('SOLO_WAKE_INTAKE_APP_CHANGED');
    if (proof.turnKey !== origin.turnKey) throw new Error('SOLO_WAKE_INTAKE_ORIGINAL_KEY_CHANGED');
    if (proof.sha256 !== origin.sha256) throw new Error('SOLO_WAKE_INTAKE_ORIGINAL_HASH_MISMATCH');
    return {id:proof.appId, name:proof.name};
  }
  if (currentConversationKey() !== key) throw new Error('SOLO_WAKE_CONVERSATION_CHANGED');
  const root = conversationMessageRoot();
  if (!root) throw new Error('SOLO_WAKE_PANE_UNVERIFIED');
  const users = getMessageUnits('user', root);
  if (conflictingPaneSource(root, users[0])) throw new Error('SOLO_WAKE_PANE_UNVERIFIED');
  await bindSoloComposerApp(key, users);
  let app;
  try { app = JSON.parse(sessionStorage.getItem(soloAppBindingKey)); } catch (_) {}
  if (!app || app.key !== key || app.turnKey !== origin?.turnKey
      || ![app.sha256, app.rendered].includes(origin.sha256)
      || messageUnitIdentity(users[0]) !== app.turnKey) throw new Error('SOLO_WAKE_APP_ORIGIN_MISSING');
  const body = soloWakeRenderedBody(users[0], app);
  if (!body || await newChatTextSha256(body) !== app.sha256
      || users.filter(u => soloWakeRenderedBody(u, app) === body || messageUnitText(u, 'user') === body).length !== 1) {
    throw new Error('SOLO_WAKE_APP_ORIGIN_CHANGED');
  }
  return {id: app.id, name: app.name};
}

function waitForSoloPicker(read, timeoutCode, timeoutMs = 5000) {
  return new Promise((resolve, reject) => {
    let timer;
    const observer = new MutationObserver(check);
    function finish(value, error) {
      observer.disconnect();
      clearTimeout(timer);
      if (error) reject(error); else resolve(value);
    }
    function check() {
      try {
        const value = read();
        if (value) finish(value);
      } catch (err) { finish(null, err); }
    }
    observer.observe(document.documentElement, {subtree: true, childList: true, characterData: true,
      attributes: true, attributeFilter: ['app-mention-path', 'aria-hidden', 'hidden']});
    timer = setTimeout(() => finish(null, new Error(timeoutCode)), timeoutMs);
    check();
  });
}

async function prepareSoloWakeDraft(editor, text, record) {
  const {soloApp: app, conversationKey: key} = record;
  const query = '@' + app.name;
  const current = () => {
    if (currentConversationKey() !== key || getEditor() !== editor || isGenerating())
      throw new Error('SOLO_WAKE_TARGET_CHANGED');
  };
  current();
  setEditorText(editor, query);
  const option = await waitForSoloPicker(() => {
    current();
    if (editorDraftText(editor) !== query) throw new Error('SOLO_WAKE_QUERY_CHANGED');
    const menus = [...document.querySelectorAll('[data-mention-list-scroll-area] [data-mention-section-items]')]
      .filter(menu => !menu.closest('article,[data-user-message-bubble="true"],[hidden],[inert]')
        && isVisible(menu));
    const matches = new Set(menus.flatMap(menu => [...menu.querySelectorAll('button[data-list-navigation-item][data-plugin-impression-id]')]
      .filter(item => isVisible(item) && !item.disabled && item.getAttribute('aria-disabled') !== 'true'
        && [...item.querySelectorAll('span')].some(label => label.textContent.trim() === app.name))));
    if (matches.size > 1) throw new Error('SOLO_WAKE_APP_OPTION_AMBIGUOUS');
    return [...matches][0];
  }, 'SOLO_WAKE_APP_OPTION_NOT_VISIBLE');
  current();
  option.click();
  await waitForSoloPicker(() => {
    current();
    const selected = soloEditorApp(editor);
    if (selected && selected.id !== app.id) throw new Error('SOLO_WAKE_APP_ID_MISMATCH');
    return selected?.name === app.name;
  }, 'SOLO_WAKE_SELECTED_CHIP_NOT_VISIBLE');
  // Append through the editor so ProseMirror serializes the native app node.
  // Never insert a synthetic chip or replace the editor after selection.
  if (!focusEditorAtEnd(editor) || !document.execCommand('insertText', false, text))
    throw new Error('SOLO_WAKE_DRAFT_INSERT_FAILED');
  const decoratedText = editorDraftText(editor);
  const gate = () => {
    current();
    const clone = editor.cloneNode(true);
    const selected = soloEditorApp(clone);
    if (selected?.id !== app.id || selected.name !== app.name)
      throw new Error('SOLO_WAKE_APP_ID_MISMATCH');
    selected.chip.remove();
    if (editorDraftText(clone) !== RelayCore.normalizeMessageText(text))
      throw new Error('SOLO_WAKE_BODY_CHANGED');
  };
  gate();
  return {decoratedText, gate};
}

async function sendPrompt(text, tracking = null, awaitReply = true) {


  if (isGenerating()) throw new Error('Target ChatGPT tab is already generating');


  const editor = await waitForEditor();

  if (isGenerating()) throw new Error('RELAY_TARGET_GENERATING');

  if (editorDraftText(editor)) throw new Error('RELAY_COMPOSER_NOT_EMPTY');
  if (tracking?.bootstrapCreatedTab === true) {
    if (currentConversationKey() || getMessageUnits('user').length || getConversationTurns().length)
      throw new Error('NEW_CHAT_BOOTSTRAP_TAB_NOT_BLANK');
    const active = loadRelayExecution();
    if (active?.relayId !== tracking.relayId || active.phase !== 'submit-intent')
      throw new Error('NEW_CHAT_BOOTSTRAP_INTENT_CHANGED');
  }


  const beforeCount = getAssistantNodes().length;


  const beforeText = lastAssistantText();

  let selectedAppDraft = null;
  if (tracking?.soloApp) {
    selectedAppDraft = await prepareSoloWakeDraft(editor, text, tracking);
  } else {
    setEditorText(editor, text);
  }

  const isNewChatBootstrap = tracking?.bootstrapCreatedTab === true;
  const submitPolicy = tracking?.submitPolicy && typeof tracking.submitPolicy === 'object'
    ? tracking.submitPolicy : {};
  const submissionState = {activationAttempted: false, method: ''};
  try {
    await submitEditor(editor, {
      expectedText: selectedAppDraft?.decoratedText ?? text,
      verifyAtClick: () => {
        selectedAppDraft?.gate();
        // Write the activation intent BEFORE click; a thrown click or page
        // navigation must never be mistaken for a proven pre-submit failure.
        if (isNewChatBootstrap && tracking?.relayId) {
          const active = loadRelayExecution();
          if (active?.relayId !== tracking.relayId || active.phase !== 'submit-intent')
            throw new Error('NEW_CHAT_BOOTSTRAP_INTENT_CHANGED');
          if (currentConversationKey() || getMessageUnits('user').length || getConversationTurns().length)
            throw new Error('NEW_CHAT_BOOTSTRAP_TAB_NOT_BLANK');
          saveRelayExecution({ ...active, phase: 'submit-activated', submittedAt: Date.now() });
          const saved = loadRelayExecution();
          if (saved?.relayId !== tracking.relayId || saved.phase !== 'submit-activated')
            throw new Error('NEW_CHAT_BOOTSTRAP_ACTIVATION_INTENT_UNVERIFIED');
        }
      },
      // On ChatGPT's blank route a synthetic Enter can become a URL query
      // instead of an actual user turn. New-chat bootstrap therefore accepts
      // only the verified send button; existing-conversation relay keeps its
      // bounded keyboard fallback for compatibility.
      allowKeyboardFallback: isNewChatBootstrap
        ? false : submitPolicy.allowKeyboardFallback !== false,
      composerWakeMode: String(submitPolicy.composerWakeMode || 'none'),
      waitMs: submitPolicy.sendButtonWaitMs,
      submissionState,
    });
  } catch (error) {
    // A provider event handler can consume the exact draft and create the user
    // turn before the synthetic click/keyboard call reports an error.  The
    // vanished draft is therefore not proof of failure.  First look for the
    // one exact new user turn fenced by this operation; only an exact DOM
    // match promotes the effect.  This closes the old
    // RELAY_DRAFT_CLEAR_UNPROVEN false-UNKNOWN without clicking twice.
    const liveEditor = getEditor();
    const expectedDraft = RelayCore.normalizeMessageText(text);
    if (!submissionState.activationAttempted) {
      if (liveEditor && editorDraftText(liveEditor) === expectedDraft) {
        setEditorText(liveEditor, '');
        const clearedEditor = getEditor();
        if (!clearedEditor || editorDraftText(clearedEditor)) {
          throw new Error('RELAY_DRAFT_CLEAR_UNPROVEN');
        }
      }
      const originalCode = String(error?.message || error || 'RELAY_SUBMIT_FAILED');
      throw new Error(`RELAY_SUBMIT_NOT_ACTIVATED:${originalCode}`);
    }
    if (!liveEditor || editorDraftText(liveEditor) !== expectedDraft) {
      if (tracking?.relayId && Array.isArray(tracking.beforeTurnKeys)) {
        const recovered = {
          ...tracking,
          relayId: tracking.relayId,
          conversationKey: tracking?.bootstrapCreatedTab === true ? '' : currentConversationKey(),
          beforeCount,
          beforeText,
          phase: 'submit-activated',
          submittedAt: Date.now(),
        };
        try {
          const routeTurnKey = await waitForExactUserSubmission(recovered, 2000);
          recovered.routeTurnKey = routeTurnKey;
          recovered.phase = 'submitted';
          saveRelayExecution(recovered);
          return { submitted: true, beforeCount, beforeText,
            recoveredAfterSubmitError: true };
        } catch (_) {}
      }
      throw new Error('RELAY_DRAFT_CLEAR_UNPROVEN');
    }
    setEditorText(liveEditor, '');
    const clearedEditor = getEditor();
    if (!clearedEditor || editorDraftText(clearedEditor)) {
      throw new Error('RELAY_DRAFT_CLEAR_UNPROVEN');
    }
    throw error;
  }

  const submittedAt = Date.now();
  const activatedRecord = tracking?.relayId ? {
    ...tracking,
    relayId: tracking.relayId,
    conversationKey: isNewChatBootstrap ? '' : currentConversationKey(),
    beforeCount,
    beforeText,
    phase: 'submit-activated',
    submittedAt,
  } : null;
  if (activatedRecord) saveRelayExecution(activatedRecord);

  const routeTurnKey = await waitForExactUserSubmission(activatedRecord || tracking);

  if (activatedRecord) saveRelayExecution({
    ...activatedRecord,
    routeTurnKey,
    phase: 'submitted',
  });

  if (!awaitReply) return { submitted: true, beforeCount, beforeText };

  return waitForReply(beforeCount, beforeText);


}

// V0 is a one-way, verbatim hand-off between two explicitly bound
// conversations. It does not create a legacy relay record, queue a prompt,
// wait for an assistant response, or interpret that response.
async function executeSimpleRelayV0(message) {
  const expectedConversationKey = String(message?.conversationKey || '').trim().toLowerCase();
  const relayId = String(message?.relayId || '').trim();
  const text = String(message?.text || '');
  const composerWakeMode = String(message?.composerWakeMode || 'none');
  const sendButtonWaitMs = Number(message?.sendButtonWaitMs ?? 1000);
  if (!relayId || !expectedConversationKey || !text || text.length > 12000) {
    return { ok: false, submitted: false, effectState: 'NOT_APPLIED', error: 'SIMPLE_RELAY_ARGUMENT_INVALID' };
  }
  if (!['none', 'trailing_space_once'].includes(composerWakeMode)
      || !Number.isInteger(sendButtonWaitMs) || sendButtonWaitMs < 0
      || sendButtonWaitMs > 8000) {
    return { ok: false, submitted: false, effectState: 'NOT_APPLIED',
      error: 'SIMPLE_RELAY_SUBMIT_POLICY_INVALID' };
  }
  if (currentConversationKey() !== expectedConversationKey) {
    return { ok: false, submitted: false, effectState: 'NOT_APPLIED', error: 'SIMPLE_RELAY_CONVERSATION_MISMATCH' };
  }
  const appWake = message.type === 'relay:soloAppWake';
  const prior = loadRelayExecution();
  if (prior?.relayId === relayId) {
    if (Boolean(prior.soloApp) !== appWake || prior.conversationKey !== expectedConversationKey
        || prior.submittedText !== RelayCore.normalizeMessageText(text)) {
      return { ok: false, submitted: false, effectState: 'NOT_APPLIED',
        error: 'SIMPLE_RELAY_OPERATION_ID_REUSE_MISMATCH' };
    }
    const routed = resolveRoutedTurn(prior);
    if (routed.ok && routed.turnKey) {
      prior.routeTurnKey = routed.turnKey;
      prior.phase = 'submitted';
      saveRelayExecution(prior);
      return { ok: true, submitted: true, replayed: true, relayId,
        conversationKey: expectedConversationKey,
        beforeAssistantCount: Number(prior.beforeCount || 0) };
    }
    // The same id reached the activation boundary but its exact user turn is
    // not currently provable. Never overwrite the page record or click again.
    return { ok: false, submitted: false, effectState: 'UNKNOWN',
      error: 'SIMPLE_RELAY_PRIOR_EFFECT_UNRESOLVED' };
  }
  try {
    const record = {
      relayId,
      conversationKey: expectedConversationKey,
      submittedText: RelayCore.normalizeMessageText(text),
      beforeTurnKeys: getConversationTurns().map(turnIdentity).filter(Boolean),
      routeTurnKey: '',
      submitPolicy: {
        allowKeyboardFallback: false,
        composerWakeMode,
        sendButtonWaitMs,
      },
    };
    if (appWake) {
      if (!/^loop-send-[0-9a-f]{32}$/.test(relayId) || !message.soloWakeOrigin)
        throw new Error('SOLO_WAKE_ORIGIN_INVALID');
      record.soloApp = await verifiedSoloWakeApp(message.soloWakeOrigin, expectedConversationKey);
    }
    const submission = await sendPrompt(text, record, false);
    if (currentConversationKey() !== expectedConversationKey) {
      return { ok: false, submitted: false, effectState: 'UNKNOWN', error: 'SIMPLE_RELAY_CONVERSATION_CHANGED_AFTER_SUBMIT' };
    }
    const persistedRecord = loadRelayExecution() || record;
    const routed = resolveRoutedTurn(persistedRecord);
    if (!routed.ok || !routed.turnKey) {
      clearRelayExecution(relayId);
      return { ok: false, submitted: false, effectState: 'UNKNOWN', error: 'SIMPLE_RELAY_ROUTE_TURN_UNVERIFIED' };
    }
    persistedRecord.routeTurnKey = routed.turnKey;
    saveRelayExecution(persistedRecord);
    return { ok: true, submitted: true, relayId, conversationKey: expectedConversationKey,
      beforeAssistantCount: Number(submission?.beforeCount || 0) };
  } catch (error) {
    const code = String(error?.message || error || 'SIMPLE_RELAY_SUBMIT_FAILED');
    const notApplied = [
      'RELAY_TARGET_GENERATING', 'Target ChatGPT tab is already generating',
      'RELAY_COMPOSER_NOT_EMPTY', 'RELAY_SEND_BUTTON_NOT_READY',
      'RELAY_EDITOR_FOCUS_OR_CARET_INVALID', 'RELAY_EDITOR_WAKE_FAILED',
      'RELAY_EDITOR_TEXT_MISMATCH', 'RELAY_SEND_BUTTON_CHANGED',
    ].includes(code) || code.startsWith('RELAY_SUBMIT_NOT_ACTIVATED:') || code.startsWith('SOLO_WAKE_');
    return { ok: false, submitted: false,
      effectState: notApplied ? 'NOT_APPLIED' : 'UNKNOWN', error: code };
  }
}

// This read is intentionally narrow: it returns only the response that appeared
// after the exact Simple Relay submission. It neither sends, queues, summarizes,
// nor marks the response as consumed.
async function readSimpleRelayV0Reply(message) {
  const expectedConversationKey = String(message?.conversationKey || '').trim().toLowerCase();
  const afterAssistantCount = Number(message?.afterAssistantCount);
  const relayId = String(message?.relayId || '').trim();
  if (!expectedConversationKey || !Number.isInteger(afterAssistantCount) || afterAssistantCount < 0) {
    return { ok: false, effectState: 'NOT_APPLIED', error: 'SIMPLE_RELAY_READ_ARGUMENT_INVALID' };
  }
  if (currentConversationKey() !== expectedConversationKey) {
    return { ok: false, effectState: 'NOT_APPLIED', error: 'SIMPLE_RELAY_READ_CONVERSATION_MISMATCH' };
  }
  if (isGenerating()) {
    return { ok: false, effectState: 'NOT_APPLIED', error: 'SIMPLE_RELAY_REPLY_STILL_GENERATING' };
  }
  const record = loadRelayExecution();
  if (!relayId || record?.relayId !== relayId || record?.conversationKey !== expectedConversationKey) {
    return { ok: false, effectState: 'NOT_APPLIED', error: 'SIMPLE_RELAY_ROUTE_RECORD_MISSING' };
  }
  try {
    const responseText = recoverCompletedReplyFromDom(record);
    if (responseText.length > 12000) {
      return { ok: false, effectState: 'NOT_APPLIED', error: 'SIMPLE_RELAY_REPLY_TOO_LARGE' };
    }
    return { ok: true, conversationKey: expectedConversationKey, responseText };
  } catch (error) {
    return { ok: false, effectState: 'NOT_APPLIED',
      error: String(error?.message || error || 'SIMPLE_RELAY_NEW_REPLY_NOT_READY').slice(0, 200) };
  }
}

async function newChatTextSha256(value) {
  const digest = await crypto.subtle.digest(
    'SHA-256', new TextEncoder().encode(String(value || '')),
  );
  return Array.from(new Uint8Array(digest), (item) =>
    item.toString(16).padStart(2, '0')).join('');
}

// A tab at chatgpt.com/ is not necessarily the regular Chat surface.  In
// particular, the desktop product can route that URL to a Codex task composer.
// New-chat bootstrap is a Chat-only protocol (it relies on /c/<uuid> and
// ordinary user/assistant turns), so classify before storing a relay record or
// touching the editor.  Unknown is deliberately fail-closed: a future product
// surface must not receive a Chat relay merely because it has a textbox.
function classifyNewChatSurface() {
  const root = document.body;
  const text = String(root?.innerText || root?.textContent || '').replace(/\s+/g, ' ').trim();
  const controlText = (selector) => Array.from(document.querySelectorAll(selector))
    .map((element) => [
      element.getAttribute?.('aria-label'), element.getAttribute?.('title'),
      element.getAttribute?.('data-testid'), element.textContent,
    ].filter(Boolean).join(' '))
    .join(' ').replace(/\s+/g, ' ').trim();
  const hasEditor = [
    '#prompt-textarea',
    'div[contenteditable="true"][data-virtualkeyboard="true"]',
    'textarea[name="prompt-textarea"]',
    'form div[contenteditable="true"][role="textbox"]',
  ].some((selector) => !!document.querySelector(selector));
  const codexMarkers = [
    ['CODEX_WORKING_DIRECTORY_KO', '작업 위치'],
    ['CODEX_ENVIRONMENT_KO', '환경 선택'],
    ['CODEX_APPROVAL_KO', '승인 요청'],
    ['CODEX_WORKING_DIRECTORY_EN', 'Working directory'],
    ['CODEX_ENVIRONMENT_EN', 'Environment'],
    ['CODEX_APPROVAL_EN', 'Approval request'],
  ].filter(([, marker]) => text.includes(marker)).map(([id]) => id);
  if (codexMarkers.length) {
    return Object.freeze({
      kind: 'CODEX_TASK',
      evidence: Object.freeze({ schema: 1, hasEditor, markers: Object.freeze(codexMarkers) }),
    });
  }

  // Positive evidence is intentionally narrow.  The welcome phrase and the
  // ordinary Chat navigation are both rendered by the regular Chat home; an
  // editor alone is shared with other product surfaces and is insufficient.
  const generalWelcome = [
    '무엇을 도와드릴까요?', '무엇이든 물어보세요',
    'What can I help with?', 'How can I help you today?',
  ].some((marker) => text.includes(marker));
  const generalNavigation = [
    '새 채팅', '대화 검색', 'New chat', 'Search chats',
  ].some((marker) => text.includes(marker));
  // The current Chat home rotates its greeting per tab, so greetings are not
  // stable identity.  Its temporary-chat control and Chat/Work composer-mode
  // chooser are ordinary-Chat controls; require both so an arbitrary page
  // with an editor is still UNKNOWN.
  const temporaryChatControls = controlText('button');
  const generalTemporaryChat = [
    '임시 채팅', 'Temporary chat',
  ].some((marker) => text.includes(marker) || temporaryChatControls.includes(marker));
  const generalChatHomeRoute = String(globalThis.location?.pathname || '') === '/';
  const legacyGeneralChat = generalWelcome && generalNavigation;
  const currentGeneralChatHome = generalTemporaryChat && generalChatHomeRoute;
  if (hasEditor && (legacyGeneralChat || currentGeneralChatHome)) {
    return Object.freeze({
      kind: 'GENERAL_CHAT',
      evidence: Object.freeze({ schema: 1, hasEditor, markers: Object.freeze([
        ...(legacyGeneralChat
          ? ['GENERAL_CHAT_WELCOME', 'GENERAL_CHAT_NAVIGATION']
          : ['GENERAL_CHAT_TEMPORARY', 'GENERAL_CHAT_HOME_ROUTE']),
      ]) }),
    });
  }
  return Object.freeze({
    kind: 'UNKNOWN',
    evidence: Object.freeze({ schema: 1, hasEditor, markers: Object.freeze([]), signals: Object.freeze({
      generalTemporaryChat, generalChatHomeRoute,
    }) }),
  });
}

// Read-only product-surface observation for Monitor. Chat and Work share URLs,
// so this deliberately relies only on an active mode control or known surface
// evidence; anything else remains UNKNOWN.
function observeConversationSurface() {
  const classified = classifyNewChatSurface();
  if (classified.kind === 'CODEX_TASK') return Object.freeze({ kind: 'CODEX', source: 'CODEX_MARKERS' });
  const selected = Array.from(document.querySelectorAll('[role="tab"][aria-selected="true"],button[aria-pressed="true"],[role="radio"][aria-checked="true"]'))
    .map((element) => String(element?.textContent || element?.getAttribute?.('aria-label') || '').replace(/\s+/g, ' ').trim().toLowerCase());
  if (selected.some((text) => text === 'work' || text === '워크')) return Object.freeze({ kind: 'WORK', source: 'ACTIVE_MODE_CONTROL' });
  if (selected.some((text) => text === 'chat' || text === '챗')) return Object.freeze({ kind: 'CHAT', source: 'ACTIVE_MODE_CONTROL' });
  if (classified.kind === 'GENERAL_CHAT') return Object.freeze({ kind: 'CHAT', source: 'GENERAL_CHAT_EVIDENCE' });
  return Object.freeze({ kind: 'UNKNOWN', source: 'NO_STABLE_MODE_EVIDENCE' });
}

async function waitForNewChatSurface(timeoutMs = 4000) {
  const initial = classifyNewChatSurface();
  if (initial.kind !== 'UNKNOWN' || !document.body || typeof MutationObserver !== 'function') {
    return initial;
  }
  return new Promise((resolve) => {
    let settled = false;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      observer.disconnect();
      clearTimeout(timer);
      resolve(value);
    };
    const observe = () => {
      const surface = classifyNewChatSurface();
      if (surface.kind !== 'UNKNOWN') finish(surface);
    };
    const observer = new MutationObserver(observe);
    const timer = setTimeout(() => finish(classifyNewChatSurface()), timeoutMs);
    observer.observe(document.body, { childList: true, subtree: true, characterData: true });
    observe();
  });
}

// Bootstrap exactly one blank ChatGPT tab. The record is stored before the
// click because ChatGPT replaces the blank document while assigning /c/<uuid>.
// sessionStorage survives that same-origin navigation, so the replacement
// document can prove the exact first user turn without a second submission.
async function executeNewChatBootstrap(message) {
  const relayId = String(message?.relayId || '').trim();
  const text = String(message?.text || '');
  const textSha256 = String(message?.textSha256 || '').trim();
  if (!relayId || !text || text.length > 12000
      || !/^[a-f0-9]{64}$/.test(textSha256)
      || await newChatTextSha256(text) !== textSha256) {
    return { ok: false, submitted: false, effectState: 'NOT_APPLIED',
      error: 'NEW_CHAT_BOOTSTRAP_ARGUMENT_INVALID' };
  }
  const surface = await waitForNewChatSurface();
  if (surface.kind !== 'GENERAL_CHAT') {
    return { ok: false, submitted: false, effectState: 'NOT_APPLIED',
      surfaceKind: surface.kind, surfaceEvidence: surface.evidence,
      error: surface.kind === 'CODEX_TASK'
        ? 'NEW_CHAT_SURFACE_CODEX_TASK' : 'NEW_CHAT_SURFACE_UNKNOWN' };
  }
  if (currentConversationKey() || getMessageUnits('user').length
      || getConversationTurns().length) {
    return { ok: false, submitted: false, effectState: 'NOT_APPLIED',
      error: 'NEW_CHAT_BOOTSTRAP_TAB_NOT_BLANK' };
  }
  const prior = loadRelayExecution();
  if (prior?.relayId) {
    if (prior.relayId === relayId && prior.requestTextSha256 === textSha256) {
      return { ok: true, submitted: prior.phase !== 'submit-intent', replayed: true,
        relayId, conversationKey: String(prior.conversationKey || '') };
    }
    return { ok: false, submitted: false, effectState: 'NOT_APPLIED',
      error: 'NEW_CHAT_BOOTSTRAP_TAB_BUSY' };
  }
  const record = {
    relayId,
    conversationKey: '',
    submittedText: RelayCore.normalizeMessageText(text),
    requestTextSha256: textSha256,
    beforeTurnKeys: [],
    routeTurnKey: '',
    bootstrapCreatedTab: true,
    ...(message.submissionOnly === true ? { submissionOnly: true } : {}),
    phase: 'submit-intent',
  };
  saveRelayExecution(record);
  try {
    const submission = await sendPrompt(text, record, false);
    const persisted = loadRelayExecution() || record;
    persisted.requestTextSha256 = textSha256;
    persisted.bootstrapCreatedTab = true;
    saveRelayExecution(persisted);
    return { ok: true, submitted: true, relayId,
      conversationKey: String(persisted.conversationKey || currentConversationKey() || ''),
      beforeAssistantCount: Number(submission?.beforeCount || 0) };
  } catch (error) {
    const persisted = loadRelayExecution();
    const code = String(error?.message || error || 'NEW_CHAT_BOOTSTRAP_FAILED');
    // Missing intent is not affirmative evidence that a click did not happen.
    const preSubmit = persisted?.relayId === relayId
      && persisted.requestTextSha256 === textSha256 && persisted.phase === 'submit-intent';
    const occupied = preSubmit && code === 'RELAY_COMPOSER_NOT_EMPTY';
    if (occupied) clearRelayExecution(relayId); // only our non-activated record; leave the draft untouched
    return { ok: false, submitted: false,
      effectState: preSubmit ? 'NOT_APPLIED' : 'UNKNOWN',
      notAppliedProof: occupied ? { stage: 'BEFORE_ACTIVATION', relayId, textSha256, reason: code } : null,
      error: code };
  }
}

async function readNewChatBootstrapStatus(message) {
  const relayId = String(message?.relayId || '').trim();
  const textSha256 = String(message?.textSha256 || '').trim();
  const record = loadRelayExecution();
  if (!relayId || record?.relayId !== relayId
      || record?.requestTextSha256 !== textSha256
      || record?.bootstrapCreatedTab !== true) {
    return { ok: false, effectState: 'NOT_APPLIED',
      error: 'NEW_CHAT_BOOTSTRAP_RECORD_MISSING' };
  }
  const conversationKey = currentConversationKey();
  if (record.submissionOnly === true && !['submit-activated', 'submitted', 'completed'].includes(record.phase)) {
    return { ok: true, submitted: false, completed: false, conversationKey,
      pendingReason: 'NEW_CHAT_ACTIVATION_INTENT_UNVERIFIED' };
  }
  if (!conversationKey) {
    return { ok: true, submitted: false, completed: false, conversationKey: '' };
  }
  const routed = resolveRoutedTurn(record);
  if (!routed.ok || !routed.turnKey) {
    return { ok: true, submitted: false, completed: false, conversationKey,
      pendingReason: String(routed.reason || 'NEW_CHAT_ROUTE_PENDING') };
  }
  // A matching DOM label alone is not an authenticated submission proof.
  // Verify the rendered user content against the operation's exact digest
  // before persisting SUBMITTED or allowing the domain receipt to advance.
  const renderedUserText = turnUserText(routed.turn);
  if (!renderedUserText || await newChatTextSha256(renderedUserText) !== textSha256) {
    return { ok: true, submitted: false, completed: false, conversationKey,
      pendingReason: 'NEW_CHAT_RENDERED_USER_HASH_MISMATCH' };
  }
  record.conversationKey = conversationKey;
  record.routeTurnKey = routed.turnKey;
  record.phase = 'submitted';
  saveRelayExecution(record);
  if (turnIsGenerating(routed.turn) || isGenerating()) {
    return { ok: true, submitted: true, completed: false, conversationKey, userTurnKey: routed.turnKey, userTextSha256: textSha256 };
  }
  try {
    const reply = recoverCompletedReplyFromDom(record);
    record.phase = 'completed';
    saveRelayExecution(record);
    return { ok: true, submitted: true, completed: true,
      conversationKey, reply, userTurnKey: routed.turnKey, userTextSha256: textSha256 };
  } catch (error) {
    return { ok: true, submitted: true, completed: false, conversationKey,
      userTurnKey: routed.turnKey, userTextSha256: textSha256,
      pendingReason: String(error?.message || error || 'NEW_CHAT_REPLY_PENDING') };
  }
}

function currentConversationKey() {


  return RelayCore.conversationKey(location.href);


}


const RELAY_EXECUTION_KEY = 'relayActiveExecutionV1';
// Only exact durable-receipt retirement adds an ID. Late collectors in this
// document must not resurrect it after a new relay has entered the composer.
const retiredRelayExecutions = new Set();


function loadRelayExecution() { try { return JSON.parse(sessionStorage.getItem(RELAY_EXECUTION_KEY) || 'null'); } catch (_) { return null; } }


function saveRelayExecution(value) { if (retiredRelayExecutions.has(value?.relayId)) return; try { sessionStorage.setItem(RELAY_EXECUTION_KEY, JSON.stringify(value)); } catch (_) {} }


function clearRelayExecution(relayId) { const current=loadRelayExecution(); if (!relayId || current?.relayId===relayId) try { sessionStorage.removeItem(RELAY_EXECUTION_KEY); } catch (_) {} }


const RELAY_DEFERRED_QUEUE_KEY = 'relayDeferredQueueV1';


function loadDeferredRelayQueue() { try { const q=JSON.parse(sessionStorage.getItem(RELAY_DEFERRED_QUEUE_KEY) || '[]'); return Array.isArray(q) ? q : []; } catch (_) { return []; } }


function recoverCompletedReplyFromDom(record) {
  const routed = resolveRoutedTurn(record);
  if (!routed.ok) throw new Error(`RELAY_RECOVERY_DOM_UNKNOWN:${routed.reason}`);
  if (!submittedPromptMatchesTurn(record, routed.turn)) throw new Error('RELAY_RECOVERY_PROMPT_IDENTITY_MISMATCH');
  if (turnGenerationInterrupted(routed.turn)) throw new Error('RELAY_RECOVERY_ASSISTANT_INTERRUPTED');

  const completeState = turnCompletionState(routed.turn) === 'complete';
  const completionUiReady = !!routed.turn.querySelector(
    'button[data-testid="copy-turn-action-button"],button[data-testid*="copy"],button[aria-label="Copy"],button[aria-label="복사"],button[aria-label="복사하기"]'
  );
  // ChatGPT can leave an inert stop control in the document after a completed
  // background turn.  Treat it as stale only when the exact routed turn has
  // both independent terminal signals.  Otherwise recovery remains fail-closed.
  const exactTurnTerminal = completeState && completionUiReady;
  if (!exactTurnTerminal && turnIsGenerating(routed.turn)) {
    throw new Error('RELAY_RECOVERY_ASSISTANT_STILL_STREAMING');
  }

  const candidates = assistantCandidatesForTurn(routed.turn);
  const selected = RelayCore.selectAssistantCandidate(candidates);
  if (!selected.ok) throw new Error(`RELAY_RECOVERY_DOM_UNKNOWN:${selected.reason}`);

  if (!completeState && !completionUiReady) throw new Error('RELAY_RECOVERY_FINAL_STATE_UNKNOWN');
  return selected.candidate.text;
}

function normalizedUiText(value) { return String(value || '').replace(/\s+/g, ' ').trim(); }
