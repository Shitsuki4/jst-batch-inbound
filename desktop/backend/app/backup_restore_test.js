'use strict';
// Exercise the shipped restore UI with an in-memory DOM and native/API doubles.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

function element(id) {
  return {id, value: '', textContent: '', innerHTML: '', style: {}, dataset: {},
    disabled: false, listeners: {},
    addEventListener(type, fn) { this.listeners[type] = fn; },
    querySelectorAll() { return []; },
    closest() { return this; }};
}

(async () => {
  const elements = Object.fromEntries(['backup-restore', 'restore-confirm', 'restore-go',
    'restore-selected', 'restore-file', 'restore-zip', 'restore-refresh', 'restore-cancel',
    'restore-pending', 'restore-blockers', 'restore-list', 'restore-preview', 'restore-msg']
    .map(id => [id, element(id)]));
  const valid = {verify: {ok: true, errors: []}, blockers: [], preview: {
    dbs: {'jst.db': {in_backup: true, backup: {inbound_job: 1}, current: {inbound_job: 2}}},
    missing_inbound: [
      {db: 'jst.db', mode: '有采购单收货', io_ids: ['P-NEW']},
      {db: 'unplanned.db', mode: '无采购单收货', io_ids: ['U-NEW']},
      {db: 'joint_receipts.db', mode: '联合收货', io_ids: ['J-NEW']},
    ], inbound_check_errors: [],
  }};
  let inspection = valid, transportError = null;
  const nativeCalls = [], requests = [];
  const context = vm.createContext({console, document: {
    getElementById: id => elements[id], addEventListener() {},
  }, NativeDesk: {available: true, call: async (command, args) => {
    nativeCalls.push({command, args});
    return command === 'chooseBackup' ? {path: args.kind === 'zip' ? 'fixture.zip' : 'fixture/manifest.json'}
      : {message: '已准备恢复'};
  }}, JstDialog: {confirm: async () => true}, fetch: async url => {
    requests.push(url);
    if (url === '/api/restore/result') return {json: async () => ({ok: true, result: null})};
    assert.ok(url.startsWith('/api/restore/preview?'), url);
    if (transportError) throw transportError;
    return {json: async () => ({ok: true, ...inspection})};
  }});
  context.window = context;
  vm.runInContext(fs.readFileSync(path.join(__dirname, 'web', 'backup-restore.js'), 'utf8'), context);
  async function click(id) {
    if (!elements[id].disabled) elements['backup-restore'].listeners.click({target: elements[id]});
    await new Promise(setImmediate);
  }
  function confirm() {
    elements['restore-confirm'].value = '恢复';
    elements['restore-confirm'].listeners.input();
  }

  await click('restore-file');
  const folderPreview = elements['restore-preview'].innerHTML;
  for (const text of ['有采购单收货', '无采购单收货', '联合收货', 'P-NEW', 'U-NEW', 'J-NEW',
    '备份行数', '当前行数', '少 1']) assert.ok(folderPreview.includes(text), text);
  assert.strictEqual(elements['restore-confirm'].value, '');
  assert.strictEqual(elements['restore-go'].disabled, true, 'show warnings before confirmation');
  confirm();
  assert.strictEqual(elements['restore-go'].disabled, false);

  await click('restore-zip');
  assert.strictEqual(elements['restore-preview'].innerHTML, folderPreview, 'ZIP and folder render identical previews');
  assert.strictEqual(elements['restore-confirm'].value, '', 'changing the source clears old confirmation');
  assert.strictEqual(elements['restore-go'].disabled, true);
  assert.ok(requests.some(url => url.endsWith('path=fixture.zip')));
  confirm();
  assert.strictEqual(elements['restore-go'].disabled, false);

  inspection = {verify: {ok: false, errors: ['校验和不一致：jst.db']}, blockers: [], preview: null};
  await click('restore-zip');
  confirm();
  assert.ok(elements['restore-preview'].innerHTML.includes('校验和不一致：jst.db'));
  assert.strictEqual(elements['restore-go'].disabled, true, 'invalid ZIP clears a previous valid selection');
  await click('restore-go');
  assert.strictEqual(nativeCalls.filter(call => call.command === 'restoreBackup').length, 0);

  inspection = {...valid, preview: {...valid.preview,
    inbound_check_errors: ['联合收货（joint_receipts.db）的当前入库记录读取失败']}};
  await click('restore-zip');
  confirm();
  assert.ok(elements['restore-preview'].innerHTML.includes('有入库记录没能核对'));
  assert.strictEqual(elements['restore-go'].disabled, true, 'incomplete inbound comparison blocks restore');

  inspection = {...valid, blockers: ['收货有未完成的入库']};
  await click('restore-zip');
  confirm();
  assert.strictEqual(elements['restore-go'].disabled, true);

  inspection = valid;
  await click('restore-zip');
  confirm();
  assert.strictEqual(elements['restore-go'].disabled, false, 'a fresh successful preview clears prior errors');
  transportError = Error('fixture transport error');
  await click('restore-zip');
  confirm();
  assert.strictEqual(elements['restore-go'].disabled, true, 'transport failure clears stale selection');
  assert.ok(elements['restore-msg'].textContent.includes('fixture transport error'));

  transportError = null;
  await click('restore-zip');
  confirm();
  await click('restore-go');
  const restored = nativeCalls.filter(call => call.command === 'restoreBackup');
  assert.strictEqual(restored.length, 1);
  assert.strictEqual(restored[0].args.path, 'fixture.zip');
  assert.strictEqual(restored[0].args.confirm, '恢复');
  console.log('backup_restore_test: folder/ZIP preview parity, three receiving modes, confirmation and failure gates PASS');
})().catch(error => { console.error(error); process.exitCode = 1; });
