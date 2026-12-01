// State-level UI regression with in-memory DOM/fetch/storage; no browser or ERP access.
'use strict';
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const {webcrypto} = require('crypto');
const tick = () => new Promise(resolve => setImmediate(resolve));

function dom() {
  const nodes = new Map(), listeners = {};
  function get(id) {
    if (!nodes.has(id)) nodes.set(id, {id, value:'', innerHTML:'', textContent:'', disabled:false, hidden:false,
      checked:id === 'op-only', dataset:{}, classList:{toggle(){}}, focus(){}, select(){},
      querySelectorAll(){return [];}, addEventListener(type, fn){this[type] = fn;}});
    return nodes.get(id);
  }
  return {get, document:{getElementById:get, querySelectorAll(){return [];}, querySelector(){return null;},
    addEventListener(type, fn){listeners[type] = fn;}, hidden:false}, listeners};
}

async function pdaRecovery(result) {
  const d = dom(), calls = [];
  const original = {id:'a'.repeat(32), path:'/api/item/scan', body:{sid:1,batch_id:21,code:'A',qty:1}};
  let stored = JSON.stringify(original), response = {ok:true,status:'unknown',response:null};
  const window = {addEventListener(){}, ReceiptEditor:{isOpen(){return false;}}};
  const sandbox = {document:d.document, window, URLSearchParams, Uint8Array, crypto:webcrypto,
    ReceivingRoundUI:{data(){return {};},report(){return '';}}, confirm(){return true;}, setInterval(){},
    localStorage:{getItem(){return stored;},setItem(key,value){stored=value;},removeItem(){stored=null;}},
    async fetch(url, opts) {
      calls.push({url, body:opts && opts.body && JSON.parse(opts.body)});
      let body;
      if (url === '/api/pda/info') body = {ok:true,company:'离线测试',user:'测试',device:'TEST'};
      else if (url === '/api/pda/receipts') body = {ok:true,rows:[{id:1,po_id:'TEST',supplier:'',state:'active'}]};
      else if (url.startsWith('/api/session/detail?')) body = {ok:true,session:{id:1,po_id:'TEST',state:'active'},groups:[{id:21,tracking_no:'TEST',lines:[]}]};
      else if (url.startsWith('/api/pda/request?')) body = response;
      else if (url === '/api/operations/note') body = {ok:true};
      else throw Error('Unexpected request: ' + url);
      return {async json(){return body;}};
    }};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,'web/pda.js'),'utf8'), sandbox);
  await tick();
  assert.strictEqual(d.get('pr-controls').disabled,true,'persisted unresolved request locks input after page boot');
  d.get('pr-recover').onclick(); await tick();
  assert.strictEqual(d.get('pr-manual').hidden,false);
  d.get('pr-note').value = '已经核查，等待主管';
  d.get('pr-ack').onclick(); await tick();
  assert.strictEqual(JSON.parse(stored).id,original.id,'adding notes must preserve pending request');
  assert.strictEqual(d.get('pr-controls').disabled,true,'notes cannot unlock scanning');
  assert.strictEqual(calls.filter(c => c.url === '/api/operations/note').length,1);
  response = {ok:true,status:'closed',response:null};
  d.get('pr-recover').onclick(); await tick();
  assert.ok(stored,'a closed label without persisted evidence must not unlock');
  response.resolution = {evidence:{result}};
  d.get('pr-recover').onclick(); await tick();
  assert.strictEqual(stored,null,'supervisor closure releases local pending state');
  assert.strictEqual(d.get('pr-controls').disabled,false);
  assert.ok(d.get('pr-message').textContent.includes(result === 'counted' ? '已计数' : '未计数'));
  assert.ok(calls.every(c => !c.url.includes('/api/item/scan') && !c.url.includes('/api/inventory/submit')),
    'receipt recovery and closure must never replay business writes');
}

async function operationsAuthority(allowed) {
  const d = dom(), calls = [];
  const ref = 'b'.repeat(32), row = {kind:'receipt',ref,status:'unknown',title:'测试PDA',scope:'/api/item/scan',detail:'核对',
    error:'待核实',actor:'设备<script>bad()</script>',created:1,context:{sid:1,batch_id:21,device:{id:'test-device'}},notes:[]};
  const sandbox = {document:d.document, window:{}, URLSearchParams, Uint8Array, crypto:webcrypto,
    async fetch(url, opts) {
      const body = opts && opts.body && JSON.parse(opts.body); calls.push({url,body});
      if (url === '/api/operations/reconcile') throw Error('simulated lost response');
      return {async json(){return url.startsWith('/api/operations/detail?') ? {ok:true,record:row,can_reconcile:allowed} : {ok:true,rows:[row],can_reconcile:allowed};}};
    }};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,'web/operations.js'),'utf8'),sandbox);
  sandbox.window.bootOperations(); await tick();
  assert.strictEqual(d.get('op-rows').innerHTML.includes('data-op-close='),allowed,'close UI follows server capability');
  assert.ok(!d.get('op-rows').innerHTML.includes('<script>'),'device names must be HTML-escaped');
  d.get('op-kind').value = 'receipt'; d.get('op-ref').value = ref;
  d.get('op-lookup').onsubmit({preventDefault(){}}); await tick();
  assert.ok(calls.some(c => c.url === '/api/operations/detail?kind=receipt&ref='+ref),'lookup addresses the original ID');
  if (!allowed) return;
  const form = {dataset:{opClose:'receipt:'+ref},elements:[
    {name:'result',value:'not_counted'}, {name:'checked_at',value:'2026-01-01T12:00'},
    {name:'basis',value:'核实依据'}, {name:'check_scope',value:'原请求/原设备/原收货单'},
    {name:'confirmed',type:'checkbox',checked:true}]};
  const submit = () => d.get('operations-view').submit({target:{closest(){return form;}},preventDefault(){}});
  submit(); await tick(); submit(); await tick();
  const requests = calls.filter(c => c.url === '/api/operations/reconcile');
  assert.strictEqual(requests.length,2);
  assert.match(requests[0].body.request_id,/^[0-9a-f]{32}$/);
  assert.strictEqual(requests[0].body.request_id,requests[1].body.request_id,'lost response retry reuses the same closure ID');
  assert.strictEqual(requests[0].body.checked_at,requests[1].body.checked_at);
  assert.strictEqual(requests[0].body.confirmed,true);
  assert.strictEqual(requests[0].body.actor,undefined,'actor identity is never supplied by UI');
}

(async () => {
  await pdaRecovery('counted'); await pdaRecovery('not_counted');
  await operationsAuthority(false); await operationsAuthority(true);
  console.log('reconciliation_ui_test: 4 state scenarios passed (mock DOM; no visual browser validation)');
})().catch(e => { console.error(e); process.exitCode=1; });
