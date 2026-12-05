"""Isolated backup/retention regression tests. No ERP, hardware, or user data."""
from contextlib import closing, contextmanager
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import backup
import restore


class BackupPolicyTest(unittest.TestCase):
    def test_backup_copies_rollback_journal_database_before_unlocking(self):
        from statelock import StateLock

        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            main, watch = data / "jst.db", data / "purchase_watch.db"
            for path, mode in ((main, "WAL"), (watch, "DELETE")):
                # Keep the writer independent from the backup connection.
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("PRAGMA journal_mode=" + mode)
                    db.execute("CREATE TABLE state (revision INTEGER)")
                    db.execute("INSERT INTO state VALUES (0)")

            class UpdateOnUnlock(StateLock):
                @contextmanager
                def released(self, reason):
                    with super().released(reason):
                        if reason == "backup":
                            with self:
                                for path in (main, watch):
                                    with closing(sqlite3.connect(path)) as db, db:
                                        db.execute("UPDATE state SET revision=1")
                        yield

            manager = backup.BackupManager(data, UpdateOnUnlock())
            manager.create()
            target = Path(manager.status()["latest"]["directory"])
            for path in (main, watch):
                with closing(sqlite3.connect(target / path.name)) as db:
                    self.assertEqual(db.execute("SELECT revision FROM state").fetchone()[0], 0)

    def test_one_installation_backup_cannot_satisfy_another(self):
        from restore_test import make_data

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shared = root / "shared"
            shared.mkdir()
            for name in ("desk-a", "desk-b"):
                data = root / name
                make_data(data, [], marker=name)
                manager = backup.BackupManager(data, threading.RLock())
                manager.update_settings({"directory": str(shared)})
                manager.before_upgrade()
                manager.daily()
                self.assertEqual(len(manager.policy.state["owned"]), 1)
            self.assertEqual(len(list(shared.glob("*/manifest.json"))), 2)
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="jst-backup-policy-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.data = self.base / "data"
        self.data.mkdir()
        with closing(sqlite3.connect(self.data / "jst.db")) as db:
            db.execute("CREATE TABLE sample (value TEXT)")
            db.execute("INSERT INTO sample VALUES ('isolated')")
            db.commit()
        self.manager = backup.BackupManager(self.data, threading.RLock())

    def make(self, reason="daily", at=None):
        root = self.manager.root if reason in ("daily", "pre-upgrade") else self.data / "backups"
        before = set(root.iterdir()) if root.exists() else set()
        if at is None:
            self.manager.create(reason)
        else:
            with patch("backup.time.time", return_value=at):
                self.manager.create(reason)
        return (set(root.iterdir()) - before).pop()

    def enable(self, **kwargs):
        return self.manager.update_settings(dict(cleanup_enabled=True, **kwargs))

    def test_default_is_non_destructive_and_restorable(self):
        first = self.make()
        second = self.make()
        status = self.manager.status()
        self.assertFalse(status["settings"]["cleanup_enabled"])
        self.assertTrue(first.is_dir() and second.is_dir())
        self.assertTrue(restore.verify(first)["ok"])
        self.assertGreater(status["usage_bytes"], 0)
        self.assertIsNotNone(status["last_auto_success"])
        self.assertEqual(json.loads((second / "manifest.json").read_text())["format"], 1)

    def test_ownership_and_cleanup_settings_survive_restart(self):
        old = self.make()
        self.enable(retention_count=1)
        self.manager = backup.BackupManager(self.data, threading.RLock())
        fresh = self.make()
        self.assertFalse(old.exists())
        self.assertTrue(restore.verify(fresh)["ok"])

    def test_unrelated_nested_directories_do_not_mark_target_unavailable(self):
        self.make()
        unrelated = self.manager.root / "other-project" / "nested"
        unrelated.mkdir(parents=True)
        (unrelated / "user.txt").write_text("untouched")
        status = self.manager.status()
        self.assertTrue(status["target_available"], status)
        self.assertGreater(status["usage_bytes"], 0)

    def test_count_retains_manual_pre_restore_legacy_foreign_and_extra_files(self):
        manual, pre = self.make("manual"), self.make("pre-restore")
        legacy = self.make()
        manifest_path = legacy / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest.pop("automatic_owner")
        restore._write_json_atomic(manifest_path, manifest)
        foreign = self.data / "backups" / "foreign-daily"
        shutil.copytree(legacy, foreign)
        extra = self.make()
        (extra / "user-notes.txt").write_text("must survive", encoding="utf-8")
        old = self.make()
        self.enable(retention_count=1)
        self.assertTrue(old.exists(), "Saving settings must not clean anything")
        fresh = self.make()
        self.assertFalse(old.exists())
        for kept in (manual, pre, legacy, foreign, extra, fresh):
            self.assertTrue(kept.is_dir(), kept)
            self.assertTrue(restore.verify(kept)["ok"], kept)
        self.assertEqual((extra / "user-notes.txt").read_text(), "must survive")
        self.assertEqual(self.manager.status()["last_cleanup"]["removed"], 1)

    def test_days_retains_recent_and_final_copy(self):
        old = self.make(at=time.time() - 40 * 86400)
        recent = self.make(at=time.time() - 86400)
        self.enable(retention_mode="days", retention_days=7)
        fresh = self.make()
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists() and fresh.exists())
        # Even if all ledger timestamps are expired, the triggering recoverable copy survives.
        with patch("backup_policy.time.time", return_value=time.time() + 100 * 86400):
            self.manager.policy.cleanup(fresh)
        self.assertFalse(recent.exists())
        self.assertTrue(restore.verify(fresh)["ok"])

    def test_external_destination_restart_and_legacy_restore_listing(self):
        local = self.make("manual")
        target = self.base / "another-volume-or-share"
        target.mkdir()
        self.manager.update_settings({"directory": str(target)})
        external = self.make("pre-upgrade")
        self.assertEqual(external.parent, target)
        restarted = backup.BackupManager(self.data, threading.RLock())
        self.assertEqual(restarted.root, target)
        self.assertIsNotNone(restarted.status()["last_auto_success"])
        restarted.update_settings({"directory": ""})
        rows = restarted.list_backups()
        self.assertEqual({Path(row["directory"]) for row in rows}, {local, external})
        self.assertEqual(len({row["id"] for row in rows}), 2)
        restore.stage(external, self.base / "restore-data")
        result = restore.apply_pending(self.base / "restore-data")
        self.assertTrue(result["ok"])
        with closing(sqlite3.connect(self.base / "restore-data" / "jst.db")) as db:
            self.assertEqual(db.execute("SELECT value FROM sample").fetchone()[0], "isolated")

    def test_disconnect_never_recreates_target_or_removes_recoverable_backup(self):
        target = self.base / "share"
        target.mkdir()
        self.manager.update_settings({"directory": str(target), "cleanup_enabled": True, "retention_count": 1})
        old = self.make()
        offline = self.base / "disconnected-share"
        target.rename(offline)
        with self.assertRaises(OSError):
            self.manager.create("daily")
        self.assertFalse(target.exists())
        self.assertTrue((offline / old.name).is_dir())
        status = self.manager.status()
        self.assertFalse(status["target_available"])
        self.assertIsNone(status["usage_bytes"])
        self.assertTrue(status["last_error"])
        self.assertEqual(status["last_auto_success"]["directory"], str(old))
        self.assertTrue(backup.BackupManager(self.data, threading.RLock()).last_error)
        self.assertTrue(self.make("manual").is_dir(), "Local recovery backup remains available")
        self.assertTrue(self.manager.status()["last_error"], "Manual success must not hide automatic failure")

    def test_offline_same_version_can_reopen_but_real_upgrade_still_fails_closed(self):
        target = self.base / "share"
        target.mkdir()
        self.manager.update_settings({"directory": str(target)})
        self.make("pre-upgrade")
        target.rename(self.base / "offline-share")
        restarted = backup.BackupManager(self.data, threading.RLock())
        with patch.object(restarted, "create", side_effect=AssertionError("same version is not a migration")):
            restarted.before_upgrade()
        with patch("backup.VERSION", "next-isolated-version"):
            with self.assertRaises(OSError):
                restarted.before_upgrade()
        self.assertFalse(target.exists())

    def test_failed_new_copy_and_corrupt_new_copy_do_not_prune(self):
        old = self.make()
        self.enable(retention_count=1)
        with patch("backup.sqlite3.connect", side_effect=sqlite3.OperationalError("isolated full disk")):
            with self.assertRaises(sqlite3.OperationalError):
                self.manager.create("daily")
        self.assertTrue(restore.verify(old)["ok"])
        self.assertTrue(self.manager.last_error)
        register = self.manager.policy.register

        def corrupt_after_registration(directory, manifest):
            register(directory, manifest)
            (directory / "jst.db").write_bytes(b"corrupt")

        with patch.object(self.manager.policy, "register", side_effect=corrupt_after_registration):
            self.make()
        self.assertTrue(restore.verify(old)["ok"])
        self.assertIn("清理已停止", self.manager.last_error)

    def test_corrupt_old_incomplete_and_changed_manifest_are_never_deleted(self):
        corrupt = self.make()
        (corrupt / "jst.db").write_bytes(b"corrupt")
        changed = self.make()
        mp = changed / "manifest.json"
        m = json.loads(mp.read_text())
        m["reason"] = "manual"
        restore._write_json_atomic(mp, m)
        incomplete = self.make()
        mp = incomplete / "manifest.json"
        m = json.loads(mp.read_text()); m["complete"] = False
        restore._write_json_atomic(mp, m)
        self.enable(retention_count=1)
        self.make()
        self.assertTrue(all(p.exists() for p in (corrupt, changed, incomplete)))

    def test_cleanup_does_not_delete_last_copy_of_a_database(self):
        with closing(sqlite3.connect(self.data / "catalog.db")) as db:
            db.execute("CREATE TABLE catalog (id INTEGER)")
        old = self.make()
        (self.data / "catalog.db").unlink()
        self.enable(retention_count=1)
        self.make()
        self.assertTrue(old.is_dir())
        self.assertTrue(restore.verify(old)["ok"])

    def test_unreadable_candidate_aborts_before_deleting_anything(self):
        first, second = self.make(), self.make()
        self.enable(retention_count=1)
        verify = self.manager.policy._verified

        def denied(path, record):
            if path == first:
                raise PermissionError("isolated access denied")
            return verify(path, record)

        with patch.object(self.manager.policy, "_verified", side_effect=denied):
            self.make()
        self.assertTrue(first.exists() and second.exists())
        self.assertIn("清理已停止", self.manager.last_error)

    def test_lost_ledger_protects_old_automatic_backups(self):
        old = self.make()
        (self.data / "backup-state.json").unlink()
        self.manager = backup.BackupManager(self.data, threading.RLock())
        self.enable(retention_count=1)
        self.make()
        self.assertTrue(old.exists())

    def test_copied_automatic_manifest_is_not_proof_of_local_creation(self):
        original = self.make()
        copied = original.parent / "user-copy-of-automatic-backup"
        shutil.copytree(original, copied)
        self.enable(retention_count=1)
        self.make()
        self.assertFalse(original.exists())
        self.assertTrue(restore.verify(copied)["ok"])

    def test_invalid_settings_and_unwritable_target_preserve_previous_settings(self):
        original = self.manager.policy.settings.copy()
        for invalid in ({"directory": "relative"}, {"retention_count": 0}, {"retention_days": -1},
                        {"retention_count": 1.2}, {"cleanup_enabled": "true"}, {"retention_mode": "all"},
                        {"directory": str(self.base / "missing")}, {"retention_count": True}):
            with self.assertRaises((ValueError, OSError)):
                self.manager.update_settings(invalid)
            self.assertEqual(self.manager.policy.settings, original)
        with patch.object(self.manager.policy, "probe", side_effect=PermissionError("isolated unwritable")):
            with self.assertRaises(PermissionError):
                self.enable()
        self.assertFalse(self.manager.policy.settings["cleanup_enabled"])

    def test_corrupt_settings_fail_closed_but_manual_backup_works(self):
        (self.data / "backup-settings.json").write_text("{invalid", encoding="utf-8")
        self.manager = backup.BackupManager(self.data, threading.RLock())
        with self.assertRaises(ValueError):
            self.manager.create("daily")
        self.assertFalse(self.manager.status()["target_available"])
        self.assertTrue(self.make("manual").exists())

    def test_foreign_malformed_manifests_do_not_hide_good_restore_entries(self):
        good = self.make()
        for i, value in enumerate(([], {"created": "bad"}, {"created": 1e100}, {"created": 1, "files": [None]})):
            directory = good.parent / ("unrelated-" + str(i))
            directory.mkdir()
            (directory / "manifest.json").write_text(json.dumps(value), encoding="utf-8")
        self.assertEqual([r["directory"] for r in self.manager.list_backups()], [str(good)])

    def test_daily_checks_target_even_if_backup_already_exists_today(self):
        self.make()
        with patch.object(self.manager, "create", side_effect=AssertionError("duplicate backup")):
            self.manager.daily()
        target = self.base / "external"
        target.mkdir()
        self.manager.update_settings({"directory": str(target)})
        self.make()
        target.rename(self.base / "offline")
        with self.assertRaises(OSError):
            self.manager.daily()

    def test_local_manual_still_satisfies_legacy_daily_schedule(self):
        self.make("manual")
        with patch.object(self.manager, "create", side_effect=AssertionError("duplicate local backup")):
            self.manager.daily()

    def test_restore_identifier_does_not_scan_other_offline_destinations(self):
        local = self.make("manual")
        identifier = self.manager.list_backups()[0]["id"]
        external = self.base / "share"
        external.mkdir()
        self.manager.update_settings({"directory": str(external)})
        with patch("backup_policy.restore.list_backups", side_effect=AssertionError("must not scan any target")):
            self.assertEqual(self.manager.resolve(identifier), str(local))
        for invalid in ("../outside", "../../outside", identifier.split(":")[0] + ":../outside"):
            with self.assertRaises(ValueError):
                self.manager.resolve(invalid)

    def test_same_folder_names_have_unique_identifiers_and_legacy_id_is_ambiguous(self):
        local = self.make("manual")
        target = self.base / "share"
        target.mkdir()
        shutil.copytree(local, target / local.name)
        self.manager.update_settings({"directory": str(target)})
        rows = self.manager.list_backups()
        self.assertEqual(len({row["id"] for row in rows}), 2)
        for row in rows:
            self.assertEqual(self.manager.resolve(row["id"]), row["directory"])
        with self.assertRaises(ValueError):
            self.manager.resolve(local.name)

    def test_registration_write_failure_never_starts_cleanup(self):
        old = self.make()
        self.enable(retention_count=1)
        with patch.object(self.manager.policy, "_save", side_effect=OSError("isolated settings disk full")):
            with self.assertRaises(OSError):
                self.manager.create("daily")
        self.assertTrue(restore.verify(old)["ok"])

    def test_cleanup_unlink_failure_keeps_new_recoverable_backup_and_reports_error(self):
        old = self.make()
        self.enable(retention_count=1)
        unlink = Path.unlink

        def denied(path, *args, **kwargs):
            if path.parent == old:
                raise PermissionError("isolated delete denied")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", denied):
            fresh = self.make()
        self.assertTrue(restore.verify(old)["ok"])
        self.assertTrue(restore.verify(fresh)["ok"])
        self.assertIn("清理已停止", self.manager.last_error)

    def test_linked_directory_is_never_followed_for_cleanup(self):
        old = self.make()
        original = self.base / "user-owned-directory"
        old.rename(original)
        try:
            old.symlink_to(original, target_is_directory=True)
        except OSError as e:
            self.skipTest("Host does not permit isolated symlinks: " + str(e))
        self.enable(retention_count=1)
        self.make()
        self.assertTrue(old.is_symlink())
        self.assertTrue(restore.verify(original)["ok"])
        old.unlink()  # Remove only the isolated symlink, never recurse into its target.


if __name__ == "__main__":
    unittest.main(verbosity=2)
