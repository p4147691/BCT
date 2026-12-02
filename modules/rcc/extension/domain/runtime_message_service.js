// Browser-owned tab scope prevents a copied page session or a second chat
// from inheriting the first submission. Serialize route and digest updates.
const soloSubmissionUpdates = new Map();
function updateSoloSubmission(tabId, change) {
  const storageKey = 'solo.submission.' + tabId;
  const prior = soloSubmissionUpdates.get(tabId) || Promise.resolve();
  const task = prior.catch(() => {}).then(async () => {
    const saved = (await stateRepository.getSession(storageKey))[storageKey];
    const next = await change(saved);
    if (next === null) {
      if (saved) await stateRepository.removeSession(storageKey);
    } else if (next && next !== saved) {
      await stateRepository.setSession({[storageKey]: next});
    }
    return next || null;
  });
  soloSubmissionUpdates.set(tabId, task);
  const release = () => {
    if (soloSubmissionUpdates.get(tabId) === task) soloSubmissionUpdates.delete(tabId);
  };
  task.then(release, release);
  return task;
}

function soloSubmissionAtUrl(saved, url) {
  if (!saved || saved.error) return saved;
  const target = new URL(url);
  const canonical = /^\/c\/([a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})\/?$/.exec(target.pathname)?.[1];
  if (target.origin !== 'https://chatgpt.com') return {...saved, error: 'ORIGIN_CHANGED'};
  if (!saved.key && (target.pathname === '/' || /^\/c\/local-chatgpt(?:%3a|:)[a-f0-9-]+\/?$/i.test(target.pathname))) return saved;
  if (canonical && !saved.key) return {...saved, key: canonical};
  if (canonical && saved.key === canonical) return saved;
  return {...saved, error: 'CONVERSATION_CHANGED'};
}

async function soloSubmissionMessage(message, sender) {
  const {id: tabId, windowId} = sender.tab;
  if (!Number.isInteger(tabId) || !Number.isInteger(windowId)) throw Error('SOLO_WAKE_INTAKE_TAB_INVALID');
  const page = new URL(sender.url || sender.tab.url);
  if (page.origin !== 'https://chatgpt.com') throw Error('SOLO_WAKE_INTAKE_ORIGIN_CHANGED');
  const record = await updateSoloSubmission(tabId, saved => {
    const {action, captureId, appId, name, sha256} = message;
    if (action === 'begin') {
      if (page.pathname !== '/' || !/^[a-f0-9]{32}$/.test(captureId) || !/^asdk_app_[a-f0-9]{32}$/.test(appId)
          || typeof name !== 'string' || !name.trim() || name.length > 100 || /[\r\n@]/.test(name))
        throw Error('SOLO_WAKE_INTAKE_CAPTURE_INVALID');
      if (saved && !saved.error && !saved.key && Date.now() - saved.at < 600000)
        return {...saved, error: 'SECOND_SUBMISSION'};
      return {schema: 1, captureId, appId, name, at: Date.now(), tabId, windowId, key: '', sha256: ''};
    }
    if (!saved) return null;
    if (saved.windowId !== windowId) return {...saved, error:'WINDOW_CHANGED'};
    if (action === 'hash') {
      if (saved.captureId !== captureId || !/^[a-f0-9]{64}$/.test(sha256)) throw Error('SOLO_WAKE_INTAKE_HASH_INVALID');
      if (saved.sha256 && saved.sha256 !== sha256) return {...saved, error: 'DRAFT_HASH_CHANGED'};
      return {...saved, sha256};
    }
    if (action === 'bind') {
      const routed = soloSubmissionAtUrl(saved, sender.tab.url || page.href);
      if (routed.error) return routed;
      if (routed.captureId !== captureId || !routed.sha256 || !routed.key || routed.key !== message.key
          || !/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}:0:user$/.test(message.turnKey)
          || (routed.boundTurn && routed.boundTurn !== message.turnKey))
        return {...routed, error:'ORIGINAL_KEY_CHANGED'};
      return {...routed, boundTurn:message.turnKey};
    }
    if (action === 'invalidate') return {...saved, error: 'SECOND_SUBMISSION'};
    if (action !== 'read') throw Error('SOLO_WAKE_INTAKE_ACTION_INVALID');
    return soloSubmissionAtUrl(saved, sender.tab.url || page.href);
  });
  return {ok: true, record};
}

function handleRuntimeMessage(message, sender, sendResponse) {
  (async () => {
    const messageDecision = RccLegacyCommandPolicy.runtimeMessage(message?.type);
    if (!messageDecision.allowed) throw new Error(RccLegacyCommandPolicy.rejectCode('RUNTIME_MESSAGE', message?.type, messageDecision));
    const senderKind = lifecycle.runtimeSenderKind(sender);
    const expectedSenderKind = message?.type === 'relay:getState'
      ? 'EXTENSION_PAGE' : 'CHAT_CONTENT';
    if (senderKind !== expectedSenderKind) {
      throw new Error(`RCC_RUNTIME_SENDER_REJECTED:${String(message?.type || '')}`);
    }
    if (message.type === 'relay:soloSubmission') return soloSubmissionMessage(message, sender);
    if (message.type === 'relay:getPendingStatus') {


          const state = await loadState();


          const relayId = String(message.relayId || '');


          const pending = state.pending?.[relayId];


          const tabId = Number(sender.tab?.id);


          const key = RelayCore.conversationKey(sender.tab?.url || '');


          if (!pending) {

            const receipt = state.resultReceipts?.[relayId] || null;

            const exactDurableResult = receipt?.resultState === 'RESULT_PERSISTED'

              && Number(receipt.tabId) === tabId

              && !!String(receipt.conversationKey || '')

              && String(receipt.conversationKey) === key;

            if (exactDurableResult) return { ok: true, found: false, completed: true,

              relayId, resultHash: String(receipt.resultHash || '') };

            return { ok: false, found: false };

          }


          if (Number(pending.tabId) !== tabId) return { ok: false, found: false };


          if (pending.conversationKey && key !== pending.conversationKey) return { ok: false, found: false, error: 'PENDING_IDENTITY_MISMATCH' };


          return { ok: true, found: true, relayId,


            deliveryConfirmed: pending.deliveryConfirmed === true,


            networkStartedAt: Number(pending.networkStartedAt || 0) || null,


            networkCompletedAt: Number(pending.networkCompletedAt || 0) || null,


            networkOk: pending.networkOk !== false,


            networkError: String(pending.networkError || '') };


        }

    if (message.type === 'relay:getState') {


          const state = await loadState();


          const tabs = (await getChatTabs()).map(publicTab);


          return { ok: true, tabs, registrations: state.registrations, settings: state.settings,
            results: state.results, simpleRelayV0Binding: state.simpleRelayV0Binding };


        }

    if (message.type === 'relay:activity') {


          const tab = sender.tab;


          if (!isChatTab(tab) || tab?.id == null) return { ok: false, error: 'Activity source is not an open ChatGPT tab' };


          const previous = endpointPresence.get(tab.id);


          const endpoint = endpointFromTab(tab, 'OPEN', 'activity');


          await attachEndpointWindowBounds(endpoint);


          endpoint.generating = !!message.generating;

          endpoint.connection = message.connection && typeof message.connection === 'object'

            ? message.connection

            : (previous?.connection && typeof previous.connection === 'object' ? previous.connection : null);


          const incomingTelemetry = message.telemetry && typeof message.telemetry === 'object' ? message.telemetry : null;


          const previousTelemetry = previous?.telemetry && typeof previous.telemetry === 'object' ? previous.telemetry : null;


          endpoint.telemetry = { ...(previousTelemetry || {}), ...(incomingTelemetry || {}) };


          endpoint.telemetry.generationState = endpoint.generating ? 'GENERATING' : 'IDLE';


          const incomingReadiness = String(incomingTelemetry?.readiness || '');


          const previousReadiness = String(previousTelemetry?.readiness || '');


          if (incomingReadiness) endpoint.telemetry.readiness = incomingReadiness;


          else if (endpoint.generating) endpoint.telemetry.readiness = 'BUSY';


          else if (previousReadiness === 'BUSY') endpoint.telemetry.readiness = 'IDLE';


          else endpoint.telemetry.readiness = previousReadiness || 'IDLE';


          if (previous && previous.generating === endpoint.generating
              && endpointComparable(previous) === endpointComparable(endpoint)
              && JSON.stringify(previous?.telemetry || null) === JSON.stringify(endpoint.telemetry || null)) {
            if (!endpoint.generating
                && typeof resumeWaitingDeliveriesForEndpoint === 'function') {
              await resumeWaitingDeliveriesForEndpoint(endpoint);
            }
            return { ok: true, unchanged: true };
          }


          endpointPresence.set(tab.id, endpoint);


          await publishEndpointDelta(endpoint, 'activity');

          if (!endpoint.generating
              && typeof resumeWaitingDeliveriesForEndpoint === 'function') {
            await resumeWaitingDeliveriesForEndpoint(endpoint);
          }


          return { ok: true, generating: endpoint.generating };


        }
    if (message.type === 'relay:orchestrationAuthorize') {
          return authorizeOrchestrationRelay(message, sender);
        }
    if (message.type === 'relay:orchestrationResult') {
          return persistOrchestrationRelayResult(message, sender);
        }
    throw new Error(`Unknown message type: ${message.type}`);
  })().then(sendResponse).catch((error) => sendResponse({ ok: false, error: error.message }));
  return true;
}
