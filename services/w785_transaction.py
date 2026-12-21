"""W785 transaction guard. SQLite keeps BEGIN IMMEDIATE; Firebird serializes writes
on the existing calibration parent record. No DDL and no scientific data changes.
All W785 mutation paths for a persisted calibration must take this lock first.
"""
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError


class W785TransactionError(ValueError):
    pass


def database_kind(bind):
    name = str(bind.dialect.name).strip().lower()
    if name == 'sqlite':
        return 'sqlite'
    if name in ('firebird', 'firebird.firebird'):
        return 'firebird'
    raise W785TransactionError('W785 不支援此資料庫。')


def missing_tables(db, *tables):
    from sqlalchemy import inspect
    inspector = inspect(db.connection())
    names = {str(name).upper() for name in inspector.get_table_names()}
    return [str(t.name if hasattr(t, 'name') else t) for t in tables
            if str(t.name if hasattr(t, 'name') else t).upper() not in names]


def require_tables(db, *tables):
    missing = missing_tables(db, *tables)
    if missing:
        raise W785TransactionError('W785 資料表尚未初始化：' + ', '.join(missing))


def lock_write(db, calibration_id=None, batch_id=None, result_id=None, actor=None):
    """Must be called inside db.begin(), before business reads/writes.

    For Firebird, a no-op UPDATE of the parent STATUS creates a write lock/version.
    Subsequent transactions either acquire it after the previous commit (read
    committed) or fail with update conflict (snapshot); never retry stale input.
    Batch/result ownership and draft status are checked again after acquisition.
    New calibration creation uses the existing unique mode registry instead.
    """
    from services.w785_calibration_service import calibration_table
    from services.w785_sample_service import batch_table
    from services.w785_result_service import result_table
    kind = database_kind(db.get_bind())
    if not (calibration_id or batch_id or result_id):
        raise W785TransactionError('缺少 W785 交易歸屬。')
    if kind == 'sqlite':
        db.execute(text('BEGIN IMMEDIATE'))

    def result_row():
        row = db.execute(select(result_table.c.BATCH_ID, result_table.c.CREATED_BY,
                                result_table.c.STATUS).where(
            result_table.c.RESULT_ID == result_id)).mappings().first()
        if (not row or (actor is not None and row['CREATED_BY'] != str(actor))
                or row['STATUS'] != 'SAMPLE_CALCULATED_UNAPPROVED'):
            raise W785TransactionError('試算版本不存在、不可編輯或無權限。')
        return row

    def batch_row(ident):
        row = db.execute(select(batch_table.c.CALIBRATION_ID, batch_table.c.CREATED_BY,
                                batch_table.c.STATUS).where(
            batch_table.c.BATCH_ID == ident)).mappings().first()
        if (not row or (actor is not None and row['CREATED_BY'] != str(actor))
                or row['STATUS'] != 'RAW_CAPTURE_UNVERIFIED'):
            raise W785TransactionError('批次不存在、非可編輯草稿或無權限。')
        return row

    if result_id:
        owner_batch = result_row()['BATCH_ID']
        if batch_id and batch_id != owner_batch:
            raise W785TransactionError('試算與批次歸屬不符。')
        batch_id = owner_batch
    if batch_id:
        owner_calibration = batch_row(batch_id)['CALIBRATION_ID']
        if calibration_id and calibration_id != owner_calibration:
            raise W785TransactionError('批次與檢量線歸屬不符。')
        calibration_id = owner_calibration
    if kind == 'firebird':
        try:
            # Deliberately use an actual UPDATE, not a process-local Python lock.
            # Firebird retains this record write lock until commit or rollback.
            changed = db.execute(update(calibration_table).where(
                calibration_table.c.CALIBRATION_ID == calibration_id,
                calibration_table.c.METHOD_CODE == 'W785').values(
                STATUS=calibration_table.c.STATUS))
        except DBAPIError as exc:
            raise W785TransactionError('W785 交易無法取得資料鎖，請重新整理後再操作。') from exc
        if changed.rowcount != 1:
            raise W785TransactionError('找不到檢量線或資料庫未確認鎖定，作業已停止。')
    elif not db.execute(select(calibration_table.c.CALIBRATION_ID).where(
            calibration_table.c.CALIBRATION_ID == calibration_id)).first():
        raise W785TransactionError('找不到檢量線。')
    if batch_id and batch_row(batch_id)['CALIBRATION_ID'] != calibration_id:
        raise W785TransactionError('批次已變更，請重新整理。')
    if result_id:
        bound=result_row()
        if bound['BATCH_ID'] != batch_id:
            raise W785TransactionError('試算已變更，請重新整理。')
        latest=db.execute(select(result_table.c.RESULT_ID,result_table.c.CREATED_AT).where(
            result_table.c.BATCH_ID==batch_id,
            result_table.c.CREATED_BY==bound['CREATED_BY']).order_by(
            result_table.c.CREATED_AT.desc()).limit(2)).all()
        if not latest or str(latest[0][0])!=str(result_id) or (len(latest)>1 and latest[0][1]<=latest[1][1]):
            raise W785TransactionError('歷史計算紀錄或版本順序待核對，請重新整理至目前紀錄。')
    return calibration_id
