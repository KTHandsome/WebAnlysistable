"""Append-only spike preparation record, scoped to exact sample result and MS file."""
from datetime import datetime
from decimal import Decimal, InvalidOperation
import uuid
from sqlalchemy import Table, Column, String, DateTime, MetaData, select, inspect, text
from database import SessionLocal
from services.w785_sample_service import batch_table
from services.w785_result_service import result_table

metadata=MetaData()
events=Table('PHYON_W785_SPIKE_EVENT',metadata,
    Column('EVENT_ID',String(36),primary_key=True),
    Column('RESULT_ID',String(36),nullable=False,index=True),
    Column('MS_FILE_ID',String(36),nullable=False),
    Column('ACTOR',String(80),nullable=False),
    Column('VALUE',String(40),nullable=False),
    Column('PREVIOUS_ID',String(36),nullable=False),
    Column('REASON',String(500),nullable=False),
    Column('CHANGED_AT',DateTime,nullable=False))

def normalize(value):
    try:
        v=Decimal(str(value).strip())
        if not v.is_finite() or not Decimal('0.000001')<=v<=Decimal('1000000') or v!=v.quantize(Decimal('0.000001')):
            raise ValueError()
        return format(v.normalize(),'f')
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError('添加量須為正數（最多六位小數，0.000001～1000000 µg/L）。')

def ready(db):
    from services.w785_transaction import missing_tables
    return not missing_tables(db, events)

def current(db,result_id):
    output={}
    for r in db.execute(select(events).where(events.c.RESULT_ID==result_id).order_by(events.c.CHANGED_AT,events.c.EVENT_ID)).mappings():
        key=str(r['MS_FILE_ID']); old=output.get(key)
        if r['PREVIOUS_ID']!=(old['revision'] if old else ''):
            raise ValueError('添加量歷程鏈不一致，請洽管理人員。')
        output[key]=dict(value=r['VALUE'],revision=r['EVENT_ID'],actor=r['ACTOR'],changed_at=r['CHANGED_AT'],reason=r['REASON'])
    return output

def read_settings(result_id, db=None):
    own_db = db is None
    db=SessionLocal() if own_db else db
    try:
        return current(db,result_id) if ready(db) else None
    finally:
        if own_db: db.close()

def save_setting(batch_id,instrument_id,actor,result_id,sha,ms_id,value,revision,reason):
    value=normalize(value); reason=str(reason or '').strip()
    if not actor or len(actor)>80 or len(reason)>500: raise ValueError('操作者或原因格式不正確。')
    db=SessionLocal()
    try:
        with db.begin():
            from services.w785_transaction import lock_write
            lock_write(db, batch_id=batch_id, result_id=result_id, actor=actor)
            if not ready(db): raise ValueError('請先初始化添加量資料表。')
            if not db.execute(select(batch_table.c.BATCH_ID).where(batch_table.c.BATCH_ID==batch_id,batch_table.c.INSTRUMENT_ID==instrument_id,batch_table.c.CREATED_BY==actor,batch_table.c.STATUS=='RAW_CAPTURE_UNVERIFIED')).first():
                raise ValueError('批次非可編輯草稿或無權限。')
            if not db.execute(select(result_table.c.RESULT_ID).where(result_table.c.RESULT_ID==result_id,result_table.c.BATCH_ID==batch_id,result_table.c.CREATED_BY==actor,result_table.c.INPUT_SHA256==sha,result_table.c.STATUS=='SAMPLE_CALCULATED_UNAPPROVED')).first():
                raise ValueError('試算版本非可編輯或已變更。')
            old=current(db,result_id).get(ms_id)
            if revision!=(old['revision'] if old else ''): raise ValueError('添加量已更新，請重新整理。')
            if old and old['value']==value: return False
            if old and not reason: raise ValueError('修改已保存添加量須填寫原因。')
            db.execute(events.insert().values(EVENT_ID=str(uuid.uuid4()),RESULT_ID=result_id,MS_FILE_ID=ms_id,ACTOR=actor,VALUE=value,PREVIOUS_ID=revision,REASON=reason,CHANGED_AT=datetime.utcnow()))
            return True
    finally: db.close()

def init_schema():
    db=SessionLocal()
    try:
        if db.get_bind().dialect.name!='sqlite': raise ValueError('僅允許 DEV SQLite 初始化。')
        metadata.create_all(db.get_bind())
    finally: db.close()

if __name__=='__main__':
    init_schema()
    print('W785 spike event schema ready (SQLite).')
