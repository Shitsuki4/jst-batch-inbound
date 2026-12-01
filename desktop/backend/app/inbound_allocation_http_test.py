"""同 SKU 分配 HTTP 边界：仅临时库、localhost 和 FakeJst。"""
import concurrent.futures
import copy
import threading
import unittest
from unittest.mock import patch

from inbound_allocation_test import allocations, purchase_rows, set_purchase
from inbound_http_test import Fixture


class AllocationHTTPTests(unittest.TestCase):
    def setUp(self):
        self.f = Fixture()
        self.f.server.JST.detail_rows = purchase_rows() + [dict(poi_id="103", sku_id="B", qty=200, in_qty=0)]
        set_purchase(self.f.server.STORE, self.f.sid, self.f.server.JST.detail_rows)

    def tearDown(self):
        self.f.close()

    def preview(self):
        p = self.f.call("/api/inbound/preview?sid=%s&wh_id=1&mode=purchase_only" % self.f.sid)
        self.assertTrue(p["ok"], p)
        return p

    def body(self):
        p = self.preview()
        return dict(sid=self.f.sid, wh_id="1", mode="purchase_only", fingerprint=p["fingerprint"],
                    expected_draft=p["allocation"]["draft_revision"], allocations=allocations())

    def assert_no_erp_write(self):
        self.assertEqual(self.f.server.JST.creates, 0)
        self.assertFalse(self.f.server.STORE.inbound_jobs(self.f.sid))

    def test_roundtrip_readback_and_concurrent_identical_retries(self):
        body = self.body()
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: self.f.call("/api/inbound/allocation", body), range(3)))
        self.assertTrue(all(r["ok"] for r in results), results)
        self.assertEqual(len({r["draft"]["revision"] for r in results}), 1)
        self.assertEqual(self.preview()["allocation"]["allocations"], allocations())
        p = self.f.call("/api/inbound/create", dict(body, confirmed=True))
        self.assertFalse(p["ok"])
        self.assertIn("协议尚未验证", p["msg"])
        self.assert_no_erp_write()

    def test_price_change_stales_confirmation_and_retry(self):
        body = self.body()
        self.f.server.JST.detail_rows[1]["price"] = "21.00"
        for _ in range(2):
            r = self.f.call("/api/inbound/allocation", body)
            self.assertFalse(r["ok"])
            self.assertIn("已变化", r["msg"])
        self.assert_no_erp_write()

    def test_invalid_sum_identity_quantity_and_origin(self):
        body = self.body()
        for values in [allocations("3", "3"), allocations("5", "2"), allocations("NaN", "4"),
                       allocations()[:1], [dict(poi_id="101", sku_id="B", qty="3"), allocations()[1]]]:
            r = self.f.call("/api/inbound/allocation", dict(body, allocations=values))
            self.assertFalse(r["ok"], r)
        self.assertFalse(self.f.call("/api/inbound/allocation", body, "https://unrelated.example")["ok"])
        self.assertFalse(self.f.call("/api/inbound/allocation", dict(body, wh_id=""))["ok"])
        self.assert_no_erp_write()

    def test_manual_refresh_discovers_remote_new_rows(self):
        set_purchase(self.f.server.STORE, self.f.sid, [purchase_rows()[0]])
        p = self.f.call("/api/inbound/preview?sid=%s&wh_id=1&mode=all_received&allocation=1" % self.f.sid)
        self.assertTrue(p["ok"], p)
        self.assertEqual(len(p["snapshot"]["purchase_lines"]), 2)
        self.assertFalse(p["allocation"]["write_supported"])
        self.assert_no_erp_write()

    def test_local_edit_during_slow_purchase_read_prevents_stale_draft_save(self):
        body = self.body()
        entered, release = threading.Event(), threading.Event()
        rows = copy.deepcopy(self.f.server.JST.detail_rows)
        def slow_read(*args):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("隔离测试等待超时")
            return {"datas": rows}
        with patch.object(self.f.server.JST, "fetch_detail", side_effect=slow_read):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                pending = pool.submit(self.f.call, "/api/inbound/allocation", body)
                try:
                    self.assertTrue(entered.wait(3))
                    edited = pool.submit(self.f.call, "/api/line/set", dict(line_id=self.f.lid, qty=8))
                    self.assertTrue(edited.result(timeout=2)["ok"])
                finally:
                    release.set()
                result = pending.result(timeout=5)
        self.assertFalse(result["ok"])
        self.assertIn("已变化", result["msg"])
        self.assertIsNone(self.f.server.STORE.get_kv("inbound_allocation:%s" % self.f.sid))
        self.assert_no_erp_write()


if __name__ == "__main__":
    unittest.main()
