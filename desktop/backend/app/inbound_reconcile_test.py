"""入库未知单人工结案：临时 SQLite / FakeJst，不连接真实ERP。"""
import concurrent.futures
import json
import os
import sqlite3
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from inbound import InboundError, InboundService, PurchaseInAPI
from inbound_http_test import Fixture
from inbound_reconcile import InboundReconciliation, TTL
import inbound_test as base
from store import Store, now_str


def allow_scope(client):
    client.partners = lambda: [{'id': 'OWNER', 'name': '测试货主'}]
    client.wms_list = lambda: [{'id': 'WAREHOUSE', 'name': '测试仓库公司'}]


def evidence(preview):
    return dict(token=preview['token'], confirmed=True, no_order=True,
                checked_from=preview['created_at'], checked_at=now_str(),
                search_scope='按原采购单、原货主和仓库公司核查主仓、全部附属仓及全部单据状态',
                basis='离线测试证据：ERP按完整时间范围查询没有原请求对应单据，截图工单 TEST-001')


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        base.InboundTests.setUp(self)
        self.add = lambda batch, sku='A', qty=2, matched=True: self.st.add_qty(
            batch['id'], self.sid, dict(sku_id=sku, name=sku, matched=matched), qty)[0]
        self.add(self.b1)
        allow_scope(self.jst)
        self.auth = patch.dict(os.environ, JST_INBOUND_RECONCILERS='WAREHOUSE:USER')
        self.auth.start(); self.addCleanup(self.auth.stop)
        self.rec = InboundReconciliation(self.svc, 'receipt')

    tearDown = base.InboundTests.tearDown

    def unknown(self, mode=None, wh='1'):
        p = self.svc.preview(self.sid, wh, mode=mode)
        with patch.object(PurchaseInAPI, 'create', side_effect=TimeoutError('离线模拟：请求未到ERP')):
            with self.assertRaises(InboundError):
                self.svc.create(self.sid, p['fingerprint'], wh, mode=mode)
        return p, self.st.inbound_jobs(self.sid)[0]

    def prepare(self, job):
        return self.rec.preview(self.sid, job['id'])

    def test_close_preserves_history_unlocks_and_old_confirm_never_resends(self):
        old, job = self.unknown()
        original = self.st.get_inbound(job['id'])
        p = self.prepare(job); calls = len(self.jst.calls)
        closed = self.rec.close(self.sid, job['id'], evidence(p))
        self.assertEqual(closed['status'], 'closed_no_order')
        for key in ('snapshot_json', 'fingerprint', 'error', 'created_at', 'io_id'):
            self.assertEqual(closed[key], original[key], key)
        self.assertEqual(closed['closure']['login_uid'], 'USER')
        self.assertEqual(closed['closure']['scope'], json.loads(original['snapshot_json']))
        self.assertEqual([c[1] for c in self.jst.calls[calls:]], ['LoadWarehouse'])
        self.assertEqual(self.jst.creates, 0)
        self.assertIsNone(self.st.batches(self.sid)[0]['inbound_job_id'])
        fresh = self.svc.preview(self.sid, '1')
        self.assertEqual(fresh['total_qty'], old['total_qty'])
        self.assertNotEqual(fresh['fingerprint'], old['fingerprint'])
        calls = len(self.jst.calls)
        for action in (lambda: self.svc.create(self.sid, old['fingerprint'], '1'),
                       lambda: self.svc.resume(job['id']), lambda: self.svc.resume(job['id'], '8001'),
                       lambda: self.rec.close(self.sid, job['id'], evidence(p))):
            with self.assertRaisesRegex(InboundError, '结案'): action()
        self.assertEqual(calls, len(self.jst.calls))
        new = self.svc.create(self.sid, fresh['fingerprint'], '1')
        self.assertEqual((new['status'], self.jst.creates), ('complete', 1))
        self.assertEqual(len(self.st.inbound_jobs(self.sid)), 2)

    def test_evidence_is_visible_in_operations_and_csv(self):
        from operations import Operations
        _, job = self.unknown()
        self.rec.close(self.sid, job['id'], evidence(self.prepare(job)))
        ops = Operations(self.st, self.jst, SimpleNamespace(history=lambda review=False: []))
        row = ops.rows()[0]
        self.assertEqual(row['status'], 'closed_no_order')
        self.assertIn('TEST-001', row['detail'])
        self.assertIn('已结案无原单', row['title'])
        self.assertIn('TEST-001', ops.export().decode('utf-8-sig'))

    def test_close_only_releases_second_partial_job(self):
        self.add(self.b1, 'X', 5, False)
        p = self.svc.preview(self.sid, '1', mode='purchase_only')
        first = self.svc.create(self.sid, p['fingerprint'], '1', mode='purchase_only')
        _, job = self.unknown('all_received')
        self.rec.close(self.sid, job['id'], evidence(self.prepare(job)))
        self.assertEqual(self.st.batches(self.sid)[0]['inbound_job_id'], first['id'])
        lines = {l['sku_id']: l['submitted_job_id'] for l in self.st.batch_lines(self.b1['id'])}
        self.assertEqual(lines, {'A': first['id'], 'X': None})
        self.assertEqual(self.svc.preview(self.sid, '1', mode='all_received')['total_qty'], '5.0')
        with self.assertRaises(Exception): self.st.set_qty(self.st.batch_lines(self.b1['id'])[0]['id'], 8)

    def test_atomic_rollback_when_evidence_cannot_be_saved(self):
        _, job = self.unknown(); p = self.prepare(job)
        self.st.db.execute("CREATE TRIGGER fail_closure BEFORE INSERT ON inbound_closure BEGIN SELECT RAISE(ABORT,'test full disk'); END")
        self.st.db.commit()
        with self.assertRaises(sqlite3.IntegrityError): self.rec.close(self.sid, job['id'], evidence(p))
        self.assertEqual(self.st.get_inbound(job['id'])['status'], 'unknown')
        self.assertEqual(self.st.batches(self.sid)[0]['inbound_job_id'], job['id'])
        self.assertIsNone(self.st.get_inbound(job['id'])['closure'])

    def test_legacy_database_and_whole_batch_lock(self):
        _, job = self.unknown(wh=None)
        self.st.db.execute('DELETE FROM inbound_line')
        self.st.db.execute('UPDATE inbound_batch SET line_scoped=0')
        self.st.db.execute('DROP TRIGGER inbound_closure_update')
        self.st.db.execute('DROP TRIGGER inbound_closure_delete')
        self.st.db.execute('DROP TABLE inbound_closure')
        self.st.db.commit(); self.st.db.close()
        self.st = Store(self.path); self.svc = InboundService(self.st, self.jst)
        self.rec = InboundReconciliation(self.svc, 'receipt')
        self.assertFalse(self.st.get_inbound(job['id'])['closure'])
        self.rec.close(self.sid, job['id'], evidence(self.prepare(job)))
        self.st.set_qty(self.st.batch_lines(self.b1['id'])[0]['id'], 3)
        self.st.db.close(); self.st = Store(self.path)
        self.assertEqual(self.st.get_inbound(job['id'])['status'], 'closed_no_order')
        with self.assertRaises(sqlite3.IntegrityError):
            self.st.db.execute('DELETE FROM inbound_closure')
        self.st.db.rollback()
        with self.assertRaises(sqlite3.IntegrityError):
            self.st.db.execute("UPDATE inbound_closure SET evidence_json='{}'")
        self.st.db.rollback()

    def test_evidence_and_times_must_be_explicit_valid_and_cover_request(self):
        _, job = self.unknown(); p = self.prepare(job); good = evidence(p)
        bad = [dict(confirmed=False), dict(confirmed='true'), dict(no_order='true'), dict(no_order=False),
               dict(search_scope=''), dict(search_scope={}), dict(basis='无'), dict(basis='x' * 2001),
               dict(basis='hello\x00world'), dict(checked_from='bad'), dict(checked_at='2999-01-01 00:00:00'),
               dict(checked_at='2000-01-01 00:00:00'), dict(checked_from='2999-01-01 00:00:00')]
        for values in bad:
            with self.subTest(values=values), self.assertRaises(InboundError):
                self.rec.close(self.sid, job['id'], dict(good, **values))
            self.assertEqual(self.st.get_inbound(job['id'])['status'], 'unknown')

    def test_only_unknown_without_io_is_eligible(self):
        _, job = self.unknown()
        for status, io in [('creating', ''), ('pending', ''), ('complete', '8001'), ('rejected', ''), ('unknown', '8001')]:
            self.st.update_inbound(job['id'], status, io_id=io)
            with self.subTest(status=status, io=io), self.assertRaises(InboundError): self.prepare(job)

    def test_default_deny_wrong_company_scope_warehouse_and_failed_queries(self):
        _, job = self.unknown()
        for identity in ['', 'WAREHOUSE:OTHER', 'OTHER:USER', '*']:
            with patch.dict(os.environ, JST_INBOUND_RECONCILERS=identity), self.assertRaises(InboundError): self.prepare(job)
        with patch.object(self.jst, 'coid', 'OTHER'), patch.dict(os.environ, JST_INBOUND_RECONCILERS='OTHER:USER'):
            with self.assertRaisesRegex(InboundError, '公司'): self.prepare(job)
        for method in ('partners', 'wms_list'):
            with patch.object(self.jst, method, return_value=None), self.assertRaises(InboundError): self.prepare(job)
            with patch.object(self.jst, method, side_effect=TimeoutError), self.assertRaises(TimeoutError): self.prepare(job)
        with patch.object(self.jst, 'partners', return_value=[]), self.assertRaises(InboundError): self.prepare(job)
        with patch.object(PurchaseInAPI, 'warehouses', return_value=[{'id':'9','name':'别的仓'}]):
            with self.assertRaisesRegex(InboundError, '仓库'): self.prepare(job)
        self.assertEqual(self.st.get_inbound(job['id'])['status'], 'unknown')

    def test_preview_bound_to_login_scope_source_session_and_local_version(self):
        _, job = self.unknown(); p = self.prepare(job)
        with self.assertRaises(InboundError): self.rec.preview(self.sid + 1, job['id'])
        with self.assertRaises(InboundError):
            InboundReconciliation(self.svc, 'unplanned').close(self.sid, job['id'], evidence(p))
        with patch.object(self.jst, 'uid', 'SECOND'), patch.dict(os.environ, JST_INBOUND_RECONCILERS='WAREHOUSE:SECOND'):
            with self.assertRaisesRegex(InboundError, '身份'): self.rec.close(self.sid, job['id'], evidence(p))
        self.add(self.b2)
        with self.assertRaisesRegex(InboundError, '变化'): self.rec.close(self.sid, job['id'], evidence(p))
        p = self.prepare(job)
        for token in ['', 'invalid', p['token'] + '0', '非法令牌', {}, False]:
            with self.assertRaises(InboundError): self.rec.close(self.sid, job['id'], dict(evidence(p), token=token))
        with patch('inbound_reconcile.time.time', return_value=time.time() + TTL + 1):
            with self.assertRaisesRegex(InboundError, '过期'): self.rec.close(self.sid, job['id'], evidence(p))

    def test_empty_permission_queries_deny_even_for_own_company(self):
        # JST converts some ERP query failures to []; the self-company fallback
        # must not turn these failures into permission to release a request.
        self.st.db.execute("UPDATE session SET owner_co_id='WAREHOUSE' WHERE id=?", (self.sid,))
        self.st.db.commit()
        allow_scope(self.jst)
        _, job = self.unknown()
        p = self.prepare(job)
        for method in ('partners', 'wms_list'):
            with self.subTest(method=method), patch.object(self.jst, method, return_value=[]):
                with self.assertRaisesRegex(InboundError, '权限'):
                    self.prepare(job)
                with self.assertRaisesRegex(InboundError, '权限'):
                    self.rec.close(self.sid, job['id'], evidence(p))
            self.assertEqual(self.st.get_inbound(job['id'])['status'], 'unknown')
            self.assertEqual(self.st.batches(self.sid)[0]['inbound_job_id'], job['id'])
            self.assertIsNone(self.st.get_inbound(job['id'])['closure'])
        self.assertEqual(self.jst.creates, 0)

    def test_permission_or_identity_change_during_remote_read_denies(self):
        _, job = self.unknown(); p = self.prepare(job)
        with patch.object(self.jst, 'partners', return_value=[]), self.assertRaises(InboundError):
            self.rec.close(self.sid, job['id'], evidence(p))
        def changed():
            self.jst.uid = 'NEW'
            return [{'id': 'OWNER'}]
        with patch.object(self.jst, 'partners', side_effect=changed):
            with self.assertRaisesRegex(InboundError, '身份'): self.prepare(job)
        self.assertEqual(self.st.get_inbound(job['id'])['status'], 'unknown')

    def test_known_original_still_binds_via_original_resume(self):
        p = self.svc.preview(self.sid, '1'); self.jst.lose_create = True
        with self.assertRaises(InboundError): self.svc.create(self.sid, p['fingerprint'], '1')
        job = self.st.inbound_jobs(self.sid)[0]
        self.assertEqual(self.svc.resume(job['id'], '8001')['status'], 'complete')
        self.assertEqual(self.jst.creates, 1)
        with self.assertRaises(InboundError): self.prepare(job)


class ReconcileHTTPTests(unittest.TestCase):
    def setUp(self):
        self.f = Fixture(); self.s = self.f.server
        self.old_data = self.s.DATA
        self.s.DATA = self.f.temp.name
        from oplog import OpLog
        self.old_oplog = self.s.OPLOG
        self.s.OPLOG = OpLog(lambda: os.path.join(self.f.temp.name, 'operation_log.db'))
        self.s.UNPLANNED.instance = None
        self.s.JOINT.instance = None
        self.auth = patch.dict(os.environ, JST_INBOUND_RECONCILERS='WAREHOUSE:USER')
        self.auth.start(); self.addCleanup(self.auth.stop)
        p = self.f.call('/api/inbound/preview?sid=%d&wh_id=1' % self.f.sid)
        self.old = dict(sid=self.f.sid, wh_id='1', confirmed=True, fingerprint=p['fingerprint'])
        with patch.object(PurchaseInAPI, 'create', side_effect=TimeoutError('offline no order')):
            self.assertFalse(self.f.call('/api/inbound/create', self.old)['ok'])
        self.job = self.s.STORE.inbound_jobs(self.f.sid)[0]
        self.body = dict(source='receipt', sid=self.f.sid, job_id=self.job['id'])

    def tearDown(self):
        for lazy in (self.s.UNPLANNED, self.s.JOINT):
            if lazy.instance is not None:
                lazy.instance.store.db.close(); lazy.instance = None
        self.s.DATA = self.old_data
        self.s.OPLOG = self.old_oplog
        self.f.close()

    def test_round_trip_duplicate_and_repreview(self):
        p = self.f.call('/api/inbound/reconcile/preview', self.body); self.assertTrue(p['ok'], p)
        body = dict(self.body, **evidence(p))
        closed = self.f.call('/api/inbound/reconcile/close', body); self.assertTrue(closed['ok'], closed)
        self.assertEqual(closed['job']['status'], 'closed_no_order')
        self.assertFalse(self.f.call('/api/inbound/reconcile/close', body)['ok'])
        self.assertFalse(self.f.call('/api/inbound/create', self.old)['ok'])
        self.assertFalse(self.f.call('/api/inbound/resume', dict(job_id=self.job['id'], io_id='8001', confirmed=True))['ok'])
        self.assertEqual(self.s.JST.creates, 0)
        records = self.s.OPLOG.query(limit=100)['rows']
        self.assertEqual(sum(r['op'] == 'inbound_reconcile' and r['result'] == 'ok' for r in records), 1)
        self.assertFalse(any('未完成的入库' in v for v in self.s.restore_blockers()))
        p = self.f.call('/api/inbound/preview?sid=%d&wh_id=1' % self.f.sid)
        self.assertNotEqual(p['fingerprint'], self.old['fingerprint'])
        self.assertTrue(self.f.call('/api/inbound/create', dict(self.old, fingerprint=p['fingerprint']))['ok'])
        for asset in ('/inbound-reconcile.js', '/unplanned.html', '/joint.html', '/purchase-watch.html'):
            with __import__('urllib.request', fromlist=['urlopen']).urlopen(self.f.base + asset) as r:
                text = r.read().decode('utf-8'); self.assertTrue(text)
                if asset.endswith('.html'): self.assertIn('/inbound-reconcile.js', text)

    def test_transport_auth_and_scope_rejections(self):
        p = self.f.call('/api/inbound/reconcile/preview', self.body); body = dict(self.body, **evidence(p))
        for route in ('preview', 'close'):
            payload = self.body if route == 'preview' else body
            self.assertFalse(self.f.call('/api/inbound/reconcile/' + route, payload, 'https://elsewhere.example')['ok'])
            with patch.dict(os.environ, JST_INBOUND_RECONCILERS=''):
                self.assertFalse(self.f.call('/api/inbound/reconcile/' + route, payload)['ok'])
            with patch.dict(os.environ, JST_LOCAL_AUTH='1', JST_NATIVE_TOKEN='offline-native-token-for-reconciliation-tests'):
                self.assertFalse(self.f.call('/api/inbound/reconcile/' + route, payload)['ok'])
        for values in (dict(source='bad'), dict(sid=self.f.sid + 1), dict(source='unplanned')):
            self.assertFalse(self.f.call('/api/inbound/reconcile/close', dict(body, **values))['ok'])
        self.assertEqual(self.s.STORE.get_inbound(self.job['id'])['status'], 'unknown')
        # Even a forged loopback Host does not authorize a LAN peer / public listener.
        for peer, bind in [('192.0.2.10', '127.0.0.1'), ('127.0.0.1', '0.0.0.0')]:
            fake = SimpleNamespace(client_address=(peer, 1), server=SimpleNamespace(server_address=(bind, 1)),
                                   _fail=lambda msg, **kw: dict(ok=False, msg=msg))
            self.assertFalse(self.s.Handler._inbound_reconcile(fake)['ok'])
        from pda import POSTS
        self.assertNotIn('/api/inbound/reconcile/close', POSTS)
        self.assertNotIn('/api/inbound/reconcile/preview', POSTS)

    def test_unrelated_unknown_inbound_still_blocks_restore(self):
        self.s.STORE.db.execute("INSERT INTO inbound_job(session_id,fingerprint,snapshot_json,login_co_id,status,created_at,updated_at) VALUES(999,'other-unknown','{}','WAREHOUSE','unknown','t','t')")
        self.s.STORE.db.commit()
        p = self.f.call('/api/inbound/reconcile/preview', self.body)
        self.assertTrue(self.f.call('/api/inbound/reconcile/close', dict(self.body, **evidence(p)))['ok'])
        self.assertTrue(any('未完成的入库' in v for v in self.s.restore_blockers()))

    def test_concurrent_close_only_once_and_audit_once(self):
        p = self.f.call('/api/inbound/reconcile/preview', self.body); body = dict(self.body, **evidence(p))
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.f.call('/api/inbound/reconcile/close', body), range(4)))
        self.assertEqual(sum(r['ok'] for r in results), 1, results)
        self.assertEqual(self.s.STORE.db.execute('SELECT COUNT(*) FROM inbound_closure').fetchone()[0], 1)
        self.assertEqual(self.s.JST.creates, 0)

    def test_close_and_original_resume_serialize(self):
        # Fake an original ERP draft found after timeout; two operators act on the same request.
        original = json.loads(self.job['snapshot_json'])
        PurchaseInAPI(self.s.JST, original['owner_co_id'], original['auth_co_id']).create(original['po_id'])
        p = self.f.call('/api/inbound/reconcile/preview', self.body)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            close = pool.submit(self.f.call, '/api/inbound/reconcile/close', dict(self.body, **evidence(p)))
            resume = pool.submit(self.f.call, '/api/inbound/resume', dict(job_id=self.job['id'], io_id='8001', confirmed=True))
            results = [close.result(), resume.result()]
        self.assertEqual(sum(r['ok'] for r in results), 1, results)
        self.assertIn(self.s.STORE.get_inbound(self.job['id'])['status'], ('closed_no_order', 'complete'))
        self.assertEqual(self.s.JST.creates, 1)


class OtherReceiptModeTests(unittest.TestCase):
    def setUp(self):
        auth = patch.dict(os.environ, JST_INBOUND_RECONCILERS='WAREHOUSE:USER')
        auth.start(); self.addCleanup(auth.stop)

    def test_unplanned_can_repreview_after_close(self):
        import unplanned_test
        t = unplanned_test.UnplannedTest(); t.setUp(); self.addCleanup(t.tearDown)
        t.receive(); t.match(); allow_scope(t.j)
        p = t.s.inbound.preview(t.sid, '3')
        with patch.object(PurchaseInAPI, 'create', side_effect=TimeoutError('offline no order')):
            with self.assertRaises(InboundError): t.s.inbound.create(t.sid, p['fingerprint'], '3')
        j = t.s.store.inbound_jobs(t.sid)[0]
        rec = InboundReconciliation(t.s.inbound, 'unplanned')
        rec.close(t.sid, j['id'], evidence(rec.preview(t.sid, j['id'])))
        self.assertFalse(t.s.state(t.sid)['locked'])
        self.assertEqual(t.s.state(t.sid)['total'], 20)
        fresh = t.s.inbound.preview(t.sid, '3')
        self.assertNotEqual(fresh['fingerprint'], p['fingerprint'])
        with self.assertRaisesRegex(InboundError, '结案'): t.s.inbound.create(t.sid, p['fingerprint'], '3')
        self.assertEqual(t.j.creates, 0)
        self.assertEqual(t.s.inbound.create(t.sid, fresh['fingerprint'], '3')['status'], 'complete')

    def test_joint_can_repreview_same_allocation_with_history_intact(self):
        import joint_receipt_test
        t = joint_receipt_test.JointTest(); t.setUp(); self.addCleanup(t.tearDown)
        t.receive(); state = t.plan(); allow_scope(t.j)
        stage = state['stages'][0]; sid = stage['sid']
        p = t.s.inbound.preview(sid, '1')
        with patch.object(PurchaseInAPI, 'create', side_effect=TimeoutError('offline no order')):
            with self.assertRaises(InboundError): t.s.inbound.create(sid, p['fingerprint'], '1', mode=stage['mode'])
        j = t.s.store.inbound_jobs(sid)[0]
        rec = InboundReconciliation(t.s.inbound, 'joint')
        rec.close(sid, j['id'], evidence(rec.preview(sid, j['id'])))
        fresh = t.s.inbound.preview(sid, '1')
        self.assertEqual(fresh['snapshot']['joint_allocation'], p['snapshot']['joint_allocation'])
        self.assertNotEqual(fresh['fingerprint'], p['fingerprint'])
        state = t.s.state(t.sid); stage = next(s for s in state['stages'] if s['sid'] == sid)
        self.assertTrue(stage['can_submit']); self.assertTrue(stage['can_cancel'])
        self.assertEqual(stage['jobs'][0]['closure']['result'], 'erp_not_created')
        with self.assertRaisesRegex(InboundError, '结案'): t.s.inbound.create(sid, p['fingerprint'], '1', mode=stage['mode'])
        self.assertEqual(t.j.creates, 0)
        self.assertEqual(t.s.inbound.create(sid, fresh['fingerprint'], '1', mode=stage['mode'])['status'], 'complete')

    def test_joint_closed_no_order_allocation_can_be_reassigned(self):
        from joint_receipt_test import JointTest
        t = JointTest(); t.setUp(); self.addCleanup(t.tearDown)
        t.batch('SF1'); t.add('A', 1); allow_scope(t.j)
        stage = t.plan()['stages'][0]
        sid = stage['sid']
        preview = t.s.inbound.preview(sid, '1')
        with patch.object(PurchaseInAPI, 'create', side_effect=TimeoutError('offline no order')):
            with self.assertRaises(InboundError):
                t.s.inbound.create(sid, preview['fingerprint'], '1', mode=stage['mode'])
        job = t.s.store.inbound_jobs(sid)[0]
        rec = InboundReconciliation(t.s.inbound, 'joint')
        rec.close(sid, job['id'], evidence(rec.preview(sid, job['id'])))
        state = t.change('cancel', stage_sid=sid)
        self.assertEqual(state['batches'][0]['lines'][0]['available'], 1)
        self.assertTrue(state['stages'][0]['cancelled'])
        self.assertFalse(state['stages'][0]['can_submit'])
        self.assertEqual(state['stages'][0]['jobs'][0]['closure']['result'], 'erp_not_created')

    def test_watch_preserves_closed_history_but_does_not_count_it_as_active(self):
        import purchase_watch_test
        t = purchase_watch_test.PurchaseWatchTest(); t.setUp(); self.addCleanup(t.tearDown)
        t.make_modified(); allow_scope(t.j)
        svc = t.service(); p = svc.preview(t.sid, '3')
        with patch.object(PurchaseInAPI, 'create', side_effect=TimeoutError('offline no order')):
            with self.assertRaises(InboundError): svc.create(t.sid, p['fingerprint'], '3')
        j = t.u.store.inbound_jobs(t.sid)[0]
        rec = InboundReconciliation(t.u.inbound, 'unplanned')
        rec.close(t.sid, j['id'], evidence(rec.preview(t.sid, j['id'])))
        cap = t.w.capture(t.get())
        self.assertFalse(cap['jobs'])
        self.assertEqual(cap['groups'][0]['jobs'][0]['status'], 'closed_no_order')
        fresh = t.service().preview(t.sid, '3')
        self.assertNotEqual(fresh['fingerprint'], p['fingerprint'])
        job = t.service().create(t.sid, fresh['fingerprint'], '3')
        t.confirm(job); t.w.poll()
        self.assertTrue(t.get()['inbound_complete'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
