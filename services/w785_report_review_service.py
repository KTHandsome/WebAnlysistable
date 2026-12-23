"""06B5C-3: batch report submission, immutable evidence and independent review.
All business writes occur under the existing W785 calibration-parent lock.
No LIMS delivery or formal release is authorized here.
"""
from datetime import datetime
import hashlib
import json
import os
import uuid
from sqlalchemy import Table, Column, String, DateTime, LargeBinary, MetaData, select
from database import SessionLocal

metadata = MetaData()
submissions = Table('PHYON_W785_REPORT_SUBMISSION', metadata,
    Column('SUBMISSION_ID', String(36), primary_key=True),
    Column('BATCH_ID', String(36), nullable=False, index=True),
    Column('RESULT_ID', String(36), nullable=False),
    Column('INSTRUMENT_ID', String(80), nullable=False),
    Column('OWNER_ID', String(80), nullable=False),
    Column('SUBMITTED_AT', DateTime, nullable=False),
    Column('STATUS', String(24), nullable=False),
    Column('PAYLOAD_SHA256', String(64), nullable=False),
    Column('PAYLOAD', LargeBinary, nullable=False))
events = Table('PHYON_W785_REPORT_REVIEW_EVENT', metadata,
    Column('EVENT_ID', String(36), primary_key=True),
    Column('SUBMISSION_ID', String(36), nullable=False, index=True),
    Column('ACTION', String(16), nullable=False),
    Column('ACTOR_ID', String(80), nullable=False),
    Column('CREATED_AT', DateTime, nullable=False),
    Column('REASON', String(500), nullable=False),
    Column('PAYLOAD_SHA256', String(64), nullable=False))
DRAFT_BATCH = 'RAW_CAPTURE_UNVERIFIED'
DRAFT_RESULT = 'SAMPLE_CALCULATED_UNAPPROVED'
REVIEW = 'UNDER_REVIEW'
APPROVED = 'APPROVED'
REJECTED = 'REJECTED'
DELETED = 'DELETED'
ACTIVE = (REVIEW, APPROVED)
# Approved policy: valid technical confirmation completes the report submission
# gate, but is not formal approval or a change to the raw RT judgment.
ALLOW_CONFIRMED_RT_FOR_REVIEW = True


def _default(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError('Unsupported report evidence: '+type(value).__name__)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                      allow_nan=False, default=_default).encode('utf-8')


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def schema_ready(db):
    from services.w785_transaction import missing_tables
    return not missing_tables(db, submissions, events)


def init_schema():
    from services.w785_transaction import database_kind
    db = SessionLocal()
    try:
        if database_kind(db.get_bind()) != 'sqlite':
            raise ValueError('此階段僅允許 DEV SQLite 初始化。')
        metadata.create_all(db.get_bind(), checkfirst=True)
    finally:
        db.close()


def gate_blockers(gate, samples, view):
    """No inferred compliance, no silent omission of outside-scope failures."""
    problems = []
    if not gate.get('scope_valid') or not gate.get('selection_ok'):
        problems.append('2-3 出具範圍未核對')
    if not view.get('spike_ready') or not (view.get('rt_technical') or {}).get('ready') or not (view.get('rt_technical') or {}).get('latest'):
        problems.append('品管／技術確認資料表或版本待核對')
    permitted = {'符合', '不適用'}
    if ALLOW_CONFIRMED_RT_FOR_REVIEW:
        permitted.add('已確認')
    groups = (gate.get('prerequisites'), gate.get('sections'), gate.get('full_display_sections'))
    for group in groups:
        if not group:
            problems.append('品管查核缺漏')
            continue
        for item in group:
            if item.get('state') not in permitted or item.get('issues'):
                problems.append(str(item.get('name') or '品管查核')+'：'+str(item.get('state') or '待確認'))
    if gate.get('monitor_blockers'):
        problems.append('2-4 IS／SS 有未處理量測')
    allowed_total = {'符合', '已確認'} if ALLOW_CONFIRMED_RT_FOR_REVIEW else {'符合'}
    if gate.get('state') not in allowed_total:
        problems.append('2-5 尚有未完成查核')
    if not samples or any(not s.get('rows') or any(s.get(k) for k in ('row_issues','missing','duplicate','extra_duplicates')) for s in samples):
        problems.append('2-3 有缺選、重複或待核對量測')
    return list(dict.fromkeys(problems))


def project(root, batch_id, instrument, owner, requested=None, db=None):
    """Same trusted projection for GET and submission under a single DB transaction."""
    from services.w785_sample_service import get_batch
    from services.w785_calibration_service import get_calibration
    from services.w785_result_service import list_results, _semantic_hash, _snapshot
    from services.w785_qaqc_inventory import inventory
    from services.w785_spike_settings import read_settings
    from services.w785_ccv_screen import ccv_screen
    from services.w785_bfb_service import read_checks
    from services.w785_bfb_coverage_service import coverage
    from services.w785_rt_technical_service import projection
    from services.w785_report_selection import get_saved
    from services.w785_report_recommendation import recommendations, display_summary
    from services.w785_qaqc_gate_service import evaluate_gate
    from services.w785_sample_record_view import decorate_history
    from services.w785_result_display_preference import get_preferences
    from services.w785_sequence_service import calculation_view, calculation_membership, parse_acquire_time
    from services.w785_report_preview_service import preview_rows
    batch = get_batch(batch_id, instrument['instrument_id'], owner, db=db)
    calibration = get_calibration(batch['calibration_id'], db=db)
    if calibration['instrument_id'] != instrument['instrument_id']:
        raise ValueError('檢量線儀器不符。')
    histories = list_results(batch_id, owner, db=db)
    history = histories[0] if histories else None
    base = dict(batch=batch, history=history, view=None, samples=[], print_token=None, blockers=[], calibration=calibration)
    if not history:
        base['blockers']=['尚未建立計算紀錄']
        return base
    rid = str(history['result_id'])
    if requested and str(requested) != rid:
        raise ValueError('請使用目前計算紀錄。')
    if batch['status'] != DRAFT_BATCH or history['status'] != DRAFT_RESULT or (len(histories)>1 and history['created_at']<=histories[1]['created_at']):
        raise ValueError('批次已鎖定或計算版本順序待核對。')
    result = history['result']
    if (_semantic_hash(result)!=history['input_sha256'] or result.get('batch_id')!=batch_id
        or result.get('calibration_id')!=batch['calibration_id'] or result.get('instrument_id')!=instrument['instrument_id']):
        raise ValueError('樣品快照雜湊或歸屬不符。')
    source = _snapshot(batch['calibration_id'], result['calibration_snapshot_id'], db=db)
    if source['_source_snapshot_sha256'] != result.get('calibration_snapshot_sha256'):
        raise ValueError('檢量線快照雜湊不符。')
    directory = os.path.join(root, 'data')
    spikes = read_settings(rid, db=db)
    view = inventory(batch, result, source, directory, spikes)
    view['spike_ready'] = spikes is not None
    view['spike_editable'] = False
    view['ccv'] = ccv_screen(batch, result, source)
    bfb = read_checks(batch_id, db=db)
    mode = calibration.get('acquisition_mode','UNKNOWN')
    if source.get('acquisition_mode') != mode: mode='UNKNOWN'
    view['bfb'] = coverage(batch, mode, bfb)
    view['rt_technical'] = projection(batch,result,source,calibration,view,history,directory,owner,False,db=db)
    plan = recommendations(root,rid,result,source,view['rows'],get_saved([history],owner,db=db),view.get('digest'))
    view['report_selection'] = plan
    gate = view['gate'] = evaluate_gate(batch,result,source,calibration,view)
    if not gate.get('scope_valid') or result.get('sequence_membership') != calculation_membership(batch['sequence']) or batch['sequence']['invalid_count']:
        raise ValueError('出具範圍或子批次歸屬待核對。')
    # Copy original quality projection before display-only decoration of scientific rows.
    from services.w785_quality_service import quality_view
    quality = quality_view(batch,result,source,plan)
    decorate_history(history,batch,db=db)
    prefs = get_preferences([rid],owner,db=db)
    for f in result['files']:
        f['nd_dilute_mdl'] = prefs.get((rid,str(f['file_id'])),False)
    samples = preview_rows(display_summary(result,plan),source,calculation_view(result,batch['sequence']),gate,view['rt_technical'],parse_acquire_time)
    evidence = dict(rule='06B5C-3', result_id=rid, result_sha256=history['input_sha256'],
                    calibration_snapshot_id=result['calibration_snapshot_id'], calibration_sha256=source['_source_snapshot_sha256'],
                    scope_sha256=plan['scope_sha'], plan_token=plan['token'], control_sha256=view['digest'],
                    effective=sorted((list(k),v) for k,v in plan['effective'].items()),
                    preferences=sorted((list(k),v) for k,v in prefs.items()),
                    bfb=bfb, bfb_coverage=view['bfb'], spikes=spikes,
                    rt_confirmation=view['rt_technical']['audit'], gate=gate, controls=view['rows'],
                    review_evidence_version=1, ccv=view['ccv'],
                    review_context=dict(year=view.get('year'), category=view.get('category'),
                        scope_label=plan.get('label'), calibration_label=calibration.get('calibrated_at'),
                        calibration_mode=mode,
                        eligible_compounds=(source.get('_source_approval_scope') or {}).get('eligible', [])),
                    samples=[dict(sample_id=s['sample_id'], subgroup=s['subgroup'],
                         selected=[dict(compound=r['compound'],file_id=str(r['file']['file_id'])) for r in s['rows'] if r.get('valid')]) for s in samples])
    base.update(view=view, samples=samples, source=source, evidence=evidence, quality=quality, bfb=bfb,
                print_token=sha(canonical(evidence)), blockers=gate_blockers(gate,samples,view))
    return base


def _row(db, ident):
    row = db.execute(select(submissions).where(submissions.c.SUBMISSION_ID==ident)).mappings().first()
    if row is None: raise ValueError('找不到送審定稿。')
    return row


def _verified(db, row):
    raw=bytes(row['PAYLOAD'])
    if sha(raw)!=row['PAYLOAD_SHA256']: raise ValueError('送審定稿 SHA-256 不一致。')
    doc=json.loads(raw.decode('utf-8'))
    if (doc.get('submission_id')!=row['SUBMISSION_ID'] or doc.get('batch_id')!=row['BATCH_ID']
            or doc.get('result_id')!=row['RESULT_ID'] or doc.get('owner_id')!=row['OWNER_ID']
            or doc.get('instrument_id')!=row['INSTRUMENT_ID']):
        raise ValueError('送審定稿歸屬不一致。')
    history=db.execute(select(events).where(events.c.SUBMISSION_ID==row['SUBMISSION_ID']).order_by(events.c.CREATED_AT,events.c.EVENT_ID)).mappings().all()
    if not history or len(history)>4 or history[0]['ACTION']!='SUBMIT' or history[0]['ACTOR_ID']!=row['OWNER_ID'] or any(e['PAYLOAD_SHA256']!=row['PAYLOAD_SHA256'] for e in history):
        raise ValueError('送審歷程不一致。')
    # Preserve the original approval; reopening is a separate terminal decision.
    # Optional DELETE remains a separate terminal event after either decision.
    deleted=history[-1]['ACTION']=='DELETE'
    original=history[:-1] if deleted else history
    chain=tuple(e['ACTION'] for e in original)
    valid_chains={
        ('SUBMIT',):REVIEW,
        ('SUBMIT','APPROVE'):APPROVED,
        ('SUBMIT','REJECT'):REJECTED,
        ('SUBMIT','APPROVE','REOPEN'):REJECTED,
    }
    if chain not in valid_chains or any(not e['ACTOR_ID'] or e['ACTOR_ID']==row['OWNER_ID'] for e in original[1:]):
        raise ValueError('審核歷程不一致。')
    if any(e['ACTION'] in ('REJECT','REOPEN') and not str(e['REASON'] or '').strip() for e in original[1:]):
        raise ValueError('退回原因缺漏。')
    if deleted and (not history[-1]['ACTOR_ID'] or not str(history[-1]['REASON'] or '').strip()):
        raise ValueError('刪除歷程不一致。')
    expected=DELETED if deleted else valid_chains[chain]
    if expected!=row['STATUS']: raise ValueError('送審狀態不一致。')
    return doc, [{k.lower():v for k,v in e.items()} for e in history]


def _status(db, table, key, ident, before, after):
    changed=db.execute(table.update().where(table.c[key]==ident,table.c.STATUS==before).values(STATUS=after))
    if changed.rowcount!=1: raise ValueError('送審狀態衝突，請重新整理。')


def submit(root,batch_id,instrument,owner,result_id,expected,render,expected_settings):
    from services.w785_transaction import lock_write, require_tables
    from services.w785_sample_service import batch_table
    from services.w785_result_service import result_table
    db=SessionLocal()
    try:
        with db.begin():
            lock_write(db,batch_id=batch_id,result_id=result_id,actor=owner)
            require_tables(db,submissions,events)
            if db.execute(select(submissions.c.SUBMISSION_ID).where(submissions.c.BATCH_ID==batch_id,submissions.c.STATUS.in_(ACTIVE))).first():
                raise ValueError('批次已有送審或核定定稿。')
            data=project(root,batch_id,instrument,owner,result_id,db=db)
            if data['blockers']: raise ValueError('禁止送審：'+'；'.join(data['blockers']))
            if not expected or data['print_token']!=expected: raise ValueError('查核或出具資料已變更，請重新整理 2-6。')
            ident=str(uuid.uuid4()); now=datetime.utcnow()
            # Render before any state update. Failure rolls back the whole operation.
            documents, settings_digest=render(data)
            if settings_digest!=expected_settings:
                raise ValueError('文件管制設定已變更，請重新整理 2-6。')
            doc=dict(submission_id=ident,batch_id=batch_id,result_id=result_id,owner_id=owner,
                     instrument_id=instrument['instrument_id'],batch_label=data['batch']['batch_label'],
                     evidence=data['evidence'],documents=documents,settings_sha256=settings_digest,
                     sample_ids=[s['sample_id'] for s in data['samples']])
            raw=canonical(doc); digest=sha(raw)
            db.execute(submissions.insert().values(SUBMISSION_ID=ident,BATCH_ID=batch_id,RESULT_ID=result_id,
                INSTRUMENT_ID=instrument['instrument_id'],OWNER_ID=owner,SUBMITTED_AT=now,STATUS=REVIEW,
                PAYLOAD_SHA256=digest,PAYLOAD=raw))
            db.execute(events.insert().values(EVENT_ID=str(uuid.uuid4()),SUBMISSION_ID=ident,ACTION='SUBMIT',
                ACTOR_ID=owner,CREATED_AT=now,REASON='',PAYLOAD_SHA256=digest))
            _status(db,batch_table,'BATCH_ID',batch_id,DRAFT_BATCH,REVIEW)
            _status(db,result_table,'RESULT_ID',result_id,DRAFT_RESULT,REVIEW)
        return ident
    finally:
        db.close()


def review(ident,instrument_id,actor,reviewer,action,expected,reason):
    from services.w785_transaction import lock_write,require_tables
    from services.w785_sample_service import batch_table
    from services.w785_result_service import result_table
    if not reviewer or not actor or action not in ('APPROVE','REJECT','REOPEN'):
        raise ValueError('無審核權限或操作無效。')
    reason=str(reason or '').strip()
    if len(reason)>500: raise ValueError('審核備註／退回原因不得超過 500 字。')
    if action in ('REJECT','REOPEN') and not reason: raise ValueError('退回原因必填。')
    before=APPROVED if action=='REOPEN' else REVIEW
    db=SessionLocal()
    try:
        # Resolve parent on a separate read transaction, then re-read inside lock.
        require_tables(db,submissions,events)
        row=_row(db,ident)
        parent=db.execute(select(batch_table.c.CALIBRATION_ID).where(batch_table.c.BATCH_ID==row['BATCH_ID'])).scalar()
        db.rollback()
        if not parent: raise ValueError('找不到原批次。')
        with db.begin():
            lock_write(db,calibration_id=parent)
            row=_row(db,ident)
            if row['INSTRUMENT_ID']!=instrument_id or row['OWNER_ID']==actor: raise ValueError('禁止審核自己建立的批次或其他設備。')
            doc,_=_verified(db,row)
            if row['STATUS']!=before or not expected or row['PAYLOAD_SHA256']!=expected:
                raise ValueError('送審版本或狀態已變更，請重新整理。')
            versions=db.execute(select(submissions.c.SUBMISSION_ID,submissions.c.SUBMITTED_AT,
                submissions.c.STATUS).where(submissions.c.BATCH_ID==row['BATCH_ID']).order_by(
                submissions.c.SUBMITTED_AT.desc())).all()
            if (not versions or versions[0][0]!=ident or
                    (len(versions)>1 and versions[0][1]<=versions[1][1]) or
                    any(v[2] in ACTIVE for v in versions[1:])):
                raise ValueError('非最新有效送審版本或狀態衝突，禁止審核。')
            batch=db.execute(select(batch_table).where(batch_table.c.BATCH_ID==row['BATCH_ID'])).mappings().first()
            result=db.execute(select(result_table).where(result_table.c.RESULT_ID==row['RESULT_ID'])).mappings().first()
            if (not batch or not result or batch['CALIBRATION_ID']!=parent
                    or batch['CREATED_BY']!=row['OWNER_ID'] or batch['INSTRUMENT_ID']!=instrument_id
                    or batch['STATUS']!=before or result['STATUS']!=before
                    or result['BATCH_ID']!=row['BATCH_ID'] or result['CREATED_BY']!=row['OWNER_ID']
                    or result['INPUT_SHA256']!=doc['evidence']['result_sha256']):
                raise ValueError('送審資料歸屬或版本已變更。')
            from services.w785_result_service import _semantic_hash
            if _semantic_hash(json.loads(bytes(result['PAYLOAD']).decode('utf-8')))!=result['INPUT_SHA256']:
                raise ValueError('樣品計算快照雜湊不一致。')
            state=APPROVED if action=='APPROVE' else REJECTED
            _status(db,submissions,'SUBMISSION_ID',ident,before,state)
            _status(db,batch_table,'BATCH_ID',row['BATCH_ID'],before,APPROVED if action=='APPROVE' else DRAFT_BATCH)
            _status(db,result_table,'RESULT_ID',row['RESULT_ID'],before,APPROVED if action=='APPROVE' else DRAFT_RESULT)
            db.execute(events.insert().values(EVENT_ID=str(uuid.uuid4()),SUBMISSION_ID=ident,ACTION=action,
                ACTOR_ID=actor,CREATED_AT=datetime.utcnow(),REASON=reason,PAYLOAD_SHA256=expected))
    finally:
        db.close()


def archive_batch(ident, actor_info, delete_allowed, reviewer, expected, expected_status, reason):
    """Archive ALL versions of the selected current batch atomically. No physical deletes."""
    from services.w785_basic_integration import preview_enabled
    from services.w785_transaction import lock_write, require_tables
    from services.w785_sample_service import batch_table
    from services.w785_result_service import result_table, _semantic_hash
    from models import AnalysisDeleteHistory
    actor = str(actor_info.get('user_id') or actor_info.get('employee_id') or '').strip()
    reason = str(reason or '').strip()
    if not preview_enabled() or not delete_allowed or not actor:
        raise PermissionError('無分析紀錄刪除權限。')
    if not 1 <= len(reason) <= 500:
        raise ValueError('刪除原因須為 1～500 字。')
    db=SessionLocal()
    try:
        require_tables(db,submissions,events,batch_table,result_table,AnalysisDeleteHistory.__table__)
        row=_row(db,ident)
        if row['OWNER_ID']!=actor and not reviewer:
            raise PermissionError('無權限存取此 W785 紀錄。')
        parent=db.execute(select(batch_table.c.CALIBRATION_ID).where(
            batch_table.c.BATCH_ID==row['BATCH_ID'])).scalar()
        db.rollback()
        if not parent: raise ValueError('找不到原批次。')
        with db.begin():
            lock_write(db,calibration_id=parent)
            row=_row(db,ident)
            if row['OWNER_ID']!=actor and not reviewer:
                raise PermissionError('無權限存取此 W785 紀錄。')
            if (row['STATUS'] not in (REVIEW,APPROVED,REJECTED) or
                    row['STATUS']!=expected_status or not expected or row['PAYLOAD_SHA256']!=expected):
                raise ValueError('送審狀態或版本已變更，請重新查詢。')
            versions=db.execute(select(submissions).where(
                submissions.c.BATCH_ID==row['BATCH_ID']).order_by(
                submissions.c.SUBMITTED_AT.desc())).mappings().all()
            if (not versions or versions[0]['SUBMISSION_ID']!=ident or
                    (len(versions)>1 and versions[0]['SUBMITTED_AT']<=versions[1]['SUBMITTED_AT'])):
                raise ValueError('只能由最新送審版本整批封存，請重新查詢。')
            if any(v['STATUS']!=REJECTED for v in versions[1:]):
                raise ValueError('批次含其他有效或異常定稿，禁止刪除。')
            batch=db.execute(select(batch_table).where(batch_table.c.BATCH_ID==row['BATCH_ID'])).mappings().first()
            batch_state=DRAFT_BATCH if row['STATUS']==REJECTED else row['STATUS']
            result_state=DRAFT_RESULT if row['STATUS']==REJECTED else row['STATUS']
            if (not batch or batch['CALIBRATION_ID']!=parent or batch['CREATED_BY']!=row['OWNER_ID']
                    or batch['INSTRUMENT_ID']!=row['INSTRUMENT_ID'] or batch['STATUS']!=batch_state):
                raise ValueError('批次歸屬或狀態不一致。')
            results=db.execute(select(result_table).where(result_table.c.BATCH_ID==row['BATCH_ID'])).mappings().all()
            by_id={r['RESULT_ID']:r for r in results}
            if not results or row['RESULT_ID'] not in by_id:
                raise ValueError('原始計算快照不存在。')
            for r in results:
                allowed=result_state if r['RESULT_ID']==row['RESULT_ID'] else DRAFT_RESULT
                if r['CREATED_BY']!=row['OWNER_ID'] or r['STATUS']!=allowed:
                    raise ValueError('批次含其他狀態或歸屬異常的計算快照。')
            # Verify every archived submission and its linked immutable calculation.
            docs={}
            for v in versions:
                if v['OWNER_ID']!=row['OWNER_ID'] or v['INSTRUMENT_ID']!=row['INSTRUMENT_ID']:
                    raise ValueError('歷史送審歸屬不一致。')
                doc,_=_verified(db,v)
                r=by_id.get(v['RESULT_ID'])
                if (not r or r['INPUT_SHA256']!=doc['evidence']['result_sha256'] or
                        _semantic_hash(json.loads(bytes(r['PAYLOAD']).decode('utf-8')))!=r['INPUT_SHA256']):
                    raise ValueError('定稿關聯計算快照不一致。')
                docs[v['SUBMISSION_ID']]=doc
            now=datetime.utcnow()
            for v in versions:
                _status(db,submissions,'SUBMISSION_ID',v['SUBMISSION_ID'],v['STATUS'],DELETED)
                db.execute(events.insert().values(EVENT_ID=str(uuid.uuid4()),SUBMISSION_ID=v['SUBMISSION_ID'],
                    ACTION='DELETE',ACTOR_ID=actor,CREATED_AT=now,REASON=reason,PAYLOAD_SHA256=v['PAYLOAD_SHA256']))
            _status(db,batch_table,'BATCH_ID',row['BATCH_ID'],batch_state,DELETED)
            for r in results:
                _status(db,result_table,'RESULT_ID',r['RESULT_ID'],r['STATUS'],DELETED)
            # Shared history uses the UUID as identity. record_id=0 is a sentinel:
            # W785 deliberately has no numeric AnalysisRecord row.
            db.add(AnalysisDeleteHistory(analysis_id=ident,record_id=0,
                exam_name=('揮發性有機化合物｜'+docs[ident]['batch_label'])[:100],
                method_code='W785',analyst_name=row['OWNER_ID'],record_status=row['STATUS'],
                deleted_by_user_id=actor,
                deleted_by_employee_id=str(actor_info.get('employee_id') or '').strip(),
                deleted_by_name=str(actor_info.get('employee_name') or actor).strip(),
                delete_reason=reason,deleted_at=now))
    finally:
        db.close()


def active_id(batch_id,instrument_id,owner):
    db=SessionLocal()
    try:
        if not schema_ready(db): return None
        rows=db.execute(select(submissions.c.SUBMISSION_ID).where(submissions.c.BATCH_ID==batch_id,
            submissions.c.INSTRUMENT_ID==instrument_id,submissions.c.OWNER_ID==owner,submissions.c.STATUS.in_(ACTIVE))).all()
        if len(rows)>1: raise ValueError('批次有多份有效送審定稿。')
        return rows[0][0] if rows else None
    finally: db.close()


def listing(instrument_id,actor,reviewer):
    db=SessionLocal()
    try:
        if not schema_ready(db): return [],False
        from services.w785_sample_service import batch_table
        cols=[c for c in submissions.c if c.name!='PAYLOAD']
        query=select(*cols,batch_table.c.BATCH_LABEL).select_from(submissions.join(batch_table,submissions.c.BATCH_ID==batch_table.c.BATCH_ID)).where(submissions.c.INSTRUMENT_ID==instrument_id)
        if not reviewer: query=query.where(submissions.c.OWNER_ID==actor)
        return [{k.lower():v for k,v in r.items()} for r in db.execute(query.order_by(submissions.c.SUBMITTED_AT.desc())).mappings()],True
    finally: db.close()


def read(ident,instrument_id,actor,reviewer,db=None):
    from services.w785_transaction import require_tables
    from services.w785_sample_service import batch_table
    from services.w785_result_service import result_table
    own_db = db is None
    if own_db: db=SessionLocal()
    try:
        require_tables(db,submissions,events)
        row=_row(db,ident)
        if not actor or (instrument_id is not None and row['INSTRUMENT_ID']!=instrument_id) or (row['OWNER_ID']!=actor and not reviewer): raise PermissionError('無權限。')
        doc,history=_verified(db,row)
        if row['STATUS'] in ACTIVE+(DELETED,):
            batch=db.execute(select(batch_table).where(batch_table.c.BATCH_ID==row['BATCH_ID'])).mappings().first()
            result=db.execute(select(result_table).where(result_table.c.RESULT_ID==row['RESULT_ID'])).mappings().first()
            from services.w785_result_service import _semantic_hash
            if (not batch or not result or batch['STATUS']!=row['STATUS'] or result['STATUS']!=row['STATUS']
                    or batch['CREATED_BY']!=row['OWNER_ID'] or batch['INSTRUMENT_ID']!=row['INSTRUMENT_ID']
                    or result['CREATED_BY']!=row['OWNER_ID'] or result['BATCH_ID']!=row['BATCH_ID']
                    or result['INPUT_SHA256']!=doc['evidence']['result_sha256']
                    or _semantic_hash(json.loads(bytes(result['PAYLOAD']).decode('utf-8')))!=result['INPUT_SHA256']):
                raise ValueError('批次與定稿鎖定狀態或計算證據不一致。')
        return {k.lower():v for k,v in row.items() if k!='PAYLOAD'},doc,history
    finally:
        if own_db: db.close()

def correction_context(ident, actor):
    """Owner-only recovery from the latest rejected, unlocked submission.
    Read-only; do not change the submission, history or calculation.
    """
    from services.w785_transaction import require_tables
    from services.w785_sample_service import batch_table
    from services.w785_result_service import result_table, list_results, _semantic_hash
    db=SessionLocal()
    try:
        row,doc,_=read(ident,None,actor,False,db=db)
        if row['status']!=REJECTED:
            raise ValueError('只有退回修正的紀錄可以進入修正。')
        require_tables(db,batch_table,result_table)
        versions=db.execute(select(submissions.c.SUBMISSION_ID,submissions.c.SUBMITTED_AT,
            submissions.c.STATUS).where(submissions.c.BATCH_ID==row['batch_id']).order_by(
            submissions.c.SUBMITTED_AT.desc())).all()
        if (not versions or versions[0][0]!=ident or
                (len(versions)>1 and versions[0][1]<=versions[1][1]) or
                any(v[2]!=REJECTED for v in versions)):
            raise ValueError('此定稿非最新退回版本，請由最新分析紀錄進入。')
        batch=db.execute(select(batch_table).where(batch_table.c.BATCH_ID==row['batch_id'])).mappings().first()
        submitted=db.execute(select(result_table).where(result_table.c.RESULT_ID==row['result_id'])).mappings().first()
        if (not batch or batch['STATUS']!=DRAFT_BATCH or batch['CREATED_BY']!=actor
                or batch['INSTRUMENT_ID']!=row['instrument_id'] or not submitted
                or submitted['STATUS']!=DRAFT_RESULT or submitted['CREATED_BY']!=actor
                or submitted['BATCH_ID']!=row['batch_id']
                or submitted['INPUT_SHA256']!=doc['evidence']['result_sha256']
                or _semantic_hash(json.loads(bytes(submitted['PAYLOAD']).decode('utf-8')))!=submitted['INPUT_SHA256']):
            raise ValueError('原批次或定稿計算版本未解鎖／證據待核對。')
        # Resume the latest saved correction, not an obsolete calculation.
        histories=list_results(row['batch_id'],actor,db=db)
        if (not histories or histories[0]['status']!=DRAFT_RESULT or
                (len(histories)>1 and histories[0]['created_at']<=histories[1]['created_at'])):
            raise ValueError('目前計算版本待核對。')
        current=histories[0]
        data=current['result']
        if (_semantic_hash(data)!=current['input_sha256'] or data.get('batch_id')!=row['batch_id']
                or data.get('calibration_id')!=batch['CALIBRATION_ID']
                or data.get('instrument_id')!=row['instrument_id']):
            raise ValueError('目前計算快照歸屬或雜湊不符。')
        control=data.get('control_context') or {}
        year=str(control.get('year') or '')
        category=str(control.get('category') or '')
        if len(year)!=4 or not year.isdigit() or category not in ('D','G','W'):
            raise ValueError('原年度管制或水質類別待核對。')
        groups=(data.get('sequence_membership') or {}).get('groups') or []
        starts=[datetime.strptime(g['start'][:10],'%Y-%m-%d').date().isoformat() for g in groups]
        ends=[datetime.strptime(g['end'][:10],'%Y-%m-%d').date().isoformat() for g in groups]
        if not starts or any(a>b for a,b in zip(starts,ends)):
            raise ValueError('原分析日期待核對。')
        return dict(batch_id=row['batch_id'],calibration_id=batch['CALIBRATION_ID'],
                    instrument_id=row['instrument_id'],instrument_model=batch['INSTRUMENT_MODEL'],
                    ctrl_year=year,category=category,analysis_start_date=min(starts),analysis_end_date=max(ends))
    finally:
        db.close()


def common_records(actor, reviewer):
    """Read-only projection; no duplicate AnalysisRecord or LIMS entities.
    Preserve historical rejected submissions; never derive metadata from live CSV.
    """
    from services.w785_basic_integration import preview_enabled
    from services.w785_sample_service import batch_table
    from services.w785_result_service import result_table, _semantic_hash
    if not actor or not preview_enabled():
        return [], []
    db = SessionLocal()
    try:
        if not schema_ready(db):
            return [], []
        from services.w785_transaction import missing_tables
        missing = missing_tables(db, batch_table, result_table)
        if missing:
            return [], ['缺少 W785 資料表：' + ', '.join(missing)]
        cols = [c for c in submissions.c if c.name != 'PAYLOAD']
        query = select(*cols).where(submissions.c.STATUS!=DELETED).order_by(submissions.c.SUBMITTED_AT.desc())
        if not reviewer:
            query = query.where(submissions.c.OWNER_ID == actor)
        rows = db.execute(query).mappings().all()
        records, issues = [], []
        seen_batches = set()
        for row in rows:
            latest = row['BATCH_ID'] not in seen_batches
            seen_batches.add(row['BATCH_ID'])
            ident = row['SUBMISSION_ID']
            try:
                # Same authorization, frozen digest, event and live lock checks as detail.
                item, doc, _ = read(ident, row['INSTRUMENT_ID'], actor, reviewer, db=db)
                batch = db.execute(select(batch_table).where(
                    batch_table.c.BATCH_ID == row['BATCH_ID'])).mappings().first()
                result = db.execute(select(result_table).where(
                    result_table.c.RESULT_ID == row['RESULT_ID'])).mappings().first()
                model = ''
                if (batch and batch['CREATED_BY'] == row['OWNER_ID']
                        and batch['INSTRUMENT_ID'] == row['INSTRUMENT_ID']):
                    model = batch['INSTRUMENT_MODEL']
                control, starts, ends = {}, [], []
                if (result and result['CREATED_BY'] == row['OWNER_ID']
                        and result['BATCH_ID'] == row['BATCH_ID']
                        and result['INPUT_SHA256'] == doc['evidence']['result_sha256']):
                    payload = json.loads(bytes(result['PAYLOAD']).decode('utf-8'))
                    if _semantic_hash(payload) != result['INPUT_SHA256']:
                        raise ValueError('樣品快照雜湊不符')
                    control = payload.get('control_context') or {}
                    for group in (payload.get('sequence_membership') or {}).get('groups', []):
                        starts.append(datetime.strptime(group['start'][:10], '%Y-%m-%d').date().isoformat())
                        ends.append(datetime.strptime(group['end'][:10], '%Y-%m-%d').date().isoformat())
                records.append(dict(is_w785_submission=True, submission_id=ident,
                    can_archive=latest and item['status'] in (REVIEW,APPROVED,REJECTED) and bool(batch) and batch['STATUS']!=DELETED,
                    payload_sha256=row['PAYLOAD_SHA256'],
                    id='W785-' + ident[:8], status=item['status'],
                    batch_label=doc['batch_label'], method_code='W785',
                    exam_name='揮發性有機化合物', exam_no='', category=control.get('category', ''),
                    ctrl_year=control.get('year', ''), instrument_id=row['INSTRUMENT_ID'],
                    instrument_model=model, analyst_name=row['OWNER_ID'],
                    analysis_start_date=min(starts) if starts else '',
                    analysis_end_date=max(ends) if ends else '',
                    created_at=row['SUBMITTED_AT']))
            except (ValueError, TypeError, KeyError, PermissionError):
                # Explicit notice rather than letting corrupt W785 data hide other methods.
                issues.append(ident)
        return records, issues
    finally:
        db.close()


def matches_common_record(record, search, pair):
    if pair and [record['method_code'], record['exam_name']] != pair:
        return False
    for field in ('ctrl_year', 'category', 'status', 'instrument_id'):
        if search[field] and str(record[field]) != search[field]:
            return False
    for field in ('exam_name', 'method_code', 'analyst_name'):
        if pair and field in ('exam_name', 'method_code'):
            continue
        if search[field] and search[field].casefold() not in str(record[field]).casefold():
            return False
    start, end = search['analysis_date_start'], search['analysis_date_end']
    if start and (not record['analysis_end_date'] or record['analysis_end_date'] < start):
        return False
    if end and (not record['analysis_start_date'] or record['analysis_start_date'] > end):
        return False
    return True

def review_time_evidence(evidence):
    """Frozen CCV screen for new submissions, recorded timestamps only for old ones."""
    if isinstance(evidence.get('ccv'),dict):
        return dict(frozen=True, screen=evidence['ccv'], nodes=[], intervals=[])
    nodes=[]
    for row in (evidence.get('bfb_coverage') or {}).get('rows',[]):
        if row.get('role') not in ('CCV','CCC'):
            continue
        try:
            time=datetime.fromisoformat(row['time'])
        except (ValueError,TypeError,KeyError):
            continue
        nodes.append((time,row))
    nodes.sort(key=lambda x:(x[0],str(x[1].get('file_id',''))))
    intervals=[]
    for (a,first),(b,last) in zip(nodes,nodes[1:]):
        intervals.append(dict(previous=first,following=last,gap=(b-a).total_seconds()/3600))
    return dict(frozen=False,screen={},nodes=[x[1] for x in nodes],intervals=intervals)
