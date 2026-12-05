# -*- coding: utf-8 -*-
"""
轻量扫码入库客户端 —— 本地服务端。

本地服务使用 http.server + sqlite3；PDA HTTPS 证书使用 cryptography。
前端为原生 HTML/JS，浏览器用 Edge --app 无边框窗口打开，跨进程零冗余。
"""
import contextlib
import http.cookies
import hmac
import csv
import hashlib
import html
import io
import logging
from logging.handlers import RotatingFileHandler
import traceback
import ipaddress
import sqlite3
import json
import os
import re
import socket
import sys
import threading
import time
import subprocess
import urllib.parse
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

def _frozen():
    """是否运行在 PyInstaller 打包出的 exe 里。"""
    return getattr(sys, "frozen", False)


HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if _frozen():
    # 只读资源（web 前端）被 PyInstaller 解到临时目录：_MEIPASS。
    # 可写数据（data/、导出/、扫码登录配置）放 exe 同目录，方便备份、重装不丢。
    BUNDLE = getattr(sys, "_MEIPASS", HERE)
    WEB = os.path.join(BUNDLE, "web")
    EXE_DIR = os.path.dirname(os.path.abspath(sys.executable))
    ROOT = EXE_DIR
else:
    WEB = os.path.join(HERE, "web")
# 环境变量优先，其次 exe 同目录（打包）/ 项目根（源码运行）
DATA = os.environ.get("JST_DB_DIR") or os.path.join(ROOT, "data")
EXPORT_DIR = os.path.join(ROOT, "导出")

_LOG = logging.getLogger("inbound.lifecycle")
_LOG.setLevel(logging.INFO)
_LOG.propagate = False
_LOG.addHandler(logging.NullHandler())
if __name__ == "__main__":
    try:
        os.makedirs(os.path.join(DATA, "logs"), exist_ok=True)
        _handler = RotatingFileHandler(os.path.join(DATA, "logs", "service.log"), maxBytes=2*1024*1024, backupCount=3, encoding="utf-8")
        _handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        _LOG.addHandler(_handler)
    except OSError:
        # A diagnostic log failure must not kill a working receiving service.
        pass

def _exception_log(kind, typ, tb):
    # No exception values or local variables: they can contain ERP response secrets.
    _LOG.error("%s: %s\n%s", kind, typ.__name__, "".join(traceback.format_tb(tb)))

_previous_excepthook = sys.excepthook
def _uncaught(typ, value, tb):
    _exception_log("主线程未处理异常", typ, tb)
    _previous_excepthook(typ, value, tb)
sys.excepthook = _uncaught
if hasattr(threading, "excepthook"):
    _previous_thread_hook = threading.excepthook
    def _thread_uncaught(args):
        _exception_log("后台线程未处理异常", args.exc_type, args.exc_traceback)
        _previous_thread_hook(args)
    threading.excepthook = _thread_uncaught
_LOG.info("进程启动 pid=%s；正在初始化本地数据", os.getpid())

sys.path.insert(0, HERE)
from jst import (JstClient, BizError, LoginError, CaptchaError,  # noqa: E402
                 CallbackRejected, PermissionDenied, SessionExpired, JstNetworkError,
                 normalize_po_row, normalize_po_item, match_item, match_item_by_any)
from store import Store, now_str, validate_qty, plan_by_key  # noqa: E402
from catalog import CatalogDB, CatalogSync, scope_key
from login_memory import LoginMemory
from inbound import InboundService, InboundError  # noqa: E402
from unplanned import UnplannedService
from express import ExpressService
import unplanned_hint
from joint_receipt import JointService
from codes import enabled_scan_candidates
from learned_codes import LearnedCodes, take_notices, clean_code as clean_learned_code
from purchase_watch import PurchaseWatch
from inventory import InventoryService
from backup import BackupManager, VERSION
import restore
import exportfiles
from operations import Operations
from reconciliation import is_supervisor
from pda import PdaHost
from download import InstallerHost
from remote_access import RemoteHost
# 导出文件统一放在导出目录（设置 → 数据与备份 里可改），结构：根目录\日期\类别\文件，和录像目录一致。
EXPORTS = exportfiles.ExportDir(DATA, EXPORT_DIR)
from updater import UpdateHost, inbound_busy_reason
import xlsx  # noqa: E402
import edgecookie  # noqa: E402
import cdp  # noqa: E402
import qrview
from report_clipboard import ReportClipboard, MAX_REQUEST_BYTES
from oplog import OpLog, DEVICE_LABELS as OPLOG_DEVICE_LABELS, MODULES as OPLOG_MODULES, OPS as OPLOG_OPS, MIN_RETENTION_DAYS, MAX_RETENTION_DAYS
import oplog_hooks
from statelock import STATE_LOCK, remote, unlocked, keyed
import errors as errreg
import diaglog
import po_rematch
diaglog.configure(DATA)
STARTED_AT = time.time()

# Local packaging diagnostic: temporary certificate only, no DB or ERP requests.
if __name__ == "__main__" and "--self-test" in sys.argv:
    import tempfile
    from types import SimpleNamespace
    with tempfile.TemporaryDirectory(prefix="jst-tls-check-") as d:
        diagnostic = PdaHost(SimpleNamespace(DATA=d))
        diagnostic.certificate("127.0.0.1")
        import qrcode
        qr = qrcode.QRCode(); qr.add_data("packaging-check"); qr.make(fit=True)
        print(json.dumps({"ok": True, "version": VERSION, "tls_certificate": bool(diagnostic.pin), "qr": bool(qr.get_matrix())}))
    sys.exit(0)

# Acquire before backups/databases/workers, not only at HTTP bind time.
_SERVICE_LEASE = None
if __name__ == "__main__":
    from service_runtime import ServiceLease
    _SERVICE_LEASE = ServiceLease(DATA)
    if not _SERVICE_LEASE.owned:
        existing_port = _SERVICE_LEASE.existing_port()
        _LOG.info("检测到同一数据目录服务已运行；复用现有页面 port=%s", existing_port)
        if existing_port and os.environ.get("JST_NO_BROWSER") != "1":
            webbrowser.open("http://127.0.0.1:%d/" % existing_port)
        _SERVICE_LEASE.close()
        sys.exit(0)

# Swap in a staged restore only while we own the data dir and before any DB is opened.
# native_entry.py does the same right after acquiring its own lease.
if __name__ == "__main__":
    _r = restore.apply_pending(DATA)
    if _r:
        _LOG.info("启动时处理待恢复备份：%s", json.dumps(_r, ensure_ascii=False))

REPORT_CLIPBOARD = ReportClipboard(os.path.join(DATA, "report-clipboard"))

PORT = int(os.environ.get("JST_PORT", "8765"))
# 「当前账号无此操作权限」只用于聚水潭明确的权限拒绝（E-JST-1401），见 errors.py。
ID_TYPES = ["po_id", "outer_po_id", "source_o_id", "plat_so_id"]
ID_TYPE_LABELS = {"po_id": "采购单号", "outer_po_id": "外部单号",
                  "source_o_id": "来源单号", "plat_so_id": "线上采购单号"}

# 全局业务锁：只保护本地状态；聚水潭 / ERP 请求、导出文件、备份复制、登录浏览器控制都在锁外
# （with remote() / unlocked()），详见 statelock.py。
state_lock = STATE_LOCK
BACKUPS = BackupManager(DATA, state_lock)
BACKUPS.before_upgrade()
STORE = Store(os.path.join(DATA, "jst.db"))
OPLOG = OpLog(lambda: os.path.join(DATA, "operation_log.db"), lambda: STORE.get_kv("oplog_retention_days", "180"))
# 自动更新：检查 / 下载全部在后台线程；"入库任务生成中"只读检查三个收货库，不取 state_lock。
UPDATER = UpdateHost(DATA, busy=lambda: inbound_busy_reason(
    [os.path.join(DATA, n) for n in ("jst.db", "unplanned.db", "joint_receipts.db")]))
JST = JstClient()
LOGIN_MEMORY = LoginMemory(DATA, STORE)
QR_LOGIN_OPTIONS = {}
INBOUND = InboundService(STORE, JST)
INVENTORY = InventoryService(STORE, JST)
OPERATIONS = Operations(STORE, JST, INVENTORY)
CATALOG = CatalogDB(os.path.join(DATA, "catalog.db"))
LEARNED = LearnedCodes(os.path.join(DATA, "learned_codes.db"))
LAST_HEARTBEAT = 0.0      # 0 = 从未收到过心跳
_started = time.time()

# 短信验证码：下发与校验必须成对，cid 由下发那一步给出，存内存不外传
SMS_STATE = {"cid": "", "mobile": ""}

# 扫码登录：用**独立**的 Edge 配置目录。
# 主 Profile 被常驻 Edge 独占锁住，Cookie 库读不出来；独立目录由本程序起、由本程序关。
# 取会话不走 SQLite：cookie 落盘是异步批提交（约 30s），且会话 cookie 根本不落盘，
# 所以开 --remote-debugging-port 用 CDP 从活着的浏览器里直接拿（cdp.py）。
QR_LOCK = threading.RLock()
QR_PROFILE = os.path.join(DATA, "edge-login")
QR_PROC = None
QR_CDP_PORT = 0
QR_ACTIVE_PROFILE = ""
QR_KIND = "official"
QR_STARTED = 0.0
QR_URL = "https://www.erp321.com/login.aspx"
QR_HOSTS = ("erp321.com", "jushuitan.com")


def note_beat():
    global LAST_HEARTBEAT
    LAST_HEARTBEAT = time.monotonic()


def log(msg):
    _LOG.info(msg)
    try:
        sys.stderr.write("[%s] %s\n" % (datetime.now().strftime("%H:%M:%S"), msg))
        sys.stderr.flush()
    except Exception:
        pass


# ---------------------------------------------------------------- 业务

def _ctx_candidates(pick_owner="", pick_auth=""):
    """货主上下文候选：用户在界面显式选的 → 上次成功的 → 用户配置的 → 通用兜底"""
    out, seen = [], set()

    def add(o, a):
        k = (str(o), str(a))
        if k not in seen and k[0] not in ("", "0"):
            seen.add(k)
            out.append(k)

    if pick_owner:
        add(pick_owner, pick_auth or JST.coid)
    pref_o = STORE.get_kv("ctx_owner")
    pref_a = STORE.get_kv("ctx_auth")
    if pref_o:
        add(pref_o, pref_a or JST.coid)
    for o in re.split(r"[,\s]+", (STORE.get_kv("owner_ids", "") or "").strip()):
        if o:
            add(o, JST.coid)
    add("2147483647", JST.coid)
    add(JST.coid, JST.coid)
    return out


def _remember_ctx(o, a):
    STORE.set_many({"ctx_owner": str(o), "ctx_auth": str(a)})


def _find_purchase_in_scope(no, owner, auth):
    """Read-only exact lookup for an existing receipt. Never rotate its company scope."""
    owner, auth = str(owner or '').strip(), str(auth or '').strip()
    if not JST.uid or not JST.coid:
        raise BizError('采购单查询需要登录，请重新登录聚水潭后再核对', code='E-JST-1102')
    if owner in ('', '0', '2147483647') or auth in ('', '0', '2147483647'):
        raise BizError('当前收货批次缺少具体货主 / 分仓范围，请核对批次，不能自动跨范围关联', code='E-PO-1003')
    errors = []
    for kind in ('po_id', 'outer_po_id'):
        try:
            with remote("search_po"):
                raw, _ = JST.search_po(no, owner, auth, kind)
            if not isinstance(raw, list) or any(not isinstance(r, dict) for r in raw):
                raise BizError('采购列表响应格式异常', code='E-JST-1201')
        except (BizError, OSError, ValueError) as exc:
            errors.append(exc)
            continue
        if len(raw) >= 25:
            raise BizError('采购单查询结果过多，无法确认唯一单据；请使用完整采购单号核对', code='E-PO-1000')
        matches = {}
        for source in raw:
            row = normalize_po_row(source)
            if not row['po_id'] or no not in (row['po_id'], row['outer_po_id']):
                continue
            if ((row['owner_co_id'] and row['owner_co_id'] != owner)
                    or (row['wms_co_id'] and row['wms_co_id'] != auth)):
                raise BizError('采购单返回的货主 / 分仓与当前收货批次范围不一致，未关联', code='E-PO-1003')
            matches[row['po_id']] = row
        if len(matches) > 1:
            raise BizError('该外部单号对应多张采购单，请输入具体采购单号后再核对', code='E-PO-1000')
        if matches:
            return next(iter(matches.values())), dict(owner=owner, auth=auth, id_type=kind)
    if errors:
        first = _most_significant(errors)
        reason = '；'.join(dict.fromkeys(_user_text(e) for e in errors))[:200]
        raise BizError('采购单查询未完成：'+reason+'。未更换原关联。',
                       code=getattr(first, 'error_code', None) or 'E-JST-1999')
    raise BizError('当前批次范围（货主 '+owner+' / 分仓 '+auth+'）未找到精确匹配的采购单。'
                   '支持采购单号或外部单号；请确认补开的采购单已保存，且属于该货主 / 分仓。', code='E-PO-1001')


def find_purchase_order(no, pick_owner="", pick_auth="", prefer="", *, strict_scope=False):
    """按单号查采购单；优先用户所选货主/分仓，再自动轮换其余上下文与单号类型。

    prefer：界面显式选定的单号类型（po_id/outer_po_id/...）。
    传「auto」或不传时自动轮换全部四种类型——即「自动识别」：
    采购单号和外部单号不用人为区分，扫到哪个算哪个，命中后在结果里带回实际命中的类型。
    """
    no = (no or "").strip()
    if not no:
        raise BizError("单号为空", code="E-PO-2008")
    if strict_scope:
        return _find_purchase_in_scope(no, pick_owner, pick_auth)
    preferred = prefer if prefer in ID_TYPES else STORE.get_kv("default_id_type", "auto")
    if preferred not in ID_TYPES:
        preferred = ""
    order = ([preferred] if preferred else []) + [t for t in ID_TYPES if t != preferred]
    failures = []
    searched = False
    for owner, auth in _ctx_candidates(pick_owner, pick_auth):
        for t in order:
            try:
                with remote("search_po"):
                    rows, _ = JST.search_po(no, owner, auth, t)
            except BizError as e:
                failures.append(e)
                continue
            searched = True
            if not rows:
                continue
            rows = [normalize_po_row(r) for r in rows if str(r.get("po_id", "")).strip()]
            if not rows:
                continue
            row = rows[0] if len(rows) == 1 else next(
                (r for r in rows if str(r["po_id"]) == no or r["outer_po_id"] == no), rows[0])
            _remember_ctx(row.get("owner_co_id") or owner, row.get("wms_co_id") or auth)
            return row, {"owner": row.get("owner_co_id") or owner,
                         "auth": row.get("wms_co_id") or auth, "id_type": t}
    log("find_purchase_order miss: %s (%s)" % (no, failures[-1] if failures else None))
    # 以前所有查询失败（断网、超时、登录失效、无权限）都被当成「找不到」，再被前端说成「无权限」。
    # 现在：一次都没查成功，或有网络 / 登录类失败时，如实报出真正原因和它的错误码。
    if failures:
        first = _most_significant(failures)
        if not searched or not isinstance(first, CallbackRejected) or isinstance(first, PermissionDenied):
            raise first
    extra = ("（另有部分货主 / 分仓范围查询失败：%s）" % _user_text(failures[-1])) if failures else ""
    raise BizError("PO_NOT_FOUND", code="E-PO-1001",
                   user_text="未找到采购单 %s。请核对采购单号或外部单号，或在「设置」里补充所属货主ID%s" % (no, extra))


def _user_text(exc):
    if hasattr(exc, "user_message"):
        return exc.user_message()
    return str(exc) or type(exc).__name__


def _most_significant(excs):
    """多次查询失败时，挑最能说明问题的那个：登录失效 > 网络 > 权限 > 其他。"""
    rank = lambda e: (0 if isinstance(e, SessionExpired) else 1 if isinstance(e, JstNetworkError)
                      else 2 if isinstance(e, PermissionDenied) else 3)
    return sorted(excs, key=rank)[0]


def fetch_items(row, ctx):
    with remote("fetch_detail"):
        raw = JST.fetch_detail(row["po_id"], ctx["owner"], ctx["auth"])
    items = [normalize_po_item(r) for r in (raw.get("datas") or [])]
    items = [it for it in items if it["sku_id"] or it["name"]]
    if not items:
        raise BizError("采购单无明细", code="E-PO-1002")
    return items


def refresh_purchase_session(sid):
    """Explicit read-only refresh, using the session's original exact company scope.

    Never activate a session, discard receipts, or substitute another PO on failure.
    Caller holds state_lock; both remote reads run outside it (remote()), and the
    result is applied only if the session's PO / company scope did not change meanwhile.
    Background two-second sync never calls this function.
    """
    s = STORE.get_session(sid)
    if not s or not JST.uid:
        raise BizError("请先登录聚水潭并选择收货单，旧数据未更新", code="E-JST-1102")
    owner, auth = s.get("owner_co_id") or "", s.get("auth_co_id") or ""
    if not owner or not auth:
        raise BizError("旧收货单缺少货主或仓库公司，请在电脑重新查询采购单", code="E-PO-1003")
    ident = (s["po_id"], owner, auth, JST.uid, JST.coid)
    with remote("search_po"):
        raw, _ = JST.search_po(s["po_id"], owner, auth, "po_id")
    exact = [r for r in raw if str(r.get("po_id", "")).strip() == str(s["po_id"])]
    if len(exact) != 1:
        raise BizError("未找到唯一的原采购单，旧数据未更新，请核对采购单状态", code="E-PO-1001")
    row = normalize_po_row(exact[0])
    if ((row.get("owner_co_id") and row["owner_co_id"] != owner)
            or (row.get("wms_co_id") and row["wms_co_id"] != auth)):
        raise BizError("采购单公司上下文不一致，已停止刷新", code="E-PO-1003")
    items = fetch_items(row, {"owner": owner, "auth": auth})
    # Both remote calls completed before changing the local snapshot. Back under the
    # lock: refuse to apply if the session vanished or its scope / login changed.
    cur = STORE.get_session(sid)
    if not cur or (cur["po_id"], cur.get("owner_co_id") or "", cur.get("auth_co_id") or "", JST.uid, JST.coid) != ident:
        raise BizError("刷新期间收货单或登录账号已变化，旧数据未更新，请重试", code="E-REQ-1409")
    with STORE.db:
        STORE.db.execute(
            "UPDATE session SET supplier=?,wh_name=?,status=?,po_date=?,outer_po_id=?,items_json=? WHERE id=?",
            (row["supplier"], row["wh_name"], row["status"], row["po_date"],
             row["outer_po_id"], json.dumps(items, ensure_ascii=False), sid))
        STORE.db.execute("INSERT OR REPLACE INTO kv(k,v) VALUES(?,?)",
            ("po_refreshed_at:" + str(sid), time.strftime("%Y-%m-%d %H:%M:%S")))
    return STORE.get_session(sid)


PARTNERS_TTL = 12 * 3600
# 清单缓存结构版本号。分仓/货主字段解析规则一变，就把它 +1，让所有旧缓存立即失效。
# 否则用户会遇到「代码明明修好了，界面还是老样子」——因为 12 小时内的旧缓存还在供数据
# （分仓名一度全是数字，就是这么"刷不掉"的）。v2：补 wms_co_name 字段。
PARTNERS_CACHE_VER = 2


def _partners_cache_ok(d):
    """缓存是否可用：版本号一致，且分仓/货主里没有「名称=id」的退化数据。"""
    try:
        if not isinstance(d, dict) or d.get("ver") != PARTNERS_CACHE_VER:
            return False
        for key in ("wms", "owners"):
            for x in (d.get(key) or []):
                if str(x.get("name")) == str(x.get("id")):
                    return False        # 有没解析出名称的条目 → 视为坏缓存，重取
        return bool(d.get("wms") or d.get("owners"))
    except Exception:
        return False


# 每次登录/切换账号清缓存时 +1。慢请求在登录前发出、登录后才返回时，
# 用它判断结果已过期，不能把旧账号的货主/分仓清单写回缓存。
PARTNERS_GEN = 0


def invalidate_partners():
    global PARTNERS_GEN
    PARTNERS_GEN += 1
    STORE.set_many({"partners_json": "", "partners_ts": "0"})


def load_partners(refresh=False):
    """货主与分仓清单。接口结果缓存 12 小时；取不到时允许返回空列表，不影响收货主流程。

    注意 refresh=True（用户点了「刷新清单」）时必须**信任本次结果**：
    以前刷新失败会静默回落到旧缓存，导致用户反复点刷新看到的还是那份坏数据
    （分仓名全是数字就是这么"刷不掉"的）。现在刷新场景下成功就用新的，
    失败则带 err 标记返回，让界面明确提示刷新失败，而不是拿旧数据糊弄。
    """
    cached = STORE.get_kv("partners_json", "")
    empty = {"owners": [], "wms": [], "err": True}
    if not JST.uid and not cached:
        return empty                # 未登录不打扰接口，避免白等一个超时
    ts = float(STORE.get_kv("partners_ts", "0") or 0)
    if cached and not refresh and time.time() - ts < PARTNERS_TTL:
        try:
            d = json.loads(cached)
            if _partners_cache_ok(d):
                return d
            log("partners 缓存过期(版本/字段升级)，重新拉取")
        except Exception:
            pass
    gen, ident = PARTNERS_GEN, (JST.uid, JST.coid)
    try:
        with remote("partners"):
            data = {"owners": JST.partners(), "wms": JST.wms_list(), "ts": now_str(),
                    "ver": PARTNERS_CACHE_VER}
        if not data["owners"] and not data["wms"]:
            raise BizError("empty partner list", user_text="聚水潭没有返回货主 / 分仓列表", code="E-JST-1201")
        if gen != PARTNERS_GEN or ident != (JST.uid, JST.coid):
            # 拉取期间登录身份变了：这份清单属于旧账号，既不缓存也不返回
            log("partners 拉取期间账号已切换，丢弃旧结果")
            return {"owners": [], "wms": [], "err": True, "err_msg": "登录账号已切换，请重新读取清单"}
        STORE.set_many({"partners_json": json.dumps(data, ensure_ascii=False),
                        "partners_ts": str(time.time())})
        return data
    except Exception as e:
        log("partners fail: %s" % e)
        if refresh:
            # 用户主动刷新却失败：不要用旧缓存掩盖问题，如实报错并附上原因
            return {"owners": [], "wms": [], "err": True, "err_msg": str(e)[:120]}
        if cached:
            try:
                d = json.loads(cached)
                if _partners_cache_ok(d):
                    return d
            except Exception:
                pass
        return {"owners": [], "wms": [], "err": True, "err_msg": str(e)[:120]}


def partners_for_scope():
    """PDA 收货范围校验用的货主 / 分仓清单。**调用方不得持有 state_lock。**

    只在读写本地缓存时短暂拿 state_lock；缓存缺失需要访问聚水潭时，用登录快照客户端
    （clone_for_catalog，与扫码 / 登录请求不共享 cookie 字典）在锁外拉取，结果回锁内按
    PARTNERS_GEN / 账号校验后再写缓存，避免一次 ERP 超时把电脑端扫码全部卡住。
    失败时与 load_partners 一样回落到同账号的旧缓存；仍没有则返回 err。
    """
    import copy
    with state_lock:
        cached = STORE.get_kv("partners_json", "")
        if not JST.uid:
            return {"owners": [], "wms": [], "err": True, "err_msg": "电脑端未登录"}
        ts = float(STORE.get_kv("partners_ts", "0") or 0)
        if cached and time.time() - ts < PARTNERS_TTL:
            try:
                d = json.loads(cached)
                if _partners_cache_ok(d):
                    return d
            except Exception:
                pass
        gen, ident = PARTNERS_GEN, (JST.uid, JST.coid)
        client = JST.clone_for_catalog() if hasattr(JST, "clone_for_catalog") else copy.copy(JST)
    try:
        data = {"owners": client.partners(), "wms": client.wms_list(), "ts": now_str(),
                "ver": PARTNERS_CACHE_VER}
        if not data["owners"] and not data["wms"]:
            raise BizError("empty partner list", user_text="聚水潭没有返回货主 / 分仓列表", code="E-JST-1201")
    except Exception as e:
        log("partners (PDA) fail: %s" % e)
        with state_lock:
            if gen == PARTNERS_GEN and ident == (JST.uid, JST.coid):
                cached = STORE.get_kv("partners_json", "")
                try:
                    d = json.loads(cached) if cached else None
                    if d and _partners_cache_ok(d):
                        return d
                except Exception:
                    pass
        return {"owners": [], "wms": [], "err": True, "err_msg": str(e)[:120]}
    with state_lock:
        if gen != PARTNERS_GEN or ident != (JST.uid, JST.coid):
            log("partners (PDA) 拉取期间账号已切换，丢弃旧结果")
            return {"owners": [], "wms": [], "err": True, "err_msg": "登录账号已切换，请重新读取清单"}
        STORE.set_many({"partners_json": json.dumps(data, ensure_ascii=False),
                        "partners_ts": str(time.time())})
    return data


def catalog_context(owner="", auth=""):
    company = str(JST.coid or STORE.get_kv("catalog_company", ""))
    return scope_key(company, owner, auth)


def catalog_provider():
    # 只在复制身份和本地配置时短暂拿锁；分页下载、写独立库不占收货请求的锁。
    with state_lock:
        if not JST.uid or not JST.coid or STORE.get_kv("catalog_auto", "1") == "0":
            return None
        client = JST.clone_for_catalog()
        identity = (JST.uid, JST.coid)
        if STORE.get_kv("catalog_company", "") != str(JST.coid):
            STORE.set_kv("catalog_company", str(JST.coid))
        targets = [(str(s.get("owner_co_id") or JST.coid), str(s.get("auth_co_id") or JST.coid),
                    "收货货主 " + str(s.get("owner_co_id") or JST.coid)) for s in STORE.open_sessions()]
        targets.append((STORE.get_kv("pick_owner", "") or str(JST.coid),
                        STORE.get_kv("pick_auth", "") or str(JST.coid), "当前所选货主"))
        for service in (globals().get('UNPLANNED'), globals().get('JOINT')):
            instance = getattr(service, 'instance', None)
            if instance is not None:
                targets += [(str(s.get('owner_co_id') or JST.coid),
                             str(s.get('auth_co_id') or JST.coid), '收货商品库')
                            for s in instance.store.open_sessions()]
                if isinstance(instance, UnplannedService):
                    targets += [(scope['owner'], scope['auth'], '独立扫码商品库')
                                for s in instance.store.open_sessions()
                                for scope in [instance.catalog_scope(s['id'])]]
        targets += [(o, str(JST.coid), "配置货主 " + o) for o in
                    re.split(r"[,，\s]+", STORE.get_kv("owner_ids", "")) if o]
    return client, targets, lambda: (JST.uid, JST.coid) == identity


CATALOG_SYNC = CatalogSync(CATALOG, catalog_provider)


def catalog_scan_match(base, candidates):
    # 共用条码/款式码不得取第一条。仅按已解析出的精确 SKU 回到原采购明细。
    sku_ids = {str(it.get("sku_id") or "").strip().lower() for it in candidates}
    matched = [it for it in base if str(it.get("sku_id") or "").strip().lower() in sku_ids]
    if len(matched) == 1: return {"mode": "one", "item": matched[0], "via": "catalog"}
    if matched: return {"mode": "multi", "items": matched, "via": "catalog"}
    return {"mode": "none"}


def lookup_item_by_code(code, owner="", auth="", all_matches=False):
    """本地资料优先；默认不联网。可在设置中显式打开缺码实时查询。"""
    code = (code or "").strip()
    if not code or STORE.get_kv("sku_lookup", "1") == "0": return None
    scope = catalog_context(owner, auth)
    rows = CATALOG.lookup(scope, code)
    if rows: return rows if all_matches else (rows[0] if len(rows) == 1 else None)
    if scope:
        found, info = CATALOG.point_get(scope, code)
        if found:
            return info if all_matches or not isinstance(info, list) else (info[0] if len(info) == 1 else None)
    # 旧版离线缓存仅在尚无公司身份的本地迁移期沿用；不得跨公司复用旧 code 主键。
    if not scope and not JST.uid:
        hit = STORE.sku_cache_get(code)
        if hit and hit["hit"] and str(hit.get("owner_co_id") or "") in ("", str(owner)):
            return dict(hit, src="legacy-cache")
    if not JST.uid or STORE.get_kv("catalog_online", "0") != "1": return None
    try:
        coid = JST.coid
        with remote("lookup_item"):
            info = JST.lookup_item(code, owner, auth or coid)
    except Exception as e:
        from jst import ItemAmbiguousError
        if isinstance(e, ItemAmbiguousError):
            CATALOG.point_put(scope, code, e.items)
            return e.items if all_matches else None
        log("item lookup fail %s: %s" % (code, e))
        return None
    CATALOG.point_put(scope, code, info)
    return info


def learned_row(scope, code):
    """Active learned mapping as a candidate row; current catalog data (name/enabled) wins over the snapshot."""
    m = LEARNED.active(scope, code)
    if not m:
        return None
    row = json.loads(m["payload"] or "{}")
    sku = m["sku_id"]
    current = [v for v in CATALOG.lookup(scope, sku) if str(v.get("sku_id") or "") == sku]
    if len(current) == 1:
        row.update(current[0])
    row.update(sku_id=sku, src="learned", match_src="learned", match_via="学习匹配", learned_id=m["id"])
    LEARNED.touch(m["id"])
    return row


def learned_resolve(code, owner="", auth="", found=None):
    """未知条码学习兜底。商品资料（found 非空）永远优先：此时只让学习匹配让位，返回 []。

    关闭「商品资料查询」时商品库根本没有被查过，无法保证优先级，因此也不使用学习匹配。"""
    code = str(code or "").strip()
    if not code or STORE.get_kv("sku_lookup", "1") == "0":
        return []
    scope = catalog_context(owner, auth)
    if not scope:
        return []
    if found:
        LEARNED.reconcile(scope, code, found)
        return []
    row = learned_row(scope, code)
    return [row] if row else []


LEARN_KINDS = {"purchase": "有采购单收货", "unplanned": "无采购单收货", "joint": "联合收货", "pda": "PDA"}


def learn_context(kind, sid):
    """(owner, auth, purchase_items) of the receiving session the user is scanning in.

    The scope always comes from the server-side session, never from the client."""
    sid = int(sid or 0)
    if kind in ("purchase", "pda"):
        s = STORE.get_session(sid)
        if not s:
            raise ValueError("找不到当前收货单，请刷新后重试")
        return s.get("owner_co_id", ""), s.get("auth_co_id", ""), json.loads(s.get("items_json") or "[]")
    if kind == "unplanned":
        svc = UNPLANNED
        s, scope = svc.session(sid), svc.catalog_scope(sid)
        same = (scope["owner"], scope["auth"]) == (s.get("owner_co_id", ""), s.get("auth_co_id", ""))
        return scope["owner"], scope["auth"], (json.loads(s.get("items_json") or "[]") if same else [])
    if kind == "joint":
        svc = JOINT.receipt
        svc.session(sid)
        JOINT.group(sid)
        scope = svc.catalog_scope(sid)
        items = []
        for p in JOINT.store.db.execute("SELECT owner,auth,live_json FROM joint_purchase WHERE group_sid=? ORDER BY id", (sid,)):
            if (str(p["owner"]), str(p["auth"])) == (str(scope["owner"]), str(scope["auth"])):
                items += json.loads(p["live_json"] or "[]")
        return scope["owner"], scope["auth"], items
    raise ValueError("不支持的收货模式")


def learn_search(kind, sid, query, limit=50):
    owner, auth, base = learn_context(kind, sid)
    scope = catalog_context(owner, auth)
    q = str(query or "").strip().lower()
    rows, seen = [], set()
    for it in base:
        text = " ".join(str(it.get(k) or "") for k in ("sku_id", "i_id", "sku_code", "name", "spec", "aux_codes")).lower()
        if (not q or q in text) and it.get("sku_id") and it["sku_id"] not in seen:
            seen.add(it["sku_id"])
            rows.append(dict({k: it.get(k, "") for k in ("sku_id", "i_id", "sku_code", "name", "spec", "pic")}, in_po=True))
    for it in CATALOG.search(scope, q, limit) if q else []:
        if it.get("sku_id") and it["sku_id"] not in seen:
            seen.add(it["sku_id"])
            row = {k: it.get(k, "") for k in ("sku_id", "i_id", "sku_code", "name", "spec", "pic")}
            row.update(in_po=False, enabled=codes_enabled(it.get("enabled")))
            rows.append(row)
    ready = bool(scope) and any(r["scope"] == scope for r in CATALOG.status(json.loads(scope)[0]))
    return {"rows": rows[:limit * 2], "owner": owner, "auth": auth, "scoped": bool(scope), "catalog_ready": ready}


def codes_enabled(value):
    from codes import product_enabled
    v = product_enabled(value)
    return None if v is None else bool(v)


def learn_code(kind, sid, code, sku_id, actor=""):
    """Validate everything server-side, then remember code → SKU for this company/owner scope."""
    code = clean_learned_code(code)
    sku_id = str(sku_id or "").strip()
    if not sku_id:
        raise ValueError("请选择商品")
    if STORE.get_kv("sku_lookup", "1") == "0":
        raise ValueError("已关闭「商品资料查询」，无法确认商品资料优先，暂不能学习条码")
    owner, auth, base = learn_context(kind, sid)
    scope = catalog_context(owner, auth)
    if not scope:
        raise ValueError("请先登录聚水潭并选择具体货主 / 仓储公司，才能学习条码")
    # 商品资料优先：此码已能被采购明细 / 商品库 / 实时查询识别时不允许学习。
    direct = match_item(base, code)
    if direct.get("mode") in ("unique", "multi") or CATALOG.lookup(scope, code):
        raise ValueError("此条码已有商品资料，无需学习；请重新扫码")
    found, info = CATALOG.point_get(scope, code)
    if found and info:
        raise ValueError("此条码已有商品资料，无需学习；请重新扫码")
    item = next((dict(it) for it in base if str(it.get("sku_id") or "") == sku_id), None)
    current = [v for v in CATALOG.lookup(scope, sku_id) if str(v.get("sku_id") or "") == sku_id]
    if item is None and len(current) == 1:
        item = dict(current[0])
    elif item is not None and len(current) == 1:
        item["enabled"] = current[0].get("enabled")
        for k in ("name", "sku_code", "spec", "i_id", "pic"):
            if not item.get(k) and current[0].get(k):
                item[k] = current[0][k]
    if item is None:
        raise ValueError("所选商品不在当前采购单或当前货主的商品资料中，请重新搜索选择")
    # 学习匹配不得绕过「扫码忽略禁用商品」。
    scan_enabled_candidates([item], owner, auth)
    return LEARNED.learn(scope, code, item, learned_by=actor, source=LEARN_KINDS.get(kind, kind))


def learned_company():
    return str(JST.coid or STORE.get_kv("catalog_company", "") or "")


def scan_enabled_candidates(rows, owner="", auth=""):
    if STORE.get_kv("scan_ignore_disabled", "1") == "0": return rows
    # Status comes from the current scoped catalog, never from names or purchase presence.
    scope = catalog_context(owner, auth)
    enriched = []
    for it in rows:
        row = dict(it)
        sku = str(row.get("sku_id") or "").strip().lower()
        matches = [v for v in CATALOG.lookup(scope, sku)
                   if str(v.get("sku_id") or "").strip().lower() == sku]
        if len(matches) == 1:
            row["enabled"] = matches[0].get("enabled")
        enriched.append(row)
    return enabled_scan_candidates(enriched, True)


def receipt_candidates(session, code):
    base = json.loads(session.get("items_json") or "[]")
    direct = match_item(base, code)
    hits = direct.get("items", []) if direct["mode"] == "multi" else ([direct["item"]] if direct.get("item") else [])
    catalog = []
    if STORE.get_kv("sku_lookup", "1") != "0":
        catalog = CATALOG.lookup(catalog_context(session.get("owner_co_id", ""), session.get("auth_co_id", "")), code)
        if not catalog and not hits:
            info = lookup_item_by_code(code, session.get("owner_co_id", ""), session.get("auth_co_id", ""), all_matches=True)
            if info: catalog = info if isinstance(info, list) else [info]
    learned = learned_resolve(code, session.get("owner_co_id", ""), session.get("auth_co_id", ""), hits + catalog)
    by_sku = {str(it.get("sku_id") or "").strip().lower(): it for it in base}
    result = {}
    for it in hits + catalog + learned:
        key = str(it.get("sku_id") or "").strip().lower()
        if not key: continue
        purchase = by_sku.get(key)
        row = dict(it, **(purchase or {}))
        row.update(matched=bool(purchase), outside_purchase=not bool(purchase))
        if not purchase: row["poi_id"] = ""
        row.setdefault("match_via", "商品资料" if it in catalog else "采购明细")
        row["_scan_via"] = direct.get("via", "catalog") if it in hits else "catalog"
        if learned and it is learned[0]:
            row.update(match_via="学习匹配", match_src="learned", _scan_via="learned")
        else:
            row.pop("match_src", None)
        result[key] = row
    return scan_enabled_candidates(list(result.values()), session.get("owner_co_id", ""), session.get("auth_co_id", ""))


def receipt_selection(session, body):
    """Re-resolve server-side; never trust candidate metadata supplied by the client."""
    selected = body.get("item") or {}
    code = str(body.get("code") or selected.get("sku_id") or "").strip()
    choices = receipt_candidates(session, code)
    found = [it for it in choices if str(it.get("sku_id")) == str(selected.get("sku_id"))
             and str(it.get("poi_id") or "") == str(selected.get("poi_id") or "")]
    if len(found) != 1: raise ValueError("商品资料或采购明细已变化，请重新扫码选择")
    return found[0]


def record_comparisons(sid):
    from purchase_snapshot import initial_view, live_view
    return {"live_purchase_total": live_view(STORE, sid), "initial_purchase": initial_view(STORE, sid)}


def session_payload(sid):
    s = STORE.get_session(sid)
    if not s:
        return None
    return {
        "id": s["id"], "po_id": s["po_id"], "outer_po_id": s["outer_po_id"],
        "input_no": s["input_no"], "supplier": s["supplier"], "wh_name": s["wh_name"],
        "status": s["status"], "po_date": s["po_date"], "state": s["state"],
        "owner_co_id": s.get("owner_co_id") or "",
        "auth_co_id": s.get("auth_co_id") or "",
        "started_at": s["started_at"], "ended_at": s["ended_at"],
        "paused_at": s.get("paused_at") or "",
        "po_refreshed_at": STORE.get_kv("po_refreshed_at:" + str(sid), ""),
        # Only known IDs recorded for this exact receiving round; never infer ERP confirmation.
        "inbound_io_ids": list(dict.fromkeys(str(j["io_id"]).strip() for j in STORE.inbound_jobs(sid)
                                             if j["status"] != "rejected" and str(j.get("io_id") or "").strip())),
    }


def full_state(sid=0):
    """当前收货上下文。sid 指定时用那张单（挂起单也能被拉出来操作），否则用 active。"""
    s = STORE.get_session(int(sid)) if sid else None
    s = s or STORE.active_session()
    openings = STORE.open_sessions()
    # 除当前展示的那张外，其余未结单都是「挂起中」，前端拿它渲染一键恢复列表
    paused = [{"id": x["id"], "po_id": x["po_id"], "outer_po_id": x["outer_po_id"],
               "supplier": x["supplier"], "paused_at": x.get("paused_at") or "",
               "started_at": x["started_at"], "state": x["state"],
               "batches": len(STORE.batches(x["id"])),
               "progress": STORE.progress(x["id"]),
               "round_progress": STORE.receiving_round(x["id"])["progress"]}
              for x in openings if not s or x["id"] != s["id"]]
    out = {
        "logged": bool(JST.uid),
        "user": {"uid": JST.uid, "coid": JST.coid, "uname": JST.uname, "coname": JST.coname},
        "session": session_payload(s["id"]) if s else None,
        "batches": STORE.batches(s["id"]) if s else [],
        "purchase_balance": STORE.purchase_balance(s["id"]) if s else [],
        "receiving_round": STORE.receiving_round(s["id"]) if s else None,
        "progress": STORE.progress(s["id"]) if s else {"plan": 0, "recv": 0},
        "paused": paused,
        "settings": {
            "default_id_type": STORE.get_kv("default_id_type", "auto"),
            "owner_ids": STORE.get_kv("owner_ids", ""),
            "scan_step": STORE.get_kv("scan_step", "1"),
            "sound": STORE.get_kv("sound", "1"),
            "sku_lookup": STORE.get_kv("sku_lookup", "1"),
            "scan_ignore_disabled": STORE.get_kv("scan_ignore_disabled", "1"),
            "oplog_retention_days": STORE.get_kv("oplog_retention_days", "180"),
            "inbound_validate_purchase": STORE.get_kv("inbound_validate_purchase", "1"),
            "catalog_auto": STORE.get_kv("catalog_auto", "1"),
            "catalog_online": STORE.get_kv("catalog_online", "0"),
            "pick_owner": STORE.get_kv("pick_owner", ""),
            "pick_auth": STORE.get_kv("pick_auth", ""),
        },
        "sku_cache": STORE.sku_cache_count(),
    }
    return out


def _pick_default_batch(sid):
    bs = STORE.batches(sid)
    return bs[-1]["id"] if bs else None


def po_items(sid, bid=0):
    """左栏「采购单明细」：采购单基线 + 每个商品的已收数量。

    排序即采购单原始顺序（基线来自 items_json，本来就按接口返回顺序存）。
    recv 取「全采购单各物流单号合计」（不只看当前子批次），progress 是行内小进度。
    """
    s = STORE.get_session(sid)
    if not s:
        return []
    try:
        base = json.loads(s["items_json"] or "[]")
    except Exception:
        base = []
    # 同一 SKU 在采购单出现多行时，实收按 SKU 合计（与差异表、purchase_balance、
    # 入库预览一致），再按采购单顺序逐行分摊：先填满前面的行，超收记在该 SKU 最后一行。
    # 这样每行 recv 之和 = SKU 实收合计，不会每行都显示总数。
    planned, _ = STORE.sku_comparison(sid, base)
    left = {k: p["recv"] for k, p in planned.items()}
    budget = {k: p["plan"] for k, p in planned.items()}
    last_idx = {}
    for i, it in enumerate(base):
        last_idx["sku:" + str(it.get("sku_id"))] = i
    out = []
    for i, it in enumerate(base):
        key = "sku:" + str(it.get("sku_id"))
        po_qty = float(it.get("qty") or 0)
        if planned[key].get("plan_basis") == "round":
            # 本轮应收按 SKU 计算（同 receiving_round），再按采购单顺序分摊到各行：
            # 每行不超过该行采购数量，余数记在该 SKU 最后一行，各行之和 = SKU 本轮应收。
            plan = budget[key] if last_idx[key] == i else min(max(po_qty, 0.0), budget[key])
            budget[key] -= plan
        else:
            plan = po_qty
        if last_idx[key] == i:
            got = left[key]
        else:
            got = min(max(plan, 0.0), left[key])
        left[key] -= got
        sku = planned[key]
        out.append({
            "idx": i, "poi_id": it.get("poi_id"), "sku_id": it.get("sku_id"),
            "i_id": it.get("i_id"), "sku_code": it.get("sku_code"),
            "aux_codes": it.get("aux_codes"), "name": it.get("name"), "spec": it.get("spec"),
            "plan": plan, "recv": got, "po_qty": po_qty,
            "done": abs(got - plan) < 1e-6,
            "over": got > plan + 1e-6,
            "sku_plan": sku["plan"], "sku_recv": sku["recv"],
            "sku_po_total": sku["po_total"], "plan_basis": sku["plan_basis"],
        })
    return out


def po_order(sid):
    """{poi_id: 在采购单里的序号} —— 给明细表按采购单顺序排序用。"""
    s = STORE.get_session(sid)
    if not s:
        return {}
    try:
        base = json.loads(s["items_json"] or "[]")
    except Exception:
        base = []
    return {str(it.get("poi_id")): i for i, it in enumerate(base) if it.get("poi_id")}


def cur_lines(sid, bid):
    """当前物流单号明细，已按「采购单顺序优先、采购单没有的沉底」排好。

    只返回这个物流单号下实际扫到的商品。以前会把「已在别的物流单号收满」的商品
    作为灰色只读行追加到底部，仓管反馈会和当前单号混在一起，4.1.10 起不再返回；
    各商品收了多少看左侧采购单明细。
    """
    if not bid:
        return []
    return STORE.batch_lines(bid, order=po_order(sid))


def api_state(q=None):
    try:
        sid = int((q or {}).get("sid") or 0)
    except Exception:
        sid = 0
    st = full_state(sid)
    bid = st["batches"][-1]["id"] if st["batches"] else None
    if q and q.get("batch_id"):
        try:
            bid = int(q["batch_id"])
        except Exception:
            pass
    st["current_batch"] = bid
    st["lines"] = cur_lines(st["session"]["id"], bid) if st["session"] else []
    # 左栏采购单明细：供前端渲染「应收 / 已收 / 进度」
    st["items"] = po_items(st["session"]["id"]) if st["session"] else []
    return st


class _UnplannedLazy:
    # Opening the original app must not create an unused second database.
    # All requests are serialized by state_lock, as are regular receipt writes.
    def __init__(self): self.instance = None
    def __getattr__(self, name):
        if self.instance is None:
            self.instance = UnplannedService(os.path.join(DATA, "unplanned.db"), JST, find_purchase_order, lookup_item_by_code, scan_filter=scan_enabled_candidates, learned=learned_resolve)
            self.instance.inbound.cross_guard = lambda store, sid: cross_receipt_guard(store, sid)
        return getattr(self.instance, name)

UNPLANNED = _UnplannedLazy()


class _ExpressLazy:
    # 快递单登记：独立 express.db，按需创建；不关联采购单（ExpressService 屏蔽全部采购接口）。
    def __init__(self): self.instance = None
    def __getattr__(self, name):
        if self.instance is None:
            self.instance = ExpressService(os.path.join(DATA, "express.db"), JST, lookup_item_by_code, scan_filter=scan_enabled_candidates, learned=learned_resolve)
        return getattr(self.instance, name)

EXPRESS = _ExpressLazy()

def unplanned_tracking_hint(session, tracking_no):
    """普通收货扫物流单号时，只读查询「无采购单收货」是否已登记同一单号。

    独立只读连接，不初始化 UNPLANNED、不写库；库不存在直接跳过。
    任何异常只记日志，绝不阻断收货。
    """
    path = os.path.join(DATA, "unplanned.db")
    if not os.path.exists(path):
        return None
    try:
        return unplanned_hint.lookup(path, tracking_no, (session or {}).get("po_id") or "")
    except Exception as e:
        try:
            log("unplanned tracking hint skipped: %s: %s" % (type(e).__name__, str(e)[:200]))
        except Exception:
            pass
        return None


def purchase_sources():
    stores = {'receipt': STORE}
    if getattr(UNPLANNED, 'instance', UNPLANNED) is not None or os.path.exists(os.path.join(DATA,'unplanned.db')):
        stores['unplanned'] = UNPLANNED.store
    return stores

class _WatchLazy:
    def __init__(self): self.instance = None
    def __getattr__(self, name):
        with state_lock:
            if self.instance is None:
                self.instance = PurchaseWatch(os.path.join(DATA,'purchase_watch.db'), JST, purchase_sources, state_lock)
            return getattr(self.instance, name)
WATCH = _WatchLazy()
INBOUND.cross_guard = lambda store, sid: WATCH.cross_guard(store,sid)


class _JointLazy:
    def __init__(self): self.instance=None
    def __getattr__(self,name):
        if self.instance is None:
            self.instance=JointService(os.path.join(DATA,'joint_receipts.db'),JST,find_purchase_order,lookup_item_by_code,scan_filter=scan_enabled_candidates,learned=learned_resolve)
            self.instance.inbound.cross_guard=cross_receipt_guard
        return getattr(self.instance,name)
JOINT=_JointLazy()

def _locked_connections(audit=False):
    """state_lock 保护的共享 SQLite 连接；释放锁前检查无未提交事务，scan_audit 归属也据此计算。"""
    out = [STORE.db]
    for lazy in (UNPLANNED, JOINT):
        inst = lazy.instance
        if inst is not None:
            out.append(inst.store.db)
    if not audit:
        watch = WATCH.instance
        if watch is not None:
            out.append(watch.db)
    return out


STATE_LOCK.register_db(_locked_connections)
STATE_LOCK.register_audit(lambda: _locked_connections(audit=True))


def rematch_other_inbound(po_id, owner, auth):
    """新采购单在其他收货方式（无采购单 / 联合）里有没有入库记录；有则返回那种方式的名字。"""
    # 4.1.8：只拦还没处理完的入库记录；那边已完成的入库是另一批货，换过来不会重复（同物流单号另有核对）
    sql = ("SELECT 1 FROM inbound_job j JOIN session s ON s.id=j.session_id WHERE j.status NOT IN ('rejected','complete','closed_no_order')"
           " AND s.po_id=? AND COALESCE(s.owner_co_id,'')=? AND COALESCE(s.auth_co_id,'')=? LIMIT 1")
    args = (str(po_id), str(owner or ""), str(auth or ""))
    for name, store in purchase_sources().items():
        if store is STORE:
            continue
        if store.db.execute(sql, args).fetchone():
            return {"unplanned": "无采购单收货"}.get(name, name)
    if JOINT.instance is not None or os.path.exists(os.path.join(DATA, 'joint_receipts.db')):
        if JOINT.store.db.execute(sql, args).fetchone():
            return "联合收货"
    return ""


def cross_receipt_guard(store,sid):
    WATCH.cross_guard(store,sid)
    if JOINT.instance is None and not os.path.exists(os.path.join(DATA,'joint_receipts.db')):return
    target=store.get_session(sid)
    from purchase_watch import identity
    for row in JOINT.store.db.execute("SELECT j.*,s.po_id,s.owner_co_id,s.auth_co_id,t.group_sid FROM inbound_job j JOIN session s ON s.id=j.session_id JOIN joint_stage t ON t.sid=s.id WHERE j.status NOT IN ('rejected','closed_no_order')"):
        j=dict(row)
        if store is JOINT.store and j['session_id']==sid:continue
        if identity(j)!=identity(target):continue
        # 4.1.8：联合收货里已完成、物流单号不同的入库不再拦（分批到货可以换收货方式）；
        # 还没处理完的入库记录、或同一物流单号已在联合收货入过库，照旧拦下。
        if j['status']!='complete':
            raise ValueError('[E-INB-2012] 此采购单在联合收货里还有没处理完的入库记录（创建中或待核实），请先处理完再生成，禁止重复开单')
        try:
            nos={str(b.get('tracking_no') or '').strip().upper() for b in (json.loads(j.get('snapshot_json') or '{}').get('batches') or [])}
        except (TypeError,ValueError):
            nos=set()
        mine={str(b['tracking_no'] or '').strip().upper() for b in store.batches(sid)}
        same=sorted((mine&nos)-{''})
        if same:
            raise ValueError('[E-INB-1001] 物流单号 %s 已在联合收货生成过入库单，同一批货不能再入库一次'%'、'.join(same))
INBOUND.cross_guard=cross_receipt_guard

def scan_step():
    """设置里的「每次累加数量」：必须是正整数；历史上存了非法值（小数/负数）时按 1 处理。"""
    try:
        return validate_qty(STORE.get_kv("scan_step", "1") or "1")
    except ValueError:
        return 1


CLIENT_OP_RE = re.compile(r"^[A-Za-z0-9_-]{8,80}$")


def client_op(b, path, fields):
    """(op, previous) for an optional client_op_id; (None, None) when absent.

    One id per physical scan / confirmation, reused by the client on retry. The
    digest covers the business fields so a reused id with different content is
    refused instead of silently replayed."""
    op_id = b.get("client_op_id")
    if op_id in (None, ""):
        return None, None
    if not isinstance(op_id, str) or not CLIENT_OP_RE.match(op_id):
        raise ValueError("操作编号格式无效")
    digest = hashlib.sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False, default=str)
                            .encode("utf-8")).hexdigest()
    op = {"id": op_id, "path": path, "digest": digest}
    return op, STORE.client_op_get(op_id)


def _rollback_open_transaction(path=""):
    """Roll back anything a request left uncommitted on the shared STORE connection.

    Every successful store write commits itself (``with self.db:``), so an open
    transaction at the end of a request means a write failed part-way (for example
    a trigger RAISE(ABORT) after an earlier statement). Discard it."""
    try:
        if STORE.db.in_transaction:
            STORE.db.rollback()
            log("%s: 已回滚未提交的本地写入" % path)
    except Exception as e:
        log("%s: rollback failed: %s" % (path, e))


# ---------------------------------------------------------------- HTTP

def restore_pending():
    return os.path.isdir(os.path.join(DATA, restore.PENDING))


_active_writes = 0
_staging_restore = False


@contextlib.contextmanager
def restore_write_block(path):
    """Keep admission closed across lock releases during a restore or a write."""
    global _active_writes, _staging_restore
    staging = path == "/api/restore/stage"
    if _staging_restore or (path != "/api/restore/cancel" and restore_pending()):
        yield "已选择恢复备份，重启应用前不能修改数据。如需继续使用，请先取消恢复。"
        return
    if staging and _active_writes:
        yield "仍有操作正在保存，请稍后重新准备恢复。"
        return
    _active_writes += 1
    _staging_restore = staging
    try:
        yield ""
    finally:
        _active_writes -= 1
        if staging:
            _staging_restore = False


def restore_source(q):
    """id = listed backup identifier (legacy folder names accepted); path = explicit source."""
    bid, path = str(q.get("id") or "").strip(), str(q.get("path") or "").strip()
    if bid:
        return BACKUPS.resolve(bid)
    if path:
        if not os.path.exists(path):
            raise ValueError("找不到备份文件：%s" % path)
        return path
    raise ValueError("请选择要恢复的备份")


def _restore_busy_rows(db, sql):
    try:
        return db.execute(sql).fetchone()[0]
    except sqlite3.Error:
        return 0


def restore_blockers():
    out = []
    dbs = [("收货", STORE.db, False)]
    for label, lazy, fname in (("无采购单", UNPLANNED, "unplanned.db"), ("联合收货", JOINT, "joint_receipts.db")):
        if lazy.instance is not None:
            dbs.append((label, lazy.instance.store.db, False))
        elif os.path.isfile(os.path.join(DATA, fname)):
            from pathlib import Path
            uri = Path(DATA, fname).resolve().as_uri() + "?mode=ro"
            dbs.append((label, sqlite3.connect(uri, uri=True, timeout=5), True))
    for label, db, own in dbs:
        try:
            if _restore_busy_rows(db, "SELECT COUNT(*) FROM inbound_job WHERE status NOT IN ('complete','rejected','closed_no_order')"):
                out.append("%s有未完成的入库" % label)
        finally:
            if own:
                db.close()
    if _restore_busy_rows(STORE.db, "SELECT COUNT(*) FROM inventory_op WHERE status IN ('sending','unknown')"):
        out.append("有正在提交或结果未知的盘点")
    if _restore_busy_rows(STORE.db, "SELECT COUNT(*) FROM pda_request WHERE status IN ('sending','unknown')"):
        out.append("有正在提交或结果未知的PDA请求")
    if getattr(LAN, "server", None):
        out.append("PDA服务正在运行，请先停止PDA服务")
    return out


class DesktopHTTPServer(ThreadingHTTPServer):
    # Windows may reject bursts above the stdlib's five pending connections.
    # WebView loads many assets while the native recorder polls this same port;
    # HTTP/1.0 intentionally closes responses to keep safe shutdown bounded.
    request_queue_size = 128


def _extra_sources():
    """记录查询里除采购单收货外的三个来源：(代码, 录像来源, 服务, 库文件)。库还没建过的来源跳过。"""
    out=[]
    for code,source,svc,db in (('unplanned','无采购单',UNPLANNED,'unplanned.db'),('express','快递单',EXPRESS,'express.db'),
                               ('joint','联合',JOINT,'joint_receipts.db')):
        if getattr(svc,'instance',svc) is not None or os.path.exists(os.path.join(DATA,db)):out.append((code,source,svc))
    return out


def _matched_trackings(svc, source, text):
    """本次关键字命中的物流单号（按会话分组），列在记录查询的结果里，便于确认搜到的就是这个单号"""
    import tracking_search
    found={}
    for h in tracking_search.hits(svc.store.db, source, text, 200):
        found.setdefault(h['sid'],[]).append(h)
    return found


def registration_stores():
    yield 'receipt', '普通收货', STORE
    for code, source, svc in _extra_sources():
        if code in ('unplanned', 'express'):
            yield code, tracking_search_label(source), svc.store


def ordinary_history(text, kind):
    matches = {}
    if kind != 'tracking':
        for row in STORE.find_sessions(text):
            matches[row['id']] = row
    if kind != 'purchase':
        for batch in STORE.find_batches(text):
            sid = batch['session_id']
            if sid not in matches:
                matches[sid] = STORE.get_session(sid)
    return [dict(source='receipt', id=r['id'], label=r['input_no'], description='采购单 ' + str(r['po_id']),
                 started_at=r['started_at'], state=r['state']) for r in matches.values()]


def extra_history(text, kind='all', exclude=None):
    """记录查询：无采购单收货、快递单登记、联合收货的历史。

    每个来源单独查：一个来源出错（例如联合收货要先登录聚水潭）只在 errors 里说明，
    不影响其他来源的结果，快递单登记的单号不会因此搜不到。
    """
    text=str(text or '').strip();rows=[];errors=[]
    for code,source,svc in _extra_sources():
        if code == exclude:
            continue
        try:
            hits=_matched_trackings(svc,source,text) if text else {}
            for r in (svc.history(text) if kind == 'all' else svc.history(text, kind)):
                matched=hits.get(r['id'],[])
                parts=[]
                if code=='unplanned':parts.append('无采购单登记 · '+str(r.get('po_id') or '未补采购单'))
                elif code=='express':parts.append('快递单登记 · '+str(r.get('tracking_count') or 0)+' 个物流单')
                else:parts.append('联合收货 · 母单 '+str(r.get('mother') or '—')+' · '+','.join(str(x) for x in (r.get('po_ids') or []) if x))
                if code!='joint' and r.get('note'):parts.append('备注 '+str(r['note']))
                rows.append(dict(source=code,id=r['id'],label=r['input_no'],description=' · '.join(parts),
                                 state=r.get('state') or '',started_at=r.get('started_at') or '',
                                 trackings=[dict(tracking_no=h['tracking_no'],first_scan_at=h.get('first_scan_at') or '',
                                                 total=float(h.get('total') or 0)) for h in matched[:20]]))
        except Exception as e:
            errors.append(tracking_search_label(source)+'：'+str(e))
    return dict(rows=rows,errors=errors)


def tracking_search_label(source):
    import tracking_search
    return tracking_search.SOURCE_LABELS.get(source,source)



def diag_environment():
    """诊断包里的版本与环境（不含账号、密码、Cookie）。"""
    try:
        from app_version import VERSION as _ver
    except Exception:
        _ver = ""
    sizes = {}
    for name in restore.DB_NAMES:
        p = os.path.join(DATA, name)
        if os.path.isfile(p):
            sizes[name] = os.path.getsize(p)
    return {
        "app_version": _ver,
        "data_dir": DATA,
        "export_dir": EXPORTS.root(),
        "portable": os.environ.get("JST_PORTABLE", "") or None,
        "db_sizes": sizes,
        "pid": os.getpid(),
        "uptime_s": int(time.time() - STARTED_AT),
    }


def diag_info():
    files = []
    for p in diaglog.files():
        try:
            st = os.stat(p)
            files.append({"name": os.path.basename(p), "size": st.st_size,
                          "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))})
        except OSError:
            continue
    return {"log_dir": diaglog.log_dir(), "export_dir": EXPORTS.root(), "files": files,
            "max_bytes": diaglog.MAX_BYTES, "backups": diaglog.BACKUPS, "environment": diag_environment()}

# ---------- 本机接口令牌 ----------
# 桌面程序启动本机服务时设 JST_LOCAL_AUTH=1：所有 /api/ 和 /files/ 都要带桌面程序分配的令牌，
# 本机其他程序（包括同一台电脑上的其他 Windows 账户）不带令牌直接请求端口会被拒绝。
# 桌面程序自己的请求带 X-Native-Token；WebView2 里的页面带 HttpOnly Cookie（由桌面程序写入，值由令牌派生）。
# 单独运行本机服务（开发、测试）时不设这个变量，不要求令牌。PDA 走自己的配对令牌，不经过这里。
LOCAL_AUTH_COOKIE = "jst_local"


def local_auth_required():
    return os.environ.get("JST_LOCAL_AUTH") == "1"


def web_session_value(token):
    return hashlib.sha256(("jst-web-session:" + token).encode("utf-8")).hexdigest()


def same_secret(given, expected):
    return bool(given) and bool(expected) and hmac.compare_digest(str(given).encode("utf-8"), str(expected).encode("utf-8"))


def mark_draft_qty(row, items):
    """新开一轮前读聚水潭里这张采购单还没确认的入库草稿，按商品写进 draft_qty（基线里据此扣应收）。

    分批到货时上一批的草稿还没确认，ERP 已入库数不含它；不扣的话第二批会被当成「没收够」继续收。
    读不到时标 draft_unknown，本轮页面提示应收可能偏多，不拦收货。"""
    try:
        api = INBOUND.context({"owner_co_id": row.get("owner_co_id"), "auth_co_id": row.get("auth_co_id")})
        drafts = api.draft_qty(row["po_id"])
    except Exception as e:
        log("draft qty fail po=%s: %s" % (row.get("po_id"), e))
        for it in items:
            it["draft_unknown"] = True
        return
    for it in items:
        q = drafts.pop(str(it.get("sku_id") or ""), None)   # 同一商品多行时只扣在第一行
        if q:
            it["draft_qty"] = str(q)


def remote_access_tunnels():
    import tunnels
    return tunnels


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "jst-scan/1.0"

    def log_message(self, fmt, *args):
        pass

    # ---------- helpers ----------
    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # Native HTTP/1.0 closes after each response. Announce it explicitly:
        # .NET concurrent requests can otherwise reuse a closing socket (WinError 10053).
        if self.close_connection and not any(k.lower() == "connection" for k in (extra or {})):
            self.send_header("Connection", "close")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def _send_file(self, code, path, ctype="application/octet-stream", extra=None, remove=False):
        """Send a known-size file in bounded chunks, optionally deleting it afterwards."""
        try:
            size = os.path.getsize(path)
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-store")
            if self.close_connection and not any(k.lower() == "connection" for k in (extra or {})):
                self.send_header("Connection", "close")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                with open(path, "rb") as source:
                    while True:
                        chunk = source.read(64 * 1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
        finally:
            if remove:
                try:
                    os.unlink(path)
                except OSError:
                    pass

    def _json(self, obj, code=200):
        self._oplog_resp = obj
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _op_device(self):
        return {"kind": "desktop", "name": "电脑"}

    @contextlib.contextmanager
    def _reply_after_unlock(self):
        """Buffer the response while the handler runs; send it only when the block exits.

        Wrap it *around* ``with state_lock`` so the bytes leave only after the handler, the
        operation-log after-hook, the rollback and the lock release are all done. A client
        holding the reply can then rely on this request no longer touching the shared
        STORE.db connection (sqlite3 connections used from two threads at once deadlock:
        the Windows CI hang in concurrency_fixes_test).
        """
        if isinstance(self.wfile, io.BytesIO):      # nested: the outer block sends
            yield
            return
        real, buf = self.wfile, io.BytesIO()
        self.wfile = buf
        try:
            yield
        finally:
            self.wfile = real
            data = buf.getvalue()
            if data:
                try:
                    real.write(data)
                except OSError:
                    self.close_connection = True    # client went away; nothing to report to

    def _run_logged(self, path, fn):
        """Run a POST handler with operation-log hooks; oplog failures never affect the request."""
        self._oplog_resp = None
        ctx = None
        STATE_LOCK.begin_request()
        try:
            ctx = oplog_hooks.before(sys.modules[__name__], self, path, self._body())
        except Exception as e:  # noqa: BLE001
            try: OPLOG._note_failure(e)
            except Exception: pass
        try:
            return fn()
        finally:
            try:
                oplog_hooks.after(sys.modules[__name__], self, path, self._body(), self._oplog_resp, ctx)
            except Exception as e:  # noqa: BLE001
                try: OPLOG._note_failure(e)
                except Exception: pass

    def _ok(self, **kw):
        d = {"ok": True}
        d.update(kw)
        notices = take_notices()
        if notices:
            d["learned_notice"] = "\n".join(notices)
        self._json(d)

    def _fail(self, msg, hint="", code=200, error_code=None, **extra):
        """所有报错的唯一出口：带错误码、日志编号，并写诊断日志。

        错误码来源：显式 error_code → 正在处理的异常（BizError 子类等自带的码）→ 消息里已有的码
        → 所在功能的默认码。msg 统一成「[E-XXX-NNNN] 原因」，旧页面直接显示 msg 也能看到错误码。
        """
        exc = errreg.current_exception()
        path = urllib.parse.urlparse(getattr(self, "path", "") or "").path
        if error_code in errreg.REGISTRY:
            ecode = error_code
        elif code == 404 and exc is None and not errreg.strip_code(str(msg or ""))[0]:
            ecode = "E-REQ-1404"
        else:
            ecode = errreg.classify(exc, msg, path)
        _, bare = errreg.strip_code(str(msg or ""))
        if exc is not None:
            raw = str(exc)
            if hasattr(exc, "user_message") and raw and raw in bare:
                bare = bare.replace(raw, exc.user_message())
            elif ecode == "E-APP-9001" and bare in (raw, repr(exc), ""):
                bare = "程序内部错误（%s）" % type(exc).__name__
            elif ecode == "E-DATA-1001" and bare == raw:
                bare = "本机数据库出错：%s" % raw
        if not bare.strip():
            bare = errreg.title(ecode)
        rid = getattr(self, "_rid", "") or diaglog.request_id() or diaglog.new_request_id()
        d = {"ok": False, "msg": errreg.format_msg(ecode, bare), "hint": hint,
             "error_code": ecode, "error_title": errreg.title(ecode), "request_id": rid}
        d.update(extra)
        notices = take_notices()
        if notices:
            d["learned_notice"] = "\n".join(notices)
        try:
            unexpected = exc is not None and not isinstance(exc, (ValueError, BizError, LoginError))
            diaglog.write("ERROR" if unexpected or ecode.startswith(("E-APP", "E-DATA-1001")) else "WARN",
                          path, bare, code=ecode, page=self._diag_page(), exc=exc,
                          with_trace=ecode == "E-APP-9001", status=code, rid=rid, **self._diag_ids())
        except Exception:
            pass
        self._json(d, code)

    def _diag_page(self):
        try:
            ref = self.headers.get("Referer") or ""
            return urllib.parse.urlparse(ref).path if ref else ""
        except Exception:
            return ""

    def _diag_ids(self):
        """日志里带上采购单号 / 物流单号 / 批次，方便按单号查日志。只取这些字段，不记整个请求体。"""
        out = {}
        try:
            b = getattr(self, "_desktop_body", None)
            if not isinstance(b, dict):
                b = {}
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            pick = lambda *keys: next((str(src.get(k) if src is b else (src.get(k) or [""])[0])
                                       for k in keys for src in (b, q) if (src.get(k) if src is b else src.get(k))), "")
            out["sid"] = pick("sid", "session_id")
            out["batch_id"] = pick("batch_id", "bid")
            out["po"] = pick("po_id", "po", "no", "new_no")
            out["outer_po"] = pick("outer_po_id")
            out["tracking"] = pick("tracking_no", "tracking")
        except Exception:
            pass
        return {k: v[:80] for k, v in out.items() if v}

    def _body(self):
        if hasattr(self, "_desktop_body"):
            return self._desktop_body
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _static(self, path):
        if path in ("", "/", "/index.html"):
            path = "/index.html"
        safe = os.path.normpath(path.lstrip("/"))
        if safe.startswith("..") or os.path.isabs(safe):
            return self._send(404, b"not found")
        p = os.path.join(WEB, safe)
        if not os.path.isfile(p):
            self._send(404, b"not found")
            return
        ctype = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".woff2": "font/woff2",
                 ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon"}.get(os.path.splitext(p)[1], "application/octet-stream")
        with open(p, "rb") as f:
            self._send(200, f.read(), ctype)

    def _actor(self):
        return "电脑端 / ERP:" + str(JST.coid) + ":" + str(JST.uid)

    def _desktop_guard(self):
        """Loopback-only authority; reject DNS rebinding and cross-site requests."""
        port = self.server.server_address[1]
        hosts = {"127.0.0.1:%d" % port, "localhost:%d" % port, "[::1]:%d" % port}
        valid = self.headers.get("Host", "").lower() in hosts
        origin = self.headers.get("Origin")
        if origin:
            valid = valid and origin.lower() in {"http://" + h for h in hosts}
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            valid = False
        if valid and not self._local_token_ok():
            self._drain_body()
            self.close_connection = True
            self._fail("本机接口需要桌面程序授权，请从收货小助手桌面程序里操作", code=401, error_code="E-REQ-1401")
            return False
        if valid:
            return True
        try:
            size = int(self.headers.get("Content-Length") or 0)
            if 0 < size <= 1024 * 1024:
                self.connection.settimeout(2)
                self.rfile.read(size)
        except (ValueError, OSError):
            pass
        self.close_connection = True
        self._fail("禁止非本机地址或跨站请求", code=403, error_code="E-REQ-1403")
        return False

    def _drain_body(self):
        try:
            size = int(self.headers.get("Content-Length") or 0)
            if 0 < size <= 1024 * 1024:
                self.connection.settimeout(2)
                self.rfile.read(size)
        except (ValueError, OSError):
            pass

    def _local_token_ok(self):
        if not local_auth_required():
            return True
        path = urllib.parse.urlparse(self.path).path
        if not (path.startswith("/api/") or path.startswith("/files/")):
            return True  # 页面、脚本、样式是公开的静态文件，不含数据
        token = os.environ.get("JST_NATIVE_TOKEN", "")
        if not token:
            return False
        if same_secret(self.headers.get("X-Native-Token"), token):
            return True
        try:
            jar = http.cookies.SimpleCookie(self.headers.get("Cookie") or "")
        except http.cookies.CookieError:
            return False
        c = jar.get(LOCAL_AUTH_COOKIE)
        return bool(c) and same_secret(c.value, web_session_value(token))

    def _clipboard_guard(self):
        # Never write this computer's clipboard on behalf of a LAN/PDA client.
        try:
            valid = ipaddress.ip_address(self.client_address[0]).is_loopback
            valid = valid and ipaddress.ip_address(self.server.server_address[0]).is_loopback
        except ValueError:
            valid = False
        if not valid:
            self.close_connection = True
            self._fail('图文剪贴板仅供本机电脑端使用', code=403)
        return valid

    def _copy_report_clipboard(self):
        if not self._clipboard_guard(): return
        self.close_connection = True  # malformed/oversize requests never leak into keep-alive
        if self.headers.get('Transfer-Encoding') or self.headers.get_content_type() != 'application/json':
            return self._fail('复制请求必须是JSON', code=400)
        try:
            size = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            return self._fail('复制请求长度无效', code=400)
        if not 0 < size <= MAX_REQUEST_BYTES:
            return self._fail('复制内容为空或超过12MB，请仅复制差异', code=413)
        try:
            self.connection.settimeout(10)
            raw = self.rfile.read(size)
            if len(raw) != size:
                return self._fail('复制请求不完整', code=400)
            payload = json.loads(raw.decode('utf-8'))
            result = REPORT_CLIPBOARD.copy(payload)
            return self._ok(**result)
        except PermissionError as e:
            return self._fail(str(e), code=403)
        except (ValueError, UnicodeError) as e:
            return self._fail(str(e), code=400)
        except Exception:
            return self._fail('图文未完整复制，请确认剪贴板未被占用后重试', code=503)

    def _update_post(self, path):
        """自动更新接口：不取 state_lock；联网工作只在 UpdateHost 的后台线程里进行。"""
        try:
            if hasattr(self, "_desktop_body"):
                del self._desktop_body
            body = self._desktop_body = self._body()
            body = body if isinstance(body, dict) else {}
            if path == "/api/update/settings":
                return self._ok(**UPDATER.update_settings(body))
            if path == "/api/update/check":
                UPDATER.check_async(force=True)
                return self._ok(**UPDATER.status())
            if path == "/api/update/download":
                ch = body.get("channel")
                return self._ok(**UPDATER.start_download(ch if isinstance(ch, str) and ch else None))
            if path == "/api/update/cancel":
                return self._ok(**UPDATER.cancel_download())
            if path == "/api/update/prepare":
                info = UPDATER.prepare_install(recording=body.get("recording") is True)
                return self._ok(install=info, **UPDATER.status())
            return self._fail("接口不存在", code=404)
        except ValueError as e:
            return self._fail(str(e))
        except Exception as e:
            log("%s crash: %s" % (path, e))
            return self._fail("更新操作失败：%s" % (str(e)[:160] or e.__class__.__name__))

    # ---------- GET ----------
    # These GETs never touch STORE / JST and must stay responsive while a long POST
    # holds state_lock (heartbeat feeds the watchdog). Every other /api/* GET runs
    # under state_lock so it cannot interleave with a locked POST on the shared
    # SQLite connection or the shared JstClient session.
    LOCK_FREE_GETS = frozenset(("/api/heartbeat", "/api/pda/download/status", "/api/backup/status",
                                "/api/report/clipboard/status", "/api/remote/status",
                                "/api/update/status", "/api/diag/info", "/api/diag/logs",
                                "/api/errors/codes", "/api/export-dir", "/api/export-dir/target",
                                "/api/oplog/export"))

    def do_GET(self):
        self._rid = diaglog.new_request_id()
        if not self._desktop_guard(): return
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/api/") and path not in self.LOCK_FREE_GETS:
            with self._reply_after_unlock(), state_lock:
                return self._do_get_safe(path)
        return self._do_get_safe(path)

    def _do_get_safe(self, path):
        try:
            return self._do_get()
        except Exception as e:  # noqa: BLE001
            log("GET %s crash: %s" % (path, e))
            if not path.startswith("/api/"):
                raise
            try:
                return self._fail(str(e), code=500)
            except Exception:
                return None

    def _do_get(self):
        global LAST_HEARTBEAT
        u = urllib.parse.urlparse(self.path)
        path, qs = u.path, urllib.parse.parse_qs(u.query)
        q = {k: v[0] for k, v in qs.items()}

        if path.startswith('/api/restore/'):
            return self._restore_get(path, q)

        if path.startswith('/api/purchase-watch/'):
            try:
                with state_lock:
                    if path == '/api/purchase-watch/list': return self._ok(**WATCH.listing())
                    if path == '/api/purchase-watch/options':
                        service = WATCH.inbound(int(q['id']),q['source'],int(q['sid']))
                        w=WATCH.get(int(q['id']))
                        if not any(g['source']==q['source'] and g['sid']==int(q['sid']) for g in WATCH.capture(w)['groups']): raise ValueError('收货来源不匹配')
                        return self._ok(warehouses=service.context(service.store.get_session(int(q['sid']))).warehouses())
                    return self._fail('接口不存在',code=404)
            except Exception as e: return self._fail(str(e))

        if path in ('/api/receipts/extra-history', '/api/receipts/search'):
            try:
                with state_lock:
                    text = q.get('q', '').strip()
                    if path.endswith('/search'):
                        if not text:
                            return self._ok(rows=[], errors=[])
                        kind = q.get('kind', 'all')
                        result = extra_history(text, kind, q.get('exclude'))
                        if q.get('exclude') != 'receipt':
                            try:
                                result['rows'] = ordinary_history(text, kind) + result['rows']
                            except Exception as exc:
                                result['errors'].append('普通收货：' + str(exc))
                        return self._ok(**result)
                    kind = q.get("kind", "all")
                    if kind not in ("all", "purchase", "tracking"):
                        return self._fail("请选择有效的查询类型")
                    return self._ok(**extra_history(text, kind))
            except Exception as e:return self._fail(str(e))
        if path.startswith('/api/joint/'):
            try:
                with state_lock:
                    sid=int(q.get('sid') or 0)
                    if path=='/api/joint/history':return self._ok(rows=JOINT.history(q.get('q',''),q.get('kind','all')))
                    if path=='/api/joint/state':return self._ok(**JOINT.state(sid))
                    if path=='/api/joint/options':
                        JOINT.group(sid)
                        return self._ok(warehouses=JOINT.inbound.context(JOINT.store.get_session(sid)).warehouses())
                    if path=='/api/joint/export':return self._send(200,JOINT.export(sid),'text/csv; charset=utf-8',{'Content-Disposition':'attachment; filename=joint-receipt.csv'})
                    return self._fail('接口不存在',code=404)
            except Exception as e:return self._fail(str(e))

        if path.startswith('/api/express/'):
            try:
                with state_lock:
                    sid = int(q.get('sid') or 0)
                    if path == '/api/express/history': return self._ok(rows=EXPRESS.history(q.get('q',''),q.get('kind','all')))
                    if path == '/api/express/state': return self._ok(**EXPRESS.state(sid))
                    if path == '/api/express/export': return self._send(200, EXPRESS.export(sid), 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', {'Content-Disposition':"attachment; filename=express-receipt.xlsx; filename*=UTF-8''"+urllib.parse.quote(EXPRESS.export_name(sid))})
                    return self._fail('接口不存在', code=404)
            except Exception as e:
                return self._fail(str(e))

        if path.startswith('/api/unplanned/'):
            try:
                with state_lock:
                    sid = int(q.get('sid') or 0)
                    if path == '/api/unplanned/history': return self._ok(rows=UNPLANNED.history(q.get('q',''),q.get('kind','all')))
                    if path == '/api/unplanned/state': return self._ok(**UNPLANNED.state(sid))
                    if path == '/api/unplanned/options': return self._ok(warehouses=UNPLANNED.inbound.context(UNPLANNED.session(sid)).warehouses())
                    if path == '/api/unplanned/export': return self._send(200, UNPLANNED.export(sid), 'text/csv; charset=utf-8', {'Content-Disposition':'attachment; filename=unplanned-receipt.csv'})
                    return self._fail('接口不存在', code=404)
            except Exception as e:
                return self._fail(str(e))

        if path == "/api/pda/download/status":
            return self._ok(**DOWNLOAD.status())

        if path == "/api/backup/status":
            try:
                return self._ok(**BACKUPS.status())  # Shared drives must not hold the business lock.
            except Exception as e:
                return self._fail(str(e))

        if path in ("/api/pda/status", "/api/operations", "/api/operations/export", "/api/operations/detail"):
            try:
                with state_lock:
                    if path == "/api/pda/status": return self._ok(**LAN.status())
                    review = not getattr(self, "_pda_request", False)
                    if path == "/api/operations/detail":
                        return self._ok(record=OPERATIONS.detail(q.get("kind"), q.get("ref"), review=review),
                                        can_reconcile=review and is_supervisor(JST))
                    if path == "/api/operations/export":
                        return self._send(200, OPERATIONS.export(), "text/csv; charset=utf-8", {"Content-Disposition": "attachment; filename=operations.csv"})
                    return self._ok(rows=OPERATIONS.rows(review=review), can_reconcile=review and is_supervisor(JST))
            except Exception as e:
                return self._fail(str(e))

        if path in ("/api/oplog/list", "/api/oplog/meta", "/api/oplog/export"):
            # operation_log.db is a separate database guarded by OpLog.lock.
            try:
                if path == "/api/oplog/meta":
                    return self._ok(devices=OPLOG.devices(), modules=OPLOG_MODULES, ops=OPLOG_OPS,
                                    device_kinds=OPLOG_DEVICE_LABELS, retention_days=OPLOG.retention_days(),
                                    min_retention_days=MIN_RETENTION_DAYS, max_retention_days=MAX_RETENTION_DAYS)
                if path == "/api/oplog/export":
                    fn = "operation-log-%s.csv" % datetime.now().strftime("%Y%m%d-%H%M%S")
                    result = OPLOG.export_csv_file(q)
                    return self._send_file(200, result["path"], "text/csv; charset=utf-8",
                                           {"Content-Disposition": "attachment; filename=%s" % fn,
                                            "X-OpLog-Matched": str(result["total"]),
                                            "X-OpLog-Exported": str(result["exported"])}, remove=True)
                return self._ok(**OPLOG.query(q, q.get("limit") or 500, q.get("offset") or 0))
            except Exception as e:
                return self._fail(str(e))

        if path == "/api/remote/status":
            return self._ok(**REMOTE.status())
        if path == "/api/update/status":
            return self._ok(**UPDATER.status())
        if path == "/api/heartbeat":
            note_beat()
            return self._ok(ts=time.time())
        if path == "/api/errors/codes":
            return self._ok(codes=errreg.registry_json())
        if path == "/api/export-dir":
            return self._ok(**EXPORTS.status())

        if path == "/api/export-dir/target":
            # 桌面程序把网页里的下载（联合收货、操作记录等 CSV）存进导出目录：根目录\日期\类别\文件
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = (q.get("name") or [""])[0]
            try:
                target = EXPORTS.target(name)
            except exportfiles.ExportDirError as e:
                return self._fail(str(e), error_code=e.error_code)
            return self._ok(path=target, folder=os.path.dirname(target), category=exportfiles.category_of(name))

        if path == "/api/diag/info":
            return self._ok(**diag_info())
        if path == "/api/diag/logs":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            one = lambda k, d="": (q.get(k) or [d])[0].strip()
            try:
                limit = int(one("limit", "200") or 200)
            except ValueError:
                limit = 200
            return self._ok(entries=diaglog.tail(limit, code=one("code"), rid=one("rid"),
                                                 level=one("level"), text=one("q")))

        if path == "/api/report/clipboard/status":
            if not self._clipboard_guard(): return
            return self._ok(**REPORT_CLIPBOARD.status())

        if path == "/api/state":
            return self._json(api_state(q))

        if path == "/api/inbound/options":
            try:
                with state_lock:
                    s = STORE.get_session(int(q.get("sid") or 0))
                    if not s:
                        return self._fail("找不到收货批次")
                    api = INBOUND.context(s)
                    partners = load_partners()
                    owner, auth = api.context["owner_co_id"], api.context["authorize_co_id"]
                    name = lambda key, value: next((str(r.get("name")) for r in partners.get(key, []) if str(r.get("id")) == str(value)), str(value))
                    return self._ok(owner=owner, auth=auth, owner_name=name("owners", owner), auth_name=name("wms", auth),
                                    warehouses=api.warehouses())
            except Exception as e:
                return self._fail(str(e))

        if path.startswith("/api/inventory/"):
            try:
                with state_lock:
                    if not JST.uid:
                        return self._fail("请先登录聚水潭")
                    if path == "/api/inventory/partners":
                        p = load_partners(refresh=True)
                        if p.get("err"):
                            return self._fail("货主／仓库公司读取失败，请检查网络和权限后重试")
                        clean = lambda rows: [r for r in rows if str(r.get("id", "")).isdigit() and str(r["id"]) not in ("0", "2147483647")]
                        owners, wms = clean(p.get("owners", [])), clean(p.get("wms", []))
                        for rows in (owners, wms):
                            if str(JST.coid).isdigit() and not any(str(r["id"]) == str(JST.coid) for r in rows):
                                rows.append({"id": str(JST.coid), "name": JST.coname or "当前公司"})
                        return self._ok(owners=owners, wms=wms, identity=str(JST.coid) + ":" + str(JST.uid))
                    if path == "/api/inventory/config":
                        return self._ok(**INVENTORY.config(q.get("owner"), q.get("auth")))
                    if path == "/api/inventory/lookup":
                        return self._ok(rows=INVENTORY.lookup(q.get("owner"), q.get("auth"), q.get("wh_id"), q.get("code"), q.get("code_type", "sku"), q.get("location", "all")))
                    if path == "/api/inventory/history":
                        return self._ok(rows=INVENTORY.history())
            except Exception as e:
                return self._fail(str(e))

        if path == "/api/inbound/preview":
            try:
                with state_lock:
                    return self._ok(**INBOUND.preview(int(q.get("sid") or 0), q.get("wh_id"), mode=q.get("mode"),
                                                      allocation=q.get("allocation") == "1"))
            except Exception as e:
                return self._fail(str(e))

        if path == "/api/diff":
            try:
                sid = int(q.get("sid") or 0)
                if not sid:
                    s = STORE.active_session()
                    if not s:
                        return self._fail("当前没有进行中的收货批次，请先查询采购单", error_code="E-PO-1000")
                    sid = s["id"]
                return self._ok(session=session_payload(sid), rows=STORE.diff_report(sid),
                                receiving_round=STORE.receiving_round(sid))
            except Exception as e:
                log("diff fail: %s" % e)
                return self._fail("差异报告读取失败：%s" % e)

        if path == "/api/query/po":
            try:
                no = (q.get("no") or "").strip()
                if not no:
                    return self._fail("请输入采购单号")
                ss = STORE.find_sessions(no)
                if not ss:
                    return self._ok(found=False, hint="本地无该采购单的收货记录")
                out = []
                for s in ss:
                    with state_lock:
                        if q.get("refresh") == "1":
                            with state_lock:
                                refresh_purchase_session(s["id"])
                        # 两段式：groups = 按物流单号分组的明细；diff = 汇总后的与采购单差异
                        out.append({"session": session_payload(s["id"]),
                                    "purchase_balance": STORE.purchase_balance(s["id"]),
                                    "receiving_round": STORE.receiving_round(s["id"]),
                                    "batches": STORE.batches(s["id"]),
                                    "groups": STORE.batches_with_lines(s["id"], order=po_order(s["id"])),
                                    "summary": STORE.received_summary(s["id"]),
                                    "po_summary": STORE.po_received_summary(s["id"]),
                                    **record_comparisons(s["id"]),
                                    "diff": STORE.diff_report(s["id"]),
                                    "progress": STORE.progress(s["id"])})
                return self._ok(found=True, records=out)
            except Exception as e:
                log("query po fail: %s" % e)
                return self._fail("按采购单查询收货记录失败：%s" % e)

        if path == "/api/query/tracking":
            try:
                no = (q.get("no") or "").strip()
                if not no:
                    return self._fail("请输入物流单号")
                bs = STORE.find_batches(no)
                for b in bs:
                    b["lines"] = STORE.batch_lines(b["id"])
                return self._ok(found=bool(bs), batches=bs)
            except Exception as e:
                log("query tracking fail: %s" % e)
                return self._fail("按物流单号查询收货记录失败：%s" % e)

        if path == "/api/export":
            return self._export(q)

        if path.startswith("/files/"):
            p = EXPORTS.resolve(urllib.parse.unquote(path[len("/files/"):]))
            if not p:
                return self._send(404, b"not found")
            name = os.path.basename(p)
            with open(p, "rb") as f:
                data = f.read()
            fn = urllib.parse.quote(name)
            return self._send(200, data,
                              "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                              if name.endswith(".xlsx") else "text/csv; charset=utf-8",
                              {"Content-Disposition": "attachment; filename*=UTF-8''%s" % fn})

        if path == "/api/recents":
            rows = STORE.recent_sessions(30)
            out = []
            for r in rows:
                p = session_payload(r["id"])
                p["batches"] = len(STORE.batches(r["id"]))
                p["progress"] = STORE.progress(r["id"])
                p["round_progress"] = STORE.receiving_round(r["id"])["progress"]
                out.append(p)
            errors = []
            for source, label, svc in _extra_sources():
                if source == 'joint':
                    continue
                try:
                    for row in svc.store.recent_sessions(30):
                        out.append(dict(source=source, id=row['id'], label=row['input_no'],
                                        description=tracking_search_label(label), state=row['state'],
                                        started_at=row['started_at']))
                except Exception as exc:
                    errors.append(tracking_search_label(label) + '：' + str(exc))
            out.sort(key=lambda row: (row['started_at'] or '', row['id']), reverse=True)
            out.sort(key=lambda row: (row['state'] == 'closed', row['state'] == 'paused'))
            return self._ok(rows=out[:30], errors=errors)

        if path == "/api/session/detail":
            """点进一张收货单：两段式数据（分物流单号明细 + 汇总差异）"""
            try:
                sid = int(q.get("sid") or 0)
            except Exception:
                sid = 0
            if not sid:
                return self._fail("参数不完整")
            s = STORE.get_session(sid)
            if not s:
                return self._fail("找不到该收货单")
            with state_lock:
                if q.get("refresh") == "1":
                    try:
                        with state_lock:
                            refresh_purchase_session(sid)
                    except Exception:
                        return self._fail("采购单实时刷新失败，未使用旧数据冒充最新结果；请检查登录、网络和原公司权限后重试")
                return self._ok(session=session_payload(sid),
                                purchase_balance=STORE.purchase_balance(sid),
                                receiving_round=STORE.receiving_round(sid),
                                groups=STORE.batches_with_lines(sid, order=po_order(sid)),
                                summary=STORE.received_summary(sid),
                                po_summary=STORE.po_received_summary(sid),
                                **record_comparisons(sid),
                                diff=STORE.diff_report(sid),
                                progress=STORE.progress(sid),
                                items=po_items(sid))

        if path == "/api/batch/lines":
            """按子批次取明细（不限是否收货中，供历史记录查看）"""
            try:
                bid = int(q.get("batch_id") or 0)
            except Exception:
                bid = 0
            if not bid:
                return self._fail("参数不完整")
            return self._ok(lines=STORE.batch_lines(bid))

        if path == "/api/partners":
            data = load_partners(refresh=q.get("refresh") == "1")
            data["pick_owner"] = STORE.get_kv("pick_owner", "")
            data["pick_auth"] = STORE.get_kv("pick_auth", "")
            return self._ok(**data)

        if path == "/api/item/pic":
            """按商品编码/条码取商品主图 URL（多候选弹窗用）。
            结果随商品资料缓存落库（7 天）；接口失败一律静默返回空图，不影响选择。"""
            code = (q.get("code") or "").strip()
            if not code:
                return self._ok(pic="")
            try:
                info = lookup_item_by_code(code, (q.get("owner") or "").strip(), (q.get("auth") or "").strip())
                if info and info.get("pic"):
                    return self._ok(pic=info["pic"])
            except Exception as e:
                log("item pic fail %s: %s" % (code, e))
            return self._ok(pic="")

        if path == "/api/accounts":
            """常用登录账号（只记账号名，不存密码），登录页快速选择用"""
            return self._ok(rows=STORE.list_accounts(), preferences=LOGIN_MEMORY.preferences())

        if path == "/api/debug/wms-raw":
            # 现场取证：把分仓/货主接口的**原始返回**原样吐出来，用于排查"分仓显示数字"。
            # 这是个只读诊断入口，不写任何缓存，出问题让用户直接开这个页面看。
            out = {"uid": JST.uid, "coid": JST.coid}
            with remote("debug-wms-raw"):
                try:
                    out["wms_raw"] = JST.wms_raw()
                except Exception as e:
                    out["wms_err"] = "%s: %s" % (type(e).__name__, str(e)[:200])
                try:
                    out["owners_raw"] = JST.owners_raw()
                except Exception as e:
                    out["owners_err"] = "%s: %s" % (type(e).__name__, str(e)[:200])
                out["wms_parsed"] = JST.wms_list()
                out["owners_parsed"] = JST.partners()
            return self._ok(**out)

        if path in ("/api/learned/search", "/api/learned/list", "/api/learned/export"):
            try:
                with state_lock:
                    if path == "/api/learned/search":
                        return self._ok(**learn_search(q.get("kind", "purchase"), q.get("sid"), q.get("q", "")))
                    company = learned_company()
                    if path == "/api/learned/export":
                        return self._send(200, LEARNED.export_csv(company), "text/csv; charset=utf-8",
                                          {"Content-Disposition": "attachment; filename=learned-codes.csv"})
                    return self._ok(rows=LEARNED.rows(company, q.get("q", "")), company=company,
                                    logged=bool(JST.uid))
            except Exception as e:
                return self._fail(str(e))

        if path == "/api/catalog/status":
            with state_lock:
                company = str(JST.coid or STORE.get_kv("catalog_company", ""))
                enabled = STORE.get_kv("catalog_auto", "1") != "0"
            return self._ok(sync=CATALOG_SYNC.status(), rows=CATALOG.status(company) if company else [],
                            logged=bool(JST.uid), enabled=enabled, interval_hours=6)

        if path == "/api/settings":
            return self._json(full_state()["settings"])

        if path == "/api/captcha":
            # 代理官方图形验证码。id 必须是登录账号，且 ValidCode.aspx 种下的
            # 会话 cookie 要由 JST 客户端带着去验 —— 不能让浏览器直接请求。
            acc = (q.get("account") or "").strip()
            if not acc:
                return self._send(400, b"missing account")
            try:
                with remote("captcha"):
                    raw, ctype = JST.validcode_image(acc)
            except LoginError as e:
                log("captcha fail: %s" % e)
                return self._send(502, str(e).encode("utf-8"), "text/plain; charset=utf-8")
            except Exception as e:
                log("captcha crash: %s" % e)
                return self._send(502, b"captcha unavailable")
            return self._send(200, raw, ctype)

        if path == "/api/qr/poll":
            # 扫码期间前端每 2 秒问一次；登录成功则自动采纳会话并关掉扫码窗口
            try:
                return self._json(qr_poll())
            except LoginError as e:
                return self._ok(logged=False, pending=str(e))
            except Exception as e:
                log("qr poll crash: %s" % e)
                return self._ok(logged=False)

        return self._static(path)

    def _export(self, q):
        mode = q.get("mode", "range")
        fmt = q.get("format", "csv")
        if mode in ("po", "tracking") and not str(q.get("value") or "").strip():
            return self._fail("请填写采购单号或登记批次号" if mode == "po" else "请填写物流单号")
        try:
            rows = []
            for _, label, store in registration_stores():
                rows.extend(store.export_rows(mode, q.get("value", ""), q.get("start", ""), q.get("end", ""), label))
        except Exception as e:
            log("export fail: %s" % e)
            return self._fail("导出数据读取失败：%s" % e, error_code="E-DATA-1006")
        if not rows:
            return self._fail("所选范围内没有可导出的收货记录", hint="请确认筛选条件")

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        tag = {"po": "采购单%s" % q.get("value", ""), "tracking": "物流单%s" % q.get("value", ""),
               "range": "%s至%s" % (q.get("start", ""), q.get("end", ""))}.get(mode, "全部")
        base = "收货明细_%s_%s" % (tag, stamp)
        cols = ["采购单号", "对应物流单号", "扫描时间", "商品编码", "商品名称", "数量", "登记来源", "登记批次号"]
        # 数据已在锁内取完；写导出文件是本地慢 I/O，放到锁外。
        with unlocked("export-file"):
            try:
                with EXPORTS.output(base + (".xlsx" if fmt == "xlsx" else ".csv"), "收货明细") as (path, temporary):
                    if fmt == "xlsx":
                        # 物流单号、商品编码按文字写，Excel 打开不变科学计数
                        xlsx.write_xlsx(temporary, "收货明细", cols, rows, text_cols=[0, 1, 3, 7])
                    else:
                        with open(temporary, "w", encoding="utf-8-sig", newline="") as f:
                            w = csv.writer(f)
                            w.writerow(cols)
                            for r in rows:
                                w.writerow(exportfiles.csv_row(r))
            except exportfiles.ExportDirError as e:
                return self._fail(str(e), error_code=e.error_code)
            except OSError as e:
                return self._fail("写入导出文件失败：%s" % (e.strerror or e), error_code="E-DATA-1006",
                                  hint="请检查导出目录是否可写，或在「设置 → 数据与备份」里换一个导出目录")
        name = os.path.basename(path)
        return self._ok(name=name, rows=len(rows), url=EXPORTS.relative_url(path),
                        path=path, folder=os.path.dirname(path), preview={"cols": cols, "rows": rows[:5]})

    # ---------- POST ----------
    def do_POST(self):
        self._rid = diaglog.new_request_id()
        path = urllib.parse.urlparse(self.path).path
        if not self._desktop_guard(): return
        if path == "/api/report/clipboard":
            return self._copy_report_clipboard()
        if path.startswith("/api/update/"):
            return self._update_post(path)
        with self._reply_after_unlock():
            return self._do_post_locked(path)

    def _do_post_locked(self, path):
        try:
            # Consume once even for no-argument routes; keep-alive must not treat
            # an unread JSON body as the next HTTP request.
            if hasattr(self, "_desktop_body"):
                del self._desktop_body
            self._desktop_body = self._body()
            fn = getattr(self, "_post_" + path.strip("/").replace("/", "_").replace("-", "_"), self._nf)
            with state_lock, restore_write_block(path) as blocked:
                if blocked:
                    return self._fail(blocked, code=409)
                try:
                    if path in ("/api/login", "/api/login/restore", "/api/sms/login", "/api/qr/finish", "/api/logout"):
                        LAN.invalidate()
                    return self._run_logged(path, fn)
                finally:
                    # A handler that failed (or caught its own error) must never leave a
                    # half-written transaction on the shared connection for the next
                    # request's commit() to publish.
                    _rollback_open_transaction(path)
        except Exception as e:
            log("%s crash: %s" % (path, e))
            try:
                # 以前这里一律显示「当前账号无此操作权限」。现在按异常类型给出真实原因和错误码。
                return self._fail(str(e))
            except Exception:
                return None

    def _nf(self):
        path = urllib.parse.urlparse(getattr(self, "path", "") or "").path
        if path.startswith("/api/"):
            return self._fail("接口不存在：%s" % path, code=404, error_code="E-REQ-1404")
        self._send(404, b"not found")

    def _post_api_purchase_watch_action(self):
        try:
            b=self._body(); action=b.get('action')
            if action=='register':
                if b.get('source')=='unplanned': UNPLANNED.store
                w=WATCH.register(b.get('source'),int(b.get('sid') or 0))
                threading.Thread(target=WATCH.poll,daemon=True).start()
                return self._ok(record=w)
            if action=='poll':
                threading.Thread(target=WATCH.poll,daemon=True).start()
                return self._ok(msg='已安排后台只读核对')
            if action=='delete':
                return self._ok(**WATCH.delete(int(b['id']),b.get('confirmed')))
            if action=='archive':
                return self._ok(record=WATCH.archive(int(b['id']),b.get('note',''),b.get('confirmed')))
            if action in ('transition','auto'):
                return self._ok(record=WATCH.transition(int(b['id']),b.get('state','pending'),b.get('note',''),action=='auto'))
            service=WATCH.inbound(int(b['id']),b['source'],int(b['sid']))
            service.cross_guard=cross_receipt_guard
            if action=='preview':
                if not b.get('wh_id'): raise ValueError('请选择入库仓库')
                return self._ok(**service.preview(int(b['sid']),str(b['wh_id'])))
            if action=='create':
                if b.get('confirmed') is not True or b.get('keep_differences') is not True or not b.get('wh_id'):raise ValueError('请预览并单次明确确认保留差异按实收生成待入库单')
                job=service.create(int(b['sid']),str(b.get('fingerprint') or ''),str(b['wh_id']))
                return self._ok(job={k:v for k,v in job.items() if k!='snapshot_json'})
            if action=='resume':
                w=WATCH.get(int(b['id']))
                if not any(g['source']==b['source'] and g['sid']==int(b['sid']) for g in WATCH.capture(w)['groups']):raise ValueError('收货来源不匹配')
                job=service.store.get_inbound(int(b['job_id']))
                if b.get('confirmed') is not True or not job or job['session_id']!=int(b['sid']):raise ValueError('请确认继续此批次的原单')
                job=service.resume(job['id'],str(b.get('io_id') or ''))
                return self._ok(job={k:v for k,v in job.items() if k!='snapshot_json'})
            raise ValueError('操作不存在')
        except Exception as e:return self._fail(str(e))

    def _post_api_joint_action(self):
        try:
            b=self._body();action=b.get('action');sid=int(b.get('sid') or 0)
            if action in ('preview','create','resume'):
                JOINT.group(sid);stage=JOINT.stage(int(b.get('stage_sid') or 0))
                if stage['group_sid']!=sid or stage['cancelled']:raise ValueError('分配不属于当前批次或已取消')
                if action=='preview':
                    if not b.get('wh_id'):raise ValueError('请选择仓库')
                    return self._ok(**JOINT.inbound.preview(stage['sid'],str(b['wh_id'])))
                if b.get('confirmed') is not True:raise ValueError('请明确确认按已分配数量生成 / 继续待入库单，不自动确认库存')
                if action=='create':
                    if not b.get('wh_id'):raise ValueError('请选择仓库')
                    job=JOINT.inbound.create(stage['sid'],str(b.get('fingerprint') or ''),str(b['wh_id']),mode=stage['mode'])
                else:
                    job=JOINT.store.get_inbound(int(b.get('job_id') or 0))
                    if not job or job['session_id']!=stage['sid']:raise ValueError('入库记录不属于当前分配')
                    job=JOINT.inbound.resume(job['id'],str(b.get('io_id') or ''))
                return self._ok(job={k:v for k,v in job.items() if k!='snapshot_json'})
            return self._ok(**JOINT.mutate(action,b))
        except Exception as e:return self._fail(str(e))

    def _post_api_learned_learn(self):
        try:
            b = self._body()
            row = learn_code(str(b.get("kind") or "purchase"), b.get("sid"), b.get("code"), b.get("sku_id"),
                             actor=self._actor())
            return self._ok(learned=row, msg="已记住：条码 %s → %s %s（商品资料查不到此码时才使用，标记「学习匹配」）"
                            % (row["code"], row["sku_id"], row["name"]))
        except Exception as e:
            return self._fail(str(e))

    def _post_api_learned_delete(self):
        try:
            b = self._body()
            n = LEARNED.delete(learned_company(), b.get("ids") or [])
            return self._ok(deleted=n, msg="已删除 %d 条学习条码" % n)
        except Exception as e:
            return self._fail(str(e))

    def _post_api_express_action(self):
        try:
            b = self._body()
            action = b.get('action')
            if action == 'new':
                b.setdefault('owner_co_id', STORE.get_kv('pick_owner', '') or str(JST.coid))
                b.setdefault('auth_co_id', STORE.get_kv('pick_auth', '') or str(JST.coid))
            result = EXPRESS.mutate(action, b)
            if action in ('new', 'context'):
                CATALOG_SYNC.event.set()
            if action == 'resolve' and not result.get('candidates'):
                result['hint'] = '当前货主 / 分仓商品库未匹配到此编码。请核对货主、分仓和条码；在设置中同步该货主商品库，或明确开启缺码实时查询。未登记任何数量。'
            return self._ok(**result)
        except Exception as e:
            return self._fail(str(e))

    def _post_api_unplanned_action(self):
        try:
            b = self._body()
            action = b.get('action')
            sid = int(b.get('sid') or 0)
            if action == 'new':
                b.setdefault('owner_co_id', STORE.get_kv('pick_owner', '') or str(JST.coid))
                b.setdefault('auth_co_id', STORE.get_kv('pick_auth', '') or str(JST.coid))
            if action == 'preview':
                if not b.get('wh_id'): raise ValueError('请选择入库仓库')
                return self._ok(**UNPLANNED.inbound.preview(sid,str(b['wh_id'])))
            if action == 'create':
                if b.get('confirmed') is not True or not b.get('wh_id'): raise ValueError('请先预览、选择仓库并确认')
                job = UNPLANNED.inbound.create(sid,str(b.get('fingerprint') or ''),str(b['wh_id']))
                return self._ok(job={k:v for k,v in job.items() if k!='snapshot_json'})
            if action == 'resume':
                if b.get('confirmed') is not True: raise ValueError('请确认继续原单')
                job = UNPLANNED.store.get_inbound(int(b.get('job_id') or 0))
                if not job or job['session_id'] != sid: raise ValueError('入库记录不属于此批次')
                result = UNPLANNED.inbound.resume(job['id'],str(b.get('io_id') or '').strip())
                return self._ok(job={k:v for k,v in result.items() if k!='snapshot_json'})
            result = UNPLANNED.mutate(action,b)
            if action in ('new', 'context'):
                CATALOG_SYNC.event.set()
            if action == 'resolve' and not result.get('candidates'):
                result['hint'] = '当前货主 / 分仓商品库未匹配到此编码。请核对货主、分仓和条码；在设置中同步该货主商品库，或明确开启缺码实时查询。未登记任何数量。'
            return self._ok(**result)
        except Exception as e:
            return self._fail(str(e))

    def _post_api_inbound_allocation(self):
        b = self._body()
        try:
            if not str(b.get("wh_id") or "").strip():
                raise ValueError("请先选择入库仓库并重新预览")
            draft = INBOUND.save_allocation(int(b.get("sid") or 0), str(b.get("fingerprint") or ""),
                b.get("allocations"), str(b["wh_id"]), mode=b.get("mode"),
                expected_draft=b.get("expected_draft", ""))
            return self._ok(draft=draft, msg="本地分配草稿已保存并回读核对，尚未写入 ERP。")
        except Exception as e:
            return self._fail(str(e))

    def _inbound_reconcile(self, closing=False):
        from inbound_reconcile import InboundReconciliation, permitted
        # Host / Origin / native-token 校验已由桌面入口执行；还必须校验真实连接双方地址。
        try:
            local = (ipaddress.ip_address(self.client_address[0]).is_loopback and
                     ipaddress.ip_address(self.server.server_address[0]).is_loopback)
        except ValueError:
            local = False
        if not local:
            return self._fail('人工结案仅限本机电脑端操作', code=403)
        if not permitted(JST):
            return self._fail('当前ERP身份没有人工结案权限，请由主机管理员授权', code=403)
        try:
            b = self._body()
            source = b.get('source')
            sid, job_id = int(b.get('sid') or 0), int(b.get('job_id') or 0)
            if source == 'receipt':
                service = INBOUND
            elif source == 'unplanned':
                service = UNPLANNED.inbound
            elif source == 'joint':
                stage = JOINT.stage(sid)
                if stage['cancelled']:
                    raise InboundError('分配已取消，不能结案')
                JOINT.group(stage['group_sid'])
                service = JOINT.inbound
            else:
                raise InboundError('请选择明确的入库记录来源')
            reconcile = InboundReconciliation(service, source)
            if not closing:
                return self._ok(**reconcile.preview(sid, job_id))
            job = reconcile.close(sid, job_id, b)
            return self._ok(job={k: v for k, v in job.items() if k != 'snapshot_json'},
                            msg='已登记ERP查无原单并结案；未创建或重发入库单。请重新预览并明确确认下一次生成。')
        except Exception as e:
            return self._fail(str(e))

    def _post_api_inbound_reconcile_preview(self):
        return self._inbound_reconcile()

    def _post_api_inbound_reconcile_close(self):
        return self._inbound_reconcile(closing=True)

    def _post_api_inbound_create(self):
        b = self._body()
        if b.get("confirmed") is not True:
            return self._fail("请先预览并明确确认生成待入库单")
        if not str(b.get("wh_id") or "").strip():
            return self._fail("请先选择入库仓库并重新预览")
        try:
            job = INBOUND.create(int(b.get("sid") or 0), str(b.get("fingerprint") or ""), str(b["wh_id"]), mode=b.get("mode"))
            return self._ok(job={k: v for k, v in job.items() if k != "snapshot_json"},
                            msg="；".join(["已按实收生成待入库单 %s（未自动确认入库）" % job["io_id"]] + list(job.get("notes") or [])))
        except Exception as e:
            return self._fail(str(e))

    def _post_api_inbound_resume(self):
        b = self._body()
        if b.get("confirmed") is not True:
            return self._fail("请先确认继续原入库单")
        try:
            job = INBOUND.resume(int(b.get("job_id") or 0), str(b.get("io_id") or "").strip())
            return self._ok(job={k: v for k, v in job.items() if k != "snapshot_json"},
                            msg="；".join(["入库单 %s 已完成实收数量核对（未自动确认入库）" % job["io_id"]] + list(job.get("notes") or [])))
        except Exception as e:
            return self._fail(str(e))

    def _post_api_inventory_preview(self):
        try:
            b = dict(self._body())
            b["actor"] = self._actor()
            return self._ok(job=INVENTORY.preview(b))
        except Exception as e:
            return self._fail(str(e))

    def _post_api_inventory_submit(self):
        b = self._body()
        if b.get("confirmed") is not True:
            return self._fail("请先预览并明确确认库存修改")
        try:
            return self._ok(job=INVENTORY.submit(str(b.get("token") or "")))
        except Exception as e:
            return self._fail(str(e))

    def _post_api_inventory_verify(self):
        try:
            return self._ok(job=INVENTORY.verify(str(self._body().get("token") or "")))
        except Exception as e:
            return self._fail(str(e))

    # ---------- restore ----------
    def _restore_get(self, path, q):
        try:
            if path == "/api/restore/list":
                with state_lock.released("backup-list"):
                    rows = BACKUPS.list_backups()
                return self._ok(backups=rows, pending=restore_pending(),
                                blockers=restore_blockers())
            if path == "/api/restore/preview":
                with state_lock.released("backup-preview"):
                    src = restore_source(q)
                    inspected = restore.preview_source(src, DATA)
                return self._ok(verify=inspected["verify"], preview=inspected["preview"],
                                blockers=restore_blockers())
            if path == "/api/restore/result":
                rp = os.path.join(DATA, restore.RESULT)
                if not os.path.isfile(rp):
                    return self._ok(result=None)
                with open(rp, encoding="utf-8") as f:
                    res = json.load(f)
                os.remove(rp)  # one-time banner
                return self._ok(result=res)
            return self._fail("接口不存在", code=404)
        except Exception as e:
            return self._fail(str(e))

    def _post_api_restore_stage(self):
        b = self._body()
        if os.environ.get("JST_NATIVE_PORT"):
            token = os.environ.get("JST_NATIVE_TOKEN", "")
            if not same_secret(self.headers.get("X-Native-Token"), token):
                return self._fail("恢复备份只能在本机应用内操作", code=403)
        if b.get("confirm") != "恢复":
            return self._fail("请输入“恢复”确认后再恢复备份", code=400)
        if b.get("recording") is True:
            return self._fail("正在录像，请先停止录像再恢复备份", code=409)
        blockers = restore_blockers()
        if blockers:
            return self._fail("当前不能恢复：" + "；".join(blockers), code=409)
        try:
            src = restore_source(b)
        except Exception as e:
            return self._fail(str(e), code=400)
        # Preview is advisory. Recheck the selected source immediately before
        # creating the pre-restore backup, and stage() verifies it once more
        # after extraction so a changed ZIP cannot bypass the gate.
        inspected = restore.preview_source(src, DATA)
        checked = inspected["verify"]
        if not checked["ok"]:
            return self._fail("备份校验失败，未恢复：" + "；".join(checked["errors"]))
        check_errors = inspected["preview"]["inbound_check_errors"]
        if check_errors:
            return self._fail("入库记录未能完整核对，未恢复：" + "；".join(check_errors))
        try:
            pre = BACKUPS.create("pre-restore")
        except Exception as e:
            return self._fail("恢复前自动备份失败，已取消恢复：" + str(e))
        try:
            manifest = restore.stage(src, DATA)
        except Exception as e:
            return self._fail("备份校验失败，未恢复：" + str(e))
        log("已选择恢复备份 %s；已完成恢复前自动备份" % src)
        return self._ok(pending=True, pre_restore=pre, pre_restore_label=restore.REASON_LABELS["pre-restore"],
                        manifest=manifest, msg="已准备恢复，请重启应用完成恢复")

    def _post_api_restore_cancel(self):
        self._body()
        import shutil
        for name in (restore.PENDING, restore.PENDING_TMP):
            p = os.path.join(DATA, name)
            if os.path.isdir(p):
                shutil.rmtree(p)
        return self._ok(pending=False, msg="已取消恢复")

    def _post_api_backup_create(self):
        self._body()
        try:
            manifest = BACKUPS.create("manual")
            with state_lock.released("backup-status"):
                status = BACKUPS.status()
            return self._ok(backup=manifest, **status)
        except Exception as e:
            return self._fail("备份失败：" + str(e))

    def _post_api_backup_settings(self):
        try:
            return self._ok(**BACKUPS.update_settings(self._body()),
                            note="备份设置已保存；清理仅在下一份自动备份成功并校验后执行。旧目录中的备份仍保留。")
        except (ValueError, OSError) as e:
            return self._fail("备份设置未保存：" + str(e), code=400)

    def _post_api_pda_download_start(self):
        b = self._body()
        if b.get("confirmed") is not True:
            return self._fail("请确认仅向可信局域网开放安装包下载10分钟")
        try:
            return self._ok(**DOWNLOAD.start(str(b.get("host") or ""), b.get("port", 8767)))
        except (ValueError, OSError) as e:
            return self._fail(str(e))

    def _post_api_pda_download_stop(self):
        DOWNLOAD.stop()
        return self._ok(**DOWNLOAD.status())

    def _post_api_pda_start(self):
        b = self._body()
        try:
            if b.get("confirmed") is not True: return self._fail("请确认仅向可信局域网启用PDA服务")
            return self._ok(**LAN.start(str(b.get("host") or ""), b.get("port", 8766)))
        except Exception as e:
            return self._fail(str(e))

    def _post_api_pda_stop(self):
        self._body()
        LAN.stop()
        return self._ok(**LAN.status())

    def _post_api_pda_pairing(self):
        self._body()
        try:
            return self._ok(**LAN.pairing())
        except Exception as e:
            return self._fail(str(e))

    def _post_api_pda_revoke(self):
        LAN.revoke(str(self._body().get("id") or ""))
        return self._ok(**LAN.status())

    def _post_api_remote_config(self):
        try:
            return self._ok(msg="远程管理页设置已保存", **REMOTE.update(self._body()))
        except ValueError as e:
            return self._fail(str(e))
        except OSError as e:
            return self._fail("远程管理页设置未保存：%s" % e)

    def _post_api_remote_tailscale_logout(self):
        """内置 Tailscale：从 tailnet 注销这台电脑，删掉本机节点状态（之后可以换账号重新登录）。"""
        self._body()
        try:
            note = REMOTE.tailscale_logout()
        except OSError as e:
            return self._fail("Tailscale 退出登录失败：%s" % e)
        if note:
            return self._fail(note)
        return self._ok(msg="已退出 Tailscale 登录", **REMOTE.status())

    def _post_api_remote_cpolar_restart(self):
        """内置 cpolar：手动重连（换一个新的免费地址，或下载失败后重试）。"""
        self._body()
        c = REMOTE.config()
        if not (c["enabled"] and c["tunnel_enabled"] and c["cpolar_token"] and REMOTE.tunnel):
            return self._fail("内置 cpolar 没有在用：请先启用远程管理页、勾选 cpolar 穿透并填好 Authtoken")
        REMOTE.cpolar.stop()
        REMOTE.cpolar.configure(remote_access_tunnels().unprotect(c["cpolar_token"]), REMOTE.tunnel.server_address[1], c["cpolar_region"])
        REMOTE.cpolar.start()
        return self._ok(msg="cpolar 正在重新连接", **REMOTE.status())

    def _post_api_remote_firewall(self):
        self._body()
        try:
            return self._ok(**REMOTE.open_firewall())
        except (ValueError, OSError) as e:
            return self._fail(str(e))

    def _post_api_operations_note(self):
        b = self._body()
        try:
            OPERATIONS.note(str(b.get("kind") or ""), str(b.get("ref") or ""), b.get("text", ""), self._actor())
            return self._ok(msg="备注已追加；未解锁或重新执行任何操作")
        except Exception as e:
            return self._fail(str(e))

    def _post_api_operations_reconcile(self):
        if getattr(self, "_pda_request", False):
            return self._fail("人工对账结案只能由授权主管在电脑端操作", code=403)
        try:
            result = OPERATIONS.reconcile(self._body(), self._actor())
            return self._ok(resolution=result, msg="已人工对账结案；未重放扫码、未修改实收或ERP库存")
        except PermissionError as e:
            return self._fail(str(e), code=403, error_code="E-REQ-1403")
        except Exception as e:
            return self._fail(str(e))

    def _post_api_catalog_sync(self):
        self._body()
        if not JST.uid: return self._fail("请先登录聚水潭")
        if STORE.get_kv("catalog_auto", "1") == "0": return self._fail("请先开启并保存商品资料自动同步设置")
        queued = CATALOG_SYNC.request()
        return self._ok(msg="已安排后台更新，扫码继续使用旧资料" if queued else "正在同步，请稍候")

    def _post_api_settings(self):
        b = self._body()
        allow = ("default_id_type", "owner_ids", "scan_step", "sound",
                 "sku_lookup", "pick_owner", "pick_auth", "catalog_auto", "catalog_online",
                 "inbound_validate_purchase", "scan_ignore_disabled", "oplog_retention_days")
        d = {}
        for k, v in b.items():
            if k not in allow:
                continue
            v = str(v)
            if k == "inbound_validate_purchase" and v not in ("0", "1"):
                return self._fail("校验采购单明细开关只能为0或1")
            if k == "scan_ignore_disabled" and v not in ("0", "1"):
                return self._fail("扫码忽略禁用商品开关只能为0或1")
            if k == "oplog_retention_days":
                try:
                    n = int(v)
                except ValueError:
                    return self._fail("操作记录保留天数必须是整数")
                if not MIN_RETENTION_DAYS <= n <= MAX_RETENTION_DAYS:
                    return self._fail("操作记录保留天数需在%d–%d天之间" % (MIN_RETENTION_DAYS, MAX_RETENTION_DAYS))
                v = str(n)
            if k == "scan_step":
                try:
                    v = str(validate_qty(b[k]))
                except ValueError:
                    return self._fail("每次累加数量必须是正整数（商品数量不能有小数）")
            # 单号类型只收合法值；auto = 界面「自动识别」（四种类型轮换）
            if k == "default_id_type" and v not in ID_TYPES + ["auto"]:
                continue
            d[k] = v
        if d:
            STORE.set_many(d)
        CATALOG_SYNC.event.set()
        return self._ok(msg="设置已保存")

    def _post_api_login_restore(self):
        # 用独立探测客户端在锁外验证保存的登录；成功后才写入共享 JST。
        with keyed("jst-login"):
            result = LOGIN_MEMORY.restore(JST, lambda: JstClient(timeout=10),
                                          outside=lambda: remote("login-restore"))
        if result['restored']:
            invalidate_partners()
        return self._ok(**result)

    def _post_api_login_preferences(self):
        b = self._body()
        prefs = {k: b.get(k) is True for k in ('remember_account', 'keep_signed_in')}
        STORE.set_many({'login_remember': '1' if prefs['remember_account'] else '0',
                        'login_keep': '1' if prefs['keep_signed_in'] else '0'})
        if not prefs['keep_signed_in']:
            LOGIN_MEMORY.forget()
        QR_LOGIN_OPTIONS.update(prefs)
        return self._ok(preferences=prefs)

    def _post_api_login(self):
        b = self._body()
        acc = (b.get("account") or "").strip()
        pwd = b.get("password") or ""
        if not acc or not pwd:
            return self._fail("请输入账号和密码")
        fp = {k: (v or "")[:12] for k, v in (("jd3", b.get("jd3", "")), ("vd144", b.get("vd144", "")))}
        code = (b.get("verify_code") or "").strip()
        log("login attempt account=%s fp=%s captcha=%s" % (acc, fp, bool(code)))
        try:
            with keyed("jst-login"), remote("login"):
                info = JST.login(acc, pwd, code, b.get("jd3", ""), b.get("vd144", ""))
        except CaptchaError as e:
            log("login need captcha account=%s reason=%s" % (acc, e))
            return self._ok(need_captcha=True, msg=str(e) or "请输入图形验证码后再登录")
        except LoginError as e:
            log("login FAIL account=%s reason=%s" % (acc, e))
            return self._fail(str(e))
        except Exception as e:
            log("login crash: %s" % e)
            return self._fail("登录失败，请稍后重试")
        log("login OK uid=%s coid=%s" % (info.get("uid"), info.get("coid")))
        warning = LOGIN_MEMORY.completed(JST, b, acc, 'pw')
        invalidate_partners()
        return self._ok(user=info, warning=warning)

    # ---------------- 短信验证码登录 ----------------

    def _post_api_sms_send(self):
        b = self._body()
        mobile = (b.get("mobile") or "").strip()
        suffix = (b.get("suffix") or "").strip()
        if not mobile:
            return self._fail("请输入手机号")
        SMS_STATE.clear()  # new challenge invalidates older mobile/suffix/cid
        try:
            with keyed("jst-login"), remote("sms_send"):
                r = JST.sms_send(mobile, suffix)
        except LoginError as e:
            log("sms send fail: %s" % e)
            return self._fail(str(e))
        except Exception as e:
            log("sms send crash: %s" % e)
            return self._fail("验证码下发失败，请稍后重试")
        if r["need_suffix"]:
            # 命中了登录账号，需要先验证手机号后两位（对应用户在网页上的那一步）
            return self._ok(need_suffix=True, prefix=r["prefix"],
                            msg="需要验证账号绑定的手机号，请根据提示输入绑定手机号后两位")
        if not r["cid"]:
            return self._fail("服务端未返回验证码凭据，请稍后重试")
        SMS_STATE["cid"] = r["cid"]
        SMS_STATE["mobile"] = mobile
        SMS_STATE["suffix"] = suffix
        SMS_STATE["sent_at"] = time.time()
        log("sms sent to %s***" % mobile[:3])
        return self._ok(msg="验证码已发送，请注意查收")

    def _post_api_sms_login(self):
        b = self._body()
        mobile = (b.get("mobile") or "").strip()
        code = (b.get("code") or "").strip()
        suffix = (b.get("suffix") or "").strip()
        cid = SMS_STATE.get("cid", "")
        if not mobile or not code:
            return self._fail("请输入手机号和验证码")
        if (not cid or SMS_STATE.get("mobile", "") != mobile or
                SMS_STATE.get("suffix", "") != suffix or time.time() - SMS_STATE.get("sent_at", 0) > 600):
            return self._fail("请先获取验证码", hint="验证码凭据已失效，请重新点「获取验证码」")
        try:
            with keyed("jst-login"), remote("sms_login"):
                info = JST.sms_login(mobile, code, cid, suffix)
        except LoginError as e:
            log("sms login fail: %s" % e)
            return self._fail(str(e))
        except Exception as e:
            log("sms login crash: %s" % e)
            return self._fail("登录失败，请稍后重试")
        SMS_STATE["cid"] = ""
        log("sms login OK uid=%s" % info.get("uid"))
        warning = LOGIN_MEMORY.completed(JST, b, mobile, 'sms')
        invalidate_partners()
        return self._ok(user=info, warning=warning)

    # ---------------- 扫码登录（微信 / 钉钉） ----------------

    def _post_api_qr_open(self):
        b = self._body()
        QR_LOGIN_OPTIONS.clear()
        QR_LOGIN_OPTIONS.update({k: b.get(k, v) for k, v in LOGIN_MEMORY.preferences().items()})
        kind = (b.get("kind") or "weixin").strip()
        try:
            r = qr_launch(kind, refresh=b.get("refresh") is True)
        except BizError as e:
            return self._fail(str(e))
        except Exception as e:
            log("qr open crash: %s" % e)
            return self._fail("打开扫码登录窗口失败")
        tip = "请扫描本页显示的官方二维码；如需绑定或安全验证，请切换到官方网页登录。"
        if kind == "official":
            tip = "已打开独立官方窗口，请完成登录及所需安全验证，成功后自动返回。"
        return self._ok(opened=True, reused=r.get("reused"), kind=kind, tip=tip)

    def _post_api_qr_finish(self):
        try:
            r = qr_adopt()
        except LoginError as e:
            log("qr adopt fail: %s" % e)
            return self._fail(str(e), hint="也可以用账号密码或短信验证码登录")
        except Exception as e:
            log("qr adopt crash: %s" % e)
            return self._fail("读取官方登录状态失败，请重新打开登录窗口",
                              hint="请重新打开官方登录窗口并保持打开，无需管理员权限，不读取Cookie文件")
        return self._ok(user=r["user"], cookies=r["cookies"], msg="扫码登录成功", warning=r.get("warning", ""))

    def _post_api_qr_cancel(self):
        with unlocked("qr-close"):
            qr_close()
        return self._ok(msg="已关闭扫码登录窗口")

    def _post_api_logout(self):
        LOGIN_MEMORY.forget()
        QR_LOGIN_OPTIONS.clear()
        qr_close(wait=False)
        SMS_STATE["cid"] = ""
        self._reset()
        return self._ok()

    def _reset(self):
        JST.cookies = {}
        JST.uid = JST.coid = JST.uname = JST.coname = ""
        JST._vs_cache = {}
        JST._sku_cache = {}
        invalidate_partners()

    def _po_create(self):
        """创建收货批次：查一张采购单并把它置为当前收货。

        与旧版「激活」的关键差别：**不再因为已有单据收货中而拒绝**。
        同一张采购单只保留一张收货单（重复创建则复用并恢复），
        之前那张正在收的单会自动挂起，随时可从「挂起批次」列表点回来。
        """
        b = self._body()
        no = (b.get("no") or "").strip()
        if not no:
            return self._fail("请输入或扫描采购单号")
        # 界面上选的商家/分仓优先；没选就走自动轮换
        pick_owner = (b.get("owner_co_id") or STORE.get_kv("pick_owner", "") or "").strip()
        pick_auth = (b.get("authorize_co_id") or STORE.get_kv("pick_auth", "") or "").strip()
        # 单号类型：界面选了具体类型就优先按它试，选「自动识别」则四种类型轮换
        prefer = (b.get("id_type") or "").strip()
        log("po create no=%s type=%s owner=%s auth=%s"
            % (no, prefer or "-", pick_owner or "-", pick_auth or "-"))
        try:
            row, ctx = find_purchase_order(no, pick_owner, pick_auth, prefer=prefer)
            items = fetch_items(row, ctx)
        except BizError as e:
            return self._fail(e.user_message(),
                              hint=errreg.suggestion(getattr(e, "error_code", "") or "E-JST-1999"))
        except Exception as e:
            return self._fail(str(e))

        existing = STORE.find_session_by_po(row["po_id"], ctx["owner"], ctx["auth"])
        was_closed = bool(existing and existing["state"] == "closed")
        if was_closed and str(b.get("new_round_from") or "") != str(existing["id"]):
            return self._ok(require_new_round_confirmation=True,
                previous_round_id=existing["id"], po_id=row["po_id"],
                msg="该采购单上一轮已结束。新一轮按当前ERP剩余量作为应收，历史实收不计入新一轮。请先核对上轮收货是否已在ERP处理完毕；未完成入库的旧货不要在新一轮重复扫描。")
        row["owner_co_id"] = ctx["owner"]
        row["auth_co_id"] = ctx["auth"]
        if not existing or was_closed:
            mark_draft_qty(row, items)
        sid = STORE.open_session(no, row["po_id"], ctx["id_type"], row, items)
        STORE.set_kv("po_refreshed_at:" + str(sid), time.strftime("%Y-%m-%d %H:%M:%S"))
        STORE.activate_session(sid)
        return self._ok(session=session_payload(sid), head=row,
                        id_type=ctx["id_type"],
                        id_type_label=ID_TYPE_LABELS.get(ctx["id_type"], ctx["id_type"]),
                        resumed=bool(existing) and not was_closed,
                        reopened=was_closed,
                        items=[{k: v for k, v in it.items() if k != "aux_codes"} for it in items],
                        hint=("按外部单号 %s 匹配到采购单 %s" % (no, row["po_id"])
                              if row["po_id"] != no else ""))

    # 兼容旧前端/旧书签
    _post_api_po_activate = _po_create
    _post_api_po_create = _po_create

    def _rematch_lookup(self, b):
        """更换采购单：先查本地能不能换（不用联网），再查聚水潭，最后在锁内算预览。"""
        try:
            sid = int(b.get("sid") or 0)
        except (TypeError, ValueError):
            sid = 0
        no = str(b.get("no") or "").strip()
        if not no:
            raise errreg.AppError("E-PO-2008")
        s = po_rematch.check_session(STORE, sid)
        prefer = str(b.get("id_type") or "").strip()
        row, ctx = find_purchase_order(no, s.get("owner_co_id") or "", s.get("auth_co_id") or "", prefer=prefer)
        items = fetch_items(row, ctx)
        other = rematch_other_inbound(row["po_id"], ctx["owner"], ctx["auth"])
        return no, po_rematch.preview(STORE, sid, row, ctx, items, other_inbound=other)

    def _post_api_po_rematch_preview(self):
        """只读：按新单号查采购单，列出已收商品在新单上的匹配 / 不在新单上 / 超收。"""
        b = self._body()
        try:
            _, p = self._rematch_lookup(b)
        except BizError as e:
            return self._fail(e.user_message(), error_code=getattr(e, "error_code", "") or "E-JST-1999")
        except errreg.AppError as e:
            return self._fail(str(e), hint=e.hint or errreg.suggestion(e.error_code))
        return self._ok(**po_rematch.public(p))

    def _post_api_po_rematch_confirm(self):
        """确认更换：重新查聚水潭、重新预览，指纹和预览时一致才写库；同一事务里改单号、重新匹配并记审计。"""
        b = self._body()
        if b.get("confirmed") is not True:
            return self._fail("请先预览并确认更换", error_code="E-PO-2005")
        fingerprint = str(b.get("fingerprint") or "")
        try:
            no, p = self._rematch_lookup(b)
            if not fingerprint or fingerprint != p["fingerprint"]:
                raise errreg.AppError("E-PO-2005")
            detail = po_rematch.apply(STORE, p, no, time.strftime("%Y-%m-%d %H:%M:%S"))
        except BizError as e:
            return self._fail(e.user_message(), error_code=getattr(e, "error_code", "") or "E-JST-1999")
        except errreg.AppError as e:
            return self._fail(str(e), hint=e.hint or errreg.suggestion(e.error_code), **(
                {"preview": po_rematch.public(p)} if e.error_code == "E-PO-2005" and "p" in locals() else {}))
        except sqlite3.IntegrityError as e:
            # 兜底：数据库触发器拒绝（例如并发生成了入库单）
            return self._fail("更换未完成，数据未改动：%s" % e, error_code="E-PO-2002")
        sid = p["sid"]
        old, new = p["old"], p["new"]
        summary = "更换采购单 %s%s → %s%s" % (old["po_id"], ("（外部单号 %s）" % old["outer_po_id"]) if old["outer_po_id"] else "",
                                         new["po_id"], ("（外部单号 %s）" % new["outer_po_id"]) if new.get("outer_po_id") else "")
        try:
            OPLOG.write([{"module": "receipt", "op": "purchase_link", "source": "receipt", "sid": sid,
                          "po_id": new["po_id"], "outer_po_id": new.get("outer_po_id", ""), "summary": summary,
                          "detail": {"old_po": old["po_id"], "old_outer": old["outer_po_id"], "new_po": new["po_id"],
                                     "new_outer": new.get("outer_po_id", ""), "missing": len(p["missing"]),
                                     "over": len(p["over"]), "lines": p["lines"]}}],
                        self._op_device(), oplog_hooks.erp(sys.modules[__name__]))
        except Exception as e:  # noqa: BLE001 - 操作记录失败不影响已完成的更换
            log("rematch oplog fail: %s" % e)
        diaglog.info("/api/po/rematch/confirm", summary, sid=sid, po=new["po_id"], outer_po=new.get("outer_po_id", ""),
                     old_po=old["po_id"], old_outer=old["outer_po_id"])
        return self._ok(session=session_payload(sid), changed=detail, **po_rematch.public(p))

    def _post_api_session_pause(self):
        """退出批次：把当前收货中的单挂起，人立刻空闲，可去创建别的批次。
        数据全部保留，随时可以从「挂起批次」列表点回来接着扫。"""
        b = self._body()
        s = None
        try:
            sid = int(b.get("sid") or 0)
        except Exception:
            sid = 0
        s = STORE.get_session(sid) if sid else STORE.active_session()
        if not s:
            return self._fail("当前没有正在收货的批次")
        STORE.pause_session(s["id"])
        return self._ok(session=session_payload(s["id"]), msg="已退出批次 %s，可继续创建其他批次" % s["po_id"])

    def _post_api_session_pause_report(self):
        """保存并挂起本轮，返回本地差异快照；不结单、不刷新或写入 ERP。"""
        b = self._body()
        raw_sid = b.get("sid")
        # 必须显式指定目标，非法参数不能退回到另一个 active 批次。
        if isinstance(raw_sid, bool) or not str(raw_sid or "").isdigit():
            return self._fail("请指定有效的收货批次")
        sid = int(raw_sid)
        s = STORE.get_session(sid) if sid > 0 else None
        if not s:
            return self._fail("找不到该收货批次")
        if s["state"] not in ("active", "paused"):
            return self._fail("该采购单已结单，不能暂存；请在历史记录中查看差异")
        # do_POST 已持有 state_lock；报告和暂停与其他收货写入串行。
        rows = STORE.diff_report(sid)
        prog = STORE.progress(sid)
        batches = STORE.batches(sid)
        receiving_round = STORE.receiving_round(sid)
        STORE.pause_session(sid)
        return self._ok(session=session_payload(sid), diff=rows, progress=prog,
                        batches=batches, receiving_round=receiving_round,
                        msg="明细已暂存，本轮未结单，可继续对单或恢复收货")

    def _post_api_session_resume(self):
        """重新进入一张挂起的批次，接着上次继续扫。"""
        b = self._body()
        try:
            sid = int(b.get("sid") or 0)
        except Exception:
            sid = 0
        s = STORE.get_session(sid)
        if not s:
            return self._fail("找不到该收货批次")
        if s["state"] == "closed":
            return self._fail("该采购单已结单，不能继续扫码", hint="如需继续收货，请重新「创建收货批次」")
        if b.get("refresh") is True:
            refresh_purchase_session(sid)
            s = STORE.get_session(sid)    # 刷新在锁外读取 ERP：回锁后按最新状态判断
            if not s:
                return self._fail("找不到该收货批次")
            if s["state"] == "closed":
                return self._fail("该采购单已结单，不能继续扫码", hint="如需继续收货，请重新「创建收货批次」")
        STORE.activate_session(sid)
        return self._ok(session=session_payload(sid), batches=STORE.batches(sid),
                        progress=STORE.progress(sid), msg="已回到 %s，可继续扫码" % s["po_id"])

    def _post_api_session_close(self):
        """结单：整单收尾，汇总全部物流单号后给出完整差异报告。"""
        try:
            b = self._body()
        except Exception:
            b = {}
        try:
            sid = int((b or {}).get("sid") or 0)
        except Exception:
            sid = 0
        s = STORE.get_session(sid) if sid else STORE.active_session()
        if not s:
            return self._fail("当前没有正在收货的采购单")
        rows = STORE.diff_report(s["id"])
        prog = STORE.progress(s["id"])
        batches = STORE.batches(s["id"])
        STORE.close_session(s["id"])
        return self._ok(diff=rows, progress=prog, batches=batches, session=session_payload(s["id"]),
                        receiving_round=STORE.receiving_round(s["id"]))

    def _replay_client_op(self, op, old, sid, bid=None):
        """Duplicate client_op_id: return the original result, never add again."""
        if old["path"] != op["path"] or old["digest"] != op["digest"]:
            return self._fail("同一操作编号的请求内容不一致，未重复入账；请刷新后核对实收")
        try:
            resp = json.loads(old["response_json"]) if old.get("response_json") else None
        except ValueError:
            resp = None
        if not isinstance(resp, dict):
            resp = {"ok": True, "line_id": old["line_id"], "qty": old["qty"], "added": old["added"]}
        resp["duplicate"] = True
        # 附上当前明细，避免界面回到旧快照；数量本身不再变化
        if sid:
            resp["items"] = po_items(sid)
            resp["progress"] = STORE.progress(sid)
            if bid:
                resp["lines"] = cur_lines(sid, bid)
        resp.pop("ok", None)
        return self._ok(**resp)

    def _ok_op(self, op, **kw):
        if op:
            STORE.client_op_finish(op["id"], dict(ok=True, **kw))
        return self._ok(**kw)

    @staticmethod
    def _scan_round(sid):
        """扫码入账后的本轮数量（receiving_round），商品列表据此即时刷新。

        查询失败不影响已入账的结果。"""
        try:
            return STORE.receiving_round(sid)
        except Exception as e:   # 只用于刷新显示，不能让已入账的扫码返回失败
            log("receiving_round after scan fail: %s" % e)
            return None

    def _recheck_target(self, s, bid, mark, op=None):
        """缺码实时查询等远程调用会在锁外进行：回锁后重新校验写入目标，并重查操作编号。

        返回 (错误信息, 已有的同编号操作)；都为 None 表示可以照常入账（累加仍在锁内原子完成）。"""
        if STATE_LOCK.mark() == mark:
            return None, None
        cur = STORE.get_session(s["id"])
        if not cur:
            return "收货批次已被删除，请刷新后重试", None
        if cur["state"] == "closed":
            return "该采购单已结单", None
        if any(cur.get(k) != s.get(k) for k in ("po_id", "owner_co_id", "auth_co_id", "items_json")):
            return "采购明细已更新，请重新扫码核对", None
        if not any(x["id"] == bid for x in STORE.batches(s["id"])):
            return "物流子批次已删除或变更，请重新扫描物流单号", None
        return None, (STORE.client_op_get(op["id"]) if op else None)

    def _cur_session(self, sid=None):
        """只在兼容未提供 sid 的旧调用方时使用当前批次。"""
        if sid is None:
            return STORE.active_session()
        try:
            return STORE.get_session(int(sid))
        except (TypeError, ValueError):
            return None

    def _post_api_tracking_scan(self):
        b = self._body()
        s = self._cur_session(b.get("sid"))
        if not s:
            return self._fail("请先创建收货批次")
        if s["state"] == "closed":
            return self._fail("该采购单已结单", hint="如需继续收货，请重新「创建收货批次」")
        no = (b.get("tracking_no") or "").strip()
        if not no:
            return self._fail("请输入或扫描物流单号")
        # 新物流单号才查「无采购单收货」登记；已在本单建过的子批次（补扫）不再提示。
        hint = None
        if not STORE.db.execute("SELECT 1 FROM batch WHERE session_id=? AND tracking_no=?", (s["id"], no)).fetchone():
            hint = unplanned_tracking_hint(s, no)
        # 只有桌面收货界面会传 check_unplanned=true：命中时先不建子批次，等用户确认。
        # PDA / 原生桥 / 旧调用方不传该参数：照常建子批次，只在返回里附带 unplanned_hint。
        if hint and b.get("check_unplanned") is True and b.get("confirm_unplanned") is not True:
            return self._ok(confirm_required=True, unplanned_hint=hint, tracking_no=no, sid=s["id"])
        if s["state"] == "paused" and not getattr(self, "_pda_request", False):
            STORE.activate_session(s["id"])    # 电脑端挂着扫单号 = 顺手恢复；PDA 只建子批次，不抢电脑端当前单
        batch, created = STORE.ensure_batch(s["id"], no)
        extra = {"unplanned_hint": hint} if hint else {}
        return self._ok(batch=batch, created=created,
                        lines=STORE.batch_lines(batch["id"]),
                        batches=STORE.batches(s["id"]),
                        batch_id=batch["id"], **extra)

    def _post_api_item_scan(self):
        b = self._body()
        s = self._cur_session(b.get("sid"))
        if not s:
            return self._fail("请先创建收货批次")
        if s["state"] == "closed":
            return self._fail("该采购单已结单", hint="如需继续收货，请重新「创建收货批次」")
        bid = b.get("batch_id")
        if not bid:
            bs = STORE.batches(s["id"])
            if not bs:
                return self._fail("请先扫描物流单号建立子批次")
            bid = bs[-1]["id"]
        # 指定批次必须属于本单，避免拿到别的单的 batch_id 串数据
        try:
            bid_int = int(bid)
        except Exception:
            return self._fail("物流子批次参数不合法")
        owner = None
        for x in STORE.batches(s["id"]):
            if x["id"] == bid_int:
                owner = x
                break
        if owner is None:
            return self._fail("物流子批次与当前采购单不匹配", hint="请重新扫描物流单号")
        bid = bid_int
        code = (b.get("code") or "").strip()
        if not code:
            return self._fail("无效条码")
        step = scan_step()
        # qty 显式传入时用它的值（前端「待确认数量」，默认 1）；
        # qty 传 0 = 只解析不通账（前端刚扫到编码、还没确认数量）；
        # 未传 qty（旧前端/直接调用）= 按设置里的每次累加数量，保持向后兼容。
        raw_qty = b.get("qty")
        dry = False
        if raw_qty is None or raw_qty == "":
            add = step
        else:
            try:
                add = validate_qty(raw_qty, allow_zero=True)
            except ValueError as e:
                return self._fail(str(e))
            if add == 0:
                dry = True
                add = step        # dry 时不会真的入账，这个值只用于占位
        op = None
        if not dry:
            try:
                op, old = client_op(b, "/api/item/scan", {"sid": s["id"], "batch_id": bid, "code": code, "qty": add})
            except ValueError as e:
                return self._fail(str(e))
            if old:
                return self._replay_client_op(op, old, s["id"], bid)
        mark = STATE_LOCK.mark()
        try:
            candidates = receipt_candidates(s, code)
        except ValueError as e:
            return self._fail(str(e))
        err, old = self._recheck_target(s, bid, mark, op)
        if err:
            return self._fail(err)
        if old:   # 同一操作编号的重试在我们查资料期间已入账：回放，不重复累加
            return self._replay_client_op(op, old, s["id"], bid)
        info = candidates[0] if len(candidates) == 1 else None
        res = ({"mode": "multi", "items": candidates} if len(candidates) > 1 else
               {"mode": "one", "item": info, "via": info.get("_scan_via", "catalog")} if info and info["matched"] else {"mode": "none"})
        if b.get("expected_sku_id"):
            current_sku = str((res.get("item") or {}).get("sku_id") or (info or {}).get("sku_id") or code)
            if (res["mode"] == "multi" or current_sku != str(b["expected_sku_id"])
                    or ("expected_matched" in b and bool(b["expected_matched"]) != (res["mode"] != "none"))):
                return self._fail("商品资料或采购明细已更新，解析结果发生变化，请重新扫码核对后再确认")

        if res["mode"] == "multi":
            return self._ok(multi=True, code=code, resolved=bool(info), dry=dry,
                            candidates=[
                                {"poi_id": it.get("poi_id"), "sku_id": it.get("sku_id"),
                                 "i_id": it.get("i_id"),
                                 "sku_code": it.get("sku_code"), "name": it.get("name"),
                                 "spec": it.get("spec"), "qty": it.get("qty"),
                                 "match_via": it.get("match_via", ""), "matched": it.get("matched", True),
                                 "outside_purchase": it.get("outside_purchase", False)}
                                for it in res["items"]], batch_id=bid)

        if res["mode"] == "none":
            # 接口认出了这是个真商品、但采购单里没有 → 仍算差异，只不过名称用真实商品名
            key = ("RAW:" + info["sku_id"]) if info else ("RAW:" + code)
            payload = {"key": key, "sku_id": (info or {}).get("sku_id") or code,
                       "sku_code": (info or {}).get("sku_code") or code,
                       "name": (info or {}).get("name") or ("未知商品(%s)" % code),
                       "spec": (info or {}).get("spec") or "",
                       "matched": False, "poi_id": "", "match_src": (info or {}).get("match_src", "")}
            learned = payload["match_src"] == "learned"
            if dry:
                return self._ok(dry=True, code=code, unmatched=True, resolved=bool(info), learned=learned,
                                learnable=not info and bool(catalog_context(s.get("owner_co_id", ""), s.get("auth_co_id", ""))),
                                item={"sku_id": payload["sku_id"], "name": payload["name"],
                                      "spec": payload["spec"]},
                                batch_id=bid, msg=("采购单无此商品，已识别，待确认数量" if info else
                                "本地资料未识别，仍可确认收货并编辑资料；入库前会核验编码，资料不存在不能入库"))
            lid, qty = STORE.add_qty(bid, s["id"], payload, add, op=op)
            return self._ok_op(op, unmatched=True, line_id=lid, qty=qty, code=code,
                            added=add, resolved=bool(info), learned=learned,
                            lines=cur_lines(s["id"], bid),
                            items=po_items(s["id"]),
                            item={"sku_id": payload["sku_id"], "name": payload["name"],
                                  "spec": payload["spec"]},
                            progress=STORE.progress(s["id"]),
                            msg=(("采购单无此商品（已识别为「%s」），已记入差异" % payload["name"])
                                 if info else "采购单无此商品，已记入差异"))

        it = res["item"]
        payload = {"key": it.get("sku_id"), "poi_id": it.get("poi_id"), "sku_id": it.get("sku_id"),
                   "i_id": it.get("i_id"), "sku_code": it.get("sku_code"), "name": it.get("name"),
                   "spec": it.get("spec"), "matched": True, "match_src": it.get("match_src", "")}
        if dry:
            return self._ok(dry=True, code=code, resolved=True, via=res.get("via", "barcode"),
                            learned=payload["match_src"] == "learned",
                            item={k: payload[k] for k in ("sku_id", "name", "spec")},
                            batch_id=bid, msg="已识别商品，待确认数量")
        lid, qty = STORE.add_qty(bid, s["id"], payload, add, op=op)
        rnd = self._scan_round(s["id"])
        return self._ok_op(op, line_id=lid, qty=qty, added=add, via=res.get("via", "barcode"),
                        learned=payload["match_src"] == "learned",
                        item={k: payload[k] for k in ("sku_id", "name", "spec")},
                        lines=cur_lines(s["id"], bid), items=po_items(s["id"]),
                        progress=STORE.progress(s["id"]), receiving_round=rnd)

    def _post_api_item_choose(self):
        """多候选时人工选定后继续追加"""
        b = self._body()
        s = self._cur_session(b.get("sid"))
        if not s:
            return self._fail("请先创建收货批次")
        if s["state"] == "closed":
            return self._fail("该采购单已结单", hint="如需继续收货，请重新「创建收货批次」")
        bid = b.get("batch_id")
        if not any(str(x["id"]) == str(bid) for x in STORE.batches(s["id"])):
            return self._fail("物流子批次与当前采购单不匹配")
        bid = int(bid)
        # 与 item/scan 一致：显式 qty 优先（前端「待确认数量」）；缺省用设置里的累加数
        raw_qty = b.get("qty")
        try:
            add = scan_step() if raw_qty is None or raw_qty == "" else validate_qty(raw_qty)
        except ValueError as e:
            return self._fail(str(e))
        sel = b.get("item") if isinstance(b.get("item"), dict) else {}
        try:
            op, old = client_op(b, "/api/item/choose", {"sid": s["id"], "batch_id": bid, "qty": add,
                                "sku_id": sel.get("sku_id"), "poi_id": sel.get("poi_id"), "code": b.get("code")})
        except ValueError as e:
            return self._fail(str(e))
        if old:
            return self._replay_client_op(op, old, s["id"], bid)
        mark = STATE_LOCK.mark()
        try:
            it = receipt_selection(s, b)
        except ValueError as e:
            return self._fail(str(e))
        err, old = self._recheck_target(s, bid, mark, op)
        if err:
            return self._fail(err)
        if old:
            return self._replay_client_op(op, old, s["id"], bid)
        matched = it["matched"]
        payload = {"key": it["sku_id"] if matched else "RAW:" + it["sku_id"],
                   "poi_id": it.get("poi_id", ""), "sku_id": it["sku_id"], "i_id": it.get("i_id", ""),
                   "sku_code": it.get("sku_code", ""), "name": it.get("name", ""),
                   "spec": it.get("spec", ""), "matched": matched, "match_src": it.get("match_src", "")}
        lid, qty = STORE.add_qty(bid, s["id"], payload, add, op=op)
        rnd = self._scan_round(s["id"]) if matched else None
        return self._ok_op(op, line_id=lid, qty=qty, added=add, unmatched=not matched, resolved=True,
                        item=it, lines=cur_lines(s["id"], bid), items=po_items(s["id"]),
                        progress=STORE.progress(s["id"]), receiving_round=rnd)

    def _post_api_line_edit(self):
        b = self._body()
        try:
            sid, bid, lid = int(b.get("sid") or 0), int(b.get("batch_id") or 0), int(b.get("line_id") or 0)
            line = STORE.edit_receipt_line(lid, sid, bid, b.get("values") or {}, b.get("expected"))
        except (ValueError, TypeError, sqlite3.Error) as e:
            return self._fail(str(e))
        return self._ok(line=line, lines=cur_lines(sid, bid), items=po_items(sid), progress=STORE.progress(sid),
                        msg="本地收货资料已保存，实收数量未改变；入库前仍须核验商品资料")

    def _post_api_line_set(self):
        """改数量。收货中的单据直接改；已挂起 / 已结束的同样允许改（历史纠正）。"""
        b = self._body()
        try:
            lid = int(b.get("line_id"))
            qty = validate_qty(b.get("qty"), allow_zero=True)
        except ValueError as e:
            return self._fail(str(e) if "数量" in str(e) else "数量修改失败")
        except Exception:
            return self._fail("数量修改失败")
        bid = b.get("batch_id")
        s = self._cur_session(b.get("sid"))
        sid = s["id"] if s else 0
        try:
            op, old = client_op(b, "/api/line/set", {"line_id": lid, "qty": qty})
        except ValueError as e:
            return self._fail(str(e))
        if old:
            return self._replay_client_op(op, old, sid, bid)
        try:
            STORE.set_qty(lid, qty, op=op)
        except Exception as e:
            log("line set fail: %s" % e)
            return self._fail(str(e) if "入库" in str(e) else "数量修改失败")
        return self._ok_op(op, line_id=lid, qty=qty,
                           lines=cur_lines(sid, bid) if bid else [],
                           items=po_items(sid) if sid else [],
                           progress=STORE.progress(sid) if sid else None)

    def _post_api_line_del(self):
        b = self._body()
        try:
            STORE.del_line(int(b.get("line_id")))
        except Exception as e:
            log("line del fail: %s" % e)
            return self._fail(str(e) if "入库" in str(e) else "删除失败")
        bid = b.get("batch_id")
        s = self._cur_session(b.get("sid"))
        sid = s["id"] if s else 0
        return self._ok(lines=cur_lines(sid, bid) if bid else [],
                        items=po_items(sid) if sid else [],
                        progress=STORE.progress(sid) if sid else None)

    def _post_api_batch_del(self):
        """删除整个子批次（含其全部明细行）"""
        b = self._body()
        try:
            bid = int(b.get("batch_id"))
        except Exception:
            return self._fail("参数不完整")
        # 子批次必须属于指定的收货单（未指定时为当前收货中的单）。
        # 已结单的旧轮次同样允许删除 / 修改，这里只校验归属，不加只读限制。
        try:
            want = int(b.get("sid") or 0)
        except Exception:
            return self._fail("收货单参数不合法")
        if want <= 0:
            cur = STORE.active_session()
            want = cur["id"] if cur else 0
        row = STORE.db.execute("SELECT session_id FROM batch WHERE id=?", (bid,)).fetchone()
        if not row:
            return self._fail("找不到该物流子批次")
        if not want or row["session_id"] != want:
            return self._fail("物流子批次不属于指定的收货单", hint="请刷新后在该子批次所属的收货单中删除")
        try:
            n = STORE.del_batch(bid)
        except Exception as e:
            log("batch del fail: %s" % e)
            return self._fail(str(e) if "入库" in str(e) else "删除失败")
        s = STORE.get_session(want)
        bs = STORE.batches(s["id"]) if s else []
        return self._ok(deleted=n, batches=bs,
                        lines=STORE.batch_lines(bs[-1]["id"]) if bs else [],
                        progress=STORE.progress(s["id"]) if s else None,
                        msg="已删除物流单及其 %d 条明细" % n)

    def _post_api_batch_copy(self):
        try:
            from receipt_copy import copy_previous
            b = self._body(); sid = int(b.get('sid') or 0)
            def guard():
                s = STORE.get_session(sid)
                if not s or s['state'] == 'closed': raise ValueError('收货批次不存在或已结单')
                if s.get('id_type') in ('unplanned','joint','joint-allocation'): raise ValueError('请在对应的收货模块复制')
            def validate(s, rows):
                allowed = scan_enabled_candidates(rows, s.get('owner_co_id',''), s.get('auth_co_id',''))
                if {r['sku_id'] for r in allowed} != {r['sku_id'] for r in rows}:
                    raise ValueError('上一单含已停用商品，不能整单复制')
                base = {str(r.get('sku_id')):r for r in json.loads(s['items_json'] or '[]')}
                for r in rows:
                    current = base.get(str(r['sku_id']))
                    if bool(r['matched']) != bool(current) or (current and str(current.get('poi_id') or '') != str(r['poi_id'] or '')):
                        raise ValueError('采购明细已变化，请先核对上一单的商品匹配关系')
            result = copy_previous(STORE, b, account=[str(JST.uid),str(JST.coid)], guard=guard, validate=validate)
            return self._ok(**result)
        except Exception as e:
            return self._fail(str(e))

    def _post_api_batch_rename(self):
        """编辑物流单号：该单号下的收货明细保持不变，只改单号本身"""
        b = self._body()
        try:
            bid = int(b.get("batch_id") or 0)
        except Exception:
            return self._fail("参数不完整")
        no = (b.get("tracking_no") or "").strip()
        if not no:
            return self._fail("物流单号不能为空")
        try:
            STORE.rename_batch(bid, no)
        except ValueError as e:
            return self._fail(str(e))
        except Exception as e:
            log("batch rename fail: %s" % e)
            return self._fail(str(e) if "入库" in str(e) else "修改失败")
        r = STORE.db.execute("SELECT session_id FROM batch WHERE id=?", (bid,)).fetchone()
        sid = r["session_id"] if r else 0
        return self._ok(msg="物流单号已改为 %s" % no, batches=STORE.batches(sid) if sid else [])

    def _post_api_account_del(self):
        """删除一个记住的登录账号"""
        b = self._body()
        STORE.del_account((b.get("name") or "").strip())
        return self._ok(rows=STORE.list_accounts(), msg="已删除")

    def _post_api_session_del(self):
        """删除整张采购单的收货记录（含全部子批次与明细）"""
        b = self._body()
        try:
            sid = int(b.get("sid") or 0)
        except Exception:
            sid = 0
        # 必须明确指定要删的收货单：不再缺省删除「当前收货中」的单（误调用会整单丢数据）。
        if sid <= 0:
            return self._fail("请指定要删除的收货单", hint="缺少 sid，未删除任何记录")
        s = STORE.get_session(sid)
        if not s:
            return self._fail("找不到该收货单记录")
        try:
            stat = STORE.del_session(sid)
        except Exception as e:
            log("session del fail: %s" % e)
            return self._fail(str(e) if "入库" in str(e) else "删除失败")
        self._deleted_session = (sid, s["state"])   # native_bridge 据此判断是否需要停录
        return self._ok(stat=stat, msg="已删除该采购单收货记录（%d 个子批次 / %d 条明细）"
                                       % (stat["batches"], stat["lines"]))

    def _post_api_cache_clear(self):
        n = STORE.sku_cache_clear()
        JST._sku_cache = {}
        return self._ok(cleared=n, msg="已清空商品缓存 %d 条" % n)

    def _post_api_diag_export(self):
        """导出诊断包（日志 + 版本与环境 + 错误码表），放到「导出」文件夹。"""
        try:
            path = diaglog.export_zip(os.path.dirname(EXPORTS.target("诊断包.zip", "诊断包")), env=diag_environment(), codes=errreg.registry_json(),
                                      extra_files=[p for p in (os.path.join(os.path.dirname(DATA), "native-errors.log"),)
                                                   if os.path.isfile(p)])
        except exportfiles.ExportDirError as e:
            return self._fail(str(e), error_code=e.error_code)
        except OSError as e:
            return self._fail("诊断包导出失败：%s" % e, error_code="E-DATA-1006")
        diaglog.info("diag.export", "导出诊断包", file=os.path.basename(path))
        opened = False
        if os.name == "nt" and self._body().get("open", True):
            try:
                subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
                opened = True
            except OSError:
                opened = False
        return self._ok(path=path, name=os.path.basename(path), folder=os.path.dirname(path), opened=opened)

    def _post_api_diag_open_logs(self):
        folder = diaglog.log_dir()
        try:
            os.makedirs(folder, exist_ok=True)
            if os.name == "nt":
                os.startfile(folder)  # type: ignore[attr-defined]
        except OSError as e:
            return self._fail("打开日志文件夹失败：%s" % e, error_code="E-DATA-1002")
        return self._ok(folder=folder)

    def _post_api_export_dir(self):
        """设置导出目录。空 = 恢复默认。旧目录里已经导出的文件不移动，回复里给出旧目录。"""
        body = self._body()
        try:
            r = EXPORTS.set_root(str(body.get("directory") or ""))
        except exportfiles.ExportDirError as e:
            return self._fail(str(e), error_code=e.error_code)
        except OSError as e:
            return self._fail("保存导出目录设置失败：%s" % (e.strerror or e), error_code="E-DATA-1010")
        diaglog.info("export.dir", "导出目录已修改", old=r["old"], new=r["new"])
        moved_note = "" if os.path.normcase(r["old"]) == os.path.normcase(r["new"]) else \
            "以前导出的文件没有移动，仍在：%s" % r["old"]
        return self._ok(note=moved_note, **{**EXPORTS.status(), "old": r["old"]})

    def _post_api_open_folder(self):
        body = self._body()
        try:
            folder = EXPORTS.root()
            sub = str(body.get("folder") or "")
            if sub:  # 刚导出的文件所在的子目录；只认导出目录里面的
                real = os.path.realpath(sub)
                if os.path.commonpath([os.path.realpath(folder), real]) == os.path.realpath(folder) and os.path.isdir(real):
                    folder = real
            EXPORTS.check(EXPORTS.root())
            if os.name == "nt":
                os.startfile(folder)  # type: ignore[attr-defined]
        except exportfiles.ExportDirError as e:
            return self._fail(str(e), error_code=e.error_code)
        except Exception as e:
            return self._fail("无法打开导出文件夹：%s" % e, error_code="E-DATA-1008")
        return self._ok(folder=folder)


# ---------------------------------------------------------------- 启动

LAN = PdaHost(sys.modules[__name__])
DOWNLOAD = InstallerHost(sys.modules[__name__], os.path.join(BUNDLE if _frozen() else HERE, "installer"))
# 远程管理页（IPv6 直连，只读）：独立监听器与独立路由，默认关闭，绝不复用上面的 Handler。
REMOTE = RemoteHost(DATA, receipt_db=os.path.join(DATA, "jst.db"))


def watchdog():
    """心跳仅用于诊断，绝不作为用户退出指令；后台节流/睡眠/断网不能结束服务。"""
    disconnected = False
    while True:
        time.sleep(5)
        if not LAST_HEARTBEAT:
            continue
        missing = time.monotonic() - LAST_HEARTBEAT > 30
        if missing and not disconnected:
            log("网页心跳暂停；服务保持运行，可重新打开页面继续收货")
        elif disconnected and not missing:
            log("网页心跳恢复；服务继续运行")
        disconnected = missing


def edge_exe():
    """定位 msedge.exe。找不到返回 None。"""
    drive = os.environ.get("SystemDrive", "C:")
    pf = os.environ.get("ProgramFiles") or os.path.join(drive + os.sep, "Program Files")
    pfx86 = os.environ.get("ProgramFiles(x86)") or os.path.join(drive + os.sep, "Program Files (x86)")
    for p in (os.path.join(pfx86, "Microsoft", "Edge", "Application", "msedge.exe"),
              os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
              os.path.join(os.environ.get("LOCALAPPDATA", ""),
                           "Microsoft", "Edge", "Application", "msedge.exe")):
        if p and os.path.isfile(p):
            return p
    return None


def open_browser(port):
    url = "http://127.0.0.1:%d/" % port
    exe = edge_exe()
    if exe:
        try:
            import subprocess
            subprocess.Popen([exe, "--app=%s" % url, "--window-size=1366,900",
                              "--disable-features=Translate", "--no-first-run"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except Exception as e:
            log("edge launch fail: %s" % e)
    webbrowser.open(url)


# ------------------------------------------------- 扫码登录（第三方 OAuth）

def qr_launch(kind="weixin", refresh=False):
    """Dedicated per-launch profile; use the browser's actual debug port, never Cookie DB."""
    if kind not in ("weixin", "dingtalk", "official"):
        raise BizError("不支持的登录方式", code="E-LGN-1001")
    exe = edge_exe()
    if not exe:
        raise BizError("没有找到 Microsoft Edge，请安装后打开官方登录窗口", code="E-LGN-1003")
    # 启动浏览器并等待调试端口最长约 15 秒：不持有 state_lock（锁顺序：从不在持 QR_LOCK 时等 state_lock）。
    with unlocked("qr-launch"):
        return _qr_launch_locked(exe, kind, refresh)


def _qr_launch_locked(exe, kind, refresh):
    global QR_PROC, QR_CDP_PORT, QR_ACTIVE_PROFILE, QR_KIND, QR_STARTED
    import tempfile
    import subprocess
    with QR_LOCK:
        # Edge's launcher may exit while its browser process continues running.
        if QR_CDP_PORT and cdp.alive(QR_CDP_PORT, timeout=1):
            if QR_KIND == kind:
                if not refresh:
                    return {"opened": True, "reused": True, "cdp": True}
                if kind != "official":
                    try:
                        if qrview.refresh(QR_CDP_PORT):
                            QR_STARTED = time.monotonic()
                            return {"opened": True, "reused": True, "refreshed": True, "cdp": True}
                    except Exception:
                        pass  # A dead/redirected owned target falls back to a fresh login browser.
            qr_close()
        qr_close()
        QR_KIND = kind
        QR_STARTED = time.monotonic()
        os.makedirs(QR_PROFILE, exist_ok=True)
        QR_ACTIVE_PROFILE = tempfile.mkdtemp(prefix="session-", dir=QR_PROFILE)
        QR_CDP_PORT = 0
        QR_PROC = subprocess.Popen(
            [exe, "--app=%s" % QR_URL, "--user-data-dir=%s" % QR_ACTIVE_PROFILE,
             "--remote-debugging-port=0", "--remote-debugging-address=127.0.0.1",
             "--no-first-run", "--no-default-browser-check", "--disable-background-mode",
             "--enable-automation", "--disable-extensions",
             "--disable-features=Translate,msFedCmService", "--window-size=1120,860"]
            + (["--headless=new"] if kind != "official" else []),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        active = os.path.join(QR_ACTIVE_PROFILE, "DevToolsActivePort")
        for _ in range(60):
            try:
                with open(active, encoding="utf-8") as f:
                    port = int(f.readline().strip())
                if 1024 <= port <= 65535 and cdp.alive(port, timeout=0.5):
                    QR_CDP_PORT = port
                    log("official login debug channel ready")
                    return {"opened": True, "reused": False, "cdp": True}
            except (OSError, ValueError):
                pass
            time.sleep(0.25)
        qr_close()
    raise BizError("官方登录窗口的连接未就绪（可能被浏览器策略禁用）。请关闭刚打开的登录窗口后重试；不会读取Cookie文件或要求管理员权限", code="E-LGN-1003")


def _qr_live():
    return bool(QR_CDP_PORT and cdp.alive(QR_CDP_PORT, timeout=1))


def qr_take_cookies():
    if not QR_CDP_PORT:
        return None
    try:
        return cdp.cookies_for_host(QR_CDP_PORT, QR_HOSTS)
    except Exception:
        raise LoginError("官方登录窗口连接中断。请保持登录窗口打开；若已关闭，请重新打开并登录（不读取Cookie文件）")


def _adopt_browser(ck):
    info = JST.adopt_cookies(ck)
    warning = LOGIN_MEMORY.completed(JST, QR_LOGIN_OPTIONS, kind='qr')
    invalidate_partners()
    LAN.invalidate()
    log("official login OK uid=%s" % info.get("uid"))
    with unlocked("qr-close"):    # 不在持 state_lock 时等待 QR_LOCK
        qr_close(wait=False)
    return {"user": info, "cookies": len(ck), "via": "cdp", "warning": warning}


def qr_poll():
    # 与登录浏览器的 CDP 通信在 state_lock 外进行（只持 QR_LOCK）；拿到登录 cookie 后再回锁内采纳。
    with unlocked("qr-poll"):
        with QR_LOCK:
            if QR_CDP_PORT and QR_STARTED and time.monotonic() - QR_STARTED > 600:
                qr_close()
                return {"logged": False, "pending": "登录等待已超时，请刷新二维码或重新打开官方网页登录。"}
            ck = qr_take_cookies()
            if not ck or not ck.get("u_id") or not ck.get("u_co_id"):
                view = qrview.snapshot(QR_CDP_PORT, QR_KIND) if QR_CDP_PORT and QR_KIND != "official" else {}
                return dict(logged=False, **view)
    with state_lock:
        result = _adopt_browser(ck)
    result["logged"] = True
    return result


def qr_close(wait=True):
    """Close only our exact CDP browser. Never kill users' other Edge processes."""
    global QR_PROC, QR_CDP_PORT
    with QR_LOCK:
        port, proc = QR_CDP_PORT, QR_PROC
        QR_CDP_PORT, QR_PROC = 0, None
    def close():
        if port:
            try:
                cdp.command(port, "Browser.close", timeout=2)
            except Exception:
                pass  # Browser.close often closes the socket before replying.
        elif proc and proc.poll() is None:
            # Only our exact launcher, when startup failed before a CDP port existed.
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                pass
    if wait:
        close()
    else:
        threading.Thread(target=close, daemon=True, name="official-login-close").start()
    return bool(port or proc)


def qr_adopt():
    with unlocked("qr-cookies"):
        ck = qr_take_cookies()
    if not ck or not ck.get("u_id"):
        if not QR_CDP_PORT:
            raise LoginError("官方登录窗口还没有打开或已经关闭，请重新打开并完成登录；不会读取Cookie文件")
        raise LoginError("官方窗口尚未登录成功，请先完成验证码/扫码及安全验证，并保持窗口打开")
    return _adopt_browser(ck)


def pick_port(preferred, tries=20):
    """端口被占用时顺延，避免同一台机器多实例互相抢占"""
    for i in range(tries):
        p = preferred + i
        if len(str(p)) > 5:
            break
        s = socket.socket()
        s.settimeout(0.35)
        try:
            s.bind(("127.0.0.1", p))
        except OSError:
            continue
        finally:
            s.close()
        return p
    return preferred


# Native host contract: the port it passed in JST_NATIVE_PORT is busy -> exit with
# this code and the host retries with a new port (no silent fallback scanning, the
# host would otherwise talk to the wrong process).
EXIT_PORT_IN_USE = 75
NATIVE_MUTEX_NAME = "Local\\ReceivingAssistantService"
_NATIVE_MUTEX = None


class StrictHTTPServer(DesktopHTTPServer):
    # Windows SO_REUSEADDR lets a second socket bind a port that is already in use;
    # strict native binding must fail instead, so use exclusive address use there.
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def hold_native_mutex(name=NATIVE_MUTEX_NAME):
    """Create and keep a named Windows mutex for the process lifetime so the native
    host can see that a receiving service is alive. No-op on other platforms."""
    global _NATIVE_MUTEX
    if os.name != "nt" or _NATIVE_MUTEX:
        return _NATIVE_MUTEX
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        handle = kernel32.CreateMutexW(None, False, name)
        if not handle:
            log("创建服务互斥体失败 err=%s" % ctypes.get_last_error())
            return None
        _NATIVE_MUTEX = handle      # never closed: released by the OS when the process exits
    except Exception as e:
        log("创建服务互斥体失败: %s" % e)
    return _NATIVE_MUTEX


def create_http_server(port, native):
    """Native mode binds strictly to the given port or exits with EXIT_PORT_IN_USE;
    standalone mode keeps the old pick_port fallback."""
    if native:
        try:
            return StrictHTTPServer(("127.0.0.1", port), Handler), port
        except OSError as e:
            log("原生模式端口 %d 无法绑定（%s），退出码 %d 交由宿主换端口重试" % (port, e, EXIT_PORT_IN_USE))
            raise SystemExit(EXIT_PORT_IN_USE)
    port = pick_port(port)
    return DesktopHTTPServer(("127.0.0.1", port), Handler), port


def main():
    os.makedirs(DATA, exist_ok=True)
    try:
        os.makedirs(EXPORTS.root(), exist_ok=True)
    except OSError as e:  # 自定义导出目录（如拔掉的 U 盘）不在时不影响启动，导出时再带错误码提示
        log("export dir unavailable: %s" % e)
    global PORT
    native = bool(os.environ.get("JST_NATIVE_PORT"))
    if native:
        hold_native_mutex()
    srv, PORT = create_http_server(PORT, native)
    srv.daemon_threads = False
    if _SERVICE_LEASE:
        _SERVICE_LEASE.publish(PORT)
    threading.Thread(target=watchdog, daemon=True).start()
    WATCH.start()
    CATALOG_SYNC.start()
    BACKUPS.start()
    UPDATER.start()
    REMOTE.service_port = PORT
    REMOTE.start_if_enabled()   # 默认关闭；仅在设置里启用后才监听 [::]
    log("版本 %s；服务已启动 http://127.0.0.1:%d" % (VERSION, PORT))
    log("关闭/最小化网页不会退出服务。退出前请等待保存或生成完成，再在此窗口按 Ctrl+C 或关闭此窗口。日志：data/logs/service.log")
    if os.environ.get("JST_NO_BROWSER") != "1":   # 回归测试时置 1，避免弹窗
        threading.Timer(0.6, lambda: open_browser(PORT)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("收到手动退出指令，等待正在处理的本机请求结束")
    finally:
        WATCH.stop.set()
        try:
            UPDATER.stop()
        except Exception:
            pass
        try:
            REMOTE.stop()
        except Exception:
            pass
        srv.server_close()
        log("本机服务已停止")
        if _SERVICE_LEASE:
            _SERVICE_LEASE.close()


if __name__ == "__main__":
    main()
