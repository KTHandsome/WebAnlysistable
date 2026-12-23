"""Stage05G7: audit-logged sample/QAQC inclusion selection, independent of immutable snapshots.

Selection is NOT analytical approval or LIMS export authorization.
"""
import uuid
import math
from datetime import datetime
from sqlalchemy import Table, Column, MetaData, String, DateTime, select, and_
from database import SessionLocal

metadata = MetaData()
selection_table = Table('PHYON_W785_REPORT_SELECT', metadata,
    Column('RESULT_ID', String(36), primary_key=True),
    Column('FILE_ID', String(36), primary_key=True),
    Column('COMPOUND_KEY', String(96), primary_key=True),
    Column('ACTOR', String(80), primary_key=True),
    Column('EXAMNO', String(32)),
    Column('IS_SELECTED', String(1), nullable=False),
    Column('REASON', String(240)),
    Column('CHANGED_AT', DateTime, nullable=False))
audit_table = Table('PHYON_W785_REPORT_SELECT_AUDIT', metadata,
    Column('EVENT_ID', String(36), primary_key=True),
    Column('RESULT_ID', String(36), nullable=False),
    Column('FILE_ID', String(36), nullable=False),
    Column('COMPOUND_KEY', String(96), nullable=False),
    Column('ACTOR', String(80), nullable=False),
    Column('EXAMNO', String(32)),
    Column('OLD_SELECTION', String(1)),
    Column('NEW_SELECTION', String(1), nullable=False),
    Column('REASON', String(240)),
    Column('CHANGED_AT', DateTime, nullable=False))

class W785SelectionError(ValueError):
    pass

def ensure_schema():
    db = SessionLocal()
    try:
        from services.w785_transaction import database_kind, require_tables
        if database_kind(db.get_bind()) == 'firebird':
            require_tables(db, selection_table, audit_table)
        else:
            selection_table.create(db.get_bind(), checkfirst=True)
            audit_table.create(db.get_bind(), checkfirst=True)
    finally:
        db.close()

def compound_key(row):
    # Include role, LIMS EXAMNO and English name, so IS/SS remain individually traceable.
    key = '|'.join((str(row.get('role') or '').strip().upper(),
                    str(row.get('examno') or '').strip().upper(),
                    ''.join(str(row.get('compound') or '').casefold().split())))
    if len(key) > 96 or not str(row.get('compound') or '').strip():
        raise W785SelectionError('無效的化合物識別。')
    return key

def default_selected(file, row):
    quality = str(file.get('role') or '').strip().upper()
    if quality in ('BK','ICBK','CCBK','CCV','CCC','ICV','QC','MS','MSD','DUP','LCS','LCSD'):
        return True  # QAQC: include in QC record, never implies passed.
    if quality != 'SAMPLE':
        return False  # Unknown file roles must not auto-include.
    if str(row.get('role') or '').upper() != 'TARGET':
        return False
    # Stage06B.1A: diluted samples default to measured RT-pass targets only.
    try:
        factor = float(file.get('factor', 1))
    except (TypeError, ValueError, OverflowError):
        return False
    if not math.isfinite(factor) or factor < 1:
        return False
    if factor > 1:
        return row.get('rt_status') == 'PASS' and row.get('status') != 'MISSING' and row.get('area') is not None and row.get('area') > 0
    # A true zero-area nondetect may still be reported as <ND.
    # Never treat a positive-area peak with a missing R.T. as nondetect.
    if row.get('status') == 'NON_DETECT' and row.get('area') == 0:
        return True
    if row.get('rt_status') != 'PASS':
        return False
    # Historical pre-05G7 snapshots lack a trusted undiluted concentration class;
    # never infer it from a dilution-adjusted value.
    return (row.get('limit_basis') == 'UNDILUTED_SOLUTION'
            and row.get('concentration_class') == 'ABOVE_QDL')

def get_saved(batch_history, actor, db=None):
    if db is None:
        ensure_schema()
    else:
        from services.w785_transaction import require_tables
        require_tables(db, selection_table, audit_table)
    ids = [str(h.get('result_id')) for h in batch_history if h.get('result_id')]
    if not ids:
        return {}
    own_db = db is None
    db = SessionLocal() if own_db else db
    try:
        rows = db.execute(select(selection_table).where(and_(
            selection_table.c.RESULT_ID.in_(ids),
            selection_table.c.ACTOR == actor))).mappings().all()
        return {(r['RESULT_ID'],r['FILE_ID'],r['COMPOUND_KEY']): r['IS_SELECTED']=='1' for r in rows}
    finally:
        if own_db: db.close()

def update_selection(result_id, file_id, actor, rows, selected_keys, reason, recommendation=None, expected_saved=None):
    """rows: verified visible tuples (key, examno, default). Caller validates ownership.

    One audit row per change, including the first explicit choice. No snapshot edits.
    """
    ensure_schema()
    reason = str(reason or '').strip()[:240]
    if recommendation is None and any(key in selected_keys and not initial for key, _examno, initial in rows) and not reason:
        raise W785SelectionError('勾選非預設出具測項時，必須填寫原因。')
    now=datetime.utcnow()
    db=SessionLocal()
    count=0
    try:
        with db.begin():
            from services.w785_transaction import lock_write
            lock_write(db, result_id=result_id, actor=actor)
            if expected_saved is not None:
                current = db.execute(select(selection_table).where(and_(
                    selection_table.c.RESULT_ID==result_id,selection_table.c.ACTOR==actor))).mappings().all()
                current = {(r['RESULT_ID'],r['FILE_ID'],r['COMPOUND_KEY']): r['IS_SELECTED']=='1' for r in current}
                if current != expected_saved:
                    raise W785SelectionError('出具選擇已更新，請重新整理。')
            for key, examno, initial in rows:
                desired = key in selected_keys
                old=db.execute(select(selection_table.c.IS_SELECTED).where(and_(
                    selection_table.c.RESULT_ID==result_id,
                    selection_table.c.FILE_ID==file_id,
                    selection_table.c.COMPOUND_KEY==key,
                    selection_table.c.ACTOR==actor))).scalar_one_or_none()
                was = (old=='1') if old is not None else bool(initial)
                if was == desired:
                    continue
                if recommendation is not None and desired and not recommendation.get((result_id,file_id,key),False) and not reason:
                    raise W785SelectionError('勾選非推薦出具測項時，必須填寫原因。')
                if old is None:
                    db.execute(selection_table.insert().values(RESULT_ID=result_id,FILE_ID=file_id,
                        COMPOUND_KEY=key, ACTOR=actor, EXAMNO=examno,
                        IS_SELECTED='1' if desired else '0',REASON=reason,CHANGED_AT=now))
                else:
                    db.execute(selection_table.update().where(and_(
                        selection_table.c.RESULT_ID==result_id,
                        selection_table.c.FILE_ID==file_id,
                        selection_table.c.COMPOUND_KEY==key,
                        selection_table.c.ACTOR==actor)).values(
                        IS_SELECTED='1' if desired else '0', REASON=reason,CHANGED_AT=now))
                db.execute(audit_table.insert().values(EVENT_ID=str(uuid.uuid4()),
                    RESULT_ID=result_id,FILE_ID=file_id,COMPOUND_KEY=key,
                    ACTOR=actor,EXAMNO=examno,OLD_SELECTION='1' if was else '0',
                    NEW_SELECTION='1' if desired else '0',REASON=reason,CHANGED_AT=now))
                count+=1
        return count
    finally:
        db.close()
