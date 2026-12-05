"""SQLite online backups. Never include browser profiles or TLS/session secrets."""
import contextlib
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import shutil
import threading
import time
from datetime import datetime

from app_version import VERSION  # 与应用版本同源；升级后版本变化即触发一次升级前备份
from backup_policy import AUTOMATIC, BackupPolicy, plain
import restore

class BackupManager:
    def __init__(self, data, lock):
        self.data = Path(data)
        self.policy = BackupPolicy(self.data)
        self.lock = lock
        self._create_lock = threading.Lock()
        self.last_error = self.policy.state.get("last_error", "")

    @property
    def root(self):
        return self.policy.root

    def manifests(self):
        result = []
        if not self.root.is_dir():
            return result
        for path in sorted(self.root.glob("*/manifest.json"), reverse=True):
            try:
                m = json.loads(path.read_text(encoding="utf-8"))
                if (not isinstance(m, dict) or not isinstance(m.get("created"), (float, int))
                        or not math.isfinite(m["created"])):
                    continue
                datetime.fromtimestamp(m["created"])
                m["directory"] = str(path.parent)
                result.append(m)
            except (OSError, ValueError, OverflowError):
                continue
        return result

    def _local_backups(self):
        success = self.policy.state.get("last_success") or {}
        latest_local = success.get("directory") if isinstance(success, dict) else None
        owner = self.policy.state["owner"]
        return (m for m in self.manifests()
                if m.get("complete") and (m.get("backup_owner", m.get("automatic_owner")) == owner
                                           or m["directory"] == latest_local))

    def status(self):
        rows = self.list_backups()
        usage = free = None
        target_error = self.policy.settings_error
        usage_error = ""
        try:
            self.policy.probe(self.root)
            free = shutil.disk_usage(self.root).free
        except (OSError, ValueError) as e:
            target_error = str(e)
        try:
            # Actual regular-file sizes, including incomplete copies; never traverse links.
            usage = 0
            for child in self.root.iterdir():
                if child.is_symlink() or not child.is_dir() or not (child / "manifest.json").is_file():
                    continue
                try:
                    plain(child, directory=True)
                except ValueError:
                    continue
                for file in child.iterdir():
                    try:
                        usage += plain(file)[2]
                    except ValueError:
                        continue  # Unrelated nested directories or links are never traversed.
        except (OSError, ValueError) as e:
            usage = None  # Partial sums must not be shown as the total occupied space.
            usage_error = str(e)
        return {"version": VERSION, "directory": str(self.root),
                "default_directory": str(self.policy.default_root),
                "manual_directory": str(self.policy.default_root),
                "settings": dict(self.policy.settings), "target_available": not bool(target_error),
                "target_error": target_error, "last_error": self.last_error or self.policy.state_error,
                "last_success": self.policy.state.get("last_success"),
                "last_auto_success": self.policy.state.get("last_auto_success"),
                "last_cleanup": self.policy.state.get("last_cleanup"),
                "usage_bytes": usage, "free_bytes": free, "usage_error": usage_error,
                "count": len(rows), "latest": rows[0] if rows else None, "recent": rows[:10],
                "automatic": "升级前及每天；仅明确开启后清理本程序验证通过的自动备份，至少保留一份"}

    def list_backups(self):
        return self.policy.list_backups()

    def resolve(self, identifier):
        return self.policy.resolve(identifier)

    @contextlib.contextmanager
    def _serialized(self):
        # A request may hold the business lock; never wait for a backup while holding it.
        if not self._create_lock.acquire(blocking=False):
            released = getattr(self.lock, "released", None)
            with (released("backup-wait") if released else contextlib.nullcontext()):
                self._create_lock.acquire()
        try:
            yield
        finally:
            self._create_lock.release()

    def update_settings(self, changes):
        with self._serialized():
            released = getattr(self.lock, "released", None)
            with (released("backup-settings") if released else contextlib.nullcontext()):
                try:
                    self.policy.update(changes)
                    return self.status()
                except Exception as e:
                    self.last_error = str(e)
                    self.policy.error(e)
                    raise

    def create(self, reason="manual"):
        """在线备份全部业务库。

        只在固定各库读快照时短暂持有业务锁（WAL 库开读事务，跨库一致）；复制、完整性检查、
        计算摘要都在锁外进行，备份大库不会卡住扫码。恢复前备份（pre-restore）例外：它本身就是
        写入屏障，保持持锁，保证备份即恢复前的最后状态。多个备份由 _create_lock 串行。"""
        # 锁顺序：_create_lock → 业务锁。调用方（手动备份请求）可能持有业务锁，等待时先释放它。
        if reason not in ("manual", "pre-restore") + AUTOMATIC:
            raise ValueError("未知备份类型")
        with self._serialized():
            try:
                return self._create(reason)
            except Exception as e:
                self.last_error = str(e)
                self.policy.error(e)
                raise

    def _create(self, reason):
        paths = [self.data / n for n in ("jst.db", "catalog.db", "unplanned.db", "express.db", "purchase_watch.db", "joint_receipts.db", "learned_codes.db", "operation_log.db") if (self.data / n).is_file()]
        if not paths:
            return None
        automatic = reason in AUTOMATIC
        if automatic and self.policy.settings_error:
            raise ValueError(self.policy.settings_error)
        root = self.root if automatic else self.policy.default_root
        if not automatic or not self.policy.settings["directory"]:
            root.mkdir(parents=True, exist_ok=True)
        self.policy.probe(root)
        dest = root / (datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-" + reason)
        dest.mkdir()
        m = {"format": 1, "version": VERSION, "reason": reason, "created": time.time(), "files": [],
             "complete": False, "backup_owner": self.policy.state["owner"]}
        if automatic:
            m["automatic_owner"] = self.policy.state["owner"]
        sources = []
        try:
            with self.lock:
                for path in paths:
                    source = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
                    sources.append((path, source))
                    if source.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal":
                        # 固定读快照：之后的写入不进入本次备份，也不阻塞写入方。
                        source.execute("BEGIN")
                        source.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
                    else:
                        # A rollback-journal reader would block writers. Copy it
                        # before releasing the business lock to keep one snapshot.
                        with closing(sqlite3.connect(dest / path.name)) as out:
                            source.backup(out)
                released = getattr(self.lock, "released", None)
                outside = released("backup") if released and reason != "pre-restore" else contextlib.nullcontext()
                with outside:
                    for path, source in sources:
                        target = dest / path.name
                        with closing(sqlite3.connect(target)) as out:
                            if source.in_transaction:
                                source.backup(out)
                            out.execute("PRAGMA journal_mode=DELETE")
                            if out.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                                raise RuntimeError("备份数据库完整性检查失败：" + path.name)
                        if source.in_transaction:
                            source.rollback()
                        digest = hashlib.sha256()
                        with target.open("rb") as f:
                            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                                digest.update(chunk)
                        m["files"].append({"name": path.name, "bytes": target.stat().st_size, "sha256": digest.hexdigest()})
            m["complete"] = True
        except Exception as e:
            self.last_error = str(e)
            m["error"] = self.last_error
            raise
        finally:
            for _, source in sources:
                try:
                    source.close()
                except Exception:
                    pass
            restore._write_json_atomic(dest / "manifest.json", m)
        self.policy.register(dest, m)
        self.last_error = self.policy.state.get("last_error", "")
        if automatic:
            released = getattr(self.lock, "released", None)
            with (released("backup-cleanup") if released else contextlib.nullcontext()):
                try:
                    self.policy.cleanup(dest)
                except Exception as e:
                    # The new backup is valid even if retention is skipped or interrupted.
                    self.last_error = "备份成功，清理已停止：" + str(e)
                    self.policy.error(self.last_error)
        return m

    def before_upgrade(self):
        # A temporarily offline destination must not prevent reopening the same version
        # to see the error or fix its settings. A real version change still fails closed.
        if not (self.data / "jst.db").exists():
            return
        if self.policy.settings["directory"]:
            try:
                self.policy.probe(self.root)
            except (OSError, ValueError) as e:
                self.last_error = str(e)
                self.policy.error(e)
                success = self.policy.state.get("last_success") or {}
                if isinstance(success, dict) and success.get("version") == VERSION:
                    return
                raise
        if not any(m.get("version") == VERSION for m in self._local_backups()):
            self.create("pre-upgrade")  # Fail closed: do not migrate an existing DB without backup.

    def daily(self):
        if self.policy.settings_error:
            raise ValueError(self.policy.settings_error)
        if self.policy.settings["directory"]:
            self.policy.probe(self.root)
        today = datetime.now().date()
        if not any(datetime.fromtimestamp(m["created"]).date() == today for m in self._local_backups()):
            self.create("daily")

    def start(self):
        def run():
            while True:
                try:
                    self.daily()
                except Exception as e:
                    self.last_error = str(e)
                    self.policy.error(e)
                time.sleep(300)
        threading.Thread(target=run, daemon=True, name="sqlite-backup").start()
