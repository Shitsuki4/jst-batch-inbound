"""Backup listing / verification / staged restore. Pure module: no server wiring.

Flow: stage() copies a verified backup to data/restore-pending; apply_pending()
runs at the next startup (before any DB is opened), swapping DBs under a
journal so that a failure or crash is always rolled back.
"""
from contextlib import closing
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import tempfile
import time
import zipfile

FORMAT = 1
DB_NAMES = ("jst.db", "catalog.db", "unplanned.db", "express.db", "purchase_watch.db", "joint_receipts.db", "learned_codes.db")
# 备份中没有这些库时（如旧版备份不含未知条码学习数据）保留当前数据，而不是把当前库移走。
KEEP_IF_ABSENT = ("catalog.db", "learned_codes.db", "express.db")  # 快递单登记为 4.1.x 新增：旧备份没有该库时保留当前快递单记录
# 操作记录库会进备份（审计用），但恢复时始终保留当前操作记录，不用备份覆盖。
KEEP_CURRENT_NAMES = ("operation_log.db",)
ALLOWED_NAMES = DB_NAMES + KEEP_CURRENT_NAMES
SIDECARS = ("-wal", "-shm", "-journal")
ZIP_WHITELIST = set(ALLOWED_NAMES) | {"manifest.json"}
REASON_LABELS = {"manual": "手动备份", "daily": "每日自动", "pre-upgrade": "升级前自动",
                 "pre-restore": "恢复前自动备份"}
# 三种会生成聚水潭入库单的收货方式，各自的入库记录（inbound_job）在不同的库里。
# 恢复预览要逐个核对：哪个库的入库记录会因恢复而丢失，都要提醒，并写明是哪种收货方式。
INBOUND_DBS = (("jst.db", "有采购单收货"), ("unplanned.db", "无采购单收货"), ("joint_receipts.db", "联合收货"))
PENDING = "restore-pending"
PENDING_TMP = "restore-pending.tmp"
JOURNAL = "restore-journal.json"
RESULT = "restore-result.json"

_FAULT = None  # test hook: callable(step_name) invoked after each file move


class RestoreError(Exception):
    pass


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _fsync_dir(path):
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return  # Windows: directories cannot be opened
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_json_atomic(path, obj):
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def _load_manifest(backup_dir):
    try:
        manifest = json.loads((Path(backup_dir) / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RestoreError("无法读取 manifest.json：%s" % e)
    if not isinstance(manifest, dict):
        raise RestoreError("manifest.json 不是对象")
    return manifest


def list_backups(backups_dir):
    root = Path(backups_dir)
    out = []
    if not root.is_dir():
        return out
    for mp in sorted(root.glob("*/manifest.json"), reverse=True):
        try:
            m = json.loads(mp.read_text(encoding="utf-8"))
            if not isinstance(m, dict):
                continue
            files = m.get("files") or []
            created = float(m.get("created") or 0)
            if not math.isfinite(created):
                continue
            label = datetime.fromtimestamp(created).strftime("%Y-%m-%d %H:%M:%S") if created else ""
            size = sum(int(f.get("bytes") or 0) for f in files)
            names = [f.get("name") for f in files]
        except (OSError, ValueError, TypeError, AttributeError, OverflowError):
            continue
        reason = m.get("reason", "")
        if not isinstance(reason, str):
            continue
        out.append({
            "directory": str(mp.parent),
            "created": created,
            "time": label,
            "reason": reason,
            "reason_label": REASON_LABELS.get(reason, reason or "未知"),
            "version": m.get("version", ""),
            "format": m.get("format", 0),
            "complete": bool(m.get("complete")),
            "size": size,
            "dbs": names,
        })
    return out


def _verify_directory(backup_dir):
    """Verify an already materialized backup directory."""
    d = Path(backup_dir)
    errors = []
    try:
        m = _load_manifest(d)
    except RestoreError as e:
        return {"ok": False, "errors": [str(e)], "manifest": None}
    fmt = m.get("format", 0)
    if not isinstance(fmt, int) or fmt > FORMAT:
        errors.append("备份格式 %s 高于本程序支持的 %d，请先升级程序" % (fmt, FORMAT))
        return {"ok": False, "errors": errors, "manifest": m}
    if not m.get("complete"):
        errors.append("备份未完成（manifest complete=false）")
    files = m.get("files") or []
    if not isinstance(files, list):
        errors.append("manifest 的 files 不是列表")
        files = []
    if not files:
        errors.append("备份不含任何数据库")
    seen = set()
    for f in files:
        if not isinstance(f, dict):
            errors.append("manifest 含无效的文件记录：%r" % (f,))
            continue
        name = f.get("name", "")
        if name not in ALLOWED_NAMES or name in seen:
            errors.append("非法或重复的文件名：%r" % name)
            continue
        seen.add(name)
        p = d / name
        if not p.is_file():
            errors.append("缺少文件：" + name)
            continue
        try:
            digest = _sha256(p)
        except OSError as e:
            errors.append("无法读取文件 %s：%s" % (name, e))
            continue
        if digest != f.get("sha256"):
            errors.append("校验和不一致：" + name)
            continue
        try:
            with closing(sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True)) as c:
                r = c.execute("PRAGMA integrity_check").fetchone()[0]
            if r != "ok":
                errors.append("完整性检查失败：%s（%s）" % (name, r))
        except sqlite3.Error as e:
            errors.append("无法打开数据库 %s：%s" % (name, e))
    return {"ok": not errors, "errors": errors, "manifest": m}


def verify(backup_dir):
    """Return {"ok", "errors", "manifest"}; never raises for bad backups.

    ZIP sources are extracted into a private temporary directory first, so
    preview and execution use the same manifest, checksum and SQLite checks as
    folder backups without leaving extracted files behind.
    """
    d = Path(backup_dir)
    if d.is_file() and d.suffix.lower() == ".zip":
        try:
            with tempfile.TemporaryDirectory(prefix="restore-verify-") as temp:
                _extract_zip(d, temp)
                return _verify_directory(temp)
        except (RestoreError, OSError) as e:
            return {"ok": False, "errors": [str(e)], "manifest": None}
    if d.is_file() and d.name == "manifest.json":
        d = d.parent
    return _verify_directory(d)


def _counts(path):
    if not Path(path).is_file():
        return None
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as c:
            tables = [r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
            return {t: c.execute('SELECT COUNT(*) FROM "%s"' % t.replace('"', '""')).fetchone()[0] for t in tables}
    except sqlite3.Error:
        # 库损坏读不出行数：预览照常给出（入库记录的读取失败另在 inbound_check_errors 里提醒）
        return None


def _read_io_ids(path):
    """(io_id 集合, 读取错误)。库或 inbound_job 表不存在算没有入库记录，不算错误。"""
    if not Path(path).is_file():
        return set(), ""
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as c:
            if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='inbound_job'").fetchone():
                return set(), ""
            return {str(r[0]).strip() for r in c.execute("SELECT io_id FROM inbound_job WHERE io_id<>''")
                    if str(r[0]).strip()}, ""
    except sqlite3.Error as e:
        return set(), str(e) or type(e).__name__


def _io_ids(path):
    return _read_io_ids(path)[0]


def missing_inbound(backup_dir, data_dir, names):
    """逐个收货库核对：当前有、恢复后会丢的入库单号。

    names：备份里实际带的库。备份里没有某个收货库时，恢复会把当前库整个移走
    （这三个库都不在 KEEP_IF_ABSENT 里），所以当前库的全部入库记录都算会丢。
    返回 (按收货方式分组的列表, 读取失败的提醒)。
    """
    b, d = Path(backup_dir), Path(data_dir)
    groups, errors = [], []
    for db, mode in INBOUND_DBS:
        current, err = _read_io_ids(d / db)
        if err:
            errors.append("%s（%s）的当前入库记录读取失败：%s" % (mode, db, err))
            continue
        if not current:
            continue
        if db in names:
            kept, err = _read_io_ids(b / db)
            if err:
                errors.append("%s（%s）在备份里的入库记录读取失败：%s" % (mode, db, err))
                continue
        elif db in KEEP_IF_ABSENT:
            kept = current
        else:
            kept = set()
        lost = sorted(current - kept)
        if lost:
            groups.append({"db": db, "mode": mode, "io_ids": lost})
    return groups, errors


def preview(backup_dir, data_dir):
    """Row counts (backup vs current) and inbound io_ids that a restore would drop.

    missing_inbound：按收货方式（有采购单 / 无采购单 / 联合收货）分组的会丢失入库单号；
    missing_inbound_io_ids：三种合在一起，兼容旧界面；
    inbound_check_errors：某个库读不出来时的提醒（读不出来不能当成「不会丢」）。
    """
    b, d = Path(backup_dir), Path(data_dir)
    m = _load_manifest(b)
    names = [f.get("name") for f in m.get("files") or [] if f.get("name") in DB_NAMES]
    dbs = {}
    for n in DB_NAMES:
        in_backup = n in names
        if not in_backup and not (d / n).is_file():
            continue
        dbs[n] = {"in_backup": in_backup,
                  "kept_current": (not in_backup and n in KEEP_IF_ABSENT),
                  "backup": _counts(b / n) if in_backup else None,
                  "current": _counts(d / n)}
    groups, errors = missing_inbound(b, d, names)
    missing = sorted({i for g in groups for i in g["io_ids"]})
    return {"dbs": dbs, "missing_inbound": groups, "missing_inbound_io_ids": missing,
            "inbound_check_errors": errors}


def preview_source(src, data_dir):
    """Verify and preview a folder, manifest path, or ZIP backup.

    The returned shape is suitable for the restore preview API. ZIP contents
    live only for the duration of this call; callers must not use the returned
    preview as an execution authorization because stage() verifies again.
    """
    source = Path(src)
    if source.is_file() and source.suffix.lower() == ".zip":
        try:
            with tempfile.TemporaryDirectory(prefix="restore-preview-") as temp:
                _extract_zip(source, temp)
                checked = _verify_directory(temp)
                return {"verify": {"ok": checked["ok"], "errors": checked["errors"]},
                        "preview": preview(temp, data_dir) if checked["ok"] else None}
        except (RestoreError, OSError) as e:
            return {"verify": {"ok": False, "errors": [str(e)]}, "preview": None}
    directory = source.parent if source.is_file() and source.name == "manifest.json" else source
    checked = _verify_directory(directory)
    return {"verify": {"ok": checked["ok"], "errors": checked["errors"]},
            "preview": preview(directory, data_dir) if checked["ok"] else None}


def _safe_zip_members(zf):
    picked = {}
    for info in zf.infolist():
        raw = info.filename.replace("\\", "/")
        if info.is_dir():
            continue
        p = PurePosixPath(raw)
        if not raw or "\x00" in raw or raw.startswith("/") or ":" in raw or ".." in p.parts or len(p.parts) > 2:
            raise RestoreError("压缩包含不安全路径：%r" % info.filename)
        if p.name not in ZIP_WHITELIST:
            raise RestoreError("压缩包含不允许的文件：%r" % info.filename)
        if p.name in picked:
            raise RestoreError("压缩包含重复文件：%r" % p.name)
        picked[p.name] = info
    if "manifest.json" not in picked:
        raise RestoreError("压缩包缺少 manifest.json")
    return picked


def _extract_zip(src, destination):
    """Extract only whitelisted ZIP members into an empty private directory."""
    destination = Path(destination)
    try:
        with zipfile.ZipFile(src) as zf:
            for name, info in _safe_zip_members(zf).items():
                target = destination / name
                with zf.open(info) as fin, open(target, "xb") as fout:
                    shutil.copyfileobj(fin, fout, 1024 * 1024)
    except RestoreError:
        raise
    except Exception as e:
        raise RestoreError("无法读取压缩包：%s" % e)


def _rmtree(path):
    if Path(path).exists():
        shutil.rmtree(path)


def stage(src, data_dir):
    """Copy a backup (folder / manifest.json / .zip) into data/restore-pending after verification."""
    src, data = Path(src), Path(data_dir)
    tmp, pending = data / PENDING_TMP, data / PENDING
    _rmtree(tmp)
    tmp.mkdir(parents=True)
    try:
        if src.is_file() and src.suffix.lower() == ".zip":
            _extract_zip(src, tmp)
        else:
            sdir = src.parent if src.is_file() and src.name == "manifest.json" else src
            if not sdir.is_dir():
                raise RestoreError("找不到备份：%s" % src)
            m = _load_manifest(sdir)
            for f in m.get("files") or []:
                name = f.get("name", "")
                if name not in ALLOWED_NAMES:
                    raise RestoreError("manifest 含非法文件名：%r" % name)
                shutil.copyfile(sdir / name, tmp / name)
            shutil.copyfile(sdir / "manifest.json", tmp / "manifest.json")
        for p in tmp.iterdir():
            with open(p, "rb+") as f:
                os.fsync(f.fileno())
        v = verify(tmp)
        if not v["ok"]:
            raise RestoreError("；".join(v["errors"]))
        _fsync_dir(tmp)
        _rmtree(pending)
        os.replace(tmp, pending)
        _fsync_dir(data)
        return v["manifest"]
    except Exception:
        _rmtree(tmp)
        raise


def _move(src, dst, step):
    os.replace(src, dst)
    if _FAULT:
        _FAULT(step)


def _rollback(data, j, result):
    """Persist each phase before starting the next one, including during recovery."""
    pending, rb = data / PENDING, Path(j["rollback"])
    if j["state"] == "applying":
        # Older releases could leave an applying journal after parking the
        # failed restore. In that case the live files have already been put back.
        if pending.is_dir():
            for name in j["incoming"]:
                if (data / name).exists() and not (pending / name).exists():
                    os.replace(data / name, pending / name)
            _fsync_dir(pending)
            _fsync_dir(data)
        j.update(state="restoring_originals", result=result)
        _write_json_atomic(data / JOURNAL, j)
    if rb.is_dir():
        for p in rb.iterdir():
            os.replace(p, data / p.name)
        _fsync_dir(data)
        rb.rmdir()
    result = j["result"]
    result["parked"] = str(data / ("restore-failed-" + rb.name.removeprefix("restore-rollback-"))) if pending.is_dir() else ""
    j.update(state="rolled_back", result=result)
    _write_json_atomic(data / JOURNAL, j)


def _finish_apply(data, j):
    pending = data / PENDING
    result = j["result"]
    if j["state"] == "applied":
        _rmtree(pending)
    elif result["parked"] and pending.is_dir():
        os.replace(pending, result["parked"])
    _fsync_dir(data)
    _write_json_atomic(data / RESULT, result)
    (data / JOURNAL).unlink()
    _fsync_dir(data)
    return result


def _park_pending(data):
    pending = data / PENDING
    if pending.exists():
        dest = data / ("restore-failed-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
        os.replace(pending, dest)
        return str(dest)
    return ""


def apply_pending(data_dir):
    """Call at startup before opening any DB. Returns result dict or None if nothing to do."""
    data = Path(data_dir)
    jpath, pending = data / JOURNAL, data / PENDING
    if jpath.exists():
        j = json.loads(jpath.read_text(encoding="utf-8"))
        if j["state"] in ("applying", "restoring_originals"):
            result = {"ok": False, "status": "recovered", "at": time.time(),
                      "error": "上次恢复中断，已回滚到恢复前的数据"}
            _rollback(data, j, result)
        return _finish_apply(data, j)
    if not pending.is_dir():
        return None
    v = verify(pending)
    if not v["ok"]:
        parked = _park_pending(data)
        res = {"ok": False, "status": "rejected", "at": time.time(),
               "error": "；".join(v["errors"]), "parked": parked}
        _write_json_atomic(data / RESULT, res)
        return res
    incoming = [f["name"] for f in v["manifest"]["files"] if f["name"] in DB_NAMES]
    outgoing = [n for n in DB_NAMES if not (n in KEEP_IF_ABSENT and n not in incoming)]
    rb = data / ("restore-rollback-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    j = {"state": "applying", "rollback": str(rb), "incoming": incoming, "outgoing": outgoing,
         "started": time.time()}
    _write_json_atomic(jpath, j)
    try:
        rb.mkdir()
        for n in outgoing:
            for suffix in ("",) + SIDECARS:
                p = data / (n + suffix)
                if p.exists():
                    _move(p, rb / p.name, "out:" + p.name)
        for n in incoming:
            _move(pending / n, data / n, "in:" + n)
        _fsync_dir(data)
    except Exception as e:
        result = {"ok": False, "status": "rolled_back", "at": time.time(), "error": str(e)}
        _rollback(data, j, result)
        return _finish_apply(data, j)
    res = {"ok": True, "status": "applied", "at": time.time(), "restored": incoming,
           "kept_current": [n for n in DB_NAMES if n not in outgoing and (data / n).exists()],
           "rollback": str(rb), "version": v["manifest"].get("version", ""),
           "backup_created": v["manifest"].get("created")}
    j.update(state="applied", result=res)
    _write_json_atomic(jpath, j)  # Durable commit point; cleanup can be retried.
    return _finish_apply(data, j)
