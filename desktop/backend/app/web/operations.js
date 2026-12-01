(function () {
  'use strict';
  var root = document.getElementById('operations-view');
  if (!root) return;
  var rows = [], busy = false, canReconcile = false;
  var labels = {verified:'数量已核对', complete:'实收核对完成', unknown:'结果待核实', sending:'提交中/待核实',
    rejected:'明确拒绝', stale:'过期/未写入', done:'已完成', closed:'已人工对账结案', closed_no_order:'已结案 · ERP查无原单'};
  var results = {counted:'已计数', not_counted:'未计数', applied:'原盘点已生效', not_applied:'原盘点未生效', other:'实际结果另见依据'};
  function $(s) { return document.getElementById('op-' + s); }
  function esc(v) { return String(v == null ? '' : v).replace(/[&<>"']/g, function(c) { return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]; }); }
  async function api(path, body) {
    var r = await fetch(path, body === undefined ? {} : {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    var j = await r.json(); if (!j.ok) throw Error(j.msg || '请求失败'); return j;
  }
  function time(v) { return typeof v === 'number' ? new Date(v * 1000).toLocaleString() : v; }
  function uuid() { var a = new Uint8Array(16); crypto.getRandomValues(a); return Array.from(a, function(v) { return v.toString(16).padStart(2,'0'); }).join(''); }
  function audit(r) {
    if (!r.resolution) return '';
    var a = r.resolution, e = a.evidence;
    return '<div class="op-note"><b>结案结论：' + esc(results[e.result]) + '</b>'
      + (e.actual_qty === undefined ? '' : '<p>实际核实库存：' + esc(e.actual_qty) + '；ERP变动记录：' + esc(e.erp_reference) + '</p>')
      + '<p>核查范围：' + esc(e.check_scope) + '<br>核查时间：' + esc(e.checked_at) + '<br>依据：' + esc(e.basis) + '</p>'
      + '<small>' + esc(time(a.created)) + ' · ' + esc(a.actor) + ' · ERP ' + esc(a.login_co_id + ':' + a.login_uid)
      + '<br>结案请求 ' + esc(a.request_id) + '</small></div>';
  }
  function context(r) {
    if (r.kind === 'inventory') return '<p>库存明细 ' + esc(r.snapshot.pack_item_id) + ' · 仓位 ' + esc(r.snapshot.position || r.snapshot.bin) + '</p>';
    if (r.kind !== 'receipt') return '';
    var c = r.context || {}, b = c.batch || {}, s = c.receipt || {};
    return '<p>原设备：' + esc((c.device || {}).name || r.actor) + ' ' + esc((c.device || {}).id || '')
      + '<br>收货单 ' + esc(c.sid || '旧版未保存，结案时需人工关联') + ' · 采购单 ' + esc(s.po_id)
      + ' · 子批次 ' + esc(c.batch_id || b.id) + ' · 物流 ' + esc(c.tracking_no || b.tracking_no)
      + '<br>原请求编码 ' + esc(c.code || (c.item || {}).sku_id) + ' · 数量 ' + esc(c.qty) + '</p>'
      + (r.lines ? '<p>当前本地实收：' + r.lines.map(function(l) { return esc(l.sku_id) + ' × ' + esc(l.qty); }).join('；') + '</p>' : '')
      + '<button class="btn btn-ghost" data-op-detail="' + esc(r.ref) + '">查看原请求及当前实收</button>';
  }
  function closeForm(r) {
    if (!canReconcile || r.status !== 'unknown' || !['inventory','receipt'].includes(r.kind)) return '';
    var inv = r.kind === 'inventory';
    var options = inv ? ['applied','not_applied','other'] : ['counted','not_counted'];
    return '<details><summary>主管人工对账结案</summary><form data-op-close="' + esc(r.kind + ':' + r.ref) + '">'
      + '<p>请先查明原设备、收货记录或ERP库存变动。此操作仅登记结论并解除该记录的阻塞。</p>'
      + '<label>核实结果<select class="select" name="result" required><option value="">请选择</option>'
      + options.map(function(k) { return '<option value="' + k + '">' + results[k] + '</option>'; }).join('') + '</select></label>'
      + (inv ? '<label>实际核实库存数量<input class="input" name="actual_qty" required></label><label>ERP库存变动记录号 / 核查记录引用<input class="input" name="erp_reference" maxlength="1000" required></label>' : '')
      + (!inv && !(r.context || {}).sid ? '<label>原收货单ID<input class="input" name="sid" inputmode="numeric" required></label><label>原物流子批次ID<input class="input" name="batch_id" inputmode="numeric" required></label>' : '')
      + '<label>核查范围<input class="input" name="check_scope" maxlength="2000" required></label>'
      + '<label>核查时间（本机时区）<input class="input" type="datetime-local" name="checked_at" required></label>'
      + '<label>核实依据<textarea class="input" name="basis" maxlength="2000" required></textarea></label>'
      + '<p><label><input type="checkbox" name="confirmed" required> 确认仅结案，不重放扫码、不改变实收、不写ERP；原结论和依据将永久保留。</label></p>'
      + '<button class="btn btn-primary" type="submit">登记结论并结案</button></form></details>';
  }
  function render() {
    var filtered = rows.filter(function(r) { return !$('only').checked || !['verified','complete','rejected','stale','done','closed','closed_no_order'].includes(r.status); });
    $('rows').innerHTML = filtered.length ? filtered.map(function(r) {
      return '<article class="inbound-job"><b>' + esc(r.title) + '</b> <span class="chip">' + esc(labels[r.status] || r.status) + '</span>'
        + '<p>' + esc(r.scope) + ' · ' + esc(r.detail) + '</p><p>' + esc(r.error) + '</p>'
        + '<small>' + esc(time(r.created)) + ' · ' + esc(r.actor) + '</small><p class="mono">记录 ' + esc(r.ref) + '</p>'
        + context(r) + audit(r)
        + (r.kind === 'inventory' && ['sending','unknown'].includes(r.status) ? '<button class="btn btn-ghost" data-op-verify="' + esc(r.ref) + '">仅回读核实（不重发）</button>' : '')
        + (r.kind === 'inbound' ? '<button class="btn btn-ghost" data-inbound-sid="' + esc(r.sid) + '">查看原入库记录</button>' : '')
        + r.notes.map(function(n) { return '<p class="op-note">' + esc(time(n.created)) + ' · ' + esc(n.actor) + '<br>' + esc(n.text) + '</p>'; }).join('')
        + closeForm(r) + '<form data-op-note="' + esc(r.kind + ':' + r.ref) + '"><input class="input" name="note" aria-label="核实备注" maxlength="1000" placeholder="追加核实情况（不会解锁或重发）" required><button class="btn btn-ghost" type="submit">追加备注</button></form></article>';
    }).join('') : '<p class="empty">当前筛选无记录。</p>';
  }
  async function run(fn) {
    if (busy) return;
    busy = true; root.querySelectorAll('button,input,select,textarea').forEach(function(e) { e.disabled = true; });
    try { await fn(); } catch(e) { $('message').textContent = e.message || '网络失败，请按原编号查询结案状态后重试。'; }
    finally { busy = false; root.querySelectorAll('button,input,select,textarea').forEach(function(e) { e.disabled = false; }); }
  }
  async function load() {
    var r = await api('/api/operations'); rows = r.rows; canReconcile = r.can_reconcile; render();
    $('message').textContent = '未决盘点和PDA请求完整展示，另含最近已完成记录；旧记录可按编号查询。' + (canReconcile ? '当前主管可登记人工结案。' : '人工结案需由授权主管在电脑端处理。');
  }
  $('refresh').onclick = function() { run(load); };
  $('only').onchange = render;
  $('lookup').onsubmit = function(e) {
    e.preventDefault(); var kind = $('kind').value, ref = $('ref').value.trim();
    run(async function() { var r = await api('/api/operations/detail?' + new URLSearchParams({kind:kind, ref:ref})); rows = [r.record]; canReconcile = r.can_reconcile; $('only').checked = false; render(); $('message').textContent = '已按原编号查询；结案审计和原记录保留可查。'; });
  };
  root.addEventListener('click', function(e) {
    var v = e.target.closest('[data-op-verify]'), d = e.target.closest('[data-op-detail]');
    if (v) run(async function() { await api('/api/inventory/verify', {token:v.dataset.opVerify}); await load(); });
    if (d) run(async function() { var r = await api('/api/operations/detail?' + new URLSearchParams({kind:'receipt', ref:d.dataset.opDetail})); rows = rows.map(function(x) { return x.kind === 'receipt' && x.ref === r.record.ref ? r.record : x; }); render(); });
  });
  root.addEventListener('submit', function(e) {
    var f = e.target.closest('[data-op-note],[data-op-close]'); if (!f) return; e.preventDefault();
    var close = !!f.dataset.opClose, k = (f.dataset.opClose || f.dataset.opNote).split(':'), body = {kind:k[0], ref:k[1]};
    if (close) {
      Array.from(f.elements).forEach(function(el) { if (el.name) body[el.name] = el.type === 'checkbox' ? el.checked : el.value.trim(); });
      body.checked_at = new Date(body.checked_at).toISOString();
      body.request_id = f.dataset.requestId || (f.dataset.requestId = uuid());
    } else body.text = f.elements.note.value;
    run(async function() { await api('/api/operations/' + (close ? 'reconcile' : 'note'), body); await load(); if (close) $('message').textContent = '已登记人工结案；未重放扫码，实收和ERP库存未被结案操作修改。取消“仅看待处理”可查看结案依据。'; });
  });
  document.addEventListener('click', function(e) { if (e.target.closest('[data-tab="operations"]')) run(load); });
  window.bootOperations = function() { run(load); };
}());
