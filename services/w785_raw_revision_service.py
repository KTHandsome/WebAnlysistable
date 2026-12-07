"""Source revision, one database write transaction; never reconstruct legacy bytes."""
import hashlib, json, uuid
from datetime import datetime
from sqlalchemy import Table, Column, String, LargeBinary, DateTime, MetaData, select, text, inspect
from database import SessionLocal
from services.w785_calibration_service import (calibration_table, W785Error, parse_agilent_report, _agilent_datetime, acquisition_mode)
from services.w785_calculation_service import (calculation_table, calculation_revision_table, calculate, _stable_json)

raw_table = Table('PHYON_W785_CALIBRATION_RAW_VERSION', MetaData(),
    Column('REVISION_ID', String(36), primary_key=True),
    Column('CALIBRATION_ID', String(36), nullable=False),
    Column('OLD_SHA256', String(64), nullable=False),
    Column('NEW_SHA256', String(64), nullable=False),
    Column('OLD_PAYLOAD', LargeBinary, nullable=False),
    Column('ACTOR_ID', String(80), nullable=False),
    Column('REASON', String(500), nullable=False),
    Column('CREATED_AT', DateTime, nullable=False))

def lock_sqlite(db):
    # Legacy DEV tool API; runtime writes use w785_transaction.lock_write.
    if db.get_bind().dialect.name != 'sqlite':
        raise W785Error('僅允許 DEV SQLite。')
    db.execute(text('BEGIN IMMEDIATE'))

def source_matches(result, source):
    return (result.get('standards_sha256') == [r.get('sha256') for r in source.get('standards', [])]
        and result.get('icv_sha256') == (source.get('icv_reference') or {}).get('sha256')
        and result.get('acquisition_mode') == source.get('acquisition_mode')
        and result.get('raw_revision_id') == source.get('raw_revision_id'))

def source_digest(source):
    return hashlib.sha256('|'.join([r['sha256'] for r in source['standards']] + [source['icv_reference']['sha256']]).encode('ascii')).hexdigest()

def history(calibration_id):
    db = SessionLocal()
    try:
        from services.w785_transaction import missing_tables
        if missing_tables(db, raw_table):
            return []
        rows = db.execute(select(raw_table).where(raw_table.c.CALIBRATION_ID == calibration_id).order_by(raw_table.c.CREATED_AT.desc())).mappings().all()
        return [{**{k.lower(): v for k,v in r.items() if k != 'OLD_PAYLOAD'}, 'source': json.loads(bytes(r['OLD_PAYLOAD']).decode('utf-8'))} for r in rows]
    finally:
        db.close()

def revise(calibration_id, actor, reason, expected_raw, expected_snapshot, uploads, method, mapping):
    actor = str(actor or '').strip(); reason = str(reason or '').strip()
    if not actor or len(actor)>80 or not 4<=len(reason)<=500 or not uploads:
        raise W785Error('請選擇修正檔案並填寫 4～500 字原因。')
    db = SessionLocal()
    try:
        with db.begin():
            from services.w785_transaction import lock_write, missing_tables
            lock_write(db, calibration_id=calibration_id)
            for table in (raw_table, calculation_revision_table):
                if missing_tables(db, table):
                    raise W785Error('尚未執行資料庫遷移。')
            cal = db.execute(select(calibration_table).where(calibration_table.c.CALIBRATION_ID==calibration_id)).mappings().one()
            if cal['CREATED_BY'] != actor or cal['DATA_SHA256'] != expected_raw:
                raise W785Error('僅原始資料建立者可修正，或資料已更新，請重新整理。')
            rows = db.execute(select(calculation_table).where(calculation_table.c.CALIBRATION_ID==calibration_id)).mappings().all()
            if len(rows)>1:
                raise W785Error('存在多筆計算主紀錄，禁止自動修正。')
            row = rows[0] if rows else None
            if row is not None:
                if row['STATUS'] not in ('CALCULATED_UNAPPROVED','REJECTED','REVOKED') or row['INPUT_SHA256'] != expected_snapshot:
                    raise W785Error('目前計算狀態或版本不允許修正。')
                if hashlib.sha256(bytes(row['PAYLOAD'])).hexdigest()!=row['INPUT_SHA256']:
                    raise W785Error('計算快照雜湊驗證失敗。')
                if missing_tables(db, 'PHYON_W785_SAMPLE_CALC_SNAPSHOT'):
                    raise W785Error('缺少樣品試算表，無法驗證相依性。')
                if db.execute(text('SELECT COUNT(*) FROM PHYON_W785_SAMPLE_CALC_SNAPSHOT WHERE CALIBRATION_SNAPSHOT_ID=:sid'),{'sid':row['SNAPSHOT_ID']}).scalar():
                    raise W785Error('已有樣品試算引用，禁止修正。')
            elif expected_snapshot:
                raise W785Error('計算版本已變更。')
            old = bytes(cal['PAYLOAD']); source = json.loads(old.decode('utf-8'))
            if source_digest(source)!=cal['DATA_SHA256'] or acquisition_mode({'payload':source})=='UNKNOWN' or len(source['standards'])!=6:
                raise W785Error('舊原始資料驗證失敗。')
            if row is not None and not source_matches(json.loads(bytes(row['PAYLOAD']).decode('utf-8')),source):
                raise W785Error('舊計算與原始資料來源不一致。')
            for slot,(filename,blob) in uploads.items():
                report = parse_agilent_report(blob,filename,preserve_bytes=True)
                if slot=='icv':
                    previous = source['icv_reference']
                    source['icv_reference']=report
                elif slot in ['std'+str(i) for i in range(1,7)]:
                    idx=int(slot[3:])-1; previous=source['standards'][idx]
                    import re
                    match=re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*(?:ppb|ug/l|µg/l|μg/l)\s*',report['header']['sample id'],re.I)
                    if not match or float(match.group(1))!=previous['nominal_level_ug_l']:
                        raise W785Error(filename+'：標準濃度與替換位置不符。')
                    report['nominal_level_ug_l']=previous['nominal_level_ug_l'];source['standards'][idx]=report
                else: raise W785Error('無效替換位置。')
                if _agilent_datetime(report['header']['acquire time']).date()!=_agilent_datetime(previous['header']['acquire time']).date():
                    raise W785Error(filename+'：分析日期與原檔不同，請另行建立檢量線或查核。')
                if report['header'].get('instrument','').strip().casefold()!=previous['header'].get('instrument','').strip().casefold():
                    raise W785Error(filename+'：原始儀器表頭不一致。')
            reports=source['standards']+[source['icv_reference']]
            keys=lambda r:{(p['compound'].casefold(),p['quant_ion']) for p in r['peaks']}
            if any(keys(r)!=keys(reports[0]) for r in reports) or len({r['sha256'] for r in reports})!=7:
                raise W785Error('化合物／定量離子不一致或原始檔重複。')
            digest=source_digest(source)
            if digest==expected_raw: raise W785Error('原始檔內容未改變。')
            rid=str(uuid.uuid4())
            source['raw_revision_id']=rid
            result=calculate(source,method,mapping,str(method.get('ICV_SPIKE_CONC') or '').strip())
            result['acquisition_mode']=source['acquisition_mode']
            result['raw_revision_id']=rid
            new=_stable_json(result).encode('utf-8'); newhash=hashlib.sha256(new).hexdigest(); now=datetime.utcnow()
            db.execute(raw_table.insert().values(REVISION_ID=rid,CALIBRATION_ID=calibration_id,OLD_SHA256=expected_raw,NEW_SHA256=digest,OLD_PAYLOAD=old,ACTOR_ID=actor,REASON=reason,CREATED_AT=now))
            db.execute(calibration_table.update().where(calibration_table.c.CALIBRATION_ID==calibration_id).values(DATA_SHA256=digest,PAYLOAD=json.dumps(source,ensure_ascii=False,separators=(',',':')).encode('utf-8')))
            if row is not None:
                db.execute(calculation_revision_table.insert().values(REVISION_ID=str(uuid.uuid4()),CALIBRATION_ID=calibration_id,SNAPSHOT_ID=row['SNAPSHOT_ID'],OLD_STATUS=row['STATUS'],OLD_SHA256=row['INPUT_SHA256'],OLD_PAYLOAD=bytes(row['PAYLOAD']),NEW_SHA256=newhash,ACTOR_ID=actor,CREATED_AT=now))
                db.execute(calculation_table.update().where(calculation_table.c.SNAPSHOT_ID==row['SNAPSHOT_ID']).values(STATUS='CALCULATED_UNAPPROVED',INPUT_SHA256=newhash,PAYLOAD=new,CREATED_BY=actor,CREATED_AT=now))
            else:
                db.execute(calculation_table.insert().values(SNAPSHOT_ID=str(uuid.uuid4()),CALIBRATION_ID=calibration_id,STATUS='CALCULATED_UNAPPROVED',INPUT_SHA256=newhash,PAYLOAD=new,CREATED_BY=actor,CREATED_AT=now))
    finally: db.close()
