/* Node + 轻量 DOM 替身执行真实 inbound.js：验证渲染/事件/请求，不代表浏览器视觉验收。 */
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const test = require('node:test');

function decode(value) {
  return value.replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>').replace(/&amp;/g, '&');
}
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.attrs = {}; this.dataset = {}; this.value = ''; }
  setAttribute(k, v) { this.attrs[k] = v; }
  addEventListener() {}
  showModal() { this.open = true; }
  close() { this.open = false; }
  set innerHTML(html) {
    this.html = html;
    this.children = Array.from(html.matchAll(/<([a-z][\w-]*)\b([^>]*)>/gi), m => {
      const el = new Element(m[1]);
      for (const a of m[2].matchAll(/([\w-]+)="([^"]*)"/g)) {
        const value = decode(a[2]);
        el.attrs[a[1]] = value;
        if (a[1] === 'value') el.value = value;
        if (a[1].startsWith('data-')) el.dataset[a[1].slice(5)] = value;
      }
      return el;
    });
  }
  get innerHTML() { return this.html || ''; }
  querySelectorAll(selector) {
    const all = this.children.flatMap(el => [el, ...el.querySelectorAll('*')]);
    if (selector === '*') return all;
    return all.filter(el => selector.split(/,\s*/).some(s => {
      if (s.startsWith('.')) return (el.attrs.class || '').split(' ').includes(s.slice(1));
      if (s.startsWith('[')) return Object.hasOwn(el.attrs, s.slice(1, -1));
      return el.tag === s;
    }));
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}

function fixture(split = true) {
  let dialog;
  const state = { status: 'none', problems: [], split, assignments: [] };
  const requests = [];
  const snapshot = {
    po_id: '123', batches: [{ tracking_no: 'TEST-001' }],
    items: [{ sku_id: '<A&>', name: '测试商品', qty: '7', outside_purchase: false }],
    purchase_lines: ['101', '102'].map((pid, i) => ({
      sku_id: '<A&>', poi_id: pid, ordered_qty: '10', received_qty: '0', available_qty: '10',
      price_fields: { price: i ? '20.00' : '10.00' }, problems: []
    }))
  };
  const document = {
    createElement(tag) { dialog = new Element(tag); return dialog; },
    body: { appendChild() {} }, addEventListener() {}, dispatchEvent() {}
  };
  const context = vm.createContext({ document, window: {}, CustomEvent: class {}, fetch: async (url, options) => {
    const body = options && options.body ? JSON.parse(options.body) : undefined;
    requests.push({ url, body });
    let result;
    if (url.startsWith('/api/inbound/options')) {
      result = { ok: true, owner: 'O', auth: 'W', warehouses: [{ id: '1', name: '主仓' }] };
    } else if (url.startsWith('/api/inbound/preview')) {
      const snap = JSON.parse(JSON.stringify(snapshot));
      if (url.includes('wh_id=1')) snap.warehouse = { id: '1', name: '主仓' };
      snap.purchase_lines[0].problems = state.problems;
      result = { ok: true, snapshot: snap, fingerprint: 'FP', jobs: [], warnings: [], total_qty: '7' };
      if (state.split) result.allocation = { write_supported: false, reason: '协议尚未验证',
        draft_status: state.status, draft_revision: state.status === 'none' ? '' : 'REV',
        allocations: state.status === 'current' ? state.assignments : [] };
    } else if (url === '/api/inbound/allocation') {
      state.status = 'current'; state.assignments = body.allocations;
      result = { ok: true, msg: '本地分配草稿已保存，尚未写入 ERP' };
    } else if (url === '/api/inbound/create') result = { ok: true, msg: '模拟普通单' };
    else throw new Error('unexpected request ' + url);
    return { json: async () => result };
  } });
  vm.runInContext(fs.readFileSync(path.join(__dirname, 'web/inbound.js'), 'utf8'), context);
  const flush = async () => { await new Promise(setImmediate); await new Promise(setImmediate); };
  return { state, requests, dialog, context, flush, async open() {
    context.window.openInbound(9);
    dialog.querySelectorAll('[data-mode]')[0].onclick();
    await flush();
  }, async warehouse() {
    const el = dialog.querySelector('.inbound-warehouse'); el.value = '1'; el.onchange(); await flush();
  } };
}

test('split form displays stable IDs/prices and waits for warehouse', async () => {
  const f = fixture(); await f.open();
  const html = f.dialog.querySelector('.inbound-content').innerHTML;
  assert.ok(html.includes('101') && html.includes('102') && html.includes('10.00') && html.includes('20.00'));
  assert.ok(html.includes('&lt;A&amp;&gt;'));
  assert.ok(html.includes('未扣除其他待入库草稿'));
  assert.equal(f.dialog.querySelector('.inbound-create'), null);
  assert.equal(f.dialog.querySelector('.inbound-save-allocation'), null);
  await f.warehouse();
  assert.ok(f.dialog.querySelector('.inbound-save-allocation'));
});

test('save uses raw decimal strings and stable IDs then reloads local draft', async () => {
  const f = fixture(); await f.open(); await f.warehouse();
  const inputs = f.dialog.querySelectorAll('.inbound-allocation-qty');
  inputs[0].value = '3.25'; inputs[1].value = '3.75';
  f.dialog.querySelector('.inbound-save-allocation').onclick(); await f.flush();
  const saved = f.requests.find(r => r.url === '/api/inbound/allocation');
  assert.deepEqual(saved.body.allocations, [
    { poi_id: '101', sku_id: '<A&>', qty: '3.25' }, { poi_id: '102', sku_id: '<A&>', qty: '3.75' }
  ]);
  assert.equal(saved.body.wh_id, '1'); assert.equal(saved.body.mode, 'purchase_only');
  assert.equal(saved.body.fingerprint, 'FP'); assert.equal(saved.body.expected_draft, '');
  assert.equal(f.requests.some(r => r.url === '/api/inbound/create'), false);
  assert.ok(f.requests.some(r => r.url.includes('allocation=1')));
  assert.deepEqual(f.dialog.querySelectorAll('.inbound-allocation-qty').map(el => el.value), ['3.25', '3.75']);
  assert.ok(f.dialog.querySelector('.inbound-content').innerHTML.includes('已回读当前本地分配草稿'));
});

test('stale draft values are cleared and never offered for ERP submission', async () => {
  const f = fixture(); f.state.status = 'stale'; f.state.assignments = [{ poi_id: '101', qty: '99' }];
  await f.open(); await f.warehouse();
  assert.ok(f.dialog.querySelector('.inbound-content').innerHTML.includes('旧分配草稿已过期'));
  assert.deepEqual(f.dialog.querySelectorAll('.inbound-allocation-qty').map(el => el.value), ['', '']);
  assert.equal(f.dialog.querySelector('.inbound-create'), null);
});

test('unverifiable purchase lines cannot be saved or sent to ERP', async () => {
  const f = fixture(); f.state.problems = ['缺少唯一稳定采购明细标识'];
  await f.open(); await f.warehouse();
  assert.equal(f.dialog.querySelector('.inbound-save-allocation'), null);
  assert.equal(f.dialog.querySelector('.inbound-create'), null);
});

test('ordinary single-line orders keep the existing confirmation payload', async () => {
  const f = fixture(false); await f.open(); await f.warehouse();
  assert.equal(f.dialog.querySelector('.inbound-save-allocation'), null);
  f.dialog.querySelector('.inbound-create').onclick(); await f.flush();
  assert.deepEqual(f.requests.find(r => r.url === '/api/inbound/create').body,
    { sid: 9, wh_id: '1', fingerprint: 'FP', mode: 'purchase_only', confirmed: true });
});
