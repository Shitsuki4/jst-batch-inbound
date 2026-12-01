/* 自动备份目录与保留策略；清理默认关闭，保存设置本身不执行清理。 */
(function () {
  'use strict';
  var status = document.getElementById('backup-status');
  if (!status) return;
  var info = null, busy = false;
  function $(id) { return document.getElementById(id); }
  function native() { return !!(window.NativeDesk && window.NativeDesk.available); }
  function date(value) { return value ? new Date(value * 1000).toLocaleString() : '暂无'; }
  function size(value) { return value == null ? '未知' : (value / 1048576).toFixed(1) + ' MB'; }
  async function api(path, body) {
    var r = await fetch('/api/backup/' + path, body === undefined ? {} : {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
    });
    var j = await r.json();
    if (!j.ok) throw Error(j.msg || '备份操作失败');
    return j;
  }
  var form = document.createElement('div');
  form.innerHTML =
    '<div class="form-row"><label for="backup-directory">自动备份目录</label><div class="input-action">' +
    '<input class="input" id="backup-directory" autocomplete="off" spellcheck="false" placeholder="留空使用默认目录；支持 D:\\备份 或 \\\\服务器\\共享">' +
    '<button class="btn btn-ghost" id="backup-choose-directory" type="button">选择目录</button></div></div>' +
    '<p class="hint form-hint">可填写另一块磁盘或 UNC 共享的已有目录，须有读写权限。改目录不搬动旧备份；目标断开时报告失败。手动及恢复前备份继续保存在本机默认目录。</p>' +
    '<div class="form-row"><label for="backup-cleanup-enabled">自动清理</label><label><input id="backup-cleanup-enabled" type="checkbox"> 我明确选择开启旧自动备份清理（默认关闭）</label></div>' +
    '<div class="form-row"><label for="backup-retention-mode">保留策略</label><select class="input" id="backup-retention-mode"><option value="count">按份数</option><option value="days">按天数</option></select></div>' +
    '<div class="form-row"><label for="backup-retention-count">保留自动备份份数</label><input class="input" id="backup-retention-count" type="number" min="1" max="10000" step="1" value="30"></div>' +
    '<div class="form-row"><label for="backup-retention-days">保留自动备份天数</label><input class="input" id="backup-retention-days" type="number" min="1" max="36500" step="1" value="30"></div>' +
    '<p class="hint">只有新自动备份成功并重新校验后才会轮换当前目录中本次安装创建、登记且验证通过的自动备份，至少保留一份可恢复副本。手动、恢复前、旧版、外来、未完成或损坏的备份均不清理；包含额外文件的目录也不清理，因此实际占用可能超过策略。</p>' +
    '<button class="btn btn-primary" id="backup-settings-save" type="button">保存备份设置</button>' +
    '<p id="backup-settings-msg" class="hint" role="status" aria-live="polite"></p>';
  status.parentNode.insertBefore(form, status.previousElementSibling);
  function message(text, bad) {
    $('backup-settings-msg').textContent = text;
    $('backup-settings-msg').style.color = bad ? 'var(--danger)' : '';
  }
  function paintStatus(j) {
    info = j;
    status.textContent = '自动备份目录：' + j.directory + '；上次自动成功：' + date(j.last_auto_success && j.last_auto_success.created) +
      '；上次备份成功：' + date(j.last_success && j.last_success.created) +
      '；当前目录占用：' + size(j.usage_bytes) + '；剩余空间：' + size(j.free_bytes) +
      '；可列出备份 ' + j.count + ' 份；自动清理' + (j.settings.cleanup_enabled ? '已开启' : '未开启') +
      '；最近错误：' + (j.last_error || '无') + (j.target_error ? '；当前目标不可用：' + j.target_error : '') +
      (j.usage_error ? '；占用统计失败：' + j.usage_error : '') +
      '；手动及恢复前备份目录：' + j.manual_directory;
    status.style.color = j.last_error || j.target_error ? 'var(--danger)' : '';
  }
  function paintForm(j) {
    var s = j.settings;
    $('backup-directory').value = s.directory;
    $('backup-cleanup-enabled').checked = s.cleanup_enabled;
    $('backup-retention-mode').value = s.retention_mode;
    $('backup-retention-count').value = s.retention_count;
    $('backup-retention-days').value = s.retention_days;
    toggle();
  }
  function toggle() {
    var count = $('backup-retention-mode').value === 'count';
    $('backup-retention-count').disabled = !count;
    $('backup-retention-days').disabled = count;
  }
  async function refreshStatus() {
    var j = await api('status'); paintStatus(j); return j;
  }
  async function load() { var j = await refreshStatus(); paintForm(j); }
  async function save() {
    if (busy) return;
    busy = true; $('backup-settings-save').disabled = true;
    try {
      var enabled = $('backup-cleanup-enabled').checked;
      if (enabled && (!info || !info.settings.cleanup_enabled) &&
          !await JstDialog.confirm('确认开启旧自动备份清理？\n下一份自动备份成功并通过校验后，超期或超份数的本程序自动备份会被删除，至少保留一份。手动和旧版备份不清理。')) return;
      var j = await api('settings', {
        directory: $('backup-directory').value.trim(), cleanup_enabled: enabled,
        retention_mode: $('backup-retention-mode').value,
        retention_count: Number($('backup-retention-count').value),
        retention_days: Number($('backup-retention-days').value)
      });
      paintStatus(j); paintForm(j); message(j.note || '已保存');
    } catch (e) { message(e.message, true); }
    finally { busy = false; $('backup-settings-save').disabled = false; }
  }
  window.BackupSettings = {refreshStatus: refreshStatus};
  $('backup-retention-mode').onchange = toggle;
  $('backup-settings-save').onclick = save;
  $('backup-choose-directory').disabled = !native();
  $('backup-choose-directory').onclick = async function () {
    try {
      var r = await NativeDesk.call('chooseBackupDirectory', {initial: $('backup-directory').value || (info && info.directory) || ''});
      if (r && r.directory) { $('backup-directory').value = r.directory; message('目录已选择，请保存备份设置。'); }
    } catch (e) { message(e.message, true); }
  };
  // Refresh feedback on navigation while preserving any unsaved settings draft.
  document.addEventListener('click', function (e) {
    if (e.target.closest('[data-settings-section="data"]')) refreshStatus().catch(function (e) { message(e.message, true); });
  });
  load().catch(function (e) { message(e.message, true); });
}());
