"""Manual BFB confirmation tied to raw SCAN CCV/CCC or SIM BFB."""
from datetime import datetime
import uuid
from sqlalchemy import Table, Column, String, DateTime, MetaData, select, inspect, text
from database import SessionLocal
from services.w785_sample_service import batch_table, file_table

metadata = MetaData()
checks = Table('PHYON_W785_BFB_CHECK', metadata,
    Column('BATCH_ID', String(36), primary_key=True),
    Column('FILE_ID', String(36), primary_key=True),
    Column('VALUE', String(12), nullable=False),
    Column('ACTOR', String(80), nullable=False),
    Column('CHANGED_AT', DateTime, nullable=False),
    Column('REVISION_ID', String(36), nullable=False))
audit = Table('PHYON_W785_BFB_CHECK_AUDIT', metadata,
    Column('EVENT_ID', String(36), primary_key=True),
    Column('BATCH_ID', String(36), nullable=False),
    Column('FILE_ID', String(36), nullable=False),
    Column('OLD_VALUE', String(12), nullable=False),
    Column('NEW_VALUE', String(12), nullable=False),
    Column('ACTOR', String(80), nullable=False),
    Column('REASON', String(500), nullable=False),
    Column('CHANGED_AT', DateTime, nullable=False))
VALUES = {'PENDING','PASS','FAIL','NONE'}
class BFBError(ValueError):
    pass

def ready(db):
    from services.w785_transaction import missing_tables
    return not missing_tables(db, checks, audit)

def read_checks(batch_id, db=None):
    own_db = db is None
    db = SessionLocal() if own_db else db
    try:
        if not ready(db):
            return None
        return {str(r['FILE_ID']): dict(value=r['VALUE'], revision=r['REVISION_ID'], actor=r['ACTOR'], changed_at=r['CHANGED_AT']) for r in db.execute(select(checks).where(checks.c.BATCH_ID==batch_id)).mappings()}
    finally:
        if own_db: db.close()

def save_checks(batch_id, instrument_id, actor, submitted, reason):
    reason = str(reason or '').strip()
    if not actor or len(actor)>80 or len(reason)>500:
        raise BFBError('操作者或原因格式不正確。')
    db = SessionLocal()
    try:
        with db.begin():
            from services.w785_transaction import lock_write
            lock_write(db, batch_id=batch_id, actor=actor)
            if not ready(db):
                raise BFBError('請先初始化 BFB 資料表。')
            batch = db.execute(select(batch_table.c.CALIBRATION_ID).where(batch_table.c.BATCH_ID==batch_id,batch_table.c.INSTRUMENT_ID==instrument_id,batch_table.c.CREATED_BY==actor,batch_table.c.STATUS=='RAW_CAPTURE_UNVERIFIED')).first()
            if not batch:
                raise BFBError('批次不存在、無權限或非可編輯草稿。')
            import json
            from services.w785_calibration_service import calibration_table, acquisition_mode
            from services.w785_bfb_coverage_service import eligible_role, legacy_bfb
            cal = db.execute(select(calibration_table.c.PAYLOAD).where(
                calibration_table.c.CALIBRATION_ID==batch[0],
                calibration_table.c.INSTRUMENT_ID==instrument_id)).first()
            mode = acquisition_mode({'payload': json.loads(bytes(cal[0]).decode('utf-8'))}) if cal else 'UNKNOWN'
            records = [dict(file_id=str(f[0]), role=f[1], source_sample_id=f[2]) for f in db.execute(
                select(file_table.c.FILE_ID,file_table.c.ROLE,file_table.c.SOURCE_SAMPLE_ID).where(
                    file_table.c.BATCH_ID==batch_id,file_table.c.INSTRUMENT_ID==instrument_id))]
            if any(legacy_bfb(f) for f in records):
                raise BFBError('舊版 BFB 分類待核對，禁止修改確認結果。')
            ids = {f['file_id'] for f in records if eligible_role(mode, f['role'])}
            if set(submitted)!=ids or not ids:
                raise BFBError('BFB 查核清單或模式不符，請重新整理。')
            old = {str(r['FILE_ID']):r for r in db.execute(select(checks).where(checks.c.BATCH_ID==batch_id)).mappings()}
            changes=[]
            for ident,(value,revision) in submitted.items():
                previous=old.get(ident)
                before=previous['VALUE'] if previous else 'PENDING'
                if value not in VALUES or revision != (previous['REVISION_ID'] if previous else ''):
                    raise BFBError('結果無效或已由他人更新，請重新整理。')
                if before==value: continue
                if previous and not reason:
                    raise BFBError('變更已保存結果須填寫原因。')
                changes.append((ident,value,before,previous))
            for ident,value,before,previous in changes:
                now=datetime.utcnow(); event=str(uuid.uuid4())
                fields=dict(VALUE=value,ACTOR=actor,CHANGED_AT=now,REVISION_ID=event)
                if previous:
                    db.execute(checks.update().where(checks.c.BATCH_ID==batch_id,checks.c.FILE_ID==ident).values(**fields))
                else:
                    db.execute(checks.insert().values(BATCH_ID=batch_id,FILE_ID=ident,**fields))
                db.execute(audit.insert().values(EVENT_ID=event,BATCH_ID=batch_id,FILE_ID=ident,OLD_VALUE=before,NEW_VALUE=value,ACTOR=actor,REASON=reason,CHANGED_AT=now))
            return len(changes)
    finally:
        db.close()
