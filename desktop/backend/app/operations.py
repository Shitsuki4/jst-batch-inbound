"""Append-only notes and durable PDA receipt request journal."""
import csv
import hashlib
import io
import json
import time
from datetime import datetime
from inventory import number
from reconciliation import is_supervisor, require_supervisor, migrate, resolution
from statelock import keyed


def identifier(value):
    return isinstance(value, str) and len(value) == 32 and all(c in "0123456789abcdef" for c in value)


def required_text(body, key, limit=2000):
    value = body.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError("%s 需填写1到%d字" % (key, limit))
    return value.strip()

class Operations:
    def __init__(self, store, client, inventory):
        self.store = store
        self.db, self.client, self.inventory = store.db, client, inventory
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS operation_note (
          id INTEGER PRIMARY KEY, kind TEXT NOT NULL, ref TEXT NOT NULL,
          login_co_id TEXT NOT NULL, login_uid TEXT NOT NULL, actor TEXT NOT NULL,
          text TEXT NOT NULL, created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS pda_request (
          id TEXT PRIMARY KEY, login_co_id TEXT NOT NULL, login_uid TEXT NOT NULL,
          actor TEXT NOT NULL, path TEXT NOT NULL, digest TEXT NOT NULL,
          status TEXT NOT NULL, response TEXT, created REAL NOT NULL);
        UPDATE pda_request SET status='unknown' WHERE status='sending';
        """)
        columns = {r["name"] for r in self.db.execute("PRAGMA table_info(pda_request)")}
        if "context_json" not in columns:
            self.db.execute("ALTER TABLE pda_request ADD COLUMN context_json TEXT NOT NULL DEFAULT '{}'")
        self.db.commit()
        migrate(self.db)

    def identity(self):
        if not self.client.uid or not self.client.coid:
            raise ValueError("请先在电脑端登录聚水潭")
        return str(self.client.coid), str(self.client.uid)

    def rows(self, review=False):
        co, uid = self.identity()
        out = []
        for j in self.inventory.history(review=review):
            out.append(self._inventory_row(j))
        for r in self.db.execute("SELECT * FROM inbound_job WHERE login_co_id=? ORDER BY id DESC LIMIT 100", (co,)):
            s = json.loads(r["snapshot_json"])
            out.append({"kind":"inbound", "ref":str(r["id"]), "sid":r["session_id"], "status":r["status"],
                "title":"采购单 " + str(s.get("po_id", "")) + " / 入库单 " + (r["io_id"] or ("已结案无原单" if r['status'] == 'closed_no_order' else "待核实")),
                "scope":str(s.get("owner_co_id", "")) + " / " + str(s.get("auth_co_id", "")) + " / " + str((s.get("warehouse") or {}).get("name", "旧版原仓库")),
                "detail": "实收生成待入库单；未自动确认入库", "error":r["error"],
                "actor":"ERP公司 " + co, "created":r["created_at"]})
            closure = self.db.execute('SELECT evidence_json FROM inbound_closure WHERE job_id=?', (r['id'],)).fetchone()
            if closure:
                c = json.loads(closure['evidence_json'])
                out[-1]['detail'] = 'ERP查无原单人工结案；未重发。核查范围：%s；时间：%s 至 %s；依据：%s；结案人：%s；结案时间：%s' % (c['search_scope'], c['checked_from'], c['checked_at'], c['basis'], c['actor'], c['closed_at'])
        account, args = "login_co_id=?", [co]
        if not (review and is_supervisor(self.client)):
            account += " AND login_uid=?"
            args.append(uid)
        requests = self.db.execute("SELECT * FROM pda_request WHERE (" + account + ") AND "
            "(status IN ('sending','unknown') OR id IN (SELECT id FROM pda_request WHERE (" + account + ") "
            "AND status='closed' ORDER BY created DESC,id LIMIT 100)) "
            "ORDER BY (status IN ('sending','unknown')) DESC,created DESC,id", args + args).fetchall()
        out.extend(self._receipt_row(dict(r)) for r in requests)
        for r in out:
            self._notes(r, co)
        return out

    def _notes(self, row, co):
        row["notes"] = [dict(n) for n in self.db.execute(
            "SELECT actor,text,created FROM operation_note WHERE kind=? AND ref=? AND login_co_id=? ORDER BY id",
            (row["kind"], row["ref"], co))]
        return row

    @staticmethod
    def _inventory_row(job):
        s = job["snapshot"]
        return {"kind": "inventory", "ref": job["token"], "status": job["status"],
            "title": s["sku_id"], "scope": s["owner"] + " / " + s["auth"] + " / " + s["warehouse"],
            "detail": s["old_qty"] + " → " + s["target_qty"], "error": job["error"],
            "actor": s.get("actor", "旧版电脑端记录"), "created": job["created"],
            "snapshot": s, "resolution": job.get("resolution")}

    def _receipt_row(self, row):
        context = json.loads(row["context_json"])
        return {"kind": "receipt", "ref": row["id"], "status": row["status"], "title": "PDA收货请求",
            "scope": row["path"], "detail": "先核对本地实收明细，不要重新扫描同一件",
            "error": "已人工对账结案；原请求永不重放" if row["status"] == "closed" else "处理结果待人工核实",
            "actor": row["actor"], "created": row["created"], "context": context,
            "resolution": resolution(self.db, "receipt", row["id"], row["login_co_id"])}

    def detail(self, kind, ref, review=False):
        co, uid = self.identity()
        if kind == "inventory":
            result = self._inventory_row(self.inventory.get(ref, review=review))
        elif kind == "receipt":
            row = self.db.execute("SELECT * FROM pda_request WHERE id=?", (ref,)).fetchone()
            if (not row or row["login_co_id"] != co or
                    (row["login_uid"] != uid and not (review and is_supervisor(self.client)))):
                raise ValueError("记录不存在或不属于当前登录范围")
            result = self._receipt_row(dict(row))
            result["response"] = json.loads(row["response"]) if row["response"] else None
            context = result["context"]
            sid = context.get("sid")
            if sid:
                # Local current receipt only. Never query ERP or change counted quantities.
                result["receipt"] = self.store.get_session(sid)
                result["lines"] = [dict(r) for r in self.db.execute(
                    "SELECT * FROM line WHERE session_id=? AND (? IS NULL OR batch_id=?)",
                    (sid, context.get("batch_id"), context.get("batch_id")))]
        else:
            raise ValueError("不支持的记录类型")
        return self._notes(result, co)

    def note(self, kind, ref, text, actor):
        co, uid = self.identity()
        text = str(text).strip()
        if not text or len(text) > 1000:
            raise ValueError("备注需为1到1000字")
        if kind == "inbound":
            if not any(r["kind"] == kind and r["ref"] == ref for r in self.rows()):
                raise ValueError("记录不存在或不属于当前登录范围")
        else:
            self.detail(kind, ref)
        with self.db:
            self.db.execute("INSERT INTO operation_note(kind,ref,login_co_id,login_uid,actor,text,created) VALUES(?,?,?,?,?,?,?)",(kind,ref,co,uid,actor,text,time.time()))

    def export(self):
        f=io.StringIO(newline="")
        w=csv.writer(f)
        w.writerow(["类型","记录ID","状态","商品或单号","操作范围","数量/说明","提示","操作端","时间","核实备注","结案审计"])
        from exportfiles import csv_cell
        def cell(v):
            return csv_cell(str(v))
        for r in self.rows(review=True):
            w.writerow([cell(r.get(k,"")) for k in ("kind","ref","status","title","scope","detail","error","actor","created")] + [cell(" | ".join(n["actor"]+": "+n["text"] for n in r["notes"])), cell(json.dumps(r.get("resolution"), ensure_ascii=False))])
        return ("\ufeff"+f.getvalue()).encode("utf-8")

    def reserve(self, request_id, path, body, actor, device=None):
        co, uid=self.identity()
        if not identifier(request_id):
            raise ValueError("缺少有效请求编号")
        digest=hashlib.sha256((path+json.dumps(body,sort_keys=True,ensure_ascii=False)).encode()).hexdigest()
        old=self.request(request_id, missing_ok=True)
        if old:
            if old["digest"]!=digest:
                raise ValueError("请求编号不可用于不同内容")
            return old
        # Clearing browser storage or minting a new request ID must not bypass a
        # device's unresolved receipt. Other known devices remain independent.
        device_id = (device or {}).get("id")
        for pending in self.db.execute("SELECT actor,context_json FROM pda_request WHERE login_co_id=? AND login_uid=? "
                                       "AND status IN ('sending','unknown')", (co, uid)):
            original_device = json.loads(pending["context_json"]).get("device") or {}
            if not original_device.get("id") or not device_id or original_device["id"] == device_id:
                raise ValueError("该设备仍有未结案的收货请求，请先查询原请求并由主管结案；更换请求编号不能解锁")
        sid, bid = body.get("sid"), body.get("batch_id")
        session = self.store.get_session(sid) if sid else None
        batch = self.db.execute("SELECT id,session_id,tracking_no FROM batch WHERE id=?", (bid,)).fetchone() if bid else None
        context = {k: body.get(k) for k in ("sid", "batch_id", "tracking_no", "code", "qty", "item") if k in body}
        context["device"] = device or {"name": actor}
        context["receipt"] = {k: session.get(k) for k in ("id", "po_id", "owner_co_id", "auth_co_id")} if session else None
        context["batch"] = dict(batch) if batch else None
        with self.db:
            self.db.execute("INSERT INTO pda_request(id,login_co_id,login_uid,actor,path,digest,status,response,created,context_json) "
                "VALUES(?,?,?,?,?,?,?,NULL,?,?)", (request_id,co,uid,actor,path,digest,"sending",time.time(),json.dumps(context, ensure_ascii=False)))
        return None

    def request(self, request_id, missing_ok=False):
        co,uid=self.identity()
        r=self.db.execute("SELECT * FROM pda_request WHERE id=?",(request_id,)).fetchone()
        if not r:
            if missing_ok: return None
            return {"status":"not_received", "id":request_id}
        if (r["login_co_id"],r["login_uid"])!=(co,uid):
            raise ValueError("请求不属于当前账号")
        result = dict(r)
        result["resolution"] = resolution(self.db, "receipt", request_id, co)
        return result

    def finish(self, request_id, response):
        with self.db:
            self.db.execute("UPDATE pda_request SET status='done',response=? WHERE id=? AND status='sending'",(json.dumps(response,ensure_ascii=False),request_id))

    def reconcile(self, body, actor):
        """One atomic local close + immutable audit; never calls submit/verify/ERP."""
        require_supervisor(self.client)
        kind, ref, request_id = body.get("kind"), body.get("ref"), body.get("request_id")
        if kind not in ("receipt", "inventory") or not identifier(ref) or not identifier(request_id):
            raise ValueError("记录类型、记录编号或结案请求编号无效")
        # Share the inventory submit/verify lock. A live sending operation cannot be closed.
        with keyed(("inventory" if kind == "inventory" else "pda-request", ref)):
            require_supervisor(self.client)  # login may have changed while waiting for the lock
            co, uid = self.identity()
            if body.get("confirmed") is not True:
                raise ValueError("请明确确认：结案仅登记对账，不重放扫码、不修改实收或ERP库存")
            payload = {k: required_text(body, k) for k in ("basis", "check_scope", "checked_at")}
            try:
                checked = datetime.fromisoformat(payload["checked_at"].replace("Z", "+00:00"))
                if checked.tzinfo is None or checked.timestamp() > time.time() + 300:
                    raise ValueError()
            except (ValueError, OverflowError):
                raise ValueError("核查时间需包含时区且不能晚于当前时间")
            payload["result"] = body.get("result")
            if kind == "inventory":
                if payload["result"] not in ("applied", "not_applied", "other"):
                    raise ValueError("请选择盘点实际结果")
                qty = number(body.get("actual_qty"))
                if qty < 0 or qty > number("9999999999.9999"):
                    raise ValueError("实际核实库存数量超出范围")
                payload["actual_qty"] = str(qty)
                payload["erp_reference"] = required_text(body, "erp_reference", 1000)
            elif payload["result"] not in ("counted", "not_counted"):
                raise ValueError("请选择已计数或未计数")
            else:
                # Legacy rows predate request snapshots: require an explicit local receipt link.
                row = self.db.execute("SELECT * FROM pda_request WHERE id=? AND login_co_id=?", (ref, co)).fetchone()
                if not row:
                    raise ValueError("记录不存在或不属于当前登录范围")
                context = json.loads(row["context_json"])
                if context.get("sid"):
                    payload["receipt"] = context
                else:
                    try:
                        sid, bid = int(body.get("sid") or 0), int(body.get("batch_id") or 0)
                    except (ValueError, TypeError):
                        raise ValueError("旧版请求需填写原收货单和物流子批次ID")
                    prior = resolution(self.db, kind, ref, co)
                    if prior:
                        # A retry uses the immutable link, even if the receipt was
                        # subsequently renamed/archived. Never reconstruct old audit.
                        saved = prior["evidence"]["receipt"]
                        if (sid, bid) != (saved["sid"], saved["batch_id"]):
                            raise ValueError("该记录已结案，不能覆盖原收货关联")
                        payload["receipt"] = saved
                    else:
                        session = self.store.get_session(sid)
                        batch = self.db.execute("SELECT id,session_id,tracking_no FROM batch WHERE id=? AND session_id=?", (bid, sid)).fetchone()
                        if not session or not batch:
                            raise ValueError("旧版请求需关联可查的原收货单和物流子批次，并在依据中说明关联方法")
                        payload["receipt"] = {"sid": sid, "batch_id": bid, "po_id": session["po_id"],
                            "tracking_no": batch["tracking_no"], "legacy_manual_link": True, "device": row["actor"]}
            encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
            table, key = ("inventory_op", "token") if kind == "inventory" else ("pda_request", "id")
            with self.db:
                old = resolution(self.db, kind, ref, co)
                used = self.db.execute("SELECT kind,ref FROM operation_resolution WHERE request_id=?", (request_id,)).fetchone()
                if used and (used["kind"], used["ref"]) != (kind, ref):
                    raise ValueError("结案请求编号已用于另一条记录")
                if old:
                    if old["evidence"] != payload:
                        raise ValueError("该记录已结案，不能覆盖原结论或核实依据")
                    return old
                original = self.db.execute("SELECT * FROM " + table + " WHERE " + key + "=? AND login_co_id=?", (ref, co)).fetchone()
                if not original or original["status"] != "unknown":
                    raise ValueError("仅可结案本公司结果未知的记录；提交中或已完成记录不能人工解锁")
                now = time.time()
                self.db.execute("INSERT INTO operation_resolution VALUES(?,?,?,?,?,?,?,?,?)", (kind, ref, request_id, co, uid,
                    actor, encoded, json.dumps(dict(original), ensure_ascii=False, sort_keys=True), now))
                changed = self.db.execute("UPDATE " + table + " SET status='closed' WHERE " + key + "=? AND status='unknown'", (ref,))
                if changed.rowcount != 1:
                    raise ValueError("记录状态已变化，请重新核查")
                if kind == "inventory":
                    self.db.execute("UPDATE inventory_op SET updated=? WHERE token=?", (now, ref))
                    self.db.execute("UPDATE inventory_op SET status='stale',updated=?,error='该明细已人工对账，请重新查询预览' "
                        "WHERE identity=? AND status='preview'", (now, original["identity"]))
            return resolution(self.db, kind, ref, co)
