"""Stage05H1 W785 calibration snapshot review, with SQLite and Firebird transaction guards.

Snapshots are immutable. Review status is stored in snapshot STATUS and every state
transition has a separate append-only audit event. No LIMS writes or sample approval.
"""
import hashlib
import json
import math
import uuid
from datetime import datetime

from sqlalchemy import Column, DateTime, MetaData, String, Table, select, and_, func, text, inspect
from database import SessionLocal
from services.w785_calculation_service import calculation_table
from services.w785_calibration_service import calibration_table

meta = MetaData()
review_table = Table('PHYON_W785_CAL_REVIEW_HISTORY', meta,
    Column('EVENT_ID', String(36), primary_key=True),
    Column('CALIBRATION_ID', String(36), nullable=False),
    Column('SNAPSHOT_ID', String(36), nullable=False),
    Column('EVENT', String(20), nullable=False),
    Column('FROM_STATUS', String(32), nullable=False),
    Column('TO_STATUS', String(32), nullable=False),
    Column('ACTOR_ID', String(80), nullable=False),
    Column('ACTOR_NAME', String(120), nullable=False),
    Column('REASON', String(500), nullable=False),
    Column('SNAPSHOT_SHA256', String(64), nullable=False),
    Column('CREATED_AT', DateTime, nullable=False))

class W785ReviewError(ValueError):
    pass


def _check_sqlite(db):
    if db.get_bind().dialect.name != 'sqlite':
        raise W785ReviewError('Stage05H1 只允許開發 SQLite；Firebird 目前未啟用 W785 審核。')


def initialize_schema():
    db = SessionLocal()
    try:
        _check_sqlite(db)
        review_table.create(bind=db.get_bind(), checkfirst=True)
    finally:
        db.close()


def _id(raw):
    s = str(raw or '').strip()
    if not s or len(s) > 80:
        raise W785ReviewError('缺少有效操作人員識別。')
    return s


def _name(raw, fallback):
    return str(raw or fallback).strip()[:120]


def _get_row(db, calibration_id, snapshot_id):
    row = db.execute(select(calculation_table).where(and_(
        calculation_table.c.CALIBRATION_ID == calibration_id,
        calculation_table.c.SNAPSHOT_ID == snapshot_id))).mappings().first()
    if row is None:
        raise W785ReviewError('找不到該檢量線的計算版本。')
    return row


def _evaluate_scope(snapshot, calibration):
    """Fail-closed review against published method/compound-map snapshot, not legacy hardcoded xylene field."""
    from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
    from flask import current_app, has_app_context
    from services.compound_map_review_service import current, evidence, CompoundReviewError

    from services.w785_raw_revision_service import source_matches
    problems = []
    excluded = {}
    if not source_matches(snapshot, calibration):
        problems.append("計算快照與目前原始資料不一致，請重新計算")
    if snapshot.get('status') != 'CALCULATED_UNAPPROVED' or snapshot.get('approval_enabled') is not False:
        problems.append('計算快照不是原始未核定試算狀態')
    if snapshot.get('acquisition_mode') != calibration.get('acquisition_mode'):
        problems.append('試算快照與檢量線 SCAN／SIM 模式不一致')
    if not snapshot.get('standards_sha256') or len(snapshot['standards_sha256']) != 6:
        problems.append('標準點來源 SHA-256 不完整')
    if not snapshot.get('icv_sha256'):
        problems.append('缺少 ICV 來源 SHA-256')
    if snapshot.get('format_version', 0) < 3:
        problems.append('舊版檢量線計算快照需重算')

    settings = snapshot.get('rf_point_settings') or {}
    if settings.get('source') != 'PUBLISHED_COMPOUND_CSV':
        problems.append('尚未使用正式發布的化合物標準點設定，需重新計算')
    if snapshot.get('is_concentration_ug_l') != 5.0 or snapshot.get('ss_concentration_ug_l') != 5.0:
        problems.append('內標與擬似標準品濃度必須均為 5 µg/L')
    rounding = snapshot.get('scientific_rounding') or {}
    if rounding.get('rt_mean_digits') != 3 or rounding.get('rt_sample_digits') != 3:
        problems.append('R.T. 平均及 ICV 精度尚未採用三位小數，需重新計算')

    method = snapshot.get('method_snapshot') or {}
    try:
        rsd_max = float(method['W785_RF_RSD_MAX_PCT'])
        icv_max = float(method['W785_ICV_ERROR_MAX_PCT'])
        rt_tol = float(method['W785_RT_FIXED_TOLERANCE_MIN'])
        levels = [Decimal(v.strip()) for v in method['CALIBRATION_VALUES'].split('|')]
        if not all(math.isfinite(v) and v>0 for v in (rsd_max,icv_max,rt_tol)) or rt_tol != 0.03:
            raise ValueError('invalid limits')
        if len(levels) != 6 or any(not x.is_finite() or x <= 0 for x in levels):
            raise ValueError('wrong standard levels')
    except (KeyError, ValueError, TypeError, InvalidOperation):
        problems.append('無法驗證快照的方法設定與六點濃度')
        rsd_max = icv_max = rt_tol = None
        levels = []

    map_rows = snapshot.get('mapping_snapshot') or []
    map_by_name = {str(x.get('AGILENT_NAME') or '').strip().casefold(): x for x in map_rows if isinstance(x, dict)}
    results = snapshot.get('results') or []
    if len(results) != 65 or len(map_by_name) != 65:
        problems.append('化合物結果／快照對照不是完整 65 項')
    xy = map_by_name.get('m-xylene & p-xylene')
    if not xy or str(xy.get('CAL_CONC_FACTOR') or '').strip() not in ('2', '2.0'):
        problems.append('m-Xylene & p-Xylene 的化合物設定濃度倍率須為 2')
    published_hash = snapshot.get('mapping_source_sha256')
    if not isinstance(published_hash, str) or len(published_hash) != 64:
        problems.append('檢量線快照沒有可追溯的正式化合物 CSV SHA-256')
    if has_app_context():
        try:
            _, _, live_map = current(current_app.root_path)
            if live_map['sha256'] != published_hash:
                problems.append('正式化合物 CSV 已更新；請用最新核定設定重新計算')
            for row in live_map['rows']:
                if str(row.get('COMPOUND_ROLE') or '').upper() in ('IS', 'SS') and row.get('REVIEW_STATUS') == 'APPROVED':
                    if not evidence(current_app.root_path, row['COMPOUND_ID']):
                        problems.append(row['AGILENT_NAME'] + '：尚無獨立化合物核定稽核證據')
        except (CompoundReviewError, OSError, ValueError) as exc:
            problems.append('無法驗證正式化合物設定及核定歷程：' + str(exc))
    else:
        problems.append('無法取得正式化合物設定的驗證環境')

    if snapshot.get('mapping_review_pending_count', 1) != 0:
        problems.append('快照中仍有化合物主檔／內標對應未核定，需重新計算')

    by_compound = {str(r.get('compound') or '').strip().casefold(): r for r in results}
    if len(results)!=65 or len(by_compound)!=65 or len(map_rows)!=65 or set(by_compound) != set(map_by_name):
        problems.append('快照計算結果與化合物對照名稱不一致')

    from collections import Counter
    if Counter(r.get('role') for r in results) != {'TARGET':62,'IS':1,'SS':2}:
        problems.append('TARGET／IS／SS 清單不完整')
    for r in results:
        name = str(r.get('compound') or '?')
        row = map_by_name.get(name.casefold())
        if row is None:
            continue
        role = str(row.get('COMPOUND_ROLE') or '').strip().upper()
        if str(r.get('role') or '').upper() != role:
            problems.append(name + '：計算角色與化合物主檔不一致')
        if str(r.get('mapping_status') or '').strip().upper() != 'APPROVED' or str(row.get('REVIEW_STATUS') or '').strip().upper() != 'APPROVED':
            problems.append(name + '：化合物對照尚未核定')
        try:
            start = int(row.get('CAL_START_STD'))
            factor = Decimal(str(row.get('CAL_CONC_FACTOR')))
            if role not in ('IS', 'SS', 'TARGET') or (role == 'TARGET' and start not in (1, 2)) or (role != 'TARGET' and start != 1):
                raise ValueError()
            if not factor.is_finite() or factor <= 0:
                raise ValueError()
        except (TypeError, ValueError, InvalidOperation):
            problems.append(name + '：起始點／濃度倍率無效')
            continue
        if role == 'TARGET':
            expected_n = 7 - start
            if r.get('exclude_std1') != (start == 2) or not math.isclose(float(r.get('concentration_multiplier', 0)), float(factor), abs_tol=1e-10):
                problems.append(name + '：標準點或濃度倍率與正式設定不符')
        else:
            expected_n = 6 if role == 'SS' else 0
        points = r.get('points') or []
        if len(points) != 6:
            problems.append(name + '：STD 點數不是六筆原始資料')
        else:
            for idx, point in enumerate(points):
                included = role != 'TARGET' or idx + 1 >= start
                if point.get('rf_included') is not included:
                    problems.append(name + '：STD' + str(idx+1) + ' 納入狀態不符')
                    continue
                if levels:
                    expected_conc = Decimal('5') if role in ('IS','SS') else levels[idx] * factor
                    if not math.isclose(float(point.get('nominal_ug_l', -1)), float(expected_conc), abs_tol=1e-9):
                        problems.append(name + '：STD' + str(idx+1) + ' 標準濃度不符')
        def local_failure(message):
            if role == 'TARGET':
                excluded.setdefault(name, []).append(message)
            else:
                problems.append(name + '：' + message)
        if role != 'IS':
            if r.get('rf_point_count') != expected_n or sum(p.get('rf') is not None for p in points) != expected_n:
                problems.append(name + '：有效 RF 點數不符合設定')
            rsd = r.get('rf_rsd_pct')
            if rsd_max is None or rsd is None or not math.isfinite(float(rsd)) or float(rsd) >= rsd_max or r.get('rf_pass') is not True:
                local_failure('RF RSD 不符合')
            q = r.get('icv') or {}
            err = q.get('relative_error_pct')
            if icv_max is None or err is None or not math.isfinite(float(err)) or abs(float(err)) > icv_max or q.get('pass') is not True:
                local_failure('ICV 不符合')
        q = r.get('icv') or {}
        if role == 'IS' and q.get('area_in_50_150') is not True:
            problems.append(name + '：ICV 內標面積不符合')
        if role != 'IS':
            mean_rf = r.get('rf_mean')
            if mean_rf is None or not math.isfinite(float(mean_rf)) or float(mean_rf)<=0:
                local_failure('平均 RF 無效')
        if q.get('rt_in_fixed') is not True:
            local_failure('ICV R.T. 不符合')
        bounds = r.get('rt_fixed_min') or []
        try:
            avg = float(r['rt_mean_min'])
            if rt_tol is None or len(bounds) != 2 or not math.isclose(float(bounds[0]), avg-rt_tol, abs_tol=1e-6) or not math.isclose(float(bounds[1]), avg+rt_tol, abs_tol=1e-6):
                problems.append(name + '：R.T. 三位平均值／固定允差不一致')
        except (KeyError, TypeError, ValueError):
            problems.append(name + '：R.T. 平均值或上下限缺失')
    targets = sorted(r['compound'] for r in results if r.get('role')=='TARGET')
    eligible = [name for name in targets if name not in excluded] if not problems else []
    if not eligible and not problems:
        problems.append('無符合的 TARGET 可核定')
    return dict(ready=not problems, count=len(problems), issues=problems,
                targets=targets, eligible=eligible, excluded=excluded)


def _evaluate(snapshot, calibration):
    return _evaluate_scope(snapshot, calibration)['issues']


# These reason masks persist exactly which existing scientific checks failed.
SCOPE_REASONS = ('RF RSD 不符合','ICV 不符合','ICV R.T. 不符合','平均 RF 無效')


def scope_token(scope):
    # The APPROVE event already binds the evidence to the scientific SHA-256.
    # Bit order is the exact sorted TARGET names in that immutable payload.
    targets = scope['targets']
    allowed = set(scope['eligible'])
    excluded = scope['excluded']
    if len(targets)!=62 or len(set(targets))!=62 or not scope['ready'] or not allowed or allowed | set(excluded) != set(targets) or allowed & set(excluded):
        raise W785ReviewError('核定範圍無效')
    mask = sum(1 << i for i, name in enumerate(targets) if name in allowed)
    reasons = [sum(1 << i for i,name in enumerate(targets) if code in excluded.get(name,[])) for code in SCOPE_REASONS]
    combined = 0
    for value in reasons: combined |= value
    if combined != ((1<<62)-1) ^ mask:
        raise W785ReviewError('未核定範圍與原因不符')
    return 'SCOPE05H2:' + ':'.join(format(v,'016x') for v in [mask]+reasons)


def stored_scope(snapshot, digest, events):
    targets = sorted(r['compound'] for r in snapshot.get('results',[]) if r.get('role')=='TARGET')
    invalid = dict(eligible=[], excluded=targets, excluded_reasons={}, valid=False, legacy=False, event_id=None)
    clean = {k:v for k,v in snapshot.items() if k not in ('_source_snapshot_sha256','_source_review_status','_source_approval_scope')}
    try:
        actual = hashlib.sha256(json.dumps(clean,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode('utf-8')).hexdigest()
    except (ValueError,TypeError):
        return invalid
    if actual != digest or len(targets)!=62 or len(set(targets))!=62:
        return invalid
    approvals = [e for e in events if e['event']=='APPROVE' and e['snapshot_sha256']==digest and e.get('from_status')=='UNDER_REVIEW' and e.get('to_status')=='APPROVED']
    if not approvals:
        return invalid
    # Re-approval after a valid revocation can retain the same scientific hash.
    approvals.sort(key=lambda e:e['created_at'], reverse=True)
    if len(approvals)>1 and approvals[0]['created_at']==approvals[1]['created_at']:
        return invalid
    event = approvals[0]
    reason = event['reason'] or ''
    legacy = not reason
    limit = (1<<62)-1
    reasons = []
    try:
        if legacy:
            # Historical all-target approval, not a new evaluation or authorization.
            mask = limit
        else:
            parts = reason.split(':')
            if len(parts)!=6 or parts[0]!='SCOPE05H2' or any(len(v)!=16 for v in parts[1:]):
                raise ValueError('unknown scope')
            mask,*reasons = [int(v,16) for v in parts[1:]]
            combined=0
            for value in reasons:
                if not 0<=value<=limit: raise ValueError('invalid reason mask')
                combined |= value
            if combined != limit ^ mask: raise ValueError('reason mask mismatch')
        if not 0 < mask <= limit: raise ValueError('invalid scope')
    except (ValueError,TypeError):
        return invalid
    excluded = [n for i,n in enumerate(targets) if not mask & (1<<i)]
    return dict(eligible=[n for i,n in enumerate(targets) if mask & (1<<i)],
                excluded=excluded, excluded_reasons={n:[code for code,value in zip(SCOPE_REASONS,reasons) if value & (1<<i)] for i,n in enumerate(targets) if n in excluded},
                valid=True,legacy=legacy,event_id=event['event_id'])


def read_scope_in_session(db, calibration_id, snapshot_id, digest, snapshot):
    # Historical evidence only. Callers must check current row status separately.
    events = [{k.lower():v for k,v in row.items()} for row in db.execute(select(review_table).where(
        review_table.c.CALIBRATION_ID==calibration_id,review_table.c.SNAPSHOT_ID==snapshot_id)).mappings()]
    return stored_scope(snapshot,digest,events)


def read_approved_scope(calibration_id, snapshot_id, digest, snapshot):
    db = SessionLocal()
    try:
        return read_scope_in_session(db,calibration_id,snapshot_id,digest,snapshot)
    finally:
        db.close()


def review_readiness(calibration_id, snapshot_id):
    db = SessionLocal()
    try:
        from services.w785_transaction import database_kind
        database_kind(db.get_bind())
        row = _get_row(db, calibration_id, snapshot_id)
        cal = db.execute(select(calibration_table).where(calibration_table.c.CALIBRATION_ID == calibration_id)).mappings().first()
        if not cal:
            raise W785ReviewError('找不到檢量線原始資料。')
        p = json.loads(bytes(row['PAYLOAD']).decode('utf-8'))
        calibration = json.loads(bytes(cal['PAYLOAD']).decode('utf-8'))
        if hashlib.sha256(bytes(row['PAYLOAD'])).hexdigest() != row['INPUT_SHA256']:
            raise W785ReviewError('計算快照內容雜湊與資料庫不符；禁止審核。')
        return _evaluate_scope(p, calibration)
    finally:
        db.close()


def list_review_events(calibration_id):
    db = SessionLocal()
    try:
        from services.w785_transaction import database_kind
        database_kind(db.get_bind())
        return [{k.lower(): v for k,v in r.items()} for r in db.execute(
            select(review_table).where(review_table.c.CALIBRATION_ID == calibration_id)
            .order_by(review_table.c.CREATED_AT.desc())).mappings().all()]
    finally:
        db.close()


def _sample_reference_count(db, snapshot_id):
    """Conservatively refuse withdrawal when a sample calculation uses this calibration.

    No cascading updates or deletes are performed. An absent legacy table has zero
    references; an unexpected DB/schema error fails closed in the caller transaction.
    """
    name = 'PHYON_W785_SAMPLE_CALC_SNAPSHOT'
    from services.w785_transaction import missing_tables, database_kind
    if missing_tables(db, name):
        if database_kind(db.get_bind()) == 'firebird':
            raise W785ReviewError('缺少樣品試算表，禁止撤銷。')
        return 0
    return int(db.execute(text(
        'SELECT COUNT(*) FROM "PHYON_W785_SAMPLE_CALC_SNAPSHOT" '
        'WHERE "CALIBRATION_SNAPSHOT_ID" = :snapshot_id'
    ), {'snapshot_id': snapshot_id}).scalar() or 0)


def _revocation_requester(db, calibration_id, snapshot_id):
    """Find the latest request, not an arbitrary user-supplied claimant."""
    return db.execute(select(review_table.c.ACTOR_ID).where(and_(
        review_table.c.CALIBRATION_ID == calibration_id,
        review_table.c.SNAPSHOT_ID == snapshot_id,
        review_table.c.EVENT == 'REVOKE_REQUEST'
    )).order_by(review_table.c.CREATED_AT.desc()).limit(1)).scalar()


def transition(calibration_id, snapshot_id, action, user_id, user_name, reviewer=False, reason='', expected_sha256=None):
    user_id = _id(user_id)
    user_name = _name(user_name, user_id)
    reason = str(reason or '').strip()
    target_map = {'SUBMIT': ('CALCULATED_UNAPPROVED', 'UNDER_REVIEW'),
                  'APPROVE': ('UNDER_REVIEW', 'APPROVED'),
                  'REJECT': ('UNDER_REVIEW', 'REJECTED'),
                  'REVOKE_REQUEST': ('APPROVED', 'REVOCATION_PENDING'),
                  'REVOKE_APPROVE': ('REVOCATION_PENDING', 'REVOKED'),
                  'REVOKE_REJECT': ('REVOCATION_PENDING', 'APPROVED')}
    if action not in target_map:
        raise W785ReviewError('無效的審核動作。')
    if action in ('APPROVE', 'REJECT', 'REVOKE_APPROVE', 'REVOKE_REJECT') and not reviewer:
        raise W785ReviewError('缺少 REVIEW_ANALYSIS 審核權限。')
    if action in ('REJECT', 'REVOKE_REQUEST', 'REVOKE_REJECT') and (len(reason) < 4 or len(reason) > 500):
        raise W785ReviewError('退回原因須為 4～500 字。')
    if action not in ('REJECT', 'REVOKE_REQUEST', 'REVOKE_REJECT'):
        reason = ''
    expected, target = target_map[action]
    db = SessionLocal()
    try:
        # Conditional UPDATE plus shared parent lock protects stale submissions.
        with db.begin():
            from services.w785_raw_revision_service import source_matches
            from services.w785_transaction import lock_write
            lock_write(db, calibration_id=calibration_id)
            row = _get_row(db, calibration_id, snapshot_id)
            if expected_sha256 is not None and row['INPUT_SHA256'] != expected_sha256:
                raise W785ReviewError("計算版本已更新，請重新整理。")
            if row['STATUS'] != expected:
                raise W785ReviewError('計算版本狀態已變更，請重新整理。')
            if hashlib.sha256(bytes(row['PAYLOAD'])).hexdigest() != row['INPUT_SHA256']:
                raise W785ReviewError('計算快照內容與儲存 SHA-256 不符。')
            if action == 'SUBMIT' and str(row['CREATED_BY']) != user_id:
                raise W785ReviewError('僅允許此版本建立者送審。')
            if action == 'SUBMIT':
                pending = db.execute(select(calculation_table.c.SNAPSHOT_ID).where(and_(
                    calculation_table.c.CALIBRATION_ID == calibration_id,
                    calculation_table.c.STATUS.in_(['UNDER_REVIEW','APPROVED','REVOCATION_PENDING']))).limit(1)).first()
                if pending:
                    raise W785ReviewError('本檢量線已有審核中或已核定版本。')
            cal = db.execute(select(calibration_table).where(
                calibration_table.c.CALIBRATION_ID == calibration_id)).mappings().first()
            if cal is None:
                raise W785ReviewError('原始檢量線不存在。')
            if action in ('APPROVE', 'REJECT') and str(row['CREATED_BY']) == user_id:
                raise W785ReviewError('禁止審核自己建立的計算版本。')
            if action == 'REVOKE_REQUEST':
                if str(row['CREATED_BY']) != user_id and not reviewer:
                    raise W785ReviewError('僅原計算版本建立者或具審核權限者可以申請撤銷。')
                # A request temporarily suspends an approved version. It must
                # never change the immutable scientific calculation payload.
            if action in ('REVOKE_APPROVE', 'REVOKE_REJECT'):
                requester = _revocation_requester(db, calibration_id, snapshot_id)
                if not requester:
                    raise W785ReviewError('缺少有效的撤銷申請稽核紀錄。')
                # A REVIEW_ANALYSIS reviewer may decide their own revocation
                # request. This exception applies ONLY to revocation decisions;
                # initial APPROVE/REJECT retain separation of duties above.
                # The audit trail still records request and decision separately.
                if action == 'REVOKE_APPROVE':
                    # Existing sample trials must remain traceable. Never
                    # silently detach or re-point them to another calibration.
                    refs = _sample_reference_count(db, snapshot_id)
                    if refs:
                        raise W785ReviewError('此版本已有 ' + str(refs) + ' 筆樣品試算引用；請先完成受影響樣品處置，不允許直接撤銷。')
            data = json.loads(bytes(row['PAYLOAD']).decode('utf-8'))
            if action in ('SUBMIT','APPROVE') and not source_matches(data,json.loads(bytes(cal['PAYLOAD']).decode('utf-8'))):
                raise W785ReviewError('原始資料已更新，禁止送審或核定舊版。')
            if action == 'APPROVE':
                # An approval of any other snapshot for the same calibration is prohibited.
                already = db.execute(select(calculation_table.c.SNAPSHOT_ID).where(and_(
                    calculation_table.c.CALIBRATION_ID == calibration_id,
                    calculation_table.c.STATUS == 'APPROVED')).limit(1)).first()
                if already:
                    raise W785ReviewError('同一檢量線已有核定版本，不允許再次核定。')
                cal_data = json.loads(bytes(cal['PAYLOAD']).decode('utf-8'))
                scope = _evaluate_scope(data, cal_data)
                failures = scope['issues']
                if failures:
                    raise W785ReviewError('無法核定：' + '；'.join(failures[:4]) + ('（另有更多不符合項目）' if len(failures)>4 else ''))
                reason = scope_token(scope)
            changed = db.execute(calculation_table.update().where(and_(
                calculation_table.c.CALIBRATION_ID == calibration_id,
                calculation_table.c.SNAPSHOT_ID == snapshot_id,
                calculation_table.c.STATUS == expected)).values(STATUS=target))
            if changed.rowcount != 1:
                raise W785ReviewError('審核狀態發生衝突，請重新整理。')
            db.execute(review_table.insert().values(
                EVENT_ID=str(uuid.uuid4()), CALIBRATION_ID=calibration_id,
                SNAPSHOT_ID=snapshot_id, EVENT=action,
                FROM_STATUS=expected, TO_STATUS=target,
                ACTOR_ID=user_id, ACTOR_NAME=user_name,
                REASON=reason, SNAPSHOT_SHA256=hashlib.sha256(bytes(row['PAYLOAD'])).hexdigest(),
                CREATED_AT=datetime.utcnow()))
        return target
    finally:
        db.close()
