"""Loopback HTTP/TLS integration with temporary data and fake ERP only."""
import concurrent.futures
import json
import os
import threading
import unittest
import uuid
from datetime import datetime, timezone
from unittest.mock import patch

from inventory import InventoryService
from operations import Operations
from pda_test import Fixture
from store import Store


class ReconciliationHTTPTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"JST_RECONCILE_SUPERVISORS": "1500:9001,1500:9002"})
        self.env.start()
        self.f = Fixture()
        self.f.pair()
        self.device = self.f.host.authorize(self.f.cookie)

    def tearDown(self):
        self.f.close()
        self.env.stop()

    def reserve(self, device=None):
        f = self.f
        ref = uuid.uuid4().hex
        scan = {"sid": f.sid, "batch_id": f.batch["id"], "code": "A", "qty": 1}
        with f.server.state_lock:
            f.server.OPERATIONS.reserve(ref, "/api/item/scan", scan, "PDA:测试原设备",
                {"id": device or self.device["id"], "name": "测试原设备"})
            f.server.STORE.db.execute("UPDATE pda_request SET status='unknown' WHERE id=?", (ref,))
            f.server.STORE.db.commit()
        return ref, scan

    def evidence(self, kind, ref, **kw):
        b = {"kind":kind, "ref":ref, "request_id":uuid.uuid4().hex, "confirmed":True,
             "result":"not_counted" if kind == "receipt" else "other",
             "basis":"离线核对原设备/收货记录/模拟ERP流水后结案", "check_scope":"测试公司/测试仓库/原请求时段",
             "checked_at":datetime.now(timezone.utc).isoformat(), "actual_qty":"13", "erp_reference":"TEST-ERP-LOG-7"}
        b.update(kw)
        return b

    def close(self, b):
        return self.f.call("/api/operations/reconcile", b)

    def test_http_permission_and_origin_guards_and_server_actor(self):
        f = self.f
        ref, _ = self.reserve()
        body = self.evidence("receipt", ref, actor="spoofed", login_uid="spoofed", role="supervisor")
        self.assertFalse(f.http_call("/api/operations")[1]["can_reconcile"])
        self.assertTrue(f.call("/api/operations")["can_reconcile"])
        self.assertEqual(f.http_call("/api/operations/reconcile", body)[0], 403)
        self.assertFalse(self.f.call("/api/operations/reconcile", body, "https://unrelated.example")["ok"])
        with patch.dict(os.environ, {"JST_RECONCILE_SUPERVISORS":""}):
            self.assertFalse(self.close(body)["ok"])
        self.assertEqual(f.server.OPERATIONS.request(ref)["status"], "unknown")
        result = self.close(body)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["resolution"]["login_uid"], "9001")
        self.assertNotIn("spoofed", result["resolution"]["actor"])
        self.assertEqual(f.http_call("/api/pda/request?id="+ref)[1]["status"], "closed")

    def test_parallel_duplicate_close_is_one_durable_audit_and_no_replay_after_reopen(self):
        f = self.f
        ref, scan = self.reserve()
        body = self.evidence("receipt", ref, result="counted")
        before = f.server.STORE.batch_lines(f.batch["id"])
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.close(body), range(6)))
        self.assertTrue(all(r["ok"] for r in results), results)
        self.assertTrue(all(r["resolution"] == results[0]["resolution"] for r in results))
        with f.server.state_lock:
            self.assertEqual(f.server.STORE.db.execute("SELECT COUNT(*) FROM operation_resolution").fetchone()[0], 1)
            path = f.server.STORE.path
            f.server.STORE.db.close()
            f.server.STORE = Store(path)
            f.server.INVENTORY = InventoryService(f.server.STORE, f.server.JST)
            f.server.OPERATIONS = Operations(f.server.STORE, f.server.JST, f.server.INVENTORY)
        self.assertEqual(self.close(body)["resolution"], results[0]["resolution"])
        self.assertFalse(f.http_call("/api/item/scan", scan, {"X-Request-ID":ref})[1]["ok"])
        self.assertEqual(f.server.STORE.batch_lines(f.batch["id"]), before)
        self.assertEqual(f.server.JST.writes, [])
        self.assertEqual(f.server.JST.creates, 0)

    def test_unclosed_notes_and_new_request_id_cannot_bypass_device_lock(self):
        f = self.f
        ref, scan = self.reserve()
        self.assertTrue(f.http_call("/api/operations/note", {"kind":"receipt", "ref":ref, "text":"操作员已核实"})[1]["ok"])
        result = f.http_call("/api/item/scan", scan, {"X-Request-ID":uuid.uuid4().hex})[1]
        self.assertFalse(result["ok"], result)
        self.assertEqual(f.server.STORE.batch_lines(f.batch["id"])[0]["qty"], 7)
        self.assertTrue(self.close(self.evidence("receipt", ref))["ok"])
        result = f.http_call("/api/item/scan", scan, {"X-Request-ID":uuid.uuid4().hex})[1]
        self.assertTrue(result["ok"], result)
        self.assertEqual(f.server.STORE.batch_lines(f.batch["id"])[0]["qty"], 8)

    def test_restore_blockers_release_only_matching_records_then_restore_can_stage(self):
        f = self.f
        a, _ = self.reserve()
        b, _ = self.reserve("other-test-device")
        inv = f.preview()["job"]
        f.server.JST.fail = "before"
        f.call("/api/inventory/submit", {"token":inv["token"], "confirmed":True})
        f.host.stop()
        blockers = lambda: f.call("/api/restore/list")["blockers"]
        self.assertTrue(any("PDA请求" in x for x in blockers()))
        self.assertFalse(f.call("/api/restore/stage", {"confirm":"恢复", "path":f.temp.name})["ok"])
        self.assertTrue(self.close(self.evidence("receipt", a))["ok"])
        self.assertTrue(any("PDA请求" in x for x in blockers()))
        self.assertTrue(self.close(self.evidence("receipt", b))["ok"])
        self.assertFalse(any("PDA请求" in x for x in blockers()))
        self.assertTrue(any("盘点" in x for x in blockers()))
        before_calls = list(f.server.JST.calls)
        self.assertTrue(self.close(self.evidence("inventory", inv["token"]))["ok"])
        self.assertEqual(f.server.JST.calls, before_calls)
        self.assertEqual(blockers(), [])
        # Stage/cancel only the isolated fixture backup; never apply to a real data directory.
        backup = f.call("/api/backup/create", {})
        self.assertTrue(backup["ok"], backup)
        rows = f.call("/api/restore/list")["backups"]
        bid = os.path.basename(rows[0]["directory"])
        staged = f.call("/api/restore/stage", {"id":bid, "confirm":"恢复"})
        try:
            self.assertTrue(staged["ok"], staged)
            self.assertFalse(self.close(self.evidence("receipt", a))["ok"])
        finally:
            self.assertTrue(f.call("/api/restore/cancel", {})["ok"])

    def test_supervisor_can_lookup_other_users_old_record_without_gaining_write_rights(self):
        f = self.f
        ref, _ = self.reserve()
        inv = f.preview()["job"]
        f.server.JST.uid = "9002"
        record = f.call("/api/operations/detail?kind=receipt&ref=" + ref)
        self.assertTrue(record["ok"], record)
        self.assertEqual(record["record"]["context"]["sid"], f.sid)
        self.assertTrue(any(r["ref"] == ref for r in f.call("/api/operations")["rows"]))
        self.assertFalse(f.call("/api/inventory/submit", {"token":inv["token"], "confirmed":True})["ok"])
        self.assertTrue(self.close(self.evidence("receipt", ref))["ok"])
        f.server.JST.uid, f.server.JST.coid = "9002", "1600"
        with patch.dict(os.environ, {"JST_RECONCILE_SUPERVISORS":"1600:9002"}):
            self.assertFalse(f.call("/api/operations/detail?kind=receipt&ref="+ref)["ok"])
            self.assertFalse(self.close(self.evidence("receipt", ref))["ok"])

    def test_inventory_readback_and_manual_close_serialize_without_reopening_closed_state(self):
        f = self.f
        inv = f.preview()["job"]
        f.server.JST.fail = "before"
        f.call("/api/inventory/submit", {"token":inv["token"], "confirmed":True})
        entered, release = threading.Event(), threading.Event()
        callback = f.server.JST.callback

        def blocked(url, method, args, **kw):
            if method == "LoadDataToJSON" and "/wms/Pack/" in url:
                entered.set()
                if not release.wait(5):
                    raise TimeoutError("offline test readback gate timed out")
            return callback(url, method, args, **kw)

        with patch.object(f.server.JST, "callback", side_effect=blocked):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                readback = pool.submit(f.call, "/api/inventory/verify", {"token":inv["token"]})
                try:
                    self.assertTrue(entered.wait(3))
                    close = pool.submit(self.close, self.evidence("inventory", inv["token"]))
                finally:
                    release.set()
                self.assertEqual(readback.result(timeout=5)["job"]["status"], "unknown")
                result = close.result(timeout=5)
                self.assertTrue(result["ok"], result)
        self.assertEqual(f.server.INVENTORY.get(inv["token"])["status"], "closed")
        self.assertEqual(len(f.server.JST.writes), 1)
        before_calls = list(f.server.JST.calls)
        self.assertEqual(f.call("/api/inventory/verify", {"token":inv["token"]})["job"]["status"], "closed")
        self.assertEqual(f.server.JST.calls, before_calls)


if __name__ == "__main__":
    unittest.main(verbosity=2)
