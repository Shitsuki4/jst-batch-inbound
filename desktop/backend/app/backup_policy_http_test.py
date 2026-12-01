"""Backup settings/restore HTTP integration, isolated temporary data only."""
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse
import urllib.request

_TMP = tempfile.TemporaryDirectory(prefix="jst-backup-http-")
os.environ["JST_DB_DIR"] = _TMP.name
os.environ["JST_NO_BROWSER"] = "1"
os.environ.pop("JST_NATIVE_PORT", None)
import server  # noqa: E402


class BackupPolicyHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.http = server.DesktopHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=cls.http.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.http.server_address[1]
        cls.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()
        server.STORE.db.close()
        _TMP.cleanup()

    def call(self, path, body=None):
        req = urllib.request.Request(self.base + path, headers={"Content-Type": "application/json"},
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with self.opener.open(req, timeout=15) as response:
                return json.load(response)
        except urllib.error.HTTPError as e:
            with e:
                return json.load(e)

    def tearDown(self):
        self.call("/api/backup/settings", {"directory": "", "cleanup_enabled": False})

    def target(self):
        target = Path(_TMP.name) / self._testMethodName
        target.mkdir()
        response = self.call("/api/backup/settings", {"directory": str(target)})
        self.assertTrue(response["ok"], response)
        return target

    def test_settings_roundtrip_status_and_invalid_values(self):
        target = self.target()
        response = self.call("/api/backup/settings", {"cleanup_enabled": True, "retention_mode": "days", "retention_days": 7})
        self.assertTrue(response["ok"], response)
        self.assertEqual(response["directory"], str(target))
        self.assertIn("下一份", response["note"])
        status = self.call("/api/backup/status")
        self.assertTrue(status["settings"]["cleanup_enabled"])
        self.assertEqual(status["settings"]["retention_days"], 7)
        self.assertTrue(status["target_available"])
        for invalid in ({"retention_count": 0}, {"cleanup_enabled": "true"}, {"directory": "relative"}):
            self.assertFalse(self.call("/api/backup/settings", invalid)["ok"])
        self.assertEqual(self.call("/api/backup/status")["directory"], str(target))

    def test_external_and_legacy_backups_remain_previewable_after_switch(self):
        self.assertTrue(self.call("/api/backup/create", {})["ok"])
        target = self.target()
        server.BACKUPS.create("daily")
        listed = self.call("/api/restore/list")
        external = next(row for row in listed["backups"] if Path(row["directory"]).parent == target)
        local = next(row for row in listed["backups"] if row["reason"] == "manual")
        self.assertNotEqual(external["id"], local["id"])
        self.assertTrue(self.call("/api/backup/settings", {"directory": ""})["ok"])
        for row in (external, local):
            preview = self.call("/api/restore/preview?id=" + urllib.parse.quote(row["id"]))
            self.assertTrue(preview["ok"], preview)
            self.assertTrue(preview["verify"]["ok"], preview)
        self.assertFalse(self.call("/api/restore/preview?id=../../outside")["ok"])

    def test_offline_target_status_and_local_manual_recovery(self):
        target = self.target()
        server.BACKUPS.create("daily")
        target.rename(target.with_name(target.name + "-offline"))
        with self.assertRaises(OSError):
            server.BACKUPS.create("daily")
        status = self.call("/api/backup/status")
        self.assertTrue(status["ok"])
        self.assertFalse(status["target_available"])
        self.assertTrue(status["last_error"])
        self.assertIsNotNone(status["last_auto_success"])
        self.assertTrue(self.call("/api/backup/create", {})["ok"])
        self.assertFalse(target.exists())

    def test_status_io_is_outside_business_lock_for_all_backup_responses(self):
        seen = []
        status = server.BACKUPS.status

        def probe():
            seen.append(server.state_lock.held())
            return status()

        with patch.object(server.BACKUPS, "status", side_effect=probe):
            self.assertTrue(self.call("/api/backup/status")["ok"])
            self.assertTrue(self.call("/api/backup/create", {})["ok"])
            self.assertTrue(self.call("/api/backup/settings", {"cleanup_enabled": False})["ok"])
        self.assertEqual(seen, [False, False, False])


if __name__ == "__main__":
    unittest.main(verbosity=2)
