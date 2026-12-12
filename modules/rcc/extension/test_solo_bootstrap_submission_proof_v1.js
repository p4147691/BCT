const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {webcrypto,createHash} = require('node:crypto');
const source=fs.readFileSync('content/simple_relay_executor.js','utf8');
const stored=new Map();
let clicks=0, edits=0, route='', generating=false;
const editor={tagName:'TEXTAREA',value:'existing user draft'};
const context=vm.createContext({
  crypto:webcrypto, TextEncoder, console, setTimeout, clearTimeout,
  RelayCore:{normalizeMessageText:v=>String(v||'').trim(),conversationKey:()=>route},
  location:{href:'https://chatgpt.com/'}, getEditor:()=>editor,
  isGenerating:()=>generating, getAssistantNodes:()=>[], lastAssistantText:()=>'',
  getMessageUnits:()=>[], getConversationTurns:()=>[],
  sessionStorage:{getItem:k=>stored.get(k)||null,setItem:(k,v)=>stored.set(k,v),removeItem:k=>stored.delete(k)},
  resolveRoutedTurn:()=>({ok:true,turnKey:'actual-user-turn',turn:{}}),
  turnUserText:()=> 'hello', turnIsGenerating:()=>generating,
  recoverCompletedReplyFromDom:()=>{throw Error('pending')},
  countEdit:()=>{edits++}, countClick:()=>{clicks++}
});
vm.runInContext(source,context);
vm.runInContext(`
  waitForNewChatSurface=async()=>({kind:'GENERAL_CHAT'});
  setEditorText=(editor,text)=>{countEdit();editor.value=text};
  submitEditor=async(editor,options)=>{
    options.verifyAtClick();
    countClick();
    if(loadRelayExecution()?.phase!=='submit-activated') throw Error('missing intent');
    throw Error('click response lost');
  };
`,context);
const digest=createHash('sha256').update('hello').digest('hex');
const message={relayId:'draft-guard',text:'hello',textSha256:digest,submissionOnly:true};
(async()=>{
  const refusal=await context.executeNewChatBootstrap(message);
  assert.equal(refusal.effectState,'NOT_APPLIED');
  assert.equal(refusal.notAppliedProof.stage,'BEFORE_ACTIVATION');
  assert.equal(editor.value,'existing user draft');
  assert.equal(clicks,0); assert.equal(edits,0);
  assert.equal(context.loadRelayExecution(),null);
  editor.value='';
  const afterClick=await context.executeNewChatBootstrap({...message,relayId:'click-loss'});
  assert.equal(afterClick.effectState,'UNKNOWN');
  assert.equal(afterClick.notAppliedProof,null);
  assert.equal(clicks,1);
  assert.equal(context.loadRelayExecution().phase,'submit-activated');
  route='6ad7f5b6-c834-83e8-9c00-ff70bab4204d';
  generating=true;
  const record=context.loadRelayExecution();
  context.saveRelayExecution({...record,phase:'submit-intent'});
  const unactivated=await context.readNewChatBootstrapStatus({relayId:'click-loss',textSha256:digest});
  assert.equal(unactivated.submitted,false);
  context.saveRelayExecution({...record,phase:'submit-activated'});
  const observed=await context.readNewChatBootstrapStatus({relayId:'click-loss',textSha256:digest});
  assert.equal(observed.submitted,true);
  assert.equal(observed.userTurnKey,'actual-user-turn');
  assert.equal(observed.userTextSha256,digest);
  console.log('solo bootstrap draft and activation proof: PASS');
})().catch(error=>{console.error(error);process.exitCode=1;});
