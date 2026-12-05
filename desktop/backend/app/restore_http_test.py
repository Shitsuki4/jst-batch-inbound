# -*- coding: utf-8 -*-
"""Restore HTTP wiring: confirm gate, pre-restore backup, write block while staged, cancel."""
import json
from concurrent.futures import ThreadPoolExecutor
import os
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request
import zipfile

_TMP = tempfile.TemporaryDirectory(prefix='jst-restore-http-')
os.environ['JST_DB_DIR'] = _TMP.name
os.environ['JST_NO_BROWSER'] = '1'
os.environ.pop('JST_NATIVE_PORT', None)
import server  # noqa: E402
import restore  # noqa: E402


class RestoreHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.http = server.DesktopHTTPServer(('127.0.0.1', 0), server.Handler)
        threading.Thread(target=cls.http.serve_forever, daemon=True).start()
        cls.base = 'http://127.0.0.1:%d' % cls.http.server_address[1]
        cls.backup = server.BACKUPS.create('manual')
        cls.bid = os.path.basename(restore.list_backups(server.BACKUPS.root)[0]['directory'])

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown(); cls.http.server_close()
        server.STORE.db.close()

    def call(self, path, body=None):
        req = urllib.request.Request(self.base + path, headers={'Content-Type': 'application/json'},
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=15) as r: return json.load(r)
        except urllib.error.HTTPError as e:
            with e: return json.load(e)

    def tearDown(self):
        self.call('/api/restore/cancel', {})

    def test_scan_waiting_for_restore_lock_is_rejected(self):
        staging, scan_waiting = threading.Event(), threading.Event()
        preview, acquire = restore.preview_source, server.state_lock.acquire
        sid = server.STORE.open_session("P", "P", "po_id", {}, [])

        def wait_for_scan(*args):
            staging.set()
            self.assertTrue(scan_waiting.wait(5))
            return preview(*args)

        def observe_lock(*args, **kwargs):
            if staging.is_set() and not server.state_lock.held():
                scan_waiting.set()
            return acquire(*args, **kwargs)

        with mock.patch.object(restore, "preview_source", wait_for_scan), mock.patch.object(server.state_lock, "acquire", observe_lock):
            with ThreadPoolExecutor(2) as pool:
                prepare = pool.submit(self.call, "/api/restore/stage", {"id": self.bid, "confirm": "恢复"})
                self.assertTrue(staging.wait(5))
                scan = pool.submit(self.call, "/api/tracking/scan", {"sid": sid, "tracking_no": "QUEUED"})
                self.assertTrue(prepare.result(timeout=10)["pending"])
                self.assertFalse(scan.result(timeout=10)["ok"])
        self.assertFalse(server.STORE.batches(sid))

    def make_zip(self, name):
        path = os.path.join(_TMP.name, name)
        backup_dir = os.path.join(server.BACKUPS.root, self.bid)
        with zipfile.ZipFile(path, 'w') as z:
            for member in os.listdir(backup_dir):
                z.write(os.path.join(backup_dir, member), 'backup/' + member)
        return path

    def assert_not_staged(self):
        self.assertFalse(os.path.exists(os.path.join(_TMP.name, restore.PENDING)))
        self.assertFalse(os.path.exists(os.path.join(_TMP.name, restore.PENDING_TMP)))

    def test_list_and_preview(self):
        r = self.call('/api/restore/list')
        self.assertTrue(r['ok'], r); self.assertFalse(r['pending'])
        self.assertIn(self.bid, [os.path.basename(b['directory']) for b in r['backups']])
        p = self.call('/api/restore/preview?id=' + self.bid)
        self.assertTrue(p['ok'], p); self.assertTrue(p['verify']['ok'], p)
        self.assertFalse(self.call('/api/restore/preview?id=../x')['ok'])

    def test_zip_preview_uses_folder_validation_and_preview(self):
        path = self.make_zip('api-preview.zip')
        folder = self.call('/api/restore/preview?id=' + self.bid)
        p = self.call('/api/restore/preview?path=' + urllib.parse.quote(path))
        self.assertTrue(p['ok'], p)
        self.assertTrue(p['verify']['ok'], p)
        self.assertIsNotNone(p['preview'], p)
        self.assertIn('dbs', p['preview'])
        self.assertEqual(p['verify'], folder['verify'])
        self.assertEqual(p['preview'], folder['preview'])
        self.assert_not_staged()

    def test_stage_accepts_manifest_path(self):
        path = os.path.join(server.BACKUPS.root, self.bid, 'manifest.json')
        p = self.call('/api/restore/preview?path=' + urllib.parse.quote(path))
        self.assertTrue(p['verify']['ok'], p)
        r = self.call('/api/restore/stage', {'path': path, 'confirm': '恢复'})
        self.assertTrue(r['ok'], r)
        self.assertTrue(r['pending'], r)

    def test_invalid_zip_preview_and_execution_are_refused(self):
        path = os.path.join(_TMP.name, 'invalid.zip')
        with zipfile.ZipFile(path, 'w') as z:
            z.writestr('manifest.json', '[]')
        p = self.call('/api/restore/preview?path=' + urllib.parse.quote(path))
        self.assertTrue(p['ok'], p)
        self.assertFalse(p['verify']['ok'], p)
        self.assertIsNone(p['preview'], p)
        self.assertTrue(p['verify']['errors'], p)
        with mock.patch.object(server.BACKUPS, 'create') as create:
            r = self.call('/api/restore/stage', {'path': path, 'confirm': '恢复'})
            create.assert_not_called()
        self.assertFalse(r['ok'], r)
        self.assert_not_staged()

    def test_execution_rechecks_zip_changed_after_preview(self):
        path = self.make_zip('changed-after-api-preview.zip')
        p = self.call('/api/restore/preview?path=' + urllib.parse.quote(path))
        self.assertTrue(p['verify']['ok'], p)
        backup_dir = os.path.join(server.BACKUPS.root, self.bid)
        with zipfile.ZipFile(path, 'w') as z:
            for name in os.listdir(backup_dir):
                if name == 'jst.db':
                    z.writestr('backup/' + name, b'changed after preview')
                else:
                    z.write(os.path.join(backup_dir, name), 'backup/' + name)
        with mock.patch.object(server.BACKUPS, 'create') as create:
            r = self.call('/api/restore/stage', {'path': path, 'confirm': '恢复'})
            create.assert_not_called()
        self.assertFalse(r['ok'], r)
        self.assertIn('校验', r['msg'])
        self.assert_not_staged()

    def test_execution_rechecks_unreadable_inbound_records(self):
        path = self.make_zip('inbound-read-error.zip')
        p = self.call('/api/restore/preview?path=' + urllib.parse.quote(path))
        self.assertEqual(p['preview']['inbound_check_errors'], [], p)
        current = os.path.join(_TMP.name, 'joint_receipts.db')
        with sqlite3.connect(current) as db:
            db.execute('CREATE TABLE inbound_job (status TEXT)')
            db.execute("INSERT INTO inbound_job VALUES ('complete')")
        db.close()
        try:
            p = self.call('/api/restore/preview?path=' + urllib.parse.quote(path))
            self.assertTrue(p['verify']['ok'], p)
            self.assertTrue(p['preview']['inbound_check_errors'], p)
            with mock.patch.object(server.BACKUPS, 'create') as create:
                r = self.call('/api/restore/stage', {'path': path, 'confirm': '恢复'})
                create.assert_not_called()
            self.assertFalse(r['ok'], r)
            self.assertIn('入库记录未能完整核对', r['msg'])
            self.assert_not_staged()
        finally:
            os.remove(current)

    def test_stage_refused_without_confirm(self):
        for body in ({'id': self.bid}, {'id': self.bid, 'confirm': 'yes'}):
            r = self.call('/api/restore/stage', body)
            self.assertFalse(r['ok'], r)
        r = self.call('/api/restore/stage', {'id': self.bid, 'confirm': '恢复', 'recording': True})
        self.assertFalse(r['ok'], r)
        self.assertFalse(os.path.isdir(os.path.join(_TMP.name, restore.PENDING)))

    def test_stage_refused_with_unfinished_inbound(self):
        db = server.STORE.db
        db.execute("PRAGMA foreign_keys=OFF")
        cur = db.execute("INSERT INTO inbound_job(session_id,fingerprint,snapshot_json,login_co_id,status,created_at,updated_at) "
                         "VALUES(999,'fp-restore-http','{}','1','unknown','t','t')")
        db.commit()
        try:
            r = self.call('/api/restore/stage', {'id': self.bid, 'confirm': '恢复'})
        finally:
            db.execute("DELETE FROM inbound_job WHERE id=?", (cur.lastrowid,)); db.commit()
        self.assertFalse(r['ok'], r); self.assertIn('入库', r['msg'])
        self.assertFalse(os.path.isdir(os.path.join(_TMP.name, restore.PENDING)))

    def test_write_blocked_while_staged_and_cancel_unblocks(self):
        before = len(restore.list_backups(server.BACKUPS.root))
        r = self.call('/api/restore/stage', {'id': self.bid, 'confirm': '恢复'})
        self.assertTrue(r['ok'], r); self.assertTrue(r['pending'])
        rows = restore.list_backups(server.BACKUPS.root)
        self.assertEqual(len(rows), before + 1)
        self.assertIn('pre-restore', [b['reason'] for b in rows])
        self.assertEqual(r['pre_restore_label'], '恢复前自动备份')
        blocked = self.call('/api/backup/create', {})
        self.assertFalse(blocked['ok'], blocked); self.assertIn('恢复', blocked['msg'])
        self.assertTrue(self.call('/api/restore/list')['pending'])
        c = self.call('/api/restore/cancel', {})
        self.assertTrue(c['ok'], c)
        self.assertFalse(os.path.isdir(os.path.join(_TMP.name, restore.PENDING)))
        self.assertTrue(self.call('/api/backup/create', {})['ok'])

    def test_result_is_one_time(self):
        restore._write_json_atomic(os.path.join(_TMP.name, restore.RESULT), {'ok': True, 'status': 'applied'})
        self.assertEqual(self.call('/api/restore/result')['result']['status'], 'applied')
        self.assertIsNone(self.call('/api/restore/result')['result'])


if __name__ == '__main__':
    unittest.main()
