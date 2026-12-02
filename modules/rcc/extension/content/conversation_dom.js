const RCC_BUILD_VERSION = '2026-11-09-rcc-dot-title-rename-v1';

function editorCandidates() {


  return [


    '#prompt-textarea',


    'div[contenteditable="true"][data-virtualkeyboard="true"]',


    'textarea[name="prompt-textarea"]',


    'form div[contenteditable="true"][role="textbox"]'


  ];


}


function isUsableEditor(editor) {
  if (!editor.isConnected || editor.disabled || editor.readOnly
      || editor.closest('[hidden], [inert], [aria-hidden="true"]')
      || editor.getClientRects().length === 0) return false;
  const style = window.getComputedStyle(editor);
  if (style.visibility !== 'visible') return false;
  return typeof editor.checkVisibility !== 'function'
    || editor.checkVisibility({opacityProperty: true, visibilityProperty: true});
}

function getEditor() {
  for (const selector of editorCandidates()) {
    const editors = Array.from(document.querySelectorAll(selector)).filter(isUsableEditor);
    if (!editors.length) continue;
    const focused = editors.filter(editor => editor.contains(document.activeElement));
    if (focused.length === 1) return focused[0];
    return editors.length === 1 ? editors[0] : null;
  }
  return null;
}

// ChatGPT can leave a complete former pane mounted under a display:none shell.
// Apply visibility only to the pane and its ancestors. Individual turns in the
// current pane may be collapsed, virtualized or outside the viewport.
function conversationMessageRoot() {
  const selector = 'main,[role="main"]';
  const panes = [...document.querySelectorAll(selector)];
  if (!panes.length) return document;
  const shown = panes.filter(pane => {
    for (let node = pane; node; node = node.parentElement) {
      if (getComputedStyle(node).display === 'none') return false;
    }
    return true;
  });
  if (shown.length !== 1) return null;
  if (panes.length === 1) return document;
  const active = shown[0];
  // A nested inactive pane or an unowned message cannot safely be
  // distinguished from a genuine second turn with this layout.
  if (panes.some(other => other !== active && active.contains(other))) return null;
  const evidence = ':is([data-turn-key],[data-content-search-turn-key],[data-testid^="conversation-turn-"],'
    + '[data-message-author-role],[data-user-message-bubble="true"],[data-markdown-text-style="assistant-message"],'
    + '[data-content-search-unit-key],[data-chatgpt-search-unit-key])';
  if (document.querySelector(evidence + ':not(main,[role="main"],main *,[role="main"] *)')) return null;
  return active;
}

function conversationObserveRoot() {
  const root = conversationMessageRoot();
  if (root !== document) return root;

  const main = document.querySelector('main') || document.querySelector('[role="main"]');

  if (main) return main;

  const turn = document.querySelector('[data-turn-key], [data-content-search-turn-key], [data-testid^="conversation-turn-"], [data-message-author-role="assistant"], [data-message-author-role="user"]');

  return turn?.closest?.('main') || turn?.parentElement || null;

}


function canonicalMessageUnit(node, role) {
  if (!(node instanceof Element)) return null;
  if (node.matches(`[data-message-author-role="${role}"]`)) {
    const semanticUnits = Array.from(node.querySelectorAll(
      `[data-content-search-unit-key$=":${role}"],[data-chatgpt-search-unit-key$=":${role}"]`
    ));
    if (semanticUnits.length === 1) return canonicalMessageUnit(semanticUnits[0], role);
  }
  const semanticSelector =
    `[data-content-search-unit-key$=":${role}"],[data-chatgpt-search-unit-key$=":${role}"]`;
  const unit = node.closest(semanticSelector);
  if (unit && role === 'user') {
    // ChatGPT can nest its search unit in a second wrapper carrying the
    // same user key. Collapse only this ancestor chain, never sibling turns.
    const key = unit.getAttribute('data-content-search-unit-key')
      || unit.getAttribute('data-chatgpt-search-unit-key');
    let canonical = unit;
    for (let parent = unit.parentElement?.closest(semanticSelector); parent;
         parent = parent.parentElement?.closest(semanticSelector)) {
      const parentKey = parent.getAttribute('data-content-search-unit-key')
        || parent.getAttribute('data-chatgpt-search-unit-key');
      if (parentKey !== key) break;
      canonical = parent;
    }
    return canonical;
  }
  if (unit) return unit;
  if (role === 'assistant') return node;
  return node.closest('[data-message-author-role="user"]')
    || node.closest('[data-user-message-bubble="true"]') || node;
}


function messageUnitRole(node) {
  if (!(node instanceof Element)) return '';
  const unit = node.matches('[data-content-search-unit-key],[data-chatgpt-search-unit-key]')
    ? node
    : node.closest('[data-content-search-unit-key],[data-chatgpt-search-unit-key]');
  return RelayCore.messageRoleFromEvidence({
    legacyRole: node.getAttribute('data-message-author-role') || node.closest('[data-message-author-role]')?.getAttribute('data-message-author-role') || '',
    unitKey: unit?.getAttribute('data-content-search-unit-key') || unit?.getAttribute('data-chatgpt-search-unit-key') || '',
    markdownStyle: node.getAttribute('data-markdown-text-style') || node.querySelector?.('[data-markdown-text-style]')?.getAttribute('data-markdown-text-style') || '',
    userBubble: node.matches('[data-user-message-bubble="true"]') || !!node.querySelector?.('[data-user-message-bubble="true"]')
  });
}


function getMessageUnits(role, root = conversationMessageRoot() || document) {
  const selectors = role === 'assistant'
    ? ['[data-message-author-role="assistant"]', '[data-content-search-unit-key$=":assistant"]', '[data-chatgpt-search-unit-key$=":assistant"]', '[data-markdown-text-style="assistant-message"]']
    : ['[data-message-author-role="user"]', '[data-content-search-unit-key$=":user"]', '[data-chatgpt-search-unit-key$=":user"]', '[data-user-message-bubble="true"]'];
  const seen = new Set();
  const units = [];
  // A single selector-list query preserves DOM order. Traversing selectors
  // individually grouped old and new assistant turns by markup variant,
  // allowing an earlier turn to appear last and be misread as the latest.
  for (const node of root.querySelectorAll(selectors.join(', '))) {
    const unit = canonicalMessageUnit(node, role);
    if (!unit || seen.has(unit) || messageUnitRole(unit) !== role) continue;
    seen.add(unit);
    units.push(unit);
  }
  return units;
}


function getConversationTurns(root = conversationMessageRoot() || document) {
  const seen = new Set();
  const turns = [];
  for (const node of root.querySelectorAll('[data-turn-key], [data-content-search-turn-key], [data-testid^="conversation-turn-"]')) {
    const keyedDescendants = Array.from(node.querySelectorAll?.('[data-turn-key]') || []);
    const turn = node.matches('[data-turn-key]')
      ? node
      : node.closest('[data-turn-key]')
        || (keyedDescendants.length === 1 ? keyedDescendants[0] : node);
    if (seen.has(turn)) continue;
    seen.add(turn);
    turns.push(turn);
  }
  // New ChatGPT DOM builds can expose a stable semantic user unit before
  // its enclosing turn wrapper. Admit only the role-keyed user unit not
  // already represented by a turn; exact-text/uniqueness gates still apply.
  const wrapperSelector =
    '[data-turn-key], [data-content-search-turn-key], [data-testid^="conversation-turn-"]';
  for (const unit of root.querySelectorAll(
    '[data-content-search-unit-key$=":user"], [data-chatgpt-search-unit-key$=":user"]'
  )) {
    if (!unit.matches('[data-content-search-unit-key$=":user"], [data-chatgpt-search-unit-key$=":user"]')
        || unit.closest(wrapperSelector) || messageUnitRole(unit) !== 'user'
        || !turnIdentity(unit) || seen.has(unit)) continue;
    seen.add(unit);
    turns.push(unit);
  }
  return turns;
}

function turnIdentity(turn) {
  if (!(turn instanceof Element)) return '';
  return turn.getAttribute('data-turn-key')
    || turn.getAttribute('data-content-search-turn-key')
    || turn.getAttribute('data-testid')
    || turn.getAttribute('data-content-search-unit-key')
    || turn.getAttribute('data-chatgpt-search-unit-key')
    || '';
}

function messageUnitIdentity(unit) {
  if (!(unit instanceof Element)) return '';
  // Prefer the semantic message-unit key. Enclosing fallback turn numbers are
  // positional and can be renumbered when ChatGPT rebuilds the page, while
  // the role-keyed unit remains the exact user/assistant identity observed by
  // the RCC content script.
  return unit.getAttribute('data-content-search-unit-key')
    || unit.getAttribute('data-chatgpt-search-unit-key')
    || turnIdentity(unit.closest(
      '[data-turn-key], [data-content-search-turn-key], [data-testid^="conversation-turn-"]'
    ) || unit);
}


function messageUnitText(node, role) {
  if (!(node instanceof Element)) return '';
  const content = role === 'assistant'
    ? node.querySelector('[data-markdown-text-style="assistant-message"], [data-message-author-role="assistant"] .markdown, .markdown') || node
    : node.querySelector('[data-user-message-bubble="true"], [data-message-author-role="user"]') || node;
  if (role === 'user') {
    // Long prompts are collapsed with an in-bubble "Show more" button.  That
    // UI chrome is not part of the submitted prompt identity.
    const clone = content.cloneNode(true);
    clone.querySelectorAll('button,[role="button"],[contenteditable="true"]').forEach((item) => item.remove());
    // Collapsed-message decoration is a sibling of the full text container,
    // not user text. Preserve literal ellipses and all unknown DOM shapes.
    clone.querySelectorAll('[data-search-result-target] + span[aria-hidden="true"]').forEach((item) => {
      if (item.textContent === '…') item.remove();
    });
    return RelayCore.normalizeMessageText(logicalUserCloneText(clone));
  }
  return RelayCore.normalizeMessageText(content.innerText || content.textContent || '');
}


// A bare mirror or the same durable key may describe the current turn.
// A different keyed copy could instead be a second submitted instruction.
function conflictingPaneSource(root, unit) {
  if (root === document || !unit) return false;
  const text = messageUnitText(unit, 'user');
  const key = messageUnitIdentity(unit);
  const copies = getMessageUnits('user', document).filter(other =>
    !root.contains(other) && messageUnitText(other, 'user') === text);
  return copies.length > 1 || copies.some(other => {
    const otherKey = messageUnitIdentity(other);
    return otherKey && otherKey !== key;
  });
}

function getAssistantNodes() {


  return getMessageUnits('assistant');


}

// Only the selected origin-confirmation read asks for this digest. The
// last assistant segment can already be a tool placeholder by this point.
async function visibleSoloProgressSha256(latestUser, assistants) {
  if (!latestUser?.isConnected) return '';
  const markers = new Set();
  const prose = '[data-markdown-text-style="assistant-message"],.markdown';
  const excluded = '[inert],[hidden],[aria-hidden="true"],pre,code,details,button,[role="button"],'
    + '[data-message-author-role="tool"],[data-message-author-role="user"],[data-user-message-bubble="true"]';
  let segments = 0;
  for (const unit of assistants) {
    if (!(latestUser.compareDocumentPosition(unit) & Node.DOCUMENT_POSITION_FOLLOWING)
        || latestUser.contains(unit) || !unit.isConnected) continue;
    if (++segments > 24) return '';
    const bodies = unit.matches(prose) ? [unit] : [...unit.querySelectorAll(prose)];
    if (!bodies.length && unit.matches('[data-message-author-role="assistant"]') && !unit.childElementCount) bodies.push(unit);
    if (bodies.length > 24) return '';
    for (const body of bodies) {
      if (body.closest(excluded)) continue;
      const text = body.innerText || '';
      if (text.length > 12000) return '';
      const lines = new Set(RelayCore.normalizeMessageText(text).split('\n').filter(
        line => /^BCT 시작 확인 [a-f0-9]{32}$/.test(line)));
      if (!lines.size) continue;
      const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
      let inspected = 0;
      for (let node; (node = walker.nextNode());) {
        if (++inspected > 1024) return '';
        const element = node.parentElement;
        if (element.closest(excluded) || !element.checkVisibility?.({opacityProperty: true, visibilityProperty: true})) continue;
        const range = document.createRange();
        range.selectNodeContents(node);
        if (![...range.getClientRects()].some(rect => rect.width > 0 && rect.height > 0)) continue;
        for (const line of lines) {
          if (node.textContent.includes(line)) markers.add(line);
        }
      }
    }
    if (markers.size > 1) return '';
  }
  return markers.size === 1 ? newChatTextSha256([...markers][0]) : '';
}


function lastAssistantNode() {


  const nodes = getAssistantNodes();


  return nodes.length ? nodes[nodes.length - 1] : null;


}


const turnWrapperSelector = '[data-turn-key],[data-content-search-turn-key],[data-testid^="conversation-turn-"]';
const copyActionSelector = 'button[data-testid*="copy"],button[aria-label="Copy"],'
  + 'button[aria-label="복사"],button[aria-label="복사하기"]';

function hasCompletionAction(node = lastAssistantNode()) {
  const scope = node?.closest(turnWrapperSelector) || node?.parentElement || node;
  return !!scope?.querySelector(copyActionSelector);
}


function lastAssistantText() {


  const nodes = getAssistantNodes();


  if (!nodes.length) return '';


  const node = nodes[nodes.length - 1];


  return messageUnitText(node, 'assistant');


}


function messageIdentityEvidence(unit) {
  if (!(unit instanceof Element)) return { messageId: '', conflict: false };
  const ids = [];
  const selectionId = unit.getAttribute('data-chatgpt-selection-message-id')
    || unit.querySelector('[data-chatgpt-selection-message-id]')?.getAttribute('data-chatgpt-selection-message-id');
  const dilId = unit.getAttribute('data-dil-message-id')
    || unit.querySelector('[data-dil-message-id]')?.getAttribute('data-dil-message-id');
  const searchIds = String(unit.getAttribute('data-chatgpt-search-message-ids') || '').split(/\s+/).filter(Boolean);
  if (selectionId) ids.push(selectionId);
  if (dilId) ids.push(dilId);
  ids.push(...searchIds);
  const unique = Array.from(new Set(ids));
  return { messageId: unique[0] || '', conflict: unique.length > 1 };
}


function assistantCandidatesForTurn(turn) {
  const units = getMessageUnits('assistant', turn).filter((unit) => isVisible(unit));
  const leafUnits = units.filter((unit) =>
    !units.some((other) => other !== unit && unit.contains(other))
  );
  const finalUnits = leafUnits.length ? [leafUnits[leafUnits.length - 1]] : [];
  return finalUnits.map((unit) => {
    const identity = messageIdentityEvidence(unit);
    const unitKey = unit.getAttribute('data-content-search-unit-key') || unit.getAttribute('data-chatgpt-search-unit-key') || '';
    const markdownStyle = unit.getAttribute('data-markdown-text-style')
      || unit.querySelector('[data-markdown-text-style]')?.getAttribute('data-markdown-text-style')
      || '';
    const semanticAncestor = unit.closest(
      '[data-message-author-role="assistant"],[data-content-search-unit-key$=":assistant"],[data-chatgpt-search-unit-key$=":assistant"],[data-markdown-text-style="assistant-message"]'
    );
    const legacyRole = unit.getAttribute('data-message-author-role')
      || unit.querySelector('[data-message-author-role]')?.getAttribute('data-message-author-role')
      || semanticAncestor?.getAttribute('data-message-author-role')
      || '';
    const ancestorUnitKey = semanticAncestor?.getAttribute('data-content-search-unit-key')
      || semanticAncestor?.getAttribute('data-chatgpt-search-unit-key')
      || '';
    const ancestorMarkdownStyle = semanticAncestor?.getAttribute('data-markdown-text-style') || '';
    const roleEvidenceCount = Number(legacyRole === 'assistant')
      + Number(/(?:^|:)assistant$/i.test(unitKey) || /(?:^|:)assistant$/i.test(ancestorUnitKey))
      + Number(markdownStyle === 'assistant-message' || ancestorMarkdownStyle === 'assistant-message');
    return {
      messageId: identity.messageId,
      messageIdConflict: identity.conflict,
      text: messageUnitText(unit, 'assistant'),
      roleEvidenceCount
    };
  });
}


function turnUserText(turn) {
  if (turn?.matches?.('[data-content-search-unit-key$=":user"], [data-chatgpt-search-unit-key$=":user"]')
      && messageUnitRole(turn) === 'user') {
    return messageUnitText(turn, 'user');
  }
  const users = getMessageUnits('user', turn);
  if (users.length !== 1) return '';
  return messageUnitText(users[0], 'user');
}


async function exactUserTurnsBySubmittedSha256(expectedHash) {
  const hash = String(expectedHash || '').trim().toLowerCase();
  if (!/^[a-f0-9]{64}$/.test(hash)) return [];
  const matches = [];
  for (const turn of getConversationTurns()) {
    const rendered = turnUserText(turn);
    if (!rendered || rendered.length > 12000) continue;
    if (await newChatTextSha256(rendered) === hash) matches.push(turn);
  }
  return matches;
}


function turnCompletionState(turn) {
  return String(turn?.getAttribute?.('data-talvt-turn-state')
    || turn?.querySelector?.('[data-talvt-turn-state]')?.getAttribute('data-talvt-turn-state')
    || '').trim().toLowerCase();
}


function latestConversationTurnHasTerminalProof() {
  const turns = getConversationTurns();
  const turn = turns.length ? turns[turns.length - 1] : null;
  const assistant = lastAssistantNode();
  if (!turn || !assistant) return false;
  if (turn !== assistant && !turn.contains?.(assistant)) return false;
  return turnCompletionState(turn) === 'complete' && hasCompletionAction();
}


function turnHasStopAction(turn) {
  return !!turn?.querySelector?.('button[data-testid="stop-button"],button[aria-label="Stop streaming"],button[aria-label="Stop"],button[aria-label="\uC911\uC9C0"],button[aria-label*="\uC751\uB2F5 \uC911\uC9C0"]');
}


function turnGenerationInterrupted(turn) {
  const state = turnCompletionState(turn);
  if (/^(interrupted|cancelled|canceled|error|failed)$/.test(state)) return true;
  const buttons = Array.from(turn?.querySelectorAll?.('button') || []);
  return buttons.some((button) => /continue generating|continue response|\uACC4\uC18D \uC0DD\uC131|\uC751\uB2F5 \uACC4\uC18D/i.test([
    button.getAttribute('aria-label'), button.getAttribute('title'), button.textContent
  ].filter(Boolean).join(' ')));
}

function turnIsGenerating(turn) {
  if (!turn) return false;
  if (turnHasStopAction(turn)) return true;
  const state = turnCompletionState(turn);
  if (/^(streaming|generating|in_progress|in-progress|running)$/.test(state)) return true;
  return !!turn.querySelector?.('.result-streaming, [data-message-status="streaming"]');
}


function submittedPromptMatchesTurn(record, turn) {
  const rendered = record?.soloApp ? soloWakeRenderedBody(turn, record.soloApp) : turnUserText(turn);
  const submitted = RelayCore.normalizeMessageText(record?.submittedText || '');
  if (!rendered || !submitted) return false;
  if (rendered === submitted) return true;
  const inlineCodeRendered = RelayCore.normalizeMessageText(
    submitted.replace(/`([^`\r\n]+)`/g, '$1')
  );
  if (rendered === inlineCodeRendered) return true;
  // Markdown rendering can replace blank-line/block boundaries with nested
  // DOM blocks. Compare the logical text only after preserving the exact and
  // inline-code paths above. The before-turn fence and unique-match rule still
  // prevent a different or duplicated user turn from acquiring provenance.
  const canonical = (value) => RelayCore.normalizeMessageText(value).replace(/\s+/g, ' ');
  return canonical(rendered) === canonical(submitted)
    || canonical(rendered) === canonical(inlineCodeRendered);
}


function resolveRoutedTurn(record) {
  const submittedText = RelayCore.normalizeMessageText(record.submittedText || '');
  if (!submittedText) return { ok: false, terminal: true, reason: 'ROUTE_PROMPT_IDENTITY_MISSING' };
  const currentKey = currentConversationKey();
  const turns = getConversationTurns();
  const before = new Set(Array.isArray(record.beforeTurnKeys) ? record.beforeTurnKeys : []);
  const matches = turns.filter((turn) => !before.has(turnIdentity(turn)) && submittedPromptMatchesTurn(record, turn));
  if (!record?.conversationKey || currentKey !== record.conversationKey) {
    // A first message starts on the blank route and ChatGPT may replace the
    // provisional document/route while the exact submitted turn is rendering.
    // Rebind only a genuinely blank bootstrap with one exact new user turn.
    // The route UUID can appear before that user turn is mounted in the DOM;
    // that narrow, initial gap is pending rather than an identity failure.
    const bootstrapRebind = record?.bootstrapCreatedTab === true
      && currentKey && before.size === 0;
    // A blank bootstrap cannot adopt a mixed conversation, even when one
    // candidate matches the submitted prompt exactly.
    const visibleUserTurns = turns.filter((turn) => !!turnUserText(turn));
    if (bootstrapRebind && visibleUserTurns.length > 1) {
      return { ok: false, terminal: true, reason: 'CONVERSATION_IDENTITY_CHANGED' };
    }
    // A blank-route submission can acquire its UUID before the exact user
    // turn is mounted. Do not classify that interim state as a different
    // conversation. Never promote without one unique exact matching turn.
    // A provisional assistant/route container can mount before the exact user
    // turn. Wait only while no user text is visible; a different user turn
    // remains a terminal identity mismatch. Never infer submission from a UUID.
    const noUserTurnMounted = turns.length === 0
      || turns.every((turn) => !turnUserText(turn));
    if (bootstrapRebind && matches.length === 0 && noUserTurnMounted) {
      return { ok: false, terminal: false, reason: 'BOOTSTRAP_ROUTE_TURN_PENDING' };
    }
    if (!bootstrapRebind || matches.length !== 1) {
      return { ok: false, terminal: true, reason: 'CONVERSATION_IDENTITY_CHANGED' };
    }
    record.conversationKey = currentKey;
    record.routeTurnKey = '';
  }
  if (record.routeTurnKey) {
    const exact = turns.filter((turn) => turnIdentity(turn) === record.routeTurnKey);
    if (exact.length !== 1) return { ok: false, terminal: false, reason: 'ROUTE_TURN_NOT_FOUND' };
    if (!submittedPromptMatchesTurn(record, exact[0])) return { ok: false, terminal: true, reason: 'ROUTE_TURN_USER_MISMATCH' };
    return { ok: true, turn: exact[0], turnKey: record.routeTurnKey };
  }
  if (matches.length > 1) return { ok: false, terminal: true, reason: 'ROUTE_TURN_AMBIGUOUS' };
  if (matches.length !== 1) return { ok: false, terminal: false, reason: 'ROUTE_TURN_NOT_RESOLVED' };
  return { ok: true, turn: matches[0], turnKey: turnIdentity(matches[0]) };
}


function logicalUserCloneText(root) {
  // A submitted multi-line Markdown prompt can be replaced by nested
  // paragraph/list DOM before RCC observes the user turn. textContent glues
  // those blocks together and omits list markers, losing exact operation
  // provenance. Reconstruct only rendered layout semantics; uniqueness and
  // before-turn fences remain mandatory.
  const blockTags = new Set([
    'ADDRESS', 'ARTICLE', 'ASIDE', 'BLOCKQUOTE', 'DIV', 'DL', 'FIELDSET',
    'FIGCAPTION', 'FIGURE', 'FOOTER', 'FORM', 'H1', 'H2', 'H3', 'H4',
    'H5', 'H6', 'HEADER', 'HR', 'LI', 'MAIN', 'NAV', 'OL', 'P', 'PRE',
    'SECTION', 'TABLE', 'UL'
  ]);
  const childrenOf = (node) => Array.from(node?.childNodes || node?.children || []);
  const tagOf = (node) => String(node?.tagName || '').toUpperCase();
  const walk = (node) => {
    if (typeof node === 'string') return node;
    if (Number(node?.nodeType) === 3) return String(node.nodeValue || '');
    const tag = tagOf(node);
    if (tag === 'BR') return '\n';
    let value = '';
    let previousBlock = false;
    childrenOf(node).forEach((child, index) => {
      const childTag = tagOf(child);
      const childBlock = blockTags.has(childTag);
      let part = walk(child);
      if (childTag === 'LI') {
        if (tag === 'UL') part = '- ' + part;
        else if (tag === 'OL') part = String(index + 1) + '. ' + part;
      }
      if (value && part && (previousBlock || childBlock)) value += '\n';
      value += part;
      previousBlock = childBlock;
    });
    return value;
  };
  return walk(root);
}


function exactSubmittedSourceForUnit(record, unit) {
  if (!record?.submittedText || !(unit instanceof Element)) return null;
  const routed = resolveRoutedTurn(record);
  if (!routed.ok || !(routed.turn instanceof Element)) return null;
  const wrapperSelector =
    '[data-turn-key], [data-content-search-turn-key], [data-testid^="conversation-turn-"]';
  const unitTurn = unit.closest(wrapperSelector) || unit;
  if (routed.turn !== unitTurn
      && !routed.turn.contains?.(unit)
      && !unitTurn.contains?.(routed.turn)) return null;
  const plainRecord = record.soloApp ? {...record, soloApp: null} : null;
  const matches = getConversationTurns().filter((turn) =>
    submittedPromptMatchesTurn(record, turn) || (plainRecord && submittedPromptMatchesTurn(plainRecord, turn)));
  if (matches.length !== 1 || matches[0] !== routed.turn) return null;
  return {
    submittedText: RelayCore.normalizeMessageText(record.submittedText),
    occurrenceCount: 1,
    turnKey: routed.turnKey,
  };
}


function isVisible(node) {


  return !!(node && node.getClientRects().length > 0 && getComputedStyle(node).visibility !== 'hidden');


}


function connectionProblem() {
  if (typeof navigator !== 'undefined' && navigator.onLine === false) {
    return { disconnected: true, reason: 'browser-offline', message: 'navigator.onLine=false' };
  }
  const selectors = [
    '[role="alert"]',
    '[aria-live="assertive"]',
    '[aria-live="polite"]',
    '[data-sonner-toast]',
    '[data-testid*="toast"]'
  ];
  const patterns = [
    /연결이\s*(?:끊어졌|끊겼|종료되었)/i,
    /네트워크\s*오류/i,
    /재연결\s*중/i,
    /connection\s+lost/i,
    /disconnected/i,
    /network\s+error/i,
    /메시지\s*전송\s*시간이?\s*초과/i,
    /시간이\s*초과되었습니다.*다시\s*시도/i,
    /message\s+(?:sending|send)\s+timed\s+out/i,
    /stream\s+recovery\s+polling\s+timed\s+out/i,
    /reconnecting/i,
    /you(?:'|’)re\s+offline|you\s+are\s+offline/i
  ];
  for (const selector of selectors) {
    for (const node of document.querySelectorAll(selector)) {
      if (node.closest?.('[data-message-author-role],[data-content-search-unit-key]')
        || node.querySelector?.('[data-message-author-role],[data-content-search-unit-key]')) continue;
      const text = String(node.textContent || node.innerText || '').trim();
      if (!text || text.length > 500 || !patterns.some((pattern) => pattern.test(text))) continue;
      return { disconnected: true, reason: 'chatgpt-connection-banner', message: text.slice(0, 240) };
    }
  }
  return { disconnected: false, reason: '', message: '' };
}

function isConnectionHealthy() {
  return connectionProblem().disconnected !== true;
}

async function waitForConnectionRecovery(timeoutMs = 120000) {
  if (isConnectionHealthy()) return { recovered: true, waitedMs: 0 };
  const started = Date.now();
  return new Promise((resolve, reject) => {
    let observer = null;
    let timer = null;
    let settled = false;
    const cleanup = () => {
      try { observer?.disconnect(); } catch (_) {}
      if (timer) clearTimeout(timer);
      try { window.removeEventListener('online', check); } catch (_) {}
    };
    const finish = (error = null) => {
      if (settled) return;
      settled = true;
      cleanup();
      if (error) reject(error);
      else resolve({ recovered: true, waitedMs: Date.now() - started });
    };
    const check = () => {
      if (isConnectionHealthy()) finish();
    };
    observer = new MutationObserver(check);
    observer.observe(document.documentElement, {
      childList: true,
      subtree: true,
      characterData: true,
      attributes: true,
      attributeFilter: ['role','aria-live','data-testid','class']
    });
    window.addEventListener('online', check);
    timer = setTimeout(() => {
      const problem = connectionProblem();
      finish(new Error(`RELAY_CONNECTION_LOST_UNRECOVERED:${problem.reason || 'unknown'}`));
    }, timeoutMs);
    check();
  });
}

function isGenerating() {


  const stopSelectors = [


    'button[data-testid="stop-button"]',

    'button[data-testid*="stop" i]',


    'button[aria-label="Stop streaming"]',


    'button[aria-label="Stop"]',

    'button[aria-label*="stop" i]',


    'button[aria-label="\uC911\uC9C0"]',

    'button[aria-label*="\uC911\uC9C0"]',

    'button[aria-label*="\uBA48\uCDA4"]',


    'button[aria-label*="\uC751\uB2F5 \uC911\uC9C0"]'


  ];


  // Background tabs can report zero client rects. Ignore controls explicitly
  // hidden by CSS, including controls inside a display:none subtree.
  const stopPresent = Array.from(document.querySelectorAll(stopSelectors.join(',')))
    .some((button) => {
      const visibility = getComputedStyle(button).visibility;
      if (visibility === 'hidden' || visibility === 'collapse') return false;
      for (let element = button; element; element = element.parentElement) {
        if (getComputedStyle(element).display === 'none') return false;
      }
      return true;
    });


  const node = lastAssistantNode();


  const streamPresent = !!node && (node.matches('.result-streaming, [data-message-status="streaming"]') ||
    !!node.querySelector('.result-streaming, [data-message-status="streaming"]'));

  if (!stopPresent && !streamPresent) return false;

  // ChatGPT can retain an inert stop/streaming marker after the exact latest
  // turn has completed.  Ignore it only with two independent terminal signals
  // on that same latest turn.  A send arrow or an empty composer is never
  // sufficient to override a genuinely active generation.
  return !latestConversationTurnHasTerminalProof();


}


function currentReasoningObservation() {
  const buttons = Array.from(document.querySelectorAll('button[aria-label]'));
  const selector = buttons.find((button) => {
    const label = String(button.getAttribute('aria-label') || '').trim();
    return /chatgpt/i.test(label) && /model|\uBAA8\uB378/i.test(label);
  });
  if (!selector) {
    return { status: 'UNAVAILABLE', level: '', source: 'chatgpt-model-selector' };
  }
  const exact = selector.querySelector('[data-effort-only="true"]');
  const lines = String(selector.innerText || selector.textContent || '')
    .split(/\r?\n/).map((value) => value.trim()).filter(Boolean);
  const level = String(exact?.textContent || lines.at(-1) || '').trim();
  if (!level || level.length > 32 || /[\r\n\0]/.test(level)) {
    return { status: 'UNAVAILABLE', level: '', source: 'chatgpt-model-selector' };
  }
  return {
    status: 'OBSERVED',
    level,
    source: 'chatgpt-model-selector',
    observedAt: Date.now(),
  };
}


function isSendReady() {


  const selectors = [


    'button[data-testid="send-button"]',


    'button[aria-label="Send"]',


    'button[aria-label="\uBCF4\uB0B4\uAE30"]'


  ];


  return selectors.some((selector) => {


    const button = document.querySelector(selector);


    return button && !button.disabled && button.getClientRects().length > 0;


  });


}

// Only a trusted first submit with the BCT Control chip can arm this
// document-local observation. Never use it as an assistant-response receipt.
let firstSubmit = null;
let firstSubmitAttempted = false;
let firstSubmitReleaseReason = '';
const firstSubmitUuid = '[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}';
const firstSubmitKey = new RegExp('^' + firstSubmitUuid + ':0:user$');
const firstSubmitRoute = new RegExp('^/c/(' + firstSubmitUuid + ')/?$');
const firstSubmitTemporary = new RegExp('^/c/local-chatgpt(?:%3a|:)(' + firstSubmitUuid + ')/?$', 'i');
const submitUserSelector = '[data-user-message-bubble="true"],[data-message-author-role="user"],'
  + '[data-chatgpt-search-unit-key$=":user"],[data-content-search-unit-key$=":user"]';
const submitLifecycleSelector = submitUserSelector + ',[data-talvt-turn-state],button';

function forgetFirstSubmit(reason) {
  if (!firstSubmit) return;
  firstSubmitReleaseReason = reason;
  firstSubmit.observer.disconnect();
  clearTimeout(firstSubmit.timer);
  firstSubmit = null;
}

// A temporary search wrapper may appear before the first durable turn ID.
// Its only use is continuity of the physical bubble, never source evidence.
function observeFirstSubmitKey(record, keyed, temporary, conversation) {
  const turn = keyed.length === 1 ? messageUnitIdentity(keyed[0]) : '';
  const prior = record.provisional || (!record.bound && record.temporaryUnit);
  if (!keyed.length && prior) {
    if (prior.bubble.deref()?.isConnected) return null;
    // A UUID-shaped first user key can already exist on the temporary URL.
    // Keep its hash and require the very same key on the saved conversation.
    record.replacement = {id: crypto.randomUUID(), prior};
    delete record.provisional;
    delete record.temporaryUnit;
  }
  if (!keyed.length) return '';
  if (record.replacement && !record.bound) {
    const bubbles = keyed[0].querySelectorAll('[data-user-message-bubble="true"]');
    if (!conversation || !record.replacement.sawEmpty || !firstSubmitKey.test(turn) ||
        (record.replacement.prior.turn && record.replacement.prior.turn !== turn) ||
        bubbles.length !== 1 || record.alias?.deref()?.isConnected ||
        record.replacement.prior.bubble.deref()?.isConnected) return null;
    return turn;
  }
  if (firstSubmitKey.test(turn)) {
    if (record.turn && record.turn !== turn) return null;
    const bubbles = keyed[0].querySelectorAll('[data-user-message-bubble="true"]');
    if (record.provisional) {
      if ((!conversation && !temporary) || bubbles.length !== 1 ||
          bubbles[0] !== record.provisional.bubble.deref()) return null;
      delete record.provisional;
    }
    if (temporary && bubbles.length === 1) {
      if (record.temporaryUnit && record.temporaryUnit.bubble.deref() !== bubbles[0]) return null;
      record.temporaryUnit ||= {turn, bubble: new WeakRef(bubbles[0])};
    }
    return turn;
  }
  if (record.turn || keyed.length > 2 || !record.alias ||
      (!record.provisional && !temporary)) return null;
  const wrappers = keyed.map(unit => {
    const id = messageUnitIdentity(unit);
    const bubbles = unit.querySelectorAll('[data-user-message-bubble="true"]');
    if (!unit.matches('[data-content-search-unit-key$=":user"],[data-chatgpt-search-unit-key$=":user"]') ||
        id.length > 160 || !id.endsWith(':user') || firstSubmitKey.test(id) ||
        /:[1-9]\d*:user$/.test(id) || bubbles.length !== 1) return null;
    return {unit, id, bubble: bubbles[0]};
  });
  const bubble = wrappers[0]?.bubble;
  if (!bubble || bubble === record.alias.deref() || wrappers.some(item => item?.bubble !== bubble)) return null;
  if (record.provisional) {
    const prior = record.provisional;
    if (prior.bubble.deref() !== bubble || wrappers.length !== prior.wrappers.length ||
        wrappers.some(({unit, id}, i) => prior.wrappers[i].node.deref() !== unit || prior.wrappers[i].id !== id)) return null;
  } else {
    record.provisional = {bubble: new WeakRef(bubble),
      wrappers: wrappers.map(({unit, id}) => ({node: new WeakRef(unit), id}))};
  }
  return '';
}

// A completed progress fragment, hidden toolbar or another turn can coexist
// with the first user's temporary removal. Only its own turn may retire proof.
function firstSubmitTerminalReason(turnKey, user, saved) {
  if (!firstSubmitKey.test(turnKey)) return '';
  const root = conversationObserveRoot();
  if (!root) return '';
  const id = turnKey.slice(0, -':0:user'.length);
  const turn = user?.closest(turnWrapperSelector)
    || root.querySelector(`[data-turn-key="${id}"],[data-content-search-turn-key="${id}"]`);
  const assistant = lastAssistantNode();
  const replyTurn = assistant?.closest(turnWrapperSelector);
  const ownReply = assistant && root.contains(assistant) && ((turn && replyTurn === turn)
    || (messageUnitIdentity(assistant).split(':')[0] === id && (!replyTurn || turnIdentity(replyTurn) === id)));
  const scope = turn || user || (ownReply && assistant);
  if (!scope || !root.contains(scope) || scope.closest('[hidden],[inert],[aria-hidden="true"]')) return '';
  const state = scope.getAttribute('data-talvt-turn-state') || user?.getAttribute('data-talvt-turn-state');
  if (['interrupted', 'error', 'failed', 'cancelled', 'canceled'].includes(state)) return 'TERMINAL_TURN_STATE';
  if (state === 'complete' && (saved || ownReply) && !isGenerating()) return 'TERMINAL_TURN_STATE';
  if (!ownReply || isGenerating()) return '';
  const excluded = '[hidden],[inert],[aria-hidden="true"],pre,code,details,[data-message-author-role="tool"]';
  const action = [...(replyTurn || assistant).querySelectorAll(copyActionSelector)].some(button =>
    button.closest(turnWrapperSelector) === replyTurn && !button.closest(excluded)
    && (assistant.compareDocumentPosition(button) & Node.DOCUMENT_POSITION_FOLLOWING)
    && (!button.dataset.testid || button.dataset.testid === 'copy-turn-action-button')
    && (button.checkVisibility?.({opacityProperty: true, visibilityProperty: true}) ?? isVisible(button)));
  return action ? 'TERMINAL_REPLY_ACTION' : '';
}

function sampleFirstSubmit() {
  const record = firstSubmit;
  if (!record) return;
  const path = location.pathname;
  const key = firstSubmitRoute.exec(path)?.[1] || '';
  const temporary = firstSubmitTemporary.exec(path)?.[1] || '';
  if (Date.now() >= record.expires) return forgetFirstSubmit('EXPIRED');
  if ((record.key && key !== record.key)
      || (!key && !temporary && (path !== '/' || record.temporary))
      || (temporary && record.temporary && record.temporary !== temporary)) return forgetFirstSubmit('ROUTE_CHANGED');
  if (key) record.key = key;
  if (temporary) record.temporary = temporary;
  if (record.pending.size > 24) return forgetFirstSubmit('PENDING_LIMIT');
  const root = conversationMessageRoot();
  if (!root) return forgetFirstSubmit('CONVERSATION_PANE_UNVERIFIED');
  const priorPane = record.pane?.deref();
  if (root !== document && priorPane?.isConnected && priorPane !== root) {
    return forgetFirstSubmit('CONVERSATION_PANE_CHANGED');
  }
  const users = getMessageUnits('user', root);
  const keyed = users.filter(unit => messageUnitIdentity(unit));
  const bare = users.filter(unit => !messageUnitIdentity(unit));
  if (bare.length > 1) return forgetFirstSubmit('EXTRA_USER_NODE');
  if (bare.length) {
    // Recognize only the original optimistic node seen before the keyed turn.
    if (record.alias?.deref() !== bare[0]) {
      if (record.alias || record.turn || keyed.length || key) return forgetFirstSubmit('EXTRA_USER_NODE');
      record.alias = new WeakRef(bare[0]);
    }
  }
  const turn = observeFirstSubmitKey(record, keyed, temporary, key);
  if (turn === null) return forgetFirstSubmit('TURN_CONTINUITY_CHANGED');
  const terminalReason = firstSubmitTerminalReason(turn || record.turn, keyed.length === 1 ? keyed[0] : null, !!key);
  if (terminalReason) return forgetFirstSubmit(terminalReason);
  if (record.replacement && key && !users.length) record.replacement.sawEmpty = true;
  if (turn) {
    record.turn = turn;
    const pane = keyed[0].closest('main,[role="main"]');
    if (pane) record.pane = new WeakRef(pane);
  }
  for (const unit of users) {
    record.seen.add(unit);
    unit.querySelectorAll(submitUserSelector).forEach(child => record.seen.add(child));
    const value = messageUnitText(unit, 'user');
    if (!value || value.length > 12020) return forgetFirstSubmit('TEXT_UNAVAILABLE');
    const semantic = !!turn && unit === keyed[0];
    const temporaryUnit = semantic ? record.temporaryUnit : null;
    const provisional = !turn && keyed.includes(unit) ? record.provisional : null;
    const bound = !!(key && semantic);
    const check = Promise.all([record.draftHashes, newChatTextSha256(value)]).then(([draft, sha]) => {
      if (record !== firstSubmit) return;
      if (!draft.includes(sha) || (semantic && record.sha && record.sha !== sha) ||
          (semantic && record.replacement && record.replacement.prior.sha !== sha)) {
        forgetFirstSubmit('HASH_CONFLICT');
      } else if (provisional) {
        if (provisional.sha && provisional.sha !== sha) forgetFirstSubmit('HASH_CONFLICT');
        else provisional.sha = sha;
      } else if (semantic) {
        record.sha = sha;
        if (temporaryUnit) temporaryUnit.sha = sha;
        if (bound) record.bound = true;
      }
    }).catch(() => { if (record === firstSubmit) forgetFirstSubmit('HASH_UNAVAILABLE'); });
    record.pending.add(check);
    check.finally(() => record.pending.delete(check));
  }
}

function firstSubmitMutations(changes) {
  const record = firstSubmit;
  if (!record) return;
  const root = conversationMessageRoot();
  if (!root) return forgetFirstSubmit('CONVERSATION_PANE_UNVERIFIED');
  let relevant = false;
  for (const change of changes) {
    if (root !== document) {
      const target = change.target.nodeType === Node.ELEMENT_NODE ? change.target : change.target.parentElement;
      const pane = target?.closest('main,[role="main"]');
      if (pane && pane !== root) continue;
    }
    if (change.type === 'attributes' || change.target.parentElement?.closest(submitUserSelector)
        || change.target.closest?.(submitUserSelector)) relevant = true;
    for (const node of change.removedNodes) {
      if (!(node instanceof Element)) continue;
      // A turn inserted and removed in the same microtask was never validated.
      const users = [...node.querySelectorAll(submitUserSelector)];
      if (node.matches(submitUserSelector)) users.push(node);
      // Moving a wrapper within this document also queues a removal. It
      // will be validated in its final location by the sample below.
      if (users.some(unit => !record.seen.has(unit) && !document.contains(unit))) return forgetFirstSubmit('UNSEEN_USER_REMOVED');
      if (users.length || node.matches('button,[data-talvt-turn-state]')) relevant = true;
    }
    for (const node of change.addedNodes) {
      if (node instanceof Element && (node.matches(submitLifecycleSelector) || node.querySelector(submitLifecycleSelector))) {
        relevant = true;
      }
    }
  }
  if (relevant) sampleFirstSubmit();
}

function firstSubmitObservation() {
  if (!firstSubmitAttempted) return 'UNARMED';
  if (!firstSubmit) return 'RELEASED';
  if (firstSubmit.bound) return 'BOUND';
  if (firstSubmit.replacement) return 'AWAITING_REPLACEMENT';
  if (firstSubmit.turn) return 'KEY_OBSERVED';
  return firstSubmit.provisional ? 'PROVISIONAL' : 'ARMED';
}

async function firstSubmitRecovery(key) {
  const record = firstSubmit;
  if (!record?.replacement) return null;
  sampleFirstSubmit();
  while (record === firstSubmit && record.pending.size) await Promise.all([...record.pending]);
  if (record !== firstSubmit || record.key !== key || currentConversationKey() !== key ||
      Date.now() >= record.expires || !record.replacement.sawEmpty || !record.replacement.prior.sha) return null;
  return {conversationKey: key, observationId: record.replacement.id, submittedAt: record.at,
    sha256: record.replacement.prior.sha, turnKey: record.bound ? record.turn : '',
    ...(record.replacement.prior.turn && {priorTurnKey: record.replacement.prior.turn})};
}

async function retainedFirstSubmitSource(key, latestUser, userSha, responseUser) {
  const record = firstSubmit;
  if (!record) return null;
  sampleFirstSubmit();
  while (record === firstSubmit && record.pending.size) await Promise.all([...record.pending]);
  if (record !== firstSubmit || !record.bound || record.key !== key
      || currentConversationKey() !== key || Date.now() >= record.expires) return null;
  const proof = {conversationKey: key, turnKey: record.turn, sha256: record.sha, submittedAt: record.at};
  if (!latestUser) return proof;
  const current = getMessageUnits('user');
  if (current.length !== 1 || current[0] !== latestUser || record.alias?.deref() !== latestUser
      || messageUnitIdentity(latestUser) || userSha !== record.sha) return null;
  return {...proof, kind: 'BOUND_ALIAS', responseSourceIsAlias: responseUser === latestUser};
}

function observeFirstSubmitEvent(event) {
  if (!event.isTrusted || !(event.target instanceof Element)) return;
  let nativeSubmit = null;
  if (event.type === 'click') {
    const button = event.target.closest('button');
    if (!button || button.disabled) return;
    if (button.dataset.testid !== 'send-button') {
      if (!button.matches('button[type="submit"]') || !button.form
          || !['보내기', 'Send', 'Send message'].includes(button.getAttribute('aria-label'))) return;
      nativeSubmit = button;
    }
  } else if (event.key !== 'Enter' || event.isComposing || event.keyCode === 229
      || event.shiftKey || event.ctrlKey || event.altKey || event.metaKey
      || !event.target.closest('[contenteditable="true"],textarea')) return;
  if (typeof onTrustedSoloComposerSubmit === 'function') onTrustedSoloComposerSubmit(event);
  if (firstSubmit) return forgetFirstSubmit('SECOND_SUBMIT');
  if (firstSubmitAttempted || location.pathname !== '/') return;
  const root = conversationMessageRoot();
  if (!root || getMessageUnits('user', root).length || getMessageUnits('assistant', root).length) return;
  const editors = [...document.querySelectorAll('[contenteditable="true"]')].filter(isUsableEditor);
  if (editors.length !== 1) return;
  const editor = editors[0];
  if (!editor.matches('#prompt-textarea,[role="textbox"],[data-virtualkeyboard="true"]')) return;
  const form = editor.closest('form');
  if (nativeSubmit && nativeSubmit.form !== form) return;
  if (event.type === 'keydown' ? !editor.contains(event.target) : form && !form.contains(event.target)) return;
  if (typeof rememberSoloComposerApp === 'function') rememberSoloComposerApp(editor);
  const clone = editor.cloneNode(true);
  const [chip, ...nested] = clone.querySelectorAll('[contenteditable="false"]');
  if (!chip || chip.textContent.trim() !== 'BCT Control') return;
  const appUrl = 'app://asdk_app_6ac3a06ea58c819195b90feb131b6da5';
  if (chip.matches('[app-mention-name],[app-mention-path],[data-prompt-link-href]') || nested.length) {
    if (chip.getAttribute('app-mention-name') !== 'bct-control'
        || chip.getAttribute('app-mention-path') !== appUrl
        || (chip.hasAttribute('data-prompt-link-href') && chip.getAttribute('data-prompt-link-href') !== appUrl)
        || nested.some(child => !chip.contains(child) || child.textContent.trim()
          || child.matches('[app-mention-name],[app-mention-path],[data-prompt-link-href]'))) return;
  }
  if (classifyNewChatSurface().kind !== 'GENERAL_CHAT') return;
  chip.remove();
  const draft = RelayCore.normalizeMessageText(logicalUserCloneText(clone));
  if (!draft || draft.length > 12000) return;
  const at = Date.now();
  firstSubmitAttempted = true;
  firstSubmitReleaseReason = '';
  const observer = new MutationObserver(firstSubmitMutations);
  firstSubmit = {at, expires: at + 120000, observer, timer: setTimeout(() => forgetFirstSubmit('EXPIRED'), 120000),
    pending: new Set(), seen: new WeakSet(), draftHashes: Promise.all([draft, 'BCT Control ' + draft].map(newChatTextSha256))};
  observer.observe(document.documentElement, {childList: true, subtree: true, characterData: true,
    attributes: true, attributeFilter: ['data-chatgpt-search-unit-key', 'data-content-search-unit-key',
      'data-user-message-bubble', 'data-message-author-role', 'data-talvt-turn-state', 'data-testid']});
}

function installFirstSubmitObserver() {
  document.addEventListener('click', observeFirstSubmitEvent, true);
  document.addEventListener('keydown', observeFirstSubmitEvent, true);
  window.addEventListener('pagehide', () => {
    if (typeof resetPendingSoloApp === 'function') resetPendingSoloApp();
    forgetFirstSubmit('PAGE_HIDDEN');
  });
  window.navigation?.addEventListener('currententrychange', event => {
    if (typeof observeSoloAppRoute === 'function') observeSoloAppRoute();
    if (location.pathname === '/' && event.from?.url && new URL(event.from.url).pathname !== '/') {
      forgetFirstSubmit('ROUTE_CHANGED');
      firstSubmitAttempted = false;
    } else {
      sampleFirstSubmit();
    }
  });
}
