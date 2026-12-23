"""Low-level RT technical disposition, not a method exemption or result release.

Append-only event chain; every write re-derives eligibility in the existing W785
parent transaction. SQLite/Firebird-compatible table definition. No implicit DDL.
"""
import hashlib
import json
import re
import uuid
from collections import defaultdict, Counter
from datetime import datetime
from pathlib import Path
from sqlalchemy import Table, Column, MetaData, String, LargeBinary, DateTime, select
from database import SessionLocal
from services.w785_rt_review import number, rt_review
from services.w785_sequence_service import build_sequence, calculation_membership, calculation_view

RULE = '06B.4F-GATE-R1.1B'
TECH = '已確認'
DEFAULT_REFERENCE = 'msdchem\\1\\DATA\\'
CONFIRM_REASON = '工作站三項定性查核已確認'
CANCEL_REASON = '檢驗人員撤銷確認'
ROLES = ('SAMPLE', 'BK', 'ICBK', 'CCBK')
ACTIONS = ('SUBMIT', 'APPROVE', 'REJECT', 'REVOKE', 'CONFIRM', 'CANCEL')
WRITE_ACTIONS = ('CONFIRM', 'CANCEL')
STATES = dict(SUBMIT='SUBMITTED', APPROVE='APPROVED', REJECT='REJECTED', REVOKE='REVOKED', CONFIRM='CONFIRMED', CANCEL='CANCELLED')
metadata = MetaData()
events = Table('PHYON_W785_RT_REVIEW_EVENT', metadata,
    Column('EVENT_ID', String(36), primary_key=True),
    Column('BATCH_ID', String(36), nullable=False),
    Column('RESULT_ID', String(36), nullable=False, index=True),
    Column('ITEM_KEY', String(64), nullable=False),
    Column('FILE_ID', String(36), nullable=False),
    Column('COMPOUND', String(200), nullable=False),
    Column('EVIDENCE_SHA256', String(64), nullable=False),
    Column('EVIDENCE', LargeBinary, nullable=False),
    Column('PREVIOUS_ID', String(36), nullable=False),
    Column('ACTION', String(16), nullable=False),
    Column('STATE', String(16), nullable=False),
    Column('ACTOR', String(80), nullable=False),
    Column('SUBMITTER', String(80), nullable=False),
    Column('REASON', String(500), nullable=False),
    Column('EVIDENCE_REF', String(500), nullable=False),
    Column('WORKSTATION_CHECKS', String(80), nullable=False),
    Column('CREATED_AT', DateTime, nullable=False))


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def sha(value):
    return hashlib.sha256(value).hexdigest()


def item_key(file_id, compound):
    return sha(canonical([str(file_id), str(compound)]))


def hex_digest(value):
    return isinstance(value, str) and bool(re.fullmatch(r'[0-9a-f]{64}', value))


def schema_ready(db):
    from services.w785_transaction import missing_tables
    return not missing_tables(db, events)


def candidates(batch, result, source, calibration, view, result_id, result_sha, directory):
    """Pure candidate derivation from trusted scientific data (no client inputs)."""
    from services.w785_result_service import _semantic_hash
    from services.w785_raw_revision_service import source_matches, source_digest
    scope = source.get('_source_approval_scope') or {}
    mode = calibration.get('acquisition_mode')
    raw_source = calibration.get('payload') or {}
    if not (batch.get('status')=='RAW_CAPTURE_UNVERIFIED' and result.get('status')=='SAMPLE_CALCULATED_UNAPPROVED'
            and result.get('approval_enabled') is False and source.get('_source_review_status')=='APPROVED'
            and scope.get('valid') and scope.get('event_id') and mode in ('SCAN','SIM') and source.get('acquisition_mode')==mode
            and source_matches(source,raw_source) and source_digest(raw_source)==calibration.get('data_sha256')
            and result.get('calibration_snapshot_sha256')==source.get('_source_snapshot_sha256')
            and hex_digest(source.get('_source_snapshot_sha256')) and _semantic_hash(result)==result_sha
            and result.get('batch_id')==batch.get('batch_id') and result.get('calibration_id')==batch.get('calibration_id')
            and result.get('instrument_id')==batch.get('instrument_id') and result.get('qaqc_point_rule_version')=='06B.4B'
            and result.get('rt_sample_digits')==3 and hex_digest(view.get('digest'))):
        return {}
    if number((source.get('method_snapshot') or {}).get('W785_RT_FIXED_TOLERANCE_MIN')) != 0.03:
        return {}
    seq=batch['sequence']; seqview=calculation_view(result,seq)
    if not seqview['valid'] or not seqview['frozen'] or seq['invalid_count'] or result.get('sequence_membership')!=calculation_membership(seq):
        return {}
    raw=batch.get('files') or []; measured=result.get('files') or []
    raw_by={str(f['file_id']):f for f in raw}; calc_by={str(f['file_id']):f for f in measured}
    if not raw or len(raw)!=len(raw_by) or len(measured)!=len(calc_by) or set(raw_by)!=set(calc_by): return {}
    for ident,f in calc_by.items():
        orig=raw_by[ident]
        if not hex_digest(orig.get('sha256')) or not all(f.get(k)==orig.get(k) for k in ('role','source_sample_id','base_sample_id','filename')) or number(f.get('factor'))!=number(orig.get('dilution_factor')) or number(f.get('factor')) is None or number(f.get('factor'))<=0:
            return {}
    expected=[r.get('compound') for r in source.get('results',[]) if r.get('role')=='TARGET']
    ctrls=view.get('rows') or []; controls={r.get('compound'):r for r in ctrls}
    if len(expected)!=62 or len(set(expected))!=62 or len(ctrls)!=62 or set(controls)!=set(expected): return {}
    eligible=set(scope.get('eligible') or [])
    try:
        directory=Path(directory)
        current_method=sha((directory/'Phyon_Method_Settings.csv').read_bytes())
        current_map=sha((directory/'Phyon_W785_Compound_Map.csv').read_bytes())
        current_annual=sha((directory/('Phyon_Control_'+str(view['year'])+'.csv')).read_bytes())
    except (OSError, KeyError):
        return {}
    if current_annual!=view['digest']: return {}
    out={}
    for ident,f in calc_by.items():
        role=f['role']; orig=raw_by[ident]
        if role not in ROLES: continue
        targets=[r for r in f.get('results',[]) if r.get('role')=='TARGET']
        if len(targets)!=62 or {r.get('compound') for r in targets}!=set(expected): continue
        for d in targets:
            name=d['compound']; c=controls[name]
            if name not in eligible or rt_review(d,c,role)!='LOW_LEVEL_REVIEW': continue
            if role!='SAMPLE':
                # Low-level treatment can never hide concentration failure, dilution or invalid data.
                limit=(c.get('ranges') or {}).get('BK')
                qrows=(view.get('blank_qc') or {}).get(ident,{}).get('rows') or []
                matching=[r for r in qrows if r.get('compound')==name]
                if (number(f.get('factor'))!=1 or not limit or len(limit)!=2 or number(limit[1])!=2*number(c['mdl'])
                        or not number(d['original_solution_ug_l'])<number(limit[1]) or len(matching)!=1
                        or matching[0].get('state')!='待確認' or matching[0].get('concentration_state')!='符合'):
                    continue
            else: limit=None
            key=item_key(ident,name)
            doc=dict(rule=RULE, batch_id=batch['batch_id'], result_id=result_id, result_sha256=result_sha,
                     calibration_id=batch['calibration_id'], calibration_snapshot_id=result['calibration_snapshot_id'],
                     calibration_sha256=source['_source_snapshot_sha256'], scope_event=str(scope['event_id']),
                     control_sha256=view['digest'], method_csv_sha256=current_method, map_csv_sha256=current_map,
                     year=view['year'], category=view['category'], instrument_id=batch['instrument_id'],
                     file_id=ident, raw_sha256=orig['sha256'], acquire_time=orig['acquire_time'], sample=f['source_sample_id'],
                     compound=name, examno=c['examno'], role=role, factor=number(f['factor']),
                     area=number(d['area']), rt_min=number(d['rt_min']), rt_status=d['rt_status'],
                     concentration_ug_l=number(d['original_solution_ug_l']), mdl_ug_l=number(c['mdl']),
                     qdl_ug_l=number(c['qdl']), upper_ug_l=number(c['upper']), bk_limit_ug_l=number(limit[1]) if limit else None)
            payload=canonical(doc)
            out[key]=dict(key=key,document=doc,evidence=payload,digest=sha(payload))
    return out


def _events(db, result_id):
    """Validate one linear, complete chain per item; refuse fork/corruption."""
    grouped=defaultdict(list)
    for r in db.execute(select(events).where(events.c.RESULT_ID==result_id)).mappings():
        grouped[r['ITEM_KEY']].append(dict(r))
    output={}
    for key,rows in grouped.items():
        by_parent={}
        for r in rows:
            raw=bytes(r['EVIDENCE']); doc=json.loads(raw.decode('utf-8'))
            if (not hex_digest(r['EVIDENCE_SHA256']) or sha(raw)!=r['EVIDENCE_SHA256'] or canonical(doc)!=raw
                    or doc.get('result_id')!=result_id or doc.get('batch_id')!=r['BATCH_ID']
                    or doc.get('file_id')!=r['FILE_ID'] or doc.get('compound')!=r['COMPOUND']
                    or item_key(r['FILE_ID'],r['COMPOUND'])!=key or doc.get('rule')!=RULE
                    or r['PREVIOUS_ID'] in by_parent or not r['ACTOR'] or not r['SUBMITTER']
                    or r['ACTION'] not in ACTIONS or r['STATE']!=STATES[r['ACTION']]
                    or r['WORKSTATION_CHECKS']!='IONS|QVALUE|PEAK'):
                raise ValueError('低濃度 R.T. 技術確認歷程證據或鏈結異常。')
            r['document']=doc
            by_parent[r['PREVIOUS_ID']]=r
        history=[]; previous=''; visited=set()
        while previous in by_parent:
            r=by_parent[previous]
            if r['EVENT_ID'] in visited: raise ValueError('低濃度確認歷程循環。')
            old=history[-1] if history else None
            action=r['ACTION']; same=bool(old and old['EVIDENCE_SHA256']==r['EVIDENCE_SHA256'])
            if action=='SUBMIT':
                valid=(r['ACTOR']==r['SUBMITTER'] and bool(r['EVIDENCE_REF']) and (not same or old['STATE'] in ('REJECTED','REVOKED')))
            elif action=='CONFIRM':
                valid=(r['ACTOR']==r['SUBMITTER'] and bool(r['EVIDENCE_REF']) and (not same or old['STATE'] in ('SUBMITTED','REJECTED','REVOKED','CANCELLED')))
            elif action=='CANCEL':
                valid=(same and old['STATE'] in ('CONFIRMED','APPROVED','SUBMITTED') and r['ACTOR']==r['SUBMITTER']==old['SUBMITTER'] and r['EVIDENCE_REF']==old['EVIDENCE_REF'])
            else:
                expected='APPROVED' if action=='REVOKE' else 'SUBMITTED'
                valid=(same and old['STATE']==expected and r['SUBMITTER']==old['SUBMITTER'] and r['ACTOR']!=r['SUBMITTER'] and r['EVIDENCE_REF']==old['EVIDENCE_REF'])
            if not valid or not 4<=len(r['REASON'])<=500: raise ValueError('低濃度確認歷程狀態不一致。')
            history.append(r); visited.add(r['EVENT_ID']); previous=r['EVENT_ID']
        if len(history)!=len(rows): raise ValueError('低濃度確認歷程缺漏。')
        output[key]=history
    return output


def _latest(db, batch_id, result_id, owner):
    from services.w785_result_service import result_table
    rows=db.execute(select(result_table.c.RESULT_ID,result_table.c.CREATED_AT).where(
        result_table.c.BATCH_ID==batch_id,result_table.c.CREATED_BY==owner,
        result_table.c.STATUS=='SAMPLE_CALCULATED_UNAPPROVED').order_by(result_table.c.CREATED_AT.desc())).all()
    return bool(rows and rows[0][0]==result_id and (len(rows)==1 or rows[0][1]>rows[1][1]))


def _project(cands, chains, latest, owner, actor, reviewer):
    result={}; approved=set(); audit=[]
    for key in sorted(set(cands)|set(chains)):
        c=cands.get(key); chain=chains.get(key,[]); old=chain[-1] if chain else None
        same=bool(c and old and old['EVIDENCE_SHA256']==c['digest'] and latest)
        state=old['STATE'] if same else 'STALE' if old else 'UNCONFIRMED'
        valid=bool(c and latest)
        can_submit=valid and actor==owner and state in ('UNCONFIRMED','STALE','SUBMITTED','REJECTED','REVOKED','CANCELLED')
        can_review=False
        can_revoke=valid and actor==owner and old and actor==old['SUBMITTER'] and state in ('CONFIRMED','APPROVED','SUBMITTED')
        token=key+':'+(old['EVENT_ID'] if old else '')+':'+c['digest'] if valid else ''
        result[key]=dict(state=state, can_submit=bool(can_submit),can_review=bool(can_review),can_revoke=bool(can_revoke),token=token,
                         sample=(c['document'] if c else old['document'])['sample'], compound=(c['document'] if c else old['document'])['compound'])
        if valid and same and state in ('APPROVED','CONFIRMED'): approved.add(key)
        for event in reversed(chain):
            audit.append(dict(sample=event['document']['sample'],compound=event['COMPOUND'],action=event['ACTION'],actor=event['ACTOR'],reason=event['REASON'],reference=event['EVIDENCE_REF'],checks=event['WORKSTATION_CHECKS'],time=event['CREATED_AT'],digest=event['EVIDENCE_SHA256'],current=bool(same and old is event)))
    audit.sort(key=lambda x:x['time'],reverse=True)
    return dict(items=result,approved=approved,audit=audit,latest=latest,ready=True)


def projection(batch,result,source,calibration,view,history,directory,actor,reviewer, db=None):
    own_db = db is None
    db=SessionLocal() if own_db else db
    try:
        if not schema_ready(db): return dict(items={},approved=set(),audit=[],latest=False,ready=False)
        ident=str(history['result_id']); owner=str(batch['created_by'])
        cands=candidates(batch,result,source,calibration,view,ident,history['input_sha256'],directory)
        return _project(cands,_events(db,ident),_latest(db,batch['batch_id'],ident,owner),owner,actor,reviewer)
    finally:
        if own_db: db.close()


def review_owner(batch_id, result_id, instrument_id):
    """Only called by an authorized reviewer; an actual submitted event grants scoped access."""
    from services.w785_sample_service import batch_table
    from services.w785_result_service import result_table
    db=SessionLocal()
    try:
        if not schema_ready(db): return None
        row=db.execute(select(batch_table.c.CREATED_BY).select_from(batch_table.join(result_table,result_table.c.BATCH_ID==batch_table.c.BATCH_ID)).where(
            batch_table.c.BATCH_ID==batch_id,batch_table.c.INSTRUMENT_ID==instrument_id,
            batch_table.c.STATUS=='RAW_CAPTURE_UNVERIFIED',result_table.c.RESULT_ID==result_id,
            result_table.c.CREATED_BY==batch_table.c.CREATED_BY,result_table.c.STATUS=='SAMPLE_CALCULATED_UNAPPROVED')).first()
        return str(row[0]) if row and _events(db,result_id) else None
    finally: db.close()


def review_queue(instrument_id, actor):
    from services.w785_sample_service import batch_table
    from services.w785_result_service import result_table
    db=SessionLocal()
    try:
        if not schema_ready(db): return []
        rows=db.execute(select(batch_table.c.BATCH_ID,batch_table.c.BATCH_LABEL,batch_table.c.CREATED_BY,result_table.c.RESULT_ID).select_from(
            batch_table.join(result_table,result_table.c.BATCH_ID==batch_table.c.BATCH_ID).join(events,events.c.RESULT_ID==result_table.c.RESULT_ID)).where(
            batch_table.c.INSTRUMENT_ID==instrument_id,batch_table.c.STATUS=='RAW_CAPTURE_UNVERIFIED',
            result_table.c.STATUS=='SAMPLE_CALCULATED_UNAPPROVED',result_table.c.CREATED_BY==batch_table.c.CREATED_BY,
            batch_table.c.CREATED_BY!=actor).distinct()).all()
        output=[]
        for bid,label,owner,rid in rows:
            chains=_events(db,rid); counts=Counter(r[-1]['STATE'] for r in chains.values())
            if counts['SUBMITTED'] or counts['APPROVED']:
                output.append(dict(batch_id=bid,label=label,owner=owner,result_id=rid,pending=counts['SUBMITTED'],approved=counts['APPROVED'],latest=_latest(db,bid,rid,owner)))
        return output
    finally: db.close()


def _locked_context(db,batch_id,result_id,instrument_id,directory):
    """Reconstruct the same trusted candidate set inside the parent's write lock."""
    from services.w785_sample_service import batch_table,file_table
    from services.w785_result_service import result_table,_semantic_hash
    from services.w785_calibration_service import calibration_table,acquisition_mode
    from services.w785_calculation_service import calculation_table
    from services.w785_calibration_review_service import read_scope_in_session
    from services.w785_qaqc_inventory import inventory
    b=db.execute(select(batch_table).where(batch_table.c.BATCH_ID==batch_id,batch_table.c.INSTRUMENT_ID==instrument_id,batch_table.c.STATUS=='RAW_CAPTURE_UNVERIFIED')).mappings().first()
    rr=db.execute(select(result_table).where(result_table.c.RESULT_ID==result_id,result_table.c.BATCH_ID==batch_id,result_table.c.STATUS=='SAMPLE_CALCULATED_UNAPPROVED')).mappings().first()
    if not b or not rr or b['CREATED_BY']!=rr['CREATED_BY']: raise ValueError('批次／試算歸屬不符。')
    owner=str(b['CREATED_BY'])
    if not _latest(db,batch_id,result_id,owner): raise ValueError('此為歷史試算，請選擇最新試算版本。')
    batch={k.lower():v for k,v in b.items()}
    columns=[c for c in file_table.c if c.name not in ('PAYLOAD','RAW_FILE')]
    raw=db.execute(select(*columns).where(file_table.c.BATCH_ID==batch_id)).mappings().all()
    if any(r['INSTRUMENT_ID']!=instrument_id for r in raw): raise ValueError('原始檔儀器歸屬不符。')
    batch['files']=[{k.lower():v for k,v in r.items()} for r in raw]
    batch['sequence']=build_sequence(batch['files'])
    result=json.loads(bytes(rr['PAYLOAD']).decode('utf-8'))
    if result.get('calibration_snapshot_id')!=rr['CALIBRATION_SNAPSHOT_ID'] or _semantic_hash(result)!=rr['INPUT_SHA256']:
        raise ValueError('樣品快照雜湊不符。')
    cal=db.execute(select(calibration_table).where(calibration_table.c.CALIBRATION_ID==b['CALIBRATION_ID'],calibration_table.c.INSTRUMENT_ID==instrument_id)).mappings().first()
    snap=db.execute(select(calculation_table).where(calculation_table.c.CALIBRATION_ID==b['CALIBRATION_ID'],calculation_table.c.SNAPSHOT_ID==rr['CALIBRATION_SNAPSHOT_ID'],calculation_table.c.STATUS=='APPROVED')).mappings().first()
    if not cal or not snap or sha(bytes(snap['PAYLOAD']))!=snap['INPUT_SHA256']: raise ValueError('檢量線核定或快照證據不符。')
    calibration={k.lower():v for k,v in cal.items() if k!='PAYLOAD'}
    calibration['payload']=json.loads(bytes(cal['PAYLOAD']).decode('utf-8'))
    calibration['acquisition_mode']=acquisition_mode(calibration)
    source=json.loads(bytes(snap['PAYLOAD']).decode('utf-8'))
    source.update(_source_snapshot_sha256=snap['INPUT_SHA256'],_source_review_status=snap['STATUS'])
    source['_source_approval_scope']=read_scope_in_session(db,b['CALIBRATION_ID'],snap['SNAPSHOT_ID'],snap['INPUT_SHA256'],source)
    view=inventory(batch,result,source,directory,None)
    return owner,candidates(batch,result,source,calibration,view,result_id,rr['INPUT_SHA256'],directory)


def _validate_tokens(tokens):
    if not tokens or len(tokens)>6500 or len(tokens)!=len(set(tokens)): raise ValueError('請選擇有效且不重複的確認項目。')
    out={}
    for token in tokens:
        parts=token.split(':')
        if len(parts)!=3 or not hex_digest(parts[0]) or not hex_digest(parts[2]) or (parts[1] and not re.fullmatch(r'[0-9a-f-]{36}',parts[1])) or parts[0] in out:
            raise ValueError('確認項目版本不合法。')
        out[parts[0]]=parts[1:]
    return out


def _append(db,batch_id,result_id,owner,actor,reviewer,action,cands,chains,tokens,reason,reference):
    """All selected items are validated first; transaction is all-or-nothing."""
    projection=_project(cands,chains,True,owner,actor,reviewer)
    changes=[]
    for key,(revision,digest) in tokens.items():
        candidate=cands.get(key); p=projection['items'].get(key) or {}
        if not candidate or p.get('token')!=key+':'+revision+':'+digest:
            raise ValueError('確認項目已失效或資料已變更，請重新整理。')
        allowed=p.get('can_submit' if action=='CONFIRM' else 'can_revoke' if action=='CANCEL' else 'can_review')
        if not allowed: raise ValueError('目前狀態或帳號不允許此項確認。')
        doc=candidate['document']; chain=chains.get(key,[]); old=chain[-1] if chain else None
        changes.append(dict(EVENT_ID=str(uuid.uuid4()),BATCH_ID=batch_id,RESULT_ID=result_id,ITEM_KEY=key,
            FILE_ID=doc['file_id'],COMPOUND=doc['compound'],EVIDENCE_SHA256=digest,EVIDENCE=candidate['evidence'],
            PREVIOUS_ID=revision,ACTION=action,STATE=STATES[action],ACTOR=actor,
            SUBMITTER=actor if action=='CONFIRM' else old['SUBMITTER'],REASON=reason,
            EVIDENCE_REF=reference if action=='CONFIRM' else old['EVIDENCE_REF'],WORKSTATION_CHECKS='IONS|QVALUE|PEAK',CREATED_AT=datetime.utcnow()))
    for row in changes: db.execute(events.insert().values(**row))
    return len(changes)


def transition(batch_id,result_id,instrument_id,actor,reviewer,action,tokens,reason,reference,checks,directory):
    from services.w785_transaction import lock_write
    from services.w785_sample_service import batch_table,file_table
    action=str(action or '').upper()
    reason=CONFIRM_REASON if action=='CONFIRM' else CANCEL_REASON
    reference=str(reference or DEFAULT_REFERENCE).strip()
    if (not actor or len(actor)>80 or action not in WRITE_ACTIONS
            or (action=='CONFIRM' and (not 4<=len(reference)<=500 or set(checks)!={'ions','qvalue','peak'} or len(checks)!=3))):
        raise ValueError('確認人員、圖譜位置或工作站三項確認不完整。')
    requested=_validate_tokens(tokens)
    db=SessionLocal()
    try:
        with db.begin():
            # No business reads before lock; actor ownership checked again within lock.
            lock_write(db,batch_id=batch_id,result_id=result_id,actor=actor)
            if not schema_ready(db): raise ValueError('請先初始化低濃度技術確認資料表。')
            owner,cands=_locked_context(db,batch_id,result_id,instrument_id,directory)
            chains=_events(db,result_id)
            # Verify selected original file bytes, not just the stored metadata hash.
            ids={cands[k]['document']['file_id']:cands[k]['document']['raw_sha256'] for k in requested if k in cands}
            for ident,digest in ids.items():
                raw=db.execute(select(file_table.c.RAW_FILE,file_table.c.SHA256).where(file_table.c.FILE_ID==ident,file_table.c.BATCH_ID==batch_id)).first()
                if not raw or raw[1]!=digest or sha(bytes(raw[0]))!=digest: raise ValueError('原始量測檔 SHA-256 不符。')
            # Check the current annual/method/map files again immediately before writing.
            for key in requested:
                if key not in cands: raise ValueError('非有效低濃度確認項目。')
            count=_append(db,batch_id,result_id,owner,actor,reviewer,action,cands,chains,requested,reason,reference)
            docs=[cands[k]['document'] for k in requested]
            for doc in docs[:1]:
                p=Path(directory)
                if (sha((p/'Phyon_Method_Settings.csv').read_bytes())!=doc['method_csv_sha256'] or sha((p/'Phyon_W785_Compound_Map.csv').read_bytes())!=doc['map_csv_sha256'] or sha((p/('Phyon_Control_'+str(doc['year'])+'.csv')).read_bytes())!=doc['control_sha256']):
                    raise ValueError('年度或方法管制檔在確認期間變更，已停止交易。')
            return count
    finally: db.close()
