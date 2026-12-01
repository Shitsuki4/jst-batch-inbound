"""Offline reconciliation regressions: temporary SQLite + StockFake only."""
import json
import os
import sqlite3
import tempfile
import time
import unittest
import uuid
from datetime import datetime, timezone
from unittest.mock import patch

from inventory import InventoryError, InventoryService
from inventory_test import StockFake
from operations import Operations
from store import Store


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="jst-reconcile-")
        self.path = os.path.join(self.tmp.name, "fixture.db")
        self.env = patch.dict(os.environ, {"JST_RECONCILE_SUPERVISORS": "1500:9001,1500:9002"})
        self.env.start()
        self.store = Store(self.path)
        self.client = StockFake()
        self.inventory = InventoryService(self.store, self.client)
        self.ops = Operations(self.store, self.client, self.inventory)
        self.sid = self.store.open_session("TEST", "TEST", "po_id",
            {"owner_co_id": "1200", "auth_co_id": "1500"}, [{"sku_id": "A", "qty": 100}])
        self.batch, _ = self.store.ensure_batch(self.sid, "TEST-TRACKING")
        self.store.add_qty(self.batch["id"], self.sid, {"sku_id": "A", "name": "测试商品"}, 7)

    def tearDown(self):
        self.store.db.close()
        self.env.stop()
        self.tmp.cleanup()

    def restart(self):
        self.store.db.close()
        self.store = Store(self.path)
        self.inventory = InventoryService(self.store, self.client)
        self.ops = Operations(self.store, self.client, self.inventory)

    def receipt(self, device="device-A", unknown=True):
        ref = uuid.uuid4().hex
        body = {"sid": self.sid, "batch_id": self.batch["id"], "code": "A", "qty": 1}
        self.ops.reserve(ref, "/api/item/scan", body, "PDA:测试 [" + device + "]", {"id": device, "name": "测试PDA"})
        if unknown:
            with self.store.db:
                self.store.db.execute("UPDATE pda_request SET status='unknown' WHERE id=?", (ref,))
        return ref, body

    def preview(self, **kw):
        body = {"owner": "1200", "auth": "1500", "wh_id": "1", "code": "A", "code_type": "sku",
                "pack_item_id": "11", "expected_qty": "10", "mode": "delta", "value": "1"}
        body.update(kw)
        return self.inventory.preview(body)

    def evidence(self, kind, ref, **kw):
        body = {"kind": kind, "ref": ref, "request_id": uuid.uuid4().hex, "confirmed": True,
            "result": "not_counted" if kind == "receipt" else "other",
            "basis": "离线测试：已核对原设备、本地收货记录及ERP变动流水，未执行任何真实业务",
            "check_scope": "测试公司/测试货主/测试仓库/原始请求及相邻变动",
            "checked_at": datetime.now(timezone.utc).isoformat()}
        if kind == "inventory":
            body.update(actual_qty="13", erp_reference="TEST-ERP-CHANGE-42")
        body.update(kw)
        return body

    def close(self, body):
        return self.ops.reconcile(body, "电脑端 / ERP:1500:" + str(self.client.uid))

    def test_receipt_both_outcomes_are_local_idempotent_and_survive_restart(self):
        for outcome in ("counted", "not_counted"):
            with self.subTest(outcome=outcome):
                ref, scan = self.receipt()
                evidence = self.evidence("receipt", ref, result=outcome)
                lines = self.store.batch_lines(self.batch["id"])
                before_calls = list(self.client.calls)
                result = self.close(evidence)
                self.assertEqual(result["original"]["status"], "unknown")
                self.assertEqual(result["evidence"]["receipt"]["device"]["id"], "device-A")
                self.assertEqual(result, self.close(evidence))
                self.restart()
                self.assertEqual(result, self.close(evidence))
                self.assertEqual(self.ops.request(ref)["status"], "closed")
                self.assertEqual(self.ops.reserve(ref, "/api/item/scan", scan, "PDA:测试")["status"], "closed")
                self.ops.finish(ref, {"ok": True})  # late responses cannot overwrite a manual close
                self.assertEqual(self.ops.request(ref)["status"], "closed")
                self.assertEqual(self.store.batch_lines(self.batch["id"]), lines)
                self.assertEqual(self.client.calls, before_calls)
                self.assertEqual(self.client.writes, [])
                self.assertEqual(self.ops.detail("receipt", ref)["resolution"], result)
                self.assertIn("TEST-TRACKING", self.ops.export().decode("utf-8"))

    def test_new_id_notes_and_restart_do_not_bypass_pending_device(self):
        ref, scan = self.receipt()
        self.ops.note("receipt", ref, "已经核实，但备注不能替代主管结案", "PDA:测试")
        self.restart()
        with self.assertRaisesRegex(ValueError, "更换请求编号不能解锁"):
            self.ops.reserve(uuid.uuid4().hex, "/api/item/scan", scan, "PDA:测试", {"id": "device-A"})
        # Another known device is independent; closing A must leave B unresolved.
        other, _ = self.receipt("device-B")
        self.close(self.evidence("receipt", ref))
        self.assertEqual(self.ops.request(other)["status"], "unknown")
        self.ops.reserve(uuid.uuid4().hex, "/api/item/scan", scan, "PDA:测试", {"id": "device-A"})
        self.assertEqual(self.store.batch_lines(self.batch["id"])[0]["qty"], 7)

    def test_inventory_target_mismatch_close_only_releases_one_detail_and_stales_old_previews(self):
        first, old_preview = self.preview(), self.preview()
        self.client.fail = "before"
        self.assertEqual(self.inventory.submit(first["token"])["status"], "unknown")
        other = self.preview(pack_item_id="12", expected_qty="7")
        self.inventory.submit(other["token"])
        self.client.stock[0]["qty"] = 13  # simulated subsequent ERP business change
        self.assertEqual(self.inventory.verify(first["token"])["status"], "unknown")
        with self.assertRaises(InventoryError):
            self.preview(expected_qty="13")
        with self.assertRaises(InventoryError):
            self.inventory.submit(old_preview["token"])
        self.restart()
        before = (list(self.client.calls), list(self.client.writes), json.dumps(self.client.stock))
        evidence = self.evidence("inventory", first["token"])
        result = self.close(evidence)
        self.assertEqual(self.inventory.get(old_preview["token"])["status"], "stale")
        self.assertEqual(self.inventory.get(other["token"])["status"], "unknown")
        self.assertEqual(self.inventory.submit(first["token"])["status"], "closed")
        self.assertEqual(self.inventory.verify(first["token"])["status"], "closed")
        self.assertEqual((self.client.calls, self.client.writes, json.dumps(self.client.stock)), before)
        self.assertEqual(self.preview(expected_qty="13")["status"], "preview")
        with self.assertRaises(InventoryError):
            self.preview(pack_item_id="12", expected_qty="7")
        self.restart()
        self.assertEqual(self.close(evidence), result)
        self.assertEqual(self.inventory.get(first["token"])["resolution"], result)

    def test_authority_default_deny_company_scope_and_supervisor_cannot_submit_others_preview(self):
        inv = self.preview()
        ref, _ = self.receipt()
        body = self.evidence("receipt", ref, actor="伪造主管", role="supervisor")
        with patch.dict(os.environ, {"JST_RECONCILE_SUPERVISORS": ""}):
            with self.assertRaises(PermissionError):
                self.close(body)
        self.client.uid = "9003"
        with self.assertRaises(PermissionError):
            self.close(body)
        self.client.coid, self.client.uid = "1600", "9002"
        with patch.dict(os.environ, {"JST_RECONCILE_SUPERVISORS": "1600:9002"}):
            with self.assertRaises(ValueError):
                self.close(body)
            self.assertEqual(self.ops.rows(review=True), [])
        self.client.coid, self.client.uid = "1500", "9002"
        self.assertEqual(self.ops.detail("receipt", ref, review=True)["ref"], ref)
        with self.assertRaises(ValueError):
            self.ops.detail("receipt", ref)
        with self.assertRaises(InventoryError):
            self.inventory.submit(inv["token"])
        self.assertEqual(self.close(body)["login_uid"], "9002")

    def test_all_pending_remain_visible_beyond_one_hundred_and_old_completed_can_be_queried(self):
        inv = self.preview()
        self.client.fail = "before"
        self.inventory.submit(inv["token"])
        ref, _ = self.receipt()
        completed = uuid.uuid4().hex
        with self.store.db:
            for i in range(125):
                self.store.db.execute("INSERT INTO inventory_op SELECT ?,identity,login_co_id,login_uid,'verified',snapshot_json,?,?,'' "
                    "FROM inventory_op WHERE token=?", (uuid.uuid4().hex, time.time()+i, time.time()+i, inv["token"]))
                self.store.db.execute("INSERT INTO pda_request SELECT ?,login_co_id,login_uid,actor,path,digest,'unknown',NULL,?,context_json "
                    "FROM pda_request WHERE id=?", (uuid.uuid4().hex, time.time()+i, ref))
            self.store.db.execute("INSERT INTO pda_request SELECT ?,login_co_id,login_uid,actor,path,digest,'done','{}',0,context_json "
                "FROM pda_request WHERE id=?", (completed, ref))
        self.assertEqual(len(self.inventory.history()), 101)
        self.assertEqual(self.inventory.history()[0]["token"], inv["token"])
        self.assertEqual(len([r for r in self.ops.rows() if r["kind"] == "receipt"]), 126)
        self.assertEqual(self.ops.detail("receipt", completed)["status"], "done")
        self.ops.note("receipt", completed, "旧记录仍可追加备注", "测试")
        self.assertEqual(len(self.ops.detail("receipt", completed)["notes"]), 1)

    def test_conflicting_retries_and_reused_id_cannot_overwrite_audit(self):
        ref, _ = self.receipt()
        body = self.evidence("receipt", ref)
        original = self.close(body)
        for change in ({"result": "counted"}, {"basis": "另一个结论"}):
            with self.assertRaisesRegex(ValueError, "不能覆盖"):
                self.close(dict(body, **change))
        other, _ = self.receipt()
        with self.assertRaisesRegex(ValueError, "另一条记录"):
            self.close(dict(body, ref=other))
        for sql in ("UPDATE operation_resolution SET actor='changed'", "DELETE FROM operation_resolution"):
            with self.assertRaises(sqlite3.IntegrityError), self.store.db:
                self.store.db.execute(sql)
        self.assertEqual(self.ops.detail("receipt", ref)["resolution"], original)
        self.assertEqual(self.ops.request(other)["status"], "unknown")

    def test_audit_failure_rolls_back_unlock_and_invalid_evidence_never_closes(self):
        ref, _ = self.receipt()
        body = self.evidence("receipt", ref)
        for change in ({"basis": " "}, {"check_scope": ""}, {"checked_at": "2026-12-02T12:00"},
                       {"checked_at": "9999-01-01T00:00:00Z"}, {"confirmed": False}, {"result": "skip"}):
            with self.assertRaises(ValueError):
                self.close(dict(body, **change))
        self.store.db.execute("CREATE TRIGGER fail_resolution BEFORE INSERT ON operation_resolution BEGIN SELECT RAISE(ABORT,'test audit failure'); END")
        self.store.db.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            self.close(body)
        self.assertEqual(self.ops.request(ref)["status"], "unknown")
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM operation_resolution").fetchone()[0], 0)

    def test_legacy_migration_requires_receipt_link_and_preserves_original_device(self):
        self.store.db.execute("DROP TABLE pda_request")
        self.store.db.execute("CREATE TABLE pda_request(id TEXT PRIMARY KEY,login_co_id TEXT,login_uid TEXT,actor TEXT,path TEXT,digest TEXT,status TEXT,response TEXT,created REAL)")
        ref = uuid.uuid4().hex
        self.store.db.execute("INSERT INTO pda_request VALUES(?,?,?,?,?,?,?,?,?)", (ref,"1500","9001","PDA:旧设备 [old-device]","/api/item/scan","old-digest","unknown",None,1))
        self.store.db.commit()
        self.ops = Operations(self.store, self.client, self.inventory)
        body = self.evidence("receipt", ref)
        with self.assertRaisesRegex(ValueError, "关联"):
            self.close(body)
        body.update(sid=self.sid, batch_id=self.batch["id"])
        result = self.close(body)
        self.assertEqual(result["original"]["actor"], "PDA:旧设备 [old-device]")
        self.assertTrue(result["evidence"]["receipt"]["legacy_manual_link"])
        with self.store.db:
            self.store.db.execute("UPDATE batch SET tracking_no='TEST-RENAMED' WHERE id=?", (self.batch["id"],))
        self.restart()
        self.assertEqual(self.close(body), result)

    def test_live_sending_cannot_close_but_restart_converts_to_reviewable_unknown(self):
        ref, _ = self.receipt(unknown=False)
        body = self.evidence("receipt", ref)
        with self.assertRaisesRegex(ValueError, "提交中"):
            self.close(body)
        inv = self.preview()
        with self.store.db:
            self.store.db.execute("UPDATE inventory_op SET status='sending' WHERE token=?", (inv["token"],))
        with self.assertRaisesRegex(ValueError, "提交中"):
            self.close(self.evidence("inventory", inv["token"]))
        self.restart()
        self.assertEqual(self.inventory.get(inv["token"])["status"], "unknown")
        self.close(body)
        self.close(self.evidence("inventory", inv["token"]))
        self.assertEqual(self.client.writes, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
