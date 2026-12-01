// 离线 DOM / fetch 替身：验证表单、重复点击、失败恢复和网络路由，未启动真实浏览器。
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, 'web/inbound-reconcile.js'), 'utf8');
const flush = () => new Promise(resolve => setImmediate(resolve));
function harness() {
  const events = {}, calls = [], replies = [], nodes = {}, emitted = [];
  const node = () => ({ innerHTML: '', textContent: '', disabled: false, onclick: null, onsubmit: null });
  const controls = [node(), node()];
  const dialog = {
    ...node(), open: false, setAttribute() {}, showModal() { this.open = true; }, close() { this.open = false; },
    querySelector(s) { return nodes[s] ||= node(); }, querySelectorAll() { return controls; },
    addEventListener(name, fn) { events['dialog:' + name] = fn; }
  };
  const document = {
    head: { appendChild() {} }, body: { appendChild() {} },
    createElement(tag) { return tag === 'dialog' ? dialog : node(); },
    addEventListener(name, fn) { events[name] = fn; },
    dispatchEvent(event) { emitted.push(event); }
  };
  const context = { window: {}, document, CustomEvent: function (type, options) { this.type = type; this.detail = options.detail; },
    fetch: async (url, options) => {
      calls.push({ url, body: JSON.parse(options.body), method: options.method });
      const reply = replies.shift();
      if (reply instanceof Error) throw reply;
      return { json: async () => reply };
    }
  };
  vm.runInNewContext(source, context);
  return { api: context.window.InboundReconcile, dialog, nodes, calls, replies, emitted,
    async open(reply) {
      replies.push(reply);
      const b = { dataset: { reconcileJob: '7', reconcileSid: '3', reconcileSource: 'receipt' } };
      events.click({ target: { closest: () => b } });
      await flush();
    },
    submit() {
      const elements = Object.fromEntries(['checked_from', 'checked_at', 'search_scope', 'basis'].map(k => [k, { value: k }]));
      elements.no_order = { checked: true };
      return nodes.form.onsubmit({ preventDefault() {}, target: { elements } });
    }
  };
}
const preview = {
  ok: true, job_id: 7, sid: 3, source: 'receipt', token: 'signed-token', identity: 'W:U',
  created_at: '2026-12-02 02:00:00', checked_at: '2026-12-02 02:10:00', error: '<原错误>',
  scope: { po_id: '<采购单>', owner_co_id: 'OWNER', auth_co_id: 'W', warehouse: null,
    warehouses: [{ id: '1', name: '<主仓>' }, { id: '3', name: '附属仓' }], tracking_nos: ['<SF>'] }, snapshot: { po_id: '<采购单>' }
};
(async () => {
  const h = harness();
  for (const status of ['complete', 'pending', 'creating', 'rejected', 'closed_no_order']) {
    assert.equal(h.api.button({ status, id: 7 }, 'receipt', 3), '');
  }
  assert.equal(h.api.button({ status: 'unknown', io_id: '8001' }, 'receipt', 3), '');
  assert.match(h.api.button({ status: 'unknown', id: 7 }, 'joint', 3), /data-reconcile-source="joint"/);
  assert.equal(h.api.history({}), '');
  const html = h.api.history({ closure: { actor: '<操作者>', basis: '<script>', search_scope: 'x', scope: { name: '<原快照>' } } });
  assert(!html.includes('<script>')); assert(html.includes('&lt;script&gt;'));
  assert(html.includes('&lt;原快照&gt;')); assert(html.includes('原请求实收快照'));
  await h.open(preview);
  assert.equal(h.calls.length, 1);
  assert.equal(h.calls[0].url, '/api/inbound/reconcile/preview');
  assert.deepEqual(h.calls[0].body, { source: 'receipt', sid: 3, job_id: 7 });
  const formHTML = h.nodes['.reconcile-content'].innerHTML;
  assert(formHTML.includes('&lt;采购单&gt;')); assert(!formHTML.includes('<采购单>'));
  assert(formHTML.includes('全部附属仓')); assert(formHTML.includes('旧版未记录'));
  for (const field of ['checked_from', 'checked_at', 'search_scope', 'basis', 'no_order']) assert(formHTML.includes('name="' + field + '"'));
  h.replies.push({ ok: true, job: { closure: { actor: '测试核查人', scope: {} } }, msg: '已结案，请重新预览' });
  const first = h.submit(), duplicate = h.submit();
  await Promise.all([first, duplicate]);
  assert.equal(h.calls.length, 2, '快速重复提交仅发送一次');
  assert.equal(h.calls[1].url, '/api/inbound/reconcile/close');
  assert.equal(h.calls[1].body.token, 'signed-token');
  assert.equal(h.calls[1].body.confirmed, true); assert.equal(h.calls[1].body.no_order, true);
  assert.equal(h.emitted[0].type, 'inbound-reconciled');
  assert.equal(h.emitted[0].detail.sid, 3);
  await h.submit(); assert.equal(h.calls.length, 2, '已成功结案不能重放表单');
  assert(!h.calls.some(c => /\/(create|resume)$/.test(c.url)));

  const denied = harness(); await denied.open({ ok: false, msg: '当前ERP身份没有人工结案权限' });
  assert.equal(denied.calls.length, 1); assert(denied.nodes['[role="status"]'].textContent.includes('没有人工结案权限'));
  assert.equal(denied.nodes.form, undefined);

  const interrupted = harness(); await interrupted.open(preview);
  interrupted.replies.push(Error('offline'));
  await interrupted.submit(); await interrupted.submit();
  assert.equal(interrupted.calls.length, 2, '响应中断绝不自动重发');
  assert(interrupted.nodes['.reconcile-content'].textContent.includes('核实是否已结案'));
  assert.equal(interrupted.emitted[0].type, 'inbound-reconciled');
  console.log('inbound reconciliation UI: 4 scenarios passed (helpers, close/double-submit, denied, interrupted)');
})().catch(err => { console.error(err); process.exitCode = 1; });
