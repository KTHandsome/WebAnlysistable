"""Audit-safe void of an unapproved W785 calculation version. Never delete source or payload."""
from datetime import datetime
from sqlalchemy import Column, DateTime, MetaData, String, Table, select, and_
from database import SessionLocal
from services.w785_calculation_service import calculation_table
from services.w785_result_service import result_table

meta = MetaData()
void_table = Table('PHYON_W785_CALC_VOID', meta,
    Column('SNAPSHOT_ID', String(36), primary_key=True),
    Column('CALIBRATION_ID', String(36), nullable=False),
    Column('VOIDED_AT', DateTime, nullable=False),
    Column('VOIDED_BY', String(80), nullable=False),
    Column('REASON', String(500), nullable=False))


def ensure_void_schema():
    """Migration only: invoked explicitly by installer, never in request handlers."""
    db = SessionLocal()
    try:
        void_table.create(bind=db.get_bind(), checkfirst=True)
    finally:
        db.close()


def void_calculation_snapshot(calibration_id, snapshot_id, actor, reason):
    actor = str(actor or '').strip()
    reason = str(reason or '').strip()
    if not actor or len(actor) > 80:
        raise ValueError('缺少有效登入人員。')
    if len(reason) < 4 or len(reason) > 500:
        raise ValueError('請填寫 4～500 字的作廢原因。')
    db = SessionLocal()
    try:
        with db.begin():
            from services.w785_transaction import lock_write
            lock_write(db, calibration_id=calibration_id)
            entry = db.execute(select(calculation_table).where(and_(
                calculation_table.c.CALIBRATION_ID == calibration_id,
                calculation_table.c.SNAPSHOT_ID == snapshot_id))).mappings().first()
            if entry is None:
                raise ValueError('找不到該檢量線的版次。')
            if entry['STATUS'] != 'CALCULATED_UNAPPROVED':
                raise ValueError('只能作廢待核定的有效版次。')
            if str(entry['CREATED_BY']) != actor:
                raise ValueError('僅允許計算版本建立人作廢，請洽權限管理人員。')
            if db.execute(select(void_table.c.SNAPSHOT_ID).where(
                void_table.c.SNAPSHOT_ID == snapshot_id)).first():
                raise ValueError('此版次已作廢。')
            # Even an unapproved trial constitutes a historical consumer of this version.
            if db.execute(select(result_table.c.RESULT_ID).where(
                result_table.c.CALIBRATION_SNAPSHOT_ID == snapshot_id).limit(1)).first():
                raise ValueError('此版次已被樣品試算引用，禁止作廢。')
            changed = db.execute(calculation_table.update().where(and_(
                calculation_table.c.CALIBRATION_ID == calibration_id,
                calculation_table.c.SNAPSHOT_ID == snapshot_id,
                calculation_table.c.STATUS == 'CALCULATED_UNAPPROVED')).values(STATUS='VOIDED'))
            if changed.rowcount != 1:
                raise ValueError('版次狀態已變更，請重新整理。')
            db.execute(void_table.insert().values(SNAPSHOT_ID=snapshot_id,
                CALIBRATION_ID=calibration_id, VOIDED_AT=datetime.utcnow(),
                VOIDED_BY=actor, REASON=reason))
    finally:
        db.close()
