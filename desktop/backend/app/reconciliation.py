"""Local, opt-in supervisor authority and immutable reconciliation evidence.

JST_RECONCILE_SUPERVISORS is a comma-separated list of exact ERP company:uid
pairs, configured by the host administrator, never by a PDA or request body.
An unset/invalid allowlist grants nobody authority. This module never calls ERP.
"""
import json
import os


def is_supervisor(client):
    co, uid = str(client.coid or ""), str(client.uid or "")
    if not co or not uid:
        return False
    allowed = os.environ.get("JST_RECONCILE_SUPERVISORS", "").split(",")
    return co + ":" + uid in {v.strip() for v in allowed if v.strip().count(":") == 1}


def require_supervisor(client):
    if not is_supervisor(client):
        raise PermissionError("当前ERP账号没有人工对账结案权限，请由本机管理员配置主管账号")


def migrate(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS operation_resolution (
          kind TEXT NOT NULL, ref TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE,
          login_co_id TEXT NOT NULL, login_uid TEXT NOT NULL, actor TEXT NOT NULL,
          payload_json TEXT NOT NULL, original_json TEXT NOT NULL, created REAL NOT NULL,
          PRIMARY KEY(kind,ref));
        CREATE TRIGGER IF NOT EXISTS operation_resolution_no_update
          BEFORE UPDATE ON operation_resolution BEGIN
          SELECT RAISE(ABORT,'reconciliation audit is append-only'); END;
        CREATE TRIGGER IF NOT EXISTS operation_resolution_no_delete
          BEFORE DELETE ON operation_resolution BEGIN
          SELECT RAISE(ABORT,'reconciliation audit is append-only'); END;
    """)
    db.commit()


def resolution(db, kind, ref, co):
    row = db.execute("SELECT * FROM operation_resolution WHERE kind=? AND ref=? AND login_co_id=?",
                     (kind, ref, str(co))).fetchone()
    if not row:
        return None
    result = dict(row)
    result["evidence"] = json.loads(result.pop("payload_json"))
    result["original"] = json.loads(result.pop("original_json"))
    return result
