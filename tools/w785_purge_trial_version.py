"""DEV-ONLY: delete one unapproved W785 calibration calculation version and its
sample trial snapshots, report selections and selection audit. Preserve sample
raw batches/files and original calibration capture. SQLite only, explicit opt-in.
"""
import argparse
import os
import sqlite3
import sys
import uuid
from datetime import datetime
from pathlib import Path

SNAPSHOT_TABLE = 'PHYON_W785_CALC_SNAPSHOT'
RESULT_TABLE = 'PHYON_W785_SAMPLE_CALC_SNAPSHOT'
SELECT_TABLE = 'PHYON_W785_REPORT_SELECT'
AUDIT_TABLE = 'PHYON_W785_REPORT_SELECT_AUDIT'
VOID_TABLE = 'PHYON_W785_CALC_VOID'
BATCH_TABLE = 'PHYON_W785_SAMPLE_BATCH'
ALLOWED_REFERENCES = {
    (RESULT_TABLE, 'CALIBRATION_SNAPSHOT_ID'),
    (VOID_TABLE, 'SNAPSHOT_ID'),
    (SELECT_TABLE, 'RESULT_ID'),
    (AUDIT_TABLE, 'RESULT_ID'),
}


def _assert_uuid(text):
    try:
        normalized = str(uuid.UUID(text))
    except (ValueError, AttributeError):
        raise ValueError('請使用完整的計算版本 UUID。')
    if normalized != text.lower():
        raise ValueError('UUID 格式不符合標準。')
    return normalized


def _tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _unknown_refs(conn):
    problems = []
    for table in _tables(conn):
        if not table.startswith('PHYON_W785_'):
            continue
        columns = {r[1].upper() for r in conn.execute('PRAGMA table_info("' + table + '")')}
        for col in ('CALIBRATION_SNAPSHOT_ID','SNAPSHOT_ID','RESULT_ID'):
            if col in columns and (table, col) not in ALLOWED_REFERENCES and table not in (SNAPSHOT_TABLE, RESULT_TABLE):
                problems.append(table + '.' + col)
    return sorted(problems)


def inspect(conn, snapshot_id):
    required = {SNAPSHOT_TABLE, RESULT_TABLE, BATCH_TABLE}
    absent = required - _tables(conn)
    if absent:
        raise ValueError('缺少資料表：' + ', '.join(sorted(absent)))
    unknown = _unknown_refs(conn)
    if unknown:
        raise ValueError('發現尚未核對的 W785 關聯欄位：' + ', '.join(unknown) + '。已停止，請核對後續新增的資料表。')
    row = conn.execute('SELECT SNAPSHOT_ID,CALIBRATION_ID,CREATED_AT,CREATED_BY,STATUS FROM "' + SNAPSHOT_TABLE + '" WHERE SNAPSHOT_ID=?', (snapshot_id,)).fetchone()
    if row is None:
        raise ValueError('找不到指定計算版本。')
    if row['STATUS'] != 'CALCULATED_UNAPPROVED':
        raise ValueError('僅允許清理未核定試算版本，目前：' + str(row['STATUS']))
    ids = [r[0] for r in conn.execute('SELECT RESULT_ID FROM "'+RESULT_TABLE+'" WHERE CALIBRATION_SNAPSHOT_ID=?', (snapshot_id,))]
    if ids:
        marks = ','.join('?' for _ in ids)
        for table in (SELECT_TABLE, AUDIT_TABLE):
            if table not in _tables(conn):
                continue
            # Explicitly reject dangling selections that reference non-existing RESULT_ID elsewhere? only controlled deletes.
    counts = {'sample_trials':len(ids), 'selections':0, 'selection_audits':0, 'batches_preserved':0, 'files_preserved':'all'}
    if ids:
        marks = ','.join('?' for _ in ids)
        for table, key in ((SELECT_TABLE,'selections'),(AUDIT_TABLE,'selection_audits')):
            if table in _tables(conn):
                counts[key] = conn.execute('SELECT count(*) FROM "' + table + '" WHERE RESULT_ID IN (' + marks + ')', ids).fetchone()[0]
        counts['batches_preserved'] = conn.execute('SELECT count(DISTINCT BATCH_ID) FROM "' + RESULT_TABLE + '" WHERE RESULT_ID IN (' + marks + ')', ids).fetchone()[0]
    if VOID_TABLE in _tables(conn) and conn.execute('SELECT 1 FROM "'+VOID_TABLE+'" WHERE SNAPSHOT_ID=?', (snapshot_id,)).fetchone():
        raise ValueError('此版本存在作廢紀錄，請先查核，不允許由此工具清理。')
    return row, ids, counts


def _database_from_project(root):
    # Read the application's actual configured bind, never assume a hardcoded SQLite path.
    sys.path.insert(0, str(root))
    os.chdir(str(root))
    from database import SessionLocal
    db=SessionLocal()
    try:
        bind=db.get_bind()
        if bind.dialect.name != 'sqlite':
            raise ValueError('禁止：此工具僅適用開發 SQLite，不能連接 Firebird。')
        path=bind.url.database
        if not path or path == ':memory:':
            raise ValueError('無法解析實際 SQLite 資料庫路徑。')
        result=Path(path)
        if not result.is_absolute(): result=(root/result).resolve()
        if not result.is_file(): raise ValueError('資料庫檔案不存在：'+str(result))
        return result
    finally:
        db.close()


def main():
    parser=argparse.ArgumentParser(description='W785 開發測試版次清理（預覽為預設，不寫入）')
    parser.add_argument('--project-root', required=True)
    parser.add_argument('--snapshot-id', required=True)
    parser.add_argument('--apply', action='store_true', help='實際清理（需 --confirm 及 --reason）')
    parser.add_argument('--confirm', help='再次輸入完整 UUID')
    parser.add_argument('--reason', help='清理原因，至少 4 字')
    args=parser.parse_args()
    root=Path(args.project_root).resolve()
    snapshot_id=_assert_uuid(args.snapshot_id)
    if not (root/'database.py').is_file(): raise ValueError('專案根目錄不正確。')
    db_file=_database_from_project(root)
    conn=sqlite3.connect(str(db_file), timeout=15)
    conn.row_factory=sqlite3.Row
    try:
        conn.execute('PRAGMA foreign_keys=ON')
        row, ids, counts=inspect(conn,snapshot_id)
        print('=== W785 開發測試版次清理預覽 ===')
        print('SQLite：',db_file)
        print('版本：',snapshot_id,'| 建立時間：',row['CREATED_AT'],'| 建立人：',row['CREATED_BY'])
        print('樣品試算：',counts['sample_trials'],'筆；出具選擇：',counts['selections'],'筆；選擇稽核：',counts['selection_audits'],'筆')
        print('保留：原始檢量線、樣品批次（涉及',counts['batches_preserved'],'批）、Agilent 原始檔與其他計算版本')
        if not args.apply:
            print('預覽完成；沒有修改任何資料。如需執行，須明確加入 --apply --confirm UUID --reason 原因。')
            return
        if os.environ.get('PHYON_ENABLE_DEV_LOGIN') != '1':
            raise ValueError('禁止執行：請先確認開發環境並設定 PHYON_ENABLE_DEV_LOGIN=1。')
        if os.environ.get('PHYON_W785_TEST_PURGE') != 'YES':
            raise ValueError('禁止執行：需設定 PHYON_W785_TEST_PURGE=YES。')
        if (args.confirm or '').lower()!=snapshot_id:
            raise ValueError('確認 UUID 不一致，已取消。')
        if not args.reason or len(args.reason.strip()) < 4:
            raise ValueError('清理原因至少 4 字。')
        # Backup through SQLite's official online backup API; leave untouched on failure.
        backup_dir=root/'backups'
        backup_dir.mkdir(exist_ok=True)
        backup=backup_dir/('W785_Stage05G9D_'+datetime.now().strftime('%Y%m%d_%H%M%S_%f')+'.sqlite3')
        dst=sqlite3.connect(str(backup))
        try:
            conn.backup(dst)
            check=dst.execute('PRAGMA integrity_check').fetchone()[0]
            if check!='ok': raise ValueError('備份完整性檢查失敗：'+str(check))
        finally:
            dst.close()
        print('已備份：',backup)
        try:
            conn.execute('BEGIN IMMEDIATE')
            current, newids, newcounts=inspect(conn,snapshot_id)
            if newids != ids or newcounts != counts or current['STATUS'] != row['STATUS']:
                raise ValueError('預覽後資料已變更，已取消，請重新執行。')
            if ids:
                marks=','.join('?' for _ in ids)
                for table in (AUDIT_TABLE, SELECT_TABLE):
                    if table in _tables(conn):
                        conn.execute('DELETE FROM "'+table+'" WHERE RESULT_ID IN ('+marks+')',ids)
            conn.execute('DELETE FROM "'+RESULT_TABLE+'" WHERE CALIBRATION_SNAPSHOT_ID=?',(snapshot_id,))
            affected=conn.execute('DELETE FROM "'+SNAPSHOT_TABLE+'" WHERE SNAPSHOT_ID=? AND STATUS=?',(snapshot_id,'CALCULATED_UNAPPROVED')).rowcount
            if affected != 1: raise ValueError('計算版本刪除數量不正確，取消。')
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        print('清理完成：僅刪除指定版本及其樣品試算／勾選紀錄；原始檔、批次與其他版本保留。')
        print('本工具僅限開發環境；正式資料必須使用稽核作廢／封存。')
    finally:
        conn.close()

if __name__=='__main__':
    try:
        main()
    except Exception as exc:
        print('停止：',str(exc),file=sys.stderr)
        sys.exit(1)
