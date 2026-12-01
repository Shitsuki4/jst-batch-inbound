/* Offline DOM harness: settings defaults, explicit cleanup confirmation, and feedback. */
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

async function main() {
  const elements = {};
  function element(id) {
    return elements[id] = {id, value: '', checked: false, disabled: false, textContent: '', style: {}};
  }
  const status = element('backup-status');
  status.parentNode = {insertBefore(form) { assert.ok(form.innerHTML.includes('backup-cleanup-enabled')); }};
  status.previousElementSibling = {};
  const listeners = {}, requests = [], confirmations = [], nativeCalls = [];
  let confirm = true, failSave = false;
  const response = {
    ok: true, directory: 'D:\\backups', manual_directory: 'C:\\data\\backups', count: 3,
    usage_bytes: 1048576, free_bytes: 10 * 1048576, target_error: '', last_error: '',
    last_auto_success: {created: 1700000000}, last_success: {created: 1700000000},
    settings: {directory: '', cleanup_enabled: false, retention_mode: 'count', retention_count: 30, retention_days: 30}
  };
  const context = {
    document: {
      getElementById: id => elements[id],
      createElement() {
        return {set innerHTML(html) {
          this.html = html;
          for (const match of html.matchAll(/id="([^"]+)"/g)) element(match[1]);
          elements['backup-retention-mode'].value = 'count';
        }, get innerHTML() { return this.html; }};
      },
      addEventListener: (event, listener) => { listeners[event] = listener; }
    },
    NativeDesk: {available: true, async call(action, args) {
      nativeCalls.push({action, args}); return {directory: '\\\\server\\backup-share'};
    }},
    JstDialog: {async confirm(text) { confirmations.push(text); return confirm; }},
    async fetch(url, options) {
      requests.push({url, options});
      if (options.method === 'POST') {
        if (failSave) return {async json() { return {ok: false, msg: 'isolated permission denied'}; }};
        response.settings = JSON.parse(options.body);
        response.directory = response.settings.directory || 'C:\\data\\backups';
        response.note = '备份设置已保存';
      }
      return {async json() { return structuredClone(response); }};
    }
  };
  context.window = context;
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, 'web/backup-settings.js'), 'utf8'), context);
  await new Promise(setImmediate);
  assert.equal(elements['backup-cleanup-enabled'].checked, false);
  assert.equal(elements['backup-retention-count'].value, 30);
  assert.equal(elements['backup-retention-days'].disabled, true);
  assert.match(status.textContent, /当前目录占用：1.0 MB/);
  assert.match(status.textContent, /最近错误：无/);

  elements['backup-directory'].value = 'unsaved';
  await context.BackupSettings.refreshStatus();
  assert.equal(elements['backup-directory'].value, 'unsaved', 'Status refresh preserves edits');
  listeners.click({target: {closest() { return {}; }}});
  await new Promise(setImmediate);
  assert.equal(elements['backup-directory'].value, 'unsaved', 'Settings navigation preserves draft');
  await elements['backup-choose-directory'].onclick();
  assert.equal(nativeCalls[0].action, 'chooseBackupDirectory');
  assert.equal(elements['backup-directory'].value, '\\\\server\\backup-share');

  elements['backup-cleanup-enabled'].checked = true;
  confirm = false;
  let posts = () => requests.filter(request => request.options.method === 'POST');
  await elements['backup-settings-save'].onclick();
  assert.equal(posts().length, 0, 'Declining cleanup confirmation must not save or enable it');
  assert.equal(elements['backup-settings-save'].disabled, false);
  confirm = true;
  elements['backup-retention-mode'].value = 'days';
  elements['backup-retention-mode'].onchange();
  elements['backup-retention-days'].value = '7';
  assert.equal(elements['backup-retention-count'].disabled, true);
  await elements['backup-settings-save'].onclick();
  const saved = JSON.parse(posts()[0].options.body);
  assert.equal(saved.cleanup_enabled, true);
  assert.equal(saved.retention_mode, 'days');
  assert.equal(saved.retention_days, 7);
  assert.equal(saved.directory, '\\\\server\\backup-share');
  assert.equal(confirmations.length, 2);
  assert.match(elements['backup-settings-msg'].textContent, /已保存/);

  failSave = true;
  elements['backup-directory'].value = 'E:\\denied';
  await elements['backup-settings-save'].onclick();
  assert.equal(elements['backup-directory'].value, 'E:\\denied');
  assert.match(elements['backup-settings-msg'].textContent, /permission denied/);
  assert.equal(elements['backup-settings-save'].disabled, false);

  response.target_error = 'isolated disconnected';
  response.last_error = 'last automatic failure';
  response.usage_bytes = null;
  await context.BackupSettings.refreshStatus();
  assert.match(status.textContent, /当前目录占用：未知/);
  assert.match(status.textContent, /isolated disconnected/);
  assert.match(status.textContent, /last automatic failure/);
  console.log('PASS backup settings: defaults, confirmation, directory picker, save/failure feedback, status');
}
main().catch(error => { console.error(error); process.exitCode = 1; });
