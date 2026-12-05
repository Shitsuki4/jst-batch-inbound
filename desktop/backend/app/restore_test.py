"""restore.py unit tests: isolated temp dirs, no server, no JST session."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
from unittest import mock
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import backup  # noqa: E402
import restore  # noqa: E402

FAILS = []


def check(name, cond):
    print("[%s] %s" % ("PASS" if cond else "FAIL", name))
    if not cond:
        FAILS.append(name)


def make_data(d, io_ids, catalog=True, marker="cur"):
    d = Path(d)
    d.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(d / "jst.db")) as c:
        c.execute("CREATE TABLE IF NOT EXISTS inbound_job (id INTEGER PRIMARY KEY, io_id TEXT NOT NULL DEFAULT '')")
        c.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
        c.execute("DELETE FROM inbound_job")
        c.executemany("INSERT INTO inbound_job(io_id) VALUES (?)", [(i,) for i in io_ids])
        c.execute("INSERT OR REPLACE INTO kv VALUES ('marker', ?)", (marker,))
        c.commit()
    if catalog:
        with closing(sqlite3.connect(d / "catalog.db")) as c:
            c.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")
            c.execute("DELETE FROM t")
            c.execute("INSERT INTO t VALUES (?)", (marker,))
            c.commit()


def marker(d, db="jst.db"):
    with closing(sqlite3.connect(Path(d) / db)) as c:
        if db == "jst.db":
            return c.execute("SELECT v FROM kv WHERE k='marker'").fetchone()[0]
        return c.execute("SELECT v FROM t").fetchone()[0]


def take_backup(data):
    backup.BackupManager(data, threading.Lock()).create("manual")
    return sorted((Path(data) / "backups").glob("*/manifest.json"))[-1].parent


def main():
    root = Path(tempfile.mkdtemp(prefix="restore-test-"))

    # --- backup + list + verify + preview ---
    data = root / "data"
    make_data(data, ["IO1", "IO2"], marker="old")
    bdir = take_backup(data)
    m = json.loads((bdir / "manifest.json").read_text(encoding="utf-8"))
    check("manifest format=1", m.get("format") == 1)
    lst = restore.list_backups(data / "backups")
    check("list_backups label/dbs", lst and lst[0]["reason_label"] == "手动备份" and "jst.db" in lst[0]["dbs"] and lst[0]["size"] > 0)
    check("verify ok", restore.verify(bdir)["ok"])
    check("verify accepts manifest path", restore.verify(bdir / "manifest.json")["ok"])
    make_data(data, ["IO1", "IO2", "IO3"], marker="new")
    pv = restore.preview(bdir, data)
    check("preview missing io_ids", pv["missing_inbound_io_ids"] == ["IO3"])
    check("preview counts", pv["dbs"]["jst.db"]["backup"]["inbound_job"] == 2 and pv["dbs"]["jst.db"]["current"]["inbound_job"] == 3)
    check("preview groups jst.db loss by mode", pv["missing_inbound"] == [
        {"db": "jst.db", "mode": "有采购单收货", "io_ids": ["IO3"]}] and pv["inbound_check_errors"] == [])

    # --- 三个收货库都核对：无采购单、联合收货的入库记录丢了也要提醒，并写明收货方式 ---
    def inbound_db(d, db, io_ids):
        with closing(sqlite3.connect(Path(d) / db)) as c:
            c.execute("CREATE TABLE IF NOT EXISTS inbound_job (id INTEGER PRIMARY KEY, io_id TEXT NOT NULL DEFAULT '')")
            c.execute("DELETE FROM inbound_job")
            c.executemany("INSERT INTO inbound_job(io_id) VALUES (?)", [(i,) for i in io_ids])
            c.commit()
    d3 = root / "three"
    make_data(d3, [], marker="old")
    inbound_db(d3, "unplanned.db", ["U1"])
    inbound_db(d3, "joint_receipts.db", [])
    b3 = take_backup(d3)
    make_data(d3, ["9001"], marker="new")
    inbound_db(d3, "unplanned.db", ["U1", "9002"])
    inbound_db(d3, "joint_receipts.db", ["9003", ""])
    pv3 = restore.preview(b3, d3)
    check("preview: all three receiving dbs checked", pv3["missing_inbound"] == [
        {"db": "jst.db", "mode": "有采购单收货", "io_ids": ["9001"]},
        {"db": "unplanned.db", "mode": "无采购单收货", "io_ids": ["9002"]},
        {"db": "joint_receipts.db", "mode": "联合收货", "io_ids": ["9003"]}])
    check("preview: combined io_ids kept for old UI", pv3["missing_inbound_io_ids"] == ["9001", "9002", "9003"])
    # 备份里没有某个收货库：恢复会把当前库移走，当前全部入库记录都算会丢
    m3 = json.loads((b3 / "manifest.json").read_text(encoding="utf-8"))
    m3["files"] = [f for f in m3["files"] if f["name"] != "unplanned.db"]
    (b3 / "manifest.json").write_text(json.dumps(m3), encoding="utf-8")
    (b3 / "unplanned.db").unlink()
    pv3b = restore.preview(b3, d3)
    check("preview: receiving db absent from backup -> all current io_ids lost",
          {"db": "unplanned.db", "mode": "无采购单收货", "io_ids": ["9002", "U1"]} in pv3b["missing_inbound"])
    # 当前库读不出来不能当成「不会丢」
    (d3 / "joint_receipts.db").write_bytes(b"not a sqlite database" * 100)
    pv3c = restore.preview(b3, d3)
    check("preview: unreadable receiving db reported", any("联合收货" in e for e in pv3c["inbound_check_errors"])
          and all(g["db"] != "joint_receipts.db" for g in pv3c["missing_inbound"]))
    # 没有 inbound_job 表（如刚建的库）算没有入库记录，不报错
    with closing(sqlite3.connect(d3 / "empty.db")) as c:
        c.execute("CREATE TABLE t (v TEXT)")
    check("no inbound_job table is not an error", restore._read_io_ids(d3 / "empty.db") == (set(), ""))

    # --- integrity failure (corrupt bytes, fix sha so only integrity_check catches it) ---
    bad = root / "bad"
    bad.mkdir()
    raw = bytearray((bdir / "jst.db").read_bytes())
    for i in range(100, min(len(raw), 4096)):
        raw[i] = 0xFF
    (bad / "jst.db").write_bytes(bytes(raw))
    bm = dict(m, files=[{"name": "jst.db", "bytes": len(raw), "sha256": restore._sha256(bad / "jst.db")}])
    (bad / "manifest.json").write_text(json.dumps(bm), encoding="utf-8")
    check("integrity failure rejected", not restore.verify(bad)["ok"])
    sha_bad = root / "shabad"
    sha_bad.mkdir()
    (sha_bad / "jst.db").write_bytes((bdir / "jst.db").read_bytes())
    (sha_bad / "manifest.json").write_text(json.dumps(dict(m, files=[{"name": "jst.db", "sha256": "0" * 64}])), encoding="utf-8")
    check("sha mismatch rejected", not restore.verify(sha_bad)["ok"])
    try:
        restore.stage(bad, root / "stage-bad")
        check("stage refuses corrupt backup", False)
    except restore.RestoreError:
        check("stage refuses corrupt backup", not (root / "stage-bad" / restore.PENDING).exists()
              and not (root / "stage-bad" / restore.PENDING_TMP).exists())

    # --- newer format refused ---
    newer = root / "newer"
    newer.mkdir()
    (newer / "jst.db").write_bytes((bdir / "jst.db").read_bytes())
    (newer / "manifest.json").write_text(json.dumps(dict(m, format=2)), encoding="utf-8")
    v = restore.verify(newer)
    check("newer format refused", not v["ok"] and "格式" in v["errors"][0])
    malformed = root / "malformed-manifest"
    malformed.mkdir()
    (malformed / "manifest.json").write_text("[]", encoding="utf-8")
    malformed_result = restore.verify(malformed)
    check("malformed manifest returns a validation error", not malformed_result["ok"]
          and any("对象" in e for e in malformed_result["errors"]))

    # --- zip-slip refused, good zip accepted ---
    zs = root / "slip.zip"
    with zipfile.ZipFile(zs, "w") as z:
        z.write(bdir / "manifest.json", "manifest.json")
        z.write(bdir / "jst.db", "../jst.db")
    try:
        restore.stage(zs, root / "zs-data")
        check("zip-slip refused", False)
    except restore.RestoreError:
        check("zip-slip refused", not (root / "jst.db").exists())
    zx = root / "extra.zip"
    with zipfile.ZipFile(zx, "w") as z:
        z.write(bdir / "manifest.json", "manifest.json")
        z.writestr("evil.exe", b"x")
    try:
        restore.stage(zx, root / "zx-data")
        check("non-whitelisted zip member refused", False)
    except restore.RestoreError:
        check("non-whitelisted zip member refused",
              not (root / "zx-data" / restore.PENDING).exists()
              and not (root / "zx-data" / restore.PENDING_TMP).exists())
    gz = root / "good.zip"
    with zipfile.ZipFile(gz, "w") as z:
        for p in bdir.iterdir():
            z.write(p, "bk/" + p.name)
    restore.stage(gz, root / "gz-data")
    check("zip stage ok", (root / "gz-data" / restore.PENDING / "jst.db").is_file())

    # --- ZIP preview uses the same verification, row counts and inbound warnings as a folder ---
    zip_data = root / "zip-preview-data"
    make_data(zip_data, ["Z0"], marker="old")
    inbound_db(zip_data, "unplanned.db", ["U0"])
    inbound_db(zip_data, "joint_receipts.db", ["J0"])
    zip_backup = take_backup(zip_data)
    make_data(zip_data, ["Z0", "Z1"], marker="new")
    inbound_db(zip_data, "unplanned.db", ["U0", "U1"])
    inbound_db(zip_data, "joint_receipts.db", ["J1"])
    parity_zip = root / "parity.zip"
    with zipfile.ZipFile(parity_zip, "w") as z:
        for p in zip_backup.iterdir():
            z.write(p, "backup/" + p.name)
    previous_tempdir = tempfile.tempdir
    tempfile.tempdir = str(root)
    try:
        folder_inspection = restore.preview_source(zip_backup, zip_data)
        zip_inspection = restore.preview_source(parity_zip, zip_data)
    finally:
        tempfile.tempdir = previous_tempdir
    check("zip preview verifies like folder", zip_inspection["verify"] == folder_inspection["verify"]
          and zip_inspection["verify"]["ok"])
    check("zip preview has the same counts and inbound warnings",
          zip_inspection["preview"] == folder_inspection["preview"]
          and zip_inspection["preview"]["missing_inbound"] == [
              {"db": "jst.db", "mode": "有采购单收货", "io_ids": ["Z1"]},
              {"db": "unplanned.db", "mode": "无采购单收货", "io_ids": ["U1"]},
              {"db": "joint_receipts.db", "mode": "联合收货", "io_ids": ["J1"]}])
    check("ZIP preview temporary extraction cleaned", not list(root.glob("restore-preview-*")))
    check("ZIP verify accepts valid backup", restore.verify(parity_zip)["ok"])
    check("manifest path preview matches folder",
          restore.preview_source(zip_backup / "manifest.json", zip_data) == folder_inspection)
    flat_zip = root / "flat.ZIP"
    with zipfile.ZipFile(flat_zip, "w") as z:
        for p in zip_backup.iterdir():
            z.write(p, p.name)
    check("flat ZIP and uppercase suffix have the same preview",
          restore.preview_source(flat_zip, zip_data) == folder_inspection)

    # Rejected archive fixtures exercise preview as well as execution. No member
    # is ever extracted outside the private temporary directory.
    not_zip = root / "not-a-zip.zip"
    not_zip.write_bytes(b"not a ZIP archive")
    missing_manifest = root / "missing-manifest.zip"
    with zipfile.ZipFile(missing_manifest, "w") as z:
        z.write(zip_backup / "jst.db", "jst.db")
    duplicate = root / "duplicate.zip"
    with zipfile.ZipFile(duplicate, "w") as z:
        z.write(zip_backup / "manifest.json", "one/manifest.json")
        z.write(zip_backup / "manifest.json", "two/manifest.json")
    invalid_archives = [(zs, "不安全路径"), (zx, "不允许"), (not_zip, "无法读取压缩包"),
                        (missing_manifest, "缺少 manifest.json"), (duplicate, "重复文件")]
    for directory, message in ((bad, "数据库"), (sha_bad, "校验和"), (newer, "格式"),
                               (malformed, "不是对象")):
        archive = root / (directory.name + ".zip")
        with zipfile.ZipFile(archive, "w") as z:
            for p in directory.iterdir():
                z.write(p, "backup/" + p.name)
        invalid_archives.append((archive, message))
    previous_tempdir = tempfile.tempdir
    tempfile.tempdir = str(root)
    try:
        for archive, message in invalid_archives:
            inspected = restore.preview_source(archive, zip_data)
            check("ZIP preview refuses " + archive.name,
                  not inspected["verify"]["ok"] and inspected["preview"] is None
                  and any(message in e for e in inspected["verify"]["errors"]))
            check("ZIP verify refuses " + archive.name, not restore.verify(archive)["ok"])
        with mock.patch.object(restore.shutil, "copyfileobj", side_effect=OSError("injected read failure")):
            inspected = restore.preview_source(parity_zip, zip_data)
        check("extraction error is reported", not inspected["verify"]["ok"]
              and inspected["preview"] is None
              and "injected read failure" in inspected["verify"]["errors"][0])
        check("all failed ZIP extractions cleaned", not list(root.glob("restore-preview-*"))
              and not list(root.glob("restore-verify-*")))
    finally:
        tempfile.tempdir = previous_tempdir
    check("ZIP preview does not stage or change current data", marker(zip_data) == "new"
          and not (zip_data / restore.PENDING).exists() and not (zip_data / restore.PENDING_TMP).exists())

    # A valid preview must not make execution trust a changed ZIP. stage() re-reads,
    # extracts and verifies the source, and removes its temporary extraction on error.
    changed_zip = root / "changed-after-preview.zip"
    changed_zip.write_bytes(parity_zip.read_bytes())
    check("ZIP is valid before replacement", restore.preview_source(changed_zip, zip_data)["verify"]["ok"])
    with zipfile.ZipFile(changed_zip, "w") as z:
        for p in zip_backup.iterdir():
            if p.name == "jst.db":
                z.writestr("backup/" + p.name, b"changed after preview")
            else:
                z.write(p, "backup/" + p.name)
    previous_tempdir = tempfile.tempdir
    tempfile.tempdir = str(root)
    try:
        changed_inspection = restore.preview_source(changed_zip, zip_data)
    finally:
        tempfile.tempdir = previous_tempdir
    check("changed ZIP fails preview validation", not changed_inspection["verify"]["ok"]
          and changed_inspection["preview"] is None)
    check("failed ZIP preview temporary extraction cleaned", not list(root.glob("restore-preview-*")))
    try:
        restore.stage(changed_zip, root / "zip-exec-data")
        check("changed ZIP refused at execution", False)
    except restore.RestoreError:
        exec_data = root / "zip-exec-data"
        check("changed ZIP refused at execution",
              not (exec_data / restore.PENDING).exists()
              and not (exec_data / restore.PENDING_TMP).exists())

    # --- apply success (staged via manifest.json path), catalog kept when absent ---
    nocat = root / "nocat"
    nocat.mkdir()
    (nocat / "jst.db").write_bytes((bdir / "jst.db").read_bytes())
    (nocat / "manifest.json").write_text(json.dumps(dict(m, files=[f for f in m["files"] if f["name"] == "jst.db"])), encoding="utf-8")
    (data / "jst.db-wal").write_bytes(b"")
    restore.stage(nocat / "manifest.json", data)
    res = restore.apply_pending(data)
    check("apply success", res and res["ok"] and marker(data) == "old")
    check("catalog kept", marker(data, "catalog.db") == "new" and "catalog.db" in res["kept_current"])
    check("old db + wal in rollback dir", (Path(res["rollback"]) / "jst.db").is_file() and (Path(res["rollback"]) / "jst.db-wal").is_file())
    check("result written, pending/journal gone", (data / restore.RESULT).is_file() and not (data / restore.PENDING).exists()
          and not (data / restore.JOURNAL).exists())
    check("nothing to apply -> None", restore.apply_pending(data) is None)

    # --- injected failure -> rollback ---
    d2 = root / "d2"
    make_data(d2, ["A"], marker="old")
    b2 = take_backup(d2)
    make_data(d2, ["A", "B"], marker="new")
    restore.stage(b2, d2)
    restore._FAULT = lambda step: (_ for _ in ()).throw(OSError("injected")) if step == "in:jst.db" else None
    try:
        res = restore.apply_pending(d2)
    finally:
        restore._FAULT = None
    check("injected failure rolled back", res["status"] == "rolled_back" and marker(d2) == "new" and marker(d2, "catalog.db") == "new")
    check("no journal / rollback dir left", not (d2 / restore.JOURNAL).exists() and not list(d2.glob("restore-rollback-*"))
          and not (d2 / restore.PENDING).exists())

    # --- crash mid-apply leaves journal -> recovery on next call ---
    class Crash(BaseException):
        pass
    d3 = root / "d3"
    make_data(d3, ["X"], marker="old")
    b3 = take_backup(d3)
    make_data(d3, ["X", "Y"], marker="new")
    restore.stage(b3, d3)

    def crash(step):
        if step == "in:jst.db":
            raise Crash()
    restore._FAULT = crash
    try:
        restore.apply_pending(d3)
        check("crash simulated", False)
    except Crash:
        check("crash leaves journal", (d3 / restore.JOURNAL).exists())
    finally:
        restore._FAULT = None
    res = restore.apply_pending(d3)
    check("leftover journal recovered", res["status"] == "recovered" and marker(d3) == "new" and marker(d3, "catalog.db") == "new"
          and not (d3 / restore.JOURNAL).exists() and not list(d3.glob("restore-rollback-*")))

    def interrupt_result(original, path, value):
        if Path(path).name == restore.RESULT:
            raise OSError("result temporarily unwritable")
        return original(path, value)

    for apply_fails in (False, True):
        folder = root / ("interrupted-result-" + str(apply_fails))
        make_data(folder, ["A"], marker="backup")
        source = take_backup(folder)
        make_data(folder, ["A", "B"], marker="current")
        restore.stage(source, folder)
        original_write = restore._write_json_atomic
        fault = (lambda step: (_ for _ in ()).throw(OSError("apply interrupted"))) if apply_fails else None
        with mock.patch.object(restore, "_FAULT", fault), mock.patch.object(
            restore, "_write_json_atomic", side_effect=lambda *args: interrupt_result(original_write, *args)
        ):
            try:
                restore.apply_pending(folder)
            except OSError:
                pass
        result = restore.apply_pending(folder)
        expected_status, expected_marker = ("rolled_back", "current") if apply_fails else ("applied", "backup")
        check("recover interrupted result " + expected_status,
              result["status"] == expected_status and marker(folder) == expected_marker
              and not (folder / restore.JOURNAL).exists())

    # --- operation_log.db 进备份但恢复时保留当前操作记录 ---
    d4 = root / "d4"
    make_data(d4, ["Z"], marker="old")
    def oplog_mark(v):
        with closing(sqlite3.connect(d4 / "operation_log.db")) as c:
            c.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")
            c.execute("DELETE FROM t")
            c.execute("INSERT INTO t VALUES (?)", (v,))
            c.commit()
    oplog_mark("old")
    b4 = take_backup(d4)
    m4 = json.loads((b4 / "manifest.json").read_text(encoding="utf-8"))
    check("backup includes operation_log.db", "operation_log.db" in [f["name"] for f in m4["files"]])
    check("verify accepts operation_log.db", restore.verify(b4)["ok"])
    make_data(d4, ["Z", "W"], marker="new")
    oplog_mark("new")
    restore.stage(b4, d4)
    res = restore.apply_pending(d4)
    check("restore keeps current operation log", res["status"] == "applied" and marker(d4) == "old"
          and marker(d4, "operation_log.db") == "new" and "operation_log.db" not in res["restored"])

    # --- learned_codes.db（未知条码学习数据）与其他库一样备份 / 恢复 / 回滚 ---
    def mark(d, db, v):
        with closing(sqlite3.connect(Path(d) / db)) as c:
            c.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")
            c.execute("DELETE FROM t")
            c.execute("INSERT INTO t VALUES (?)", (v,))
            c.commit()
    d5 = root / "d5"
    make_data(d5, ["L"], marker="old")
    mark(d5, "learned_codes.db", "old")
    b5 = take_backup(d5)
    m5 = json.loads((b5 / "manifest.json").read_text(encoding="utf-8"))
    check("backup includes learned_codes.db", "learned_codes.db" in [f["name"] for f in m5["files"]])
    check("verify accepts learned_codes.db", restore.verify(b5)["ok"])
    check("list_backups shows learned_codes.db", "learned_codes.db" in restore.list_backups(d5 / "backups")[0]["dbs"])
    make_data(d5, ["L", "M"], marker="new")
    mark(d5, "learned_codes.db", "new")
    pv5 = restore.preview(b5, d5)
    check("preview lists learned_codes.db", pv5["dbs"]["learned_codes.db"]["in_backup"]
          and pv5["dbs"]["learned_codes.db"]["backup"]["t"] == 1)
    lz = root / "learned.zip"
    with zipfile.ZipFile(lz, "w") as z:
        for p in b5.iterdir():
            z.write(p, p.name)
    restore.stage(lz, root / "lz-data")
    check("zip stage includes learned_codes.db", (root / "lz-data" / restore.PENDING / "learned_codes.db").is_file())
    (d5 / "learned_codes.db-wal").write_bytes(b"")
    restore.stage(b5, d5)
    res = restore.apply_pending(d5)
    check("restore applies learned_codes.db", res["status"] == "applied" and "learned_codes.db" in res["restored"]
          and marker(d5, "learned_codes.db") == "old" and marker(d5) == "old")
    check("old learned_codes.db + wal in rollback dir", (Path(res["rollback"]) / "learned_codes.db").is_file()
          and (Path(res["rollback"]) / "learned_codes.db-wal").is_file())
    # 注入故障：learned_codes.db 移入失败时整体回滚
    d6 = root / "d6"
    make_data(d6, ["R"], marker="old")
    mark(d6, "learned_codes.db", "old")
    b6 = take_backup(d6)
    make_data(d6, ["R", "S"], marker="new")
    mark(d6, "learned_codes.db", "new")
    restore.stage(b6, d6)
    restore._FAULT = lambda step: (_ for _ in ()).throw(OSError("injected")) if step == "in:learned_codes.db" else None
    try:
        res = restore.apply_pending(d6)
    finally:
        restore._FAULT = None
    check("learned_codes.db failure rolled back", res["status"] == "rolled_back" and marker(d6) == "new"
          and marker(d6, "learned_codes.db") == "new" and not list(d6.glob("restore-rollback-*")))
    # 旧备份不含 learned_codes.db：保留当前学习数据
    d7 = root / "d7"
    make_data(d7, ["O"], marker="old")
    b7 = take_backup(d7)
    mark(d7, "learned_codes.db", "cur")
    pv7 = restore.preview(b7, d7)
    check("preview: absent learned_codes.db kept", pv7["dbs"]["learned_codes.db"]["kept_current"])
    restore.stage(b7, d7)
    res = restore.apply_pending(d7)
    check("old backup keeps current learned_codes.db", res["status"] == "applied"
          and marker(d7, "learned_codes.db") == "cur" and "learned_codes.db" in res["kept_current"])

    import shutil
    shutil.rmtree(root, ignore_errors=True)
    print("restore_test: %d failure(s)" % len(FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
