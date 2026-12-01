"""本机授权人员人工核查 ERP 无原单后结案。只读 ERP，绝不创建、关联或重发。"""
import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import datetime

from inbound import InboundError, json_text, text
from statelock import keyed
from store import now_str

_SECRET = secrets.token_bytes(32)
TTL = 15 * 60


def permitted(client):
    """授权来自主机进程环境，HTTP / PDA 无法自行授予。无配置即禁止。"""
    identity = (text(client.coid), text(client.uid))
    allowed = {v.strip() for v in os.environ.get('JST_INBOUND_RECONCILERS', '').split(',') if v.strip()}
    return all(identity) and ':'.join(identity) in allowed


class InboundReconciliation:
    def __init__(self, service, source):
        self.service, self.store, self.client, self.source = service, service.store, service.client, source

    def _job(self, sid, job_id):
        if not permitted(self.client):
            raise InboundError('当前ERP身份没有人工结案权限；请由主机管理员授权的人员在本机操作')
        job = self.store.get_inbound(job_id)
        if not job or job['session_id'] != sid:
            raise InboundError('入库记录不属于此来源及收货批次')
        if job['status'] != 'unknown' or text(job['io_id']):
            raise InboundError('仅可结案无原单号的结果未知请求；已关联单据请继续原单，已结案不可重复操作')
        if text(self.client.coid) != job['login_co_id']:
            raise InboundError('请登录原请求所属公司账号后核查结案')
        snap = json.loads(job['snapshot_json'])
        session = self.store.get_session(sid)
        if (not session or snap.get('session_id') != sid or
                any(text(snap.get(k)) != text(session.get(k)) for k in ('po_id', 'owner_co_id', 'auth_co_id'))):
            raise InboundError('原请求与收货批次的采购单或公司范围不一致，不能结案')
        self.service.context(snap)  # 旧记录缺上下文、未登录及全范围哨兵值均拒绝。
        return job, snap

    def _token(self, job, issued):
        state = [self.store.path, self.source, job['id'], job['fingerprint'], job['snapshot_json'],
                 text(self.client.coid), text(self.client.uid), self.service.local_token(job['session_id']), issued]
        return str(issued) + '.' + hmac.new(_SECRET, json_text(state).encode('utf-8'), hashlib.sha256).hexdigest()

    def _scope(self, sid, job_id):
        job, snap = self._job(sid, job_id)
        ident = (text(self.client.coid), text(self.client.uid))
        state = self.service.local_token(sid)
        api = self.service.context(snap)
        # 不使用界面临时选择、缓存或客户端声明作为范围权限依据；查询失败即停止。
        owners, auths = self.client.partners(), self.client.wms_list()
        if not isinstance(owners, list) or not owners or not isinstance(auths, list) or not auths:
            raise InboundError('无法核实当前账号的货主及仓库公司权限')
        ids = lambda rows: {text(r.get('id')) for r in rows if isinstance(r, dict) and text(r.get('id'))}
        if (api.context['owner_co_id'] not in ids(owners) | {ident[0]} or
                api.context['authorize_co_id'] not in ids(auths) | {ident[0]}):
            raise InboundError('当前账号不在原请求的货主／仓库公司授权范围')
        warehouses = api.warehouses()
        if not warehouses or (snap.get('warehouse') and snap['warehouse'] not in warehouses):
            raise InboundError('无法核实原请求仓库范围，请先核查账号和仓库权限')
        if ident != (text(self.client.coid), text(self.client.uid)) or state != self.service.local_token(sid):
            raise InboundError('核查期间身份或收货记录已变化，请重新核查')
        self._job(sid, job_id)
        return job, snap, ident, warehouses

    def preview(self, sid, job_id):
        with keyed(self.service._key(sid)):
            job, snap, ident, warehouses = self._scope(sid, job_id)
            return dict(source=self.source, sid=sid, job_id=job_id, token=self._token(job, int(time.time())),
                        identity=':'.join(ident), created_at=job['created_at'], checked_at=now_str(),
                        scope=dict(po_id=snap['po_id'], owner_co_id=snap['owner_co_id'], auth_co_id=snap['auth_co_id'],
                                   warehouse=snap.get('warehouse'), warehouses=warehouses,
                                   tracking_nos=[b['tracking_no'] for b in snap['batches']]),
                        error=job['error'], snapshot=snap)

    def close(self, sid, job_id, body):
        with keyed(self.service._key(sid)):
            job, snap = self._job(sid, job_id)
            token = body.get('token')
            if not isinstance(token, str) or not token.isascii() or len(token) > 100:
                raise InboundError('请先读取待结案原请求并核查')
            try:
                issued = int(token.split('.')[0])
            except (AttributeError, TypeError, ValueError):
                raise InboundError('请先读取待结案原请求并核查')
            if (not 0 <= time.time() - issued <= TTL or
                    not hmac.compare_digest(token, self._token(job, issued))):
                raise InboundError('核查预览已过期，或身份／记录已变化，请重新核查')
            if body.get('confirmed') is not True or body.get('no_order') is not True:
                raise InboundError('请明确确认ERP查无原单，仅结案此请求')
            evidence = {}
            for field, label, minimum, maximum in [('search_scope', '核查范围', 5, 1000), ('basis', '核查依据', 10, 2000)]:
                value = body.get(field)
                if (not isinstance(value, str) or not minimum <= len(value.strip()) <= maximum or
                        any(ord(c) < 32 and c not in '\n\r\t' for c in value)):
                    raise InboundError('%s需填写%d到%d字的明确记录' % (label, minimum, maximum))
                evidence[field] = value.strip()
            try:
                start, end, created = [datetime.strptime(text(v), '%Y-%m-%d %H:%M:%S') for v in
                                       (body.get('checked_from'), body.get('checked_at'), job['created_at'])]
            except (ValueError, TypeError):
                raise InboundError('核查时间请填写本机时间 YYYY-MM-DD HH:MM:SS')
            if not start <= created <= end <= datetime.now():
                raise InboundError('ERP查询时间范围必须覆盖原请求创建时间，核查时间不能在未来')
            self._scope(sid, job_id)  # 提交时再次联网校验权限，仍无任何 ERP 写入。
            if not 0 <= time.time() - issued <= TTL or not hmac.compare_digest(token, self._token(job, issued)):
                raise InboundError('核查期间身份或记录已变化，请重新核查')
            evidence.update(source=self.source, sid=sid, job_id=job_id, result='erp_not_created',
                            checked_from=body['checked_from'], checked_at=body['checked_at'], closed_at=now_str(),
                            login_co_id=text(self.client.coid), login_uid=text(self.client.uid),
                            actor='电脑端 / ERP:' + text(self.client.coid) + ':' + text(self.client.uid),
                            original_fingerprint=job['fingerprint'], scope=snap)
            self.store.close_unknown_inbound(job_id, evidence)
            return self.store.get_inbound(job_id)
