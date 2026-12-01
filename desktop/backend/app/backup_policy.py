"""Opt-in retention of locally registered, reverified automatic SQLite backups."""
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import tempfile
import threading
import time
import uuid

import restore

DEFAULTS = {"directory": "", "cleanup_enabled": False, "retention_mode": "count",
            "retention_count": 30, "retention_days": 30}
AUTOMATIC = ("daily", "pre-upgrade")


def path_key(path):
    return os.path.normcase(os.path.abspath(path))


def root_id(path):
    return hashlib.sha256(path_key(path).encode("utf-8")).hexdigest()[:16]


def plain(path, directory=False):
    """Never follow a symlink, junction, or other Windows reparse point for cleanup."""
    s = path.lstat()
    if stat.S_ISLNK(s.st_mode) or getattr(s, "st_file_attributes", 0) & 0x400:
        raise ValueError("备份包含链接或重解析点，已停止清理：" + str(path))
    if not (stat.S_ISDIR(s.st_mode) if directory else stat.S_ISREG(s.st_mode)):
        raise ValueError("备份包含非普通文件，已停止清理：" + str(path))
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns)


class BackupPolicy:
    def __init__(self, data):
        self.data = Path(data)
        self.default_root = self.data / "backups"
        self.lock = threading.RLock()
        self.settings_error = self.state_error = ""
        self.settings = dict(DEFAULTS)
        self.state = {"owner": uuid.uuid4().hex, "owned": {}, "roots": [],
                      "last_success": None, "last_auto_success": None, "last_error": ""}
        for name, target in (("settings", self.settings), ("state", self.state)):
            try:
                value = json.loads(self._path(name).read_text(encoding="utf-8"))
                if not isinstance(value, dict):
                    raise ValueError("配置不是对象")
                if name == "settings":
                    value = self.validate(dict(DEFAULTS, **value))
                elif (not isinstance(value.get("owned"), dict)
                      or not isinstance(value.get("owner"), str)
                      or not isinstance(value.get("roots"), list)
                      or not all(isinstance(p, str) and os.path.isabs(p) for p in value["roots"])):
                    raise ValueError("创建记录无效")
                target.update(value)
            except FileNotFoundError:
                pass
            except (OSError, ValueError, TypeError) as e:
                setattr(self, name + "_error", "备份%s读取失败：%s" % ("设置" if name == "settings" else "创建记录", e))

    def _path(self, name):
        return self.data / ("backup-" + name + ".json")

    def _save(self, name, value):
        self.data.mkdir(parents=True, exist_ok=True)
        restore._write_json_atomic(self._path(name), value)

    @property
    def root(self):
        return Path(self.settings["directory"]) if self.settings["directory"] else self.default_root

    @staticmethod
    def validate(value):
        v = {k: value[k] for k in DEFAULTS}
        if not isinstance(v["directory"], str) or "\0" in v["directory"]:
            raise ValueError("自动备份目录无效")
        v["directory"] = v["directory"].strip().strip('"')
        if v["directory"] and (not os.path.isabs(v["directory"]) or
                               (os.name == "nt" and not os.path.splitdrive(v["directory"])[0])):
            raise ValueError("自动备份目录必须为完整盘符路径或 UNC 共享目录")
        if type(v["cleanup_enabled"]) is not bool:
            raise ValueError("必须明确选择是否开启自动清理")
        if v["retention_mode"] not in ("count", "days"):
            raise ValueError("保留策略只能按份数或天数")
        for key, limit in (("retention_count", 10000), ("retention_days", 36500)):
            if type(v[key]) is not int or not 1 <= v[key] <= limit:
                raise ValueError("保留份数须为 1–10000，保留天数须为 1–36500 的整数")
        return v

    @staticmethod
    def probe(root):
        # Probe only the selected existing directory. Never recreate a disconnected target.
        plain(root, directory=True)
        with tempfile.NamedTemporaryFile(prefix=".jst-backup-probe-", dir=root):
            pass

    def update(self, changes):
        if not isinstance(changes, dict):
            raise ValueError("备份设置必须为对象")
        with self.lock:
            value = self.validate(dict(self.settings, **{k: changes[k] for k in DEFAULTS if k in changes}))
            root = Path(value["directory"]) if value["directory"] else self.default_root
            if path_key(root) == path_key(self.default_root):
                root.mkdir(parents=True, exist_ok=True)
                value["directory"] = ""
            self.probe(root)
            if value["directory"]:
                value["directory"] = os.path.abspath(root)
            # Remember old destinations for restore listing; changing settings never prunes.
            roots = list(dict.fromkeys(self.state["roots"] + [str(self.root.absolute()), str(root.absolute())]))
            state = dict(self.state, roots=roots)
            self._save("state", state)
            self._save("settings", value)
            self.state, self.settings = state, value
            self.settings_error = ""

    def error(self, error):
        with self.lock:
            self.state["last_error"] = str(error)
            try:
                self._save("state", self.state)
            except OSError:
                pass  # Still report the original failure in memory if the data disk is full.

    def register(self, directory, manifest):
        with self.lock:
            success = {"created": manifest["created"], "directory": str(directory),
                       "reason": manifest["reason"], "version": manifest["version"]}
            self.state["last_success"] = success
            if manifest["reason"] in AUTOMATIC:
                self.state["last_error"] = ""
                self.state["last_auto_success"] = success
                self.state["owned"][path_key(directory)] = {
                    "manifest_sha256": restore._sha256(directory / "manifest.json"),
                    "identity": list(plain(directory, directory=True)[:2])}
            self._save("state", self.state)

    def _verified(self, directory, record):
        identity = plain(directory, directory=True)
        if list(identity[:2]) != record.get("identity"):
            return None
        plain(directory / "manifest.json")
        if restore._sha256(directory / "manifest.json") != record.get("manifest_sha256"):
            return None
        m = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        if (m.get("automatic_owner") != self.state["owner"] or m.get("reason") not in AUTOMATIC
                or not isinstance(m.get("created"), (int, float)) or not math.isfinite(m["created"])):
            return None
        names = [f["name"] for f in m["files"]]
        if not names or len(names) != len(set(names)) or not set(names) <= set(restore.ALLOWED_NAMES):
            return None
        children = list(directory.iterdir())
        if {p.name for p in children} != set(names) | {"manifest.json"}:
            return None  # A user-added file makes the whole directory ineligible for cleanup.
        stamps = {p.name: plain(p) for p in children}
        if not restore.verify(directory)["ok"]:
            return None
        return m, stamps, identity[:2]

    def cleanup(self, fresh):
        """Only invoked after a new automatic backup and its local ledger are durable."""
        with self.lock:
            if not self.settings["cleanup_enabled"] or self.state_error:
                return
            root = fresh.parent
            plain(root, directory=True)
            owned = self.state["owned"]
            fresh_record = owned.get(path_key(fresh))
            keeper = self._verified(fresh, fresh_record) if fresh_record else None
            if not keeper:
                raise ValueError("新自动备份重新校验失败，已停止清理并保留旧备份")
            available = []
            for child in root.iterdir():
                record = owned.get(path_key(child))
                if not record:
                    continue
                try:
                    verified = self._verified(child, record)
                except (ValueError, KeyError, TypeError):
                    continue
                # I/O failures propagate: unavailable targets must never look like empty backups.
                if verified:
                    available.append((child, verified))
            available.sort(key=lambda x: x[1][0]["created"], reverse=True)
            keep = {path_key(fresh)}  # At least this reverified recoverable copy always survives.
            if self.settings["retention_mode"] == "count":
                keep.update(path_key(p) for p, _ in available[:self.settings["retention_count"]])
            else:
                cutoff = time.time() - self.settings["retention_days"] * 86400
                keep.update(path_key(p) for p, v in available if v[0]["created"] >= cutoff)
            fresh_names = {f["name"] for f in keeper[0]["files"]}
            removed = 0
            for child, verified in available:
                if path_key(child) in keep or not {f["name"] for f in verified[0]["files"]} <= fresh_names:
                    continue
                # Recheck both copies immediately before unlinking only the known regular files.
                if not self._verified(fresh, fresh_record) or self._verified(child, owned[path_key(child)]) != verified:
                    raise ValueError("备份在清理前发生变化，已停止清理")
                for name, stamp in verified[1].items():
                    plain(root, directory=True)
                    if plain(child, directory=True)[:2] != verified[2] or plain(child / name) != stamp:
                        raise ValueError("备份文件发生变化，已停止清理")
                    (child / name).unlink()
                child.rmdir()  # Never recursively delete arbitrary directory contents.
                del owned[path_key(child)]
                removed += 1
            self.state["last_cleanup"] = {"created": time.time(), "removed": removed}
            self._save("state", self.state)

    def roots(self):
        roots = [self.default_root, self.root] + [Path(p) for p in self.state["roots"]]
        return list({path_key(p): p for p in roots}.values())

    def list_backups(self):
        rows = []
        for root in self.roots():
            try:
                items = restore.list_backups(root)
            except (OSError, ValueError, TypeError, AttributeError, OverflowError):
                continue  # Offline old targets do not hide the local recovery backups.
            prefix = root_id(root)
            for row in items:
                row["id"] = prefix + ":" + Path(row["directory"]).name
                rows.append(row)
        return sorted(rows, key=lambda m: m["created"], reverse=True)

    def resolve(self, identifier):
        # Resolve new identifiers without touching unrelated (possibly offline) destinations.
        for root in self.roots():
            prefix = root_id(root) + ":"
            if identifier.startswith(prefix):
                name = identifier[len(prefix):]
                if name and name not in (".", "..") and Path(name).name == name:
                    candidate = root / name
                    if (candidate / "manifest.json").is_file():
                        return str(candidate)
                raise ValueError("找不到该备份")
        if ":" in identifier or Path(identifier).name != identifier or identifier in (".", ".."):
            raise ValueError("找不到该备份")
        matches = [row for row in self.list_backups() if Path(row["directory"]).name == identifier]
        if len(matches) == 1:
            return matches[0]["directory"]
        if len(matches) > 1:
            raise ValueError("备份名称重复，请刷新列表后重新选择")
        raise ValueError("找不到该备份")
