"""Stage05B: audited soft-delete of W785 unapproved sample batches.

Deletion is a status transition only. Original Agilent file bytes and calculation
snapshots are retained and can be recovered through an authorized future workflow.
"""
import uuid
from datetime import datetime
from sqlalchemy import Column, DateTime, MetaData, String, Table, select, update
from database import SessionLocal
from services.w785_sample_service import batch_table, file_table
from services.w785_result_service import result_table

metadata = MetaData()
delete_audit_table = Table(
    'PHYON_W785_BATCH_DELETE_AUDIT', metadata,
    Column('EVENT_ID', String(36), primary_key=True),
    Column('BATCH_ID', String(36), nullable=False),
    Column('INSTRUMENT_ID', String(80), nullable=False),
    Column('DELETED_BY', String(80), nullable=False),
    Column('DELETED_AT', DateTime, nullable=False),
    Column('PREVIOUS_STATUS', String(28), nullable=False),
    Column('BATCH_LABEL', String(100), nullable=False),
    Column('FILE_COUNT', String(10), nullable=False),
    Column('SNAPSHOT_COUNT', String(10), nullable=False),
)

class W785BatchDeleteError(ValueError):
    pass


def ensure_schema():
    db = SessionLocal()
    try:
        delete_audit_table.create(bind=db.get_bind(), checkfirst=True)
    finally:
        db.close()


def soft_delete_batch(batch_id, instrument_id, actor, confirmed_id):
    """Require exact confirmation, ownership, instrument and unapproved statuses.

    One database transaction updates the status and inserts the audit event.
    No raw files, original peaks, calibration or calculation snapshots are removed.
    """
    if not batch_id or not actor or not instrument_id or confirmed_id != batch_id:
        raise W785BatchDeleteError('批次確認資訊不完整，請重新整理頁面。')
    db = SessionLocal()
    try:
        with db.begin():
            from services.w785_transaction import lock_write
            lock_write(db, batch_id=batch_id, actor=actor)
            row = db.execute(select(batch_table).where(
                batch_table.c.BATCH_ID == batch_id,
                batch_table.c.INSTRUMENT_ID == instrument_id,
                batch_table.c.CREATED_BY == actor)).mappings().first()
            if row is None:
                raise W785BatchDeleteError('找不到目前使用者與本儀器的批次。')
            if row['STATUS'] != 'RAW_CAPTURE_UNVERIFIED':
                raise W785BatchDeleteError('只有未核定的原始資料草稿可刪除。')
            files = db.execute(select(file_table.c.FILE_ID).where(
                file_table.c.BATCH_ID == batch_id)).all()
            snapshots = db.execute(select(result_table.c.STATUS).where(
                result_table.c.BATCH_ID == batch_id)).all()
            if any(s[0] != 'SAMPLE_CALCULATED_UNAPPROVED' for s in snapshots):
                raise W785BatchDeleteError('批次含非試算狀態的結果，不允許刪除。')
            changed = db.execute(update(batch_table).where(
                batch_table.c.BATCH_ID == batch_id,
                batch_table.c.INSTRUMENT_ID == instrument_id,
                batch_table.c.CREATED_BY == actor,
                batch_table.c.STATUS == 'RAW_CAPTURE_UNVERIFIED').values(STATUS='DELETED'))
            if changed.rowcount != 1:
                raise W785BatchDeleteError('批次狀態已變更，請重新整理。')
            db.execute(delete_audit_table.insert().values(
                EVENT_ID=str(uuid.uuid4()), BATCH_ID=batch_id,
                INSTRUMENT_ID=instrument_id, DELETED_BY=actor,
                DELETED_AT=datetime.utcnow(), PREVIOUS_STATUS=row['STATUS'],
                BATCH_LABEL=row['BATCH_LABEL'], FILE_COUNT=str(len(files)),
                SNAPSHOT_COUNT=str(len(snapshots))))
    finally:
        db.close()
