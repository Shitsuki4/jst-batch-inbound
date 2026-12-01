"""清单 7：真实临时 SQLite + FakeJst，只验证本地分配和写入拦截，不推断 ERP 协议。"""
import copy
import json
import unittest
from unittest.mock import patch

from inbound import InboundError, InboundService, PurchaseInAPI
import inbound_test as base
from store import Store


def purchase_rows():
    # 这些价格字段仅为隔离测试数据，不是线上接口抓包证据。
    return [dict(poi_id="101", sku_id="A", qty=5, in_qty=1, price="10.00"),
            dict(poi_id="102", sku_id="A", qty=10, in_qty=2, price="20.00")]


def allocations(a="3", b="4"):
    return [dict(poi_id="101", sku_id="A", qty=a),
            dict(poi_id="102", sku_id="A", qty=b)]


def set_purchase(store, sid, rows):
    # 本地采购缓存可以没有价格字段；分配快照必须重新读 Fake ERP。
    cached = [{k: v for k, v in r.items() if k != "price"} for r in rows]
    store.db.execute("UPDATE session SET items_json=? WHERE id=?", (json.dumps(cached), sid))
    store.db.commit()


class AllocationTests(unittest.TestCase):
    setUp_base = base.InboundTests.setUp
    tearDown = base.InboundTests.tearDown
    add = base.InboundTests.add

    def setUp(self):
        self.setUp_base()
        self.jst.detail_rows = purchase_rows()
        set_purchase(self.st, self.sid, self.jst.detail_rows)
        self.lid = self.add(self.b1, "A", 7)

    def preview(self, **kw):
        return self.svc.preview(self.sid, kw.pop("wh_id", "1"), mode=kw.pop("mode", "purchase_only"), **kw)

    def save(self, p=None, values=None, expected=""):
        p = p or self.preview()
        return self.svc.save_allocation(self.sid, p["fingerprint"], values if values is not None else allocations(),
                                       "1", mode="purchase_only", expected_draft=expected)

    def assert_no_write(self):
        self.assertEqual(self.jst.creates, 0)
        self.assertFalse(self.st.inbound_jobs(self.sid))
        self.assertFalse(any(c[1] in ("Save", "NewWithPurchaseByPoIds", "CheckAndChoose", "AddItemsUnify",
                                     "AddItems", "UpQtyBatch", "ConfirmBatch") for c in self.jst.calls))

    def test_preview_stable_ids_raw_prices_and_quantity_upper_bounds(self):
        p = self.preview()
        rows = p["snapshot"]["purchase_lines"]
        self.assertEqual([r["poi_id"] for r in rows], ["101", "102"])
        self.assertEqual([r["price_fields"] for r in rows], [{"price": "10.00"}, {"price": "20.00"}])
        self.assertEqual([r["available_qty"] for r in rows], ["4", "8"])
        self.assertFalse(p["allocation"]["write_supported"])
        self.jst.detail_rows.reverse()
        self.assertEqual(self.preview()["fingerprint"], p["fingerprint"])
        self.assert_no_write()

    def test_save_readback_restart_and_identical_retries(self):
        p = self.preview()
        saved = self.save(p)
        self.assertEqual(saved["allocations"], allocations())
        self.assertEqual(saved["snapshot"], p["snapshot"])
        self.assertEqual(self.save(p, list(reversed(allocations()))), saved)
        self.assertEqual(self.save(p, allocations("3.0", "4.00")), saved)
        self.st.db.close()
        self.st = Store(self.path)
        self.svc = InboundService(self.st, self.jst)
        restored = self.preview()["allocation"]
        self.assertEqual(restored["draft_status"], "current")
        self.assertEqual(restored["allocations"], allocations())
        self.assertEqual(restored["draft_revision"], saved["revision"])
        self.assertIsNone(self.st.batch_lines(self.b1["id"])[0]["submitted_job_id"])
        self.assert_no_write()

    def test_zero_and_decimal_quantities_are_explicit_and_exact(self):
        self.save(values=allocations("0", "7"))
        p = self.preview()
        draft = self.save(p, allocations("3.25", "3.75"), expected=p["allocation"]["draft_revision"])
        self.assertEqual(draft["allocations"], allocations("3.25", "3.75"))
        self.assert_no_write()

    def test_invalid_assignments_never_persist_or_write(self):
        cases = [None, {}, [], allocations()[:1], allocations() * 2,
                 allocations("3", "3"), allocations("5", "2"), allocations("-1", "8"),
                 allocations("NaN", "4"), allocations("Infinity", "4"), allocations(True, "4"),
                 allocations("", "4"), allocations(None, "4"), allocations("3.0000000000001", "4"),
                 allocations("0e-99999999", "7"), allocations("1000000001", "0"),
                 [dict(poi_id="101", sku_id="B", qty="3"), allocations()[1]],
                 [dict(poi_id="999", sku_id="A", qty="3"), allocations()[1]],
                 [allocations()[0], allocations()[0]]]
        p = self.preview()
        for values in cases:
            with self.subTest(values=values):
                with self.assertRaises(InboundError):
                    self.svc.save_allocation(self.sid, p["fingerprint"], values, "1", mode="purchase_only")
                self.assertIsNone(self.st.get_kv("inbound_allocation:%s" % self.sid))
        self.assert_no_write()

    def test_unknown_identity_prices_and_counters_stay_blocked(self):
        changes = [lambda rows: rows[0].pop("poi_id"),
                   lambda rows: rows[1].update(poi_id="101"),
                   lambda rows: rows[0].pop("price"),
                   lambda rows: rows[0].update(price="NaN"),
                   lambda rows: rows[0].update(price=True),
                   lambda rows: rows[0].pop("in_qty"),
                   lambda rows: rows[0].update(in_qty=True),
                   lambda rows: rows[0].update(in_qty=6),
                   lambda rows: rows[0].update(qty="Infinity")]
        for change in changes:
            with self.subTest(change=change):
                self.jst.detail_rows = purchase_rows()
                change(self.jst.detail_rows)
                p = self.preview()
                self.assertTrue(any(r["problems"] for r in p["snapshot"]["purchase_lines"]))
                with self.assertRaises(InboundError):
                    self.save(p)
        self.assert_no_write()

    def test_erp_remarks_do_not_expire_a_saved_allocation(self):
        saved = self.save()
        self.jst.detail_rows[0]['remark'] = '已打印标签'
        current = self.preview()['allocation']
        self.assertEqual(current['draft_status'], 'current')
        self.assertEqual(current['draft_revision'], saved['revision'])
        self.assert_no_write()

    def test_stale_source_identity_price_and_quantity_rejected(self):
        for field, value in [("poi_id", "103"), ("price", "10.01"), ("qty", 6),
                             ("in_qty", 2), ("unit_cost", "7.50")]:
            with self.subTest(field=field):
                self.jst.detail_rows = purchase_rows()
                p = self.preview()
                self.jst.detail_rows[0][field] = value
                with self.assertRaisesRegex(InboundError, "已变化"):
                    self.save(p)
                with self.assertRaisesRegex(InboundError, "已变化"):
                    self.svc.create(self.sid, p["fingerprint"], "1", mode="purchase_only")
        self.assert_no_write()

    def test_allocation_totals_are_checked_per_sku_not_grand_total(self):
        self.jst.detail_rows += [dict(poi_id="201", sku_id="B", qty=10, in_qty=0, price="5"),
                                 dict(poi_id="202", sku_id="B", qty=10, in_qty=0, price="8")]
        set_purchase(self.st, self.sid, self.jst.detail_rows)
        self.add(self.b1, "B", 3)
        values = allocations("3", "3") + [dict(poi_id="201", sku_id="B", qty="2"),
                                          dict(poi_id="202", sku_id="B", qty="2")]
        with self.assertRaisesRegex(InboundError, "同 SKU"):
            self.save(values=values)  # 总数仍为 10，但 A=6/B=4，实际应为 A=7/B=3。
        values = allocations() + [dict(poi_id="201", sku_id="B", qty="1"),
                                   dict(poi_id="202", sku_id="B", qty="2")]
        self.assertEqual(len(self.save(values=values)["allocations"]), 4)
        self.assert_no_write()

    def test_stale_receipt_mode_warehouse_and_draft_are_not_reused(self):
        p = self.preview()
        self.save(p)
        for kw in [dict(wh_id="3"), dict(mode="all_received")]:
            r = self.preview(**kw)
            self.assertEqual(r["allocation"]["draft_status"], "stale")
            self.assertEqual(r["allocation"]["allocations"], [])
        self.st.set_qty(self.lid, 8)
        with self.assertRaisesRegex(InboundError, "已变化"):
            self.save(p)
        self.assertEqual(self.preview()["allocation"]["draft_status"], "stale")
        self.assert_no_write()

    def test_read_remote_data_while_local_receipt_changes_fails_closed(self):
        def changed(*args):
            self.st.set_qty(self.lid, 8)
            return {"datas": copy.deepcopy(self.jst.detail_rows)}
        with patch.object(self.jst, "fetch_detail", side_effect=changed):
            with self.assertRaisesRegex(InboundError, "已变化"):
                self.preview()
        self.assert_no_write()

    def test_optimistic_local_draft_revision_and_idempotent_retry(self):
        p = self.preview()
        one = self.save(p)
        with self.assertRaisesRegex(InboundError, "已被其他操作修改"):
            self.save(p, allocations("4", "3"))
        two = self.save(p, allocations("4", "3"), one["revision"])
        self.assertNotEqual(one["revision"], two["revision"])
        self.assertEqual(self.save(p, allocations("4", "3"), one["revision"]), two)
        with self.assertRaisesRegex(InboundError, "已被其他操作修改"):
            self.save(p, allocations(), one["revision"])
        self.assert_no_write()

    def test_corrupt_persisted_draft_is_not_silently_overwritten(self):
        self.save()
        key = "inbound_allocation:%s" % self.sid
        corrupted = json.loads(self.st.get_kv(key))
        corrupted["allocations"][0]["qty"] = "99"
        self.st.set_kv(key, json.dumps(corrupted))
        with self.assertRaisesRegex(InboundError, "校验失败"):
            self.preview()
        self.assert_no_write()

    def test_no_erp_creation_in_either_mode_even_after_valid_local_draft(self):
        self.save()
        for mode in ["purchase_only", "all_received", None]:
            p = self.preview(mode=mode)
            for _ in range(2):
                with self.assertRaisesRegex(InboundError, "协议尚未验证"):
                    self.svc.create(self.sid, p["fingerprint"], "1", mode=mode)
        self.assert_no_write()

    def test_explicit_read_discovers_new_remote_split_without_local_duplicates(self):
        set_purchase(self.st, self.sid, purchase_rows()[:1])
        p = self.preview(allocation=True)
        self.assertEqual(len(p["snapshot"]["purchase_lines"]), 2)
        self.save(p)
        with self.assertRaises(InboundError):
            self.svc.create(self.sid, p["fingerprint"], "1", mode="purchase_only")
        self.assert_no_write()

    def test_discovered_split_survives_mode_change_restart_and_old_confirmation(self):
        set_purchase(self.st, self.sid, purchase_rows()[:1])
        old = self.preview(mode="all_received")
        self.assertNotIn("allocation", old)
        self.preview(allocation=True)
        self.assertIn("allocation", self.preview(mode="all_received"))
        self.st.db.close()
        self.st = Store(self.path)
        self.svc = InboundService(self.st, self.jst)
        self.assertIn("allocation", self.preview(mode="all_received"))
        with self.assertRaisesRegex(InboundError, "已变化"):
            self.svc.create(self.sid, old["fingerprint"], "1", mode="all_received")
        self.assert_no_write()

    def test_persisted_split_resume_and_binding_cannot_pass_sku_total_only(self):
        p = self.preview()
        job_id = self.st.reserve_inbound(p["snapshot"], p["fingerprint"], self.jst.coid)
        self.st.update_inbound(job_id, "pending", io_id="9001")
        # 人工构造历史快照，确保将来版本/迁移带入的分配单也无法走总数核对分支。
        with patch.object(PurchaseInAPI, "row", side_effect=AssertionError("不得写入或依赖按 SKU 合计")):
            for _ in range(2):
                with self.assertRaisesRegex(InboundError, "协议尚未验证"):
                    self.svc.resume(job_id)
            with self.assertRaisesRegex(InboundError, "协议尚未验证"):
                self.svc.resume(job_id, "9001")
        self.assertEqual(self.st.get_inbound(job_id)["status"], "pending")
        self.assertEqual(self.jst.creates, 0)

    def test_malformed_purchase_response_never_uses_cached_costs(self):
        for result in [None, {}, {"datas": {}}, {"datas": [None]}]:
            with self.subTest(result=result), patch.object(self.jst, "fetch_detail", return_value=result):
                with self.assertRaises(InboundError):
                    self.preview()
        self.assert_no_write()


if __name__ == "__main__":
    unittest.main()
