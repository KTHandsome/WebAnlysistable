"""W785 result presentation choice; separate from immutable scientific results.

Explicit SQLite schema migration. This never approves or changes scientific data.
"""
from datetime import datetime
import uuid
from sqlalchemy import Column, DateTime, MetaData, String, Table, select, and_, update
from database import SessionLocal

metadata = MetaData()
preferences = Table('PHYON_W785_RESULT_DISPLAY_PREF', metadata,
    Column('RESULT_ID', String(36), primary_key=True),
    Column('FILE_ID', String(36), primary_key=True),
    Column('ACTOR', String(80), primary_key=True),
    Column('ND_DILUTE_MDL', String(1), nullable=False),
    Column('CHANGED_AT', DateTime, nullable=False))
audit = Table('PHYON_W785_RESULT_DISPLAY_PREF_AUDIT', metadata,
    Column('EVENT_ID', String(36), primary_key=True),
    Column('RESULT_ID', String(36), nullable=False),
    Column('FILE_ID', String(36), nullable=False),
    Column('ACTOR', String(80), nullable=False),
    Column('OLD_VALUE', String(1), nullable=False),
    Column('NEW_VALUE', String(1), nullable=False),
    Column('CHANGED_AT', DateTime, nullable=False))

class W785DisplayPreferenceError(ValueError):
    pass


def ensure_schema():
    db = SessionLocal()
    try:
        bind = db.get_bind()
        preferences.create(bind=bind, checkfirst=True)
        audit.create(bind=bind, checkfirst=True)
    finally:
        db.close()


def get_preferences(result_ids, actor, db=None):
    if not result_ids:
        return {}
    own_db = db is None
    db = SessionLocal() if own_db else db
    try:
        from services.w785_transaction import missing_tables
        if missing_tables(db, preferences):
            raise W785DisplayPreferenceError('顯示偏好資料表尚未初始化，請由管理員執行 W785 G9L 遷移。')
        rows = db.execute(select(preferences).where(and_(
            preferences.c.RESULT_ID.in_(result_ids),
            preferences.c.ACTOR == actor))).mappings().all()
        return {(r['RESULT_ID'], r['FILE_ID']): r['ND_DILUTE_MDL'] == '1' for r in rows}
    finally:
        if own_db: db.close()


def save_preference(result_id, file_id, actor, enable):
    if not all([result_id, file_id, actor]) or len(str(actor)) > 80 or not isinstance(enable, bool):
        raise W785DisplayPreferenceError('顯示偏好參數不正確。')
    db = SessionLocal()
    try:
        with db.begin():
            from services.w785_transaction import lock_write
            lock_write(db, result_id=result_id, actor=actor)
            old = db.execute(select(preferences.c.ND_DILUTE_MDL).where(and_(
                preferences.c.RESULT_ID == result_id,
                preferences.c.FILE_ID == file_id,
                preferences.c.ACTOR == actor))).scalar_one_or_none()
            previous = old == '1'
            if previous == enable:
                return False
            now = datetime.utcnow()
            if old is None:
                db.execute(preferences.insert().values(RESULT_ID=result_id,
                    FILE_ID=file_id, ACTOR=actor, ND_DILUTE_MDL='1' if enable else '0', CHANGED_AT=now))
            else:
                db.execute(update(preferences).where(and_(
                    preferences.c.RESULT_ID == result_id,
                    preferences.c.FILE_ID == file_id,
                    preferences.c.ACTOR == actor)).values(
                    ND_DILUTE_MDL='1' if enable else '0', CHANGED_AT=now))
            db.execute(audit.insert().values(EVENT_ID=str(uuid.uuid4()),
                RESULT_ID=result_id, FILE_ID=file_id, ACTOR=actor,
                OLD_VALUE='1' if previous else '0', NEW_VALUE='1' if enable else '0',
                CHANGED_AT=now))
            return True
    finally:
        db.close()
