/* 授权人员在主机人工核实无原单；与生成、关联原单完全独立。 */
(function () {
  'use strict';
  var stylesheet = document.createElement('link');
  stylesheet.rel = 'stylesheet'; stylesheet.href = '/inbound-reconcile.css'; document.head.appendChild(stylesheet);
  var dialog = document.createElement('dialog'), busy = false, current = null;
  dialog.className = 'inbound-dialog inbound-reconcile-dialog';
  dialog.setAttribute('aria-label', 'ERP查无原单人工结案');
  document.body.appendChild(dialog);
  function esc(v) { return String(v == null ? '' : v).replace(/[&<>"']/g, function (c) {
    return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
  }); }
  function request(path, body) {
    return fetch('/api/inbound/reconcile/' + path, { method: 'POST',
      headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }).then(function (r) { return r.json(); })
      .then(function (r) { if (!r.ok) throw Error(r.msg || '核查请求失败'); return r; });
  }
  function message(v) { dialog.querySelector('[role="status"]').textContent = v; }
  function lock(value) {
    busy = value;
    dialog.querySelectorAll('button,input,textarea').forEach(function (e) { e.disabled = value; });
  }
  function head() {
    dialog.innerHTML = '<h2>ERP查无原单人工结案</h2><p role="status" aria-live="polite"></p>'
      + '<div class="reconcile-content"></div><button type="button" class="btn reconcile-dismiss">关闭</button>';
    dialog.querySelector('.reconcile-dismiss').onclick = function () { if (!busy) dialog.close(); };
  }
  function history(job) {
    var c = job.closure;
    if (!c) return '';
    return '<details><summary>ERP查无原单结案证据 · ' + esc(c.closed_at) + '</summary>'
      + '<p>核查人：' + esc(c.actor) + '<br>查询时间：' + esc(c.checked_from) + ' 至 ' + esc(c.checked_at)
      + '<br>核查范围：' + esc(c.search_scope) + '<br>核查依据：' + esc(c.basis)
      + '</p><details><summary>原请求实收快照</summary><pre>' + esc(JSON.stringify(c.scope, null, 2)) + '</pre></details></details>';
  }
  window.InboundReconcile = {
    history: history,
    button: function (job, source, sid) {
      if (job.status !== 'unknown' || job.io_id) return '';
      return '<button type="button" class="btn btn-ghost" data-reconcile-job="' + esc(job.id)
        + '" data-reconcile-source="' + esc(source) + '" data-reconcile-sid="' + esc(sid)
        + '">授权人员：ERP查无原单结案</button>';
    }
  };
  async function open(button) {
    if (busy) return;
    current = null;
    head();
    if (!dialog.open) dialog.showModal();
    lock(true); message('正在验证本机权限、ERP身份及原请求范围…');
    try {
      var r = await request('preview', { source: button.dataset.reconcileSource,
        sid: +button.dataset.reconcileSid, job_id: +button.dataset.reconcileJob });
      current = r;
      var s = r.scope;
      dialog.querySelector('.reconcile-content').innerHTML = '<p><b>仅在人工确认ERP没有创建原单后使用。</b> 如找到原单，请关闭此窗口并关联原单。</p>'
        + '<p>原请求 #' + esc(r.job_id) + ' · 收货批次 #' + esc(r.sid) + ' · 操作身份 ' + esc(r.identity)
        + '<br>采购单 ' + esc(s.po_id) + ' · 货主 ' + esc(s.owner_co_id) + ' · 仓库公司 ' + esc(s.auth_co_id)
        + '<br>原仓库：' + esc(s.warehouse ? s.warehouse.name : '旧版未记录，必须核查全部仓库')
        + '<br>须核查主仓和全部附属仓：' + s.warehouses.map(function (w) { return esc(w.name + ' (' + w.id + ')'); }).join('、')
        + '<br>物流单号：' + s.tracking_nos.map(esc).join('、') + '<br>请求时间：' + esc(r.created_at)
        + '<br>原错误：' + esc(r.error) + '</p><details><summary>查看原请求实收快照</summary><pre>'
        + esc(JSON.stringify(r.snapshot, null, 2)) + '</pre></details>'
        + '<form class="reconcile-form"><p>ERP查询时间范围须覆盖原请求创建时间，并核查全部状态、仓库及相关单据。时间均为主机本地时间。</p>'
        + '<label>ERP查询起始时间 <input name="checked_from" value="' + esc(r.created_at) + '" required placeholder="YYYY-MM-DD HH:MM:SS"></label>'
        + '<label>核查完成时间 <input name="checked_at" value="' + esc(r.checked_at) + '" required placeholder="YYYY-MM-DD HH:MM:SS"></label>'
        + '<label>实际核查范围（5–1000字）<textarea name="search_scope" minlength="5" maxlength="1000" required placeholder="记录采购单、货主、仓库公司、主仓及附属仓、单据状态和时间筛选"></textarea></label>'
        + '<label>核查依据（10–2000字）<textarea name="basis" minlength="10" maxlength="2000" required placeholder="记录ERP查询结果、截图或工单路径、核查方式和无原单结论"></textarea></label>'
        + '<label><input name="no_order" type="checkbox" required> 我已人工核实上述范围，确认ERP查无原单。仅结案此请求、释放其占用，不创建或重发入库单。</label>'
        + '<p>原请求及本次证据永久保留。结案后须重新预览并明确确认，才会生成新的待入库单。</p>'
        + '<button type="submit" class="btn btn-primary">确认查无原单并结案</button></form>';
      message('请完成ERP人工核查后填写证据；本页查询不会证明ERP无原单。');
      dialog.querySelector('form').onsubmit = closeRequest;
    } catch (e) { message(e.message || '核查信息读取失败，请关闭后重试'); }
    finally { lock(false); }
  }
  async function closeRequest(e) {
    e.preventDefault();
    if (busy || !current) return;
    var form = e.target, r = current;
    var body = { source: r.source, sid: r.sid, job_id: r.job_id, token: r.token,
      checked_from: form.elements.checked_from.value, checked_at: form.elements.checked_at.value,
      search_scope: form.elements.search_scope.value, basis: form.elements.basis.value,
      confirmed: true, no_order: form.elements.no_order.checked };
    lock(true); message('正在保存核查证据并结案，请勿重复操作…');
    try {
      var result = await request('close', body);
      current = null;
      dialog.querySelector('.reconcile-content').innerHTML = history(result.job);
      message(result.msg);
      document.dispatchEvent(new CustomEvent('inbound-reconciled', { detail: { source: r.source, sid: r.sid } }));
    } catch (err) {
      // 网络中断可能已落库；移除提交表单，要求刷新记录核实，绝不自动重发结案或创建。
      current = null;
      dialog.querySelector('.reconcile-content').textContent = '请关闭后刷新原入库记录，核实是否已结案；仍待核实时需重新打开核查入口。';
      document.dispatchEvent(new CustomEvent('inbound-reconciled', { detail: { source: r.source, sid: r.sid } }));
      message(err.message || '结案响应中断，先核实原记录状态');
    } finally { lock(false); }
  }
  dialog.addEventListener('cancel', function (e) { if (busy) e.preventDefault(); });
  document.addEventListener('click', function (e) {
    var button = e.target.closest('[data-reconcile-job]');
    if (button) open(button);
  });
}());
