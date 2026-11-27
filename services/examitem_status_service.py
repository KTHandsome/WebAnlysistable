"""Stage 36A-1: LIMS EXAMITEM execution eligibility, independent of control charts.

Activation: PHYON_EXAMITEM_ENFORCE=1 (off by default for backward compatibility).
Company: query LIMS ODBC; home: optional data/Phyon_ExamItem_Status.csv snapshot.
No network fallback to stale snapshot unless explicitly configured with PHYON_EXAMITEM_SOURCE=csv.
"""
import csv
import os
from contextlib import closing
from pathlib import Path

FIELDS = ('EXAMNO', 'VERIFIED', 'EXECUTABLE', 'HALTED', 'VERIFIED2')


def enabled():
    return os.environ.get('PHYON_EXAMITEM_ENFORCE', '').strip() == '1'


def _normalize(row, exam_no):
    data = {k: str(row.get(k) if row.get(k) is not None else '').strip() for k in FIELDS}
    if data['EXAMNO'].upper() != exam_no.upper():
        raise ValueError('EXAMITEM 測項代碼不符。')
    for key in ('VERIFIED', 'EXECUTABLE', 'HALTED'):
        if data[key] not in ('0', '1'):
            raise ValueError('EXAMITEM {} 欄位不是 0 或 1。'.format(key))
    return data


def _csv_status(root, exam_no):
    path = Path(root) / 'data' / 'Phyon_ExamItem_Status.csv'
    if not path.is_file():
        raise ValueError('找不到 EXAMITEM 同步檔，暫時無法確認執行資格。')
    with path.open('r', encoding='utf-8-sig', newline='') as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames or not set(FIELDS).issubset({x.strip().upper() for x in reader.fieldnames}):
            raise ValueError('EXAMITEM 同步檔缺少必要欄位。')
        matches = []
        for row in reader:
            upper_row = {str(k).strip().upper(): v for k, v in row.items() if k is not None}
            if str(upper_row.get('EXAMNO') or '').strip().upper() == exam_no.upper():
                matches.append(upper_row)
    if len(matches) != 1:
        raise ValueError('EXAMITEM 同步檔查無唯一對應測項。')
    return _normalize(matches[0], exam_no)


def _lims_status(exam_no):
    try:
        import pyodbc
        from services.lims_analysis_service import get_analysis_connection_string
    except ImportError:
        raise ValueError('無法載入 LIMS ODBC 連線模組。')
    try:
        with closing(pyodbc.connect(get_analysis_connection_string(), timeout=5)) as conn:
            with closing(conn.cursor()) as cur:
                cur.execute('SELECT EXAMNO, VERIFIED, EXECUTABLE, HALTED, VERIFIED2 FROM EXAMITEM WHERE EXAMNO = ?', exam_no)
                rows = cur.fetchmany(2)
    except Exception:
        # Do not disclose database credentials or connection details to the client.
        raise ValueError('無法查詢 LIMS EXAMITEM，請確認連線後再試。')
    if len(rows) != 1:
        raise ValueError('LIMS EXAMITEM 查無唯一對應測項。')
    row = dict(zip(FIELDS, rows[0]))
    return _normalize(row, exam_no)


def check_new_record(root, exam_no):
    """Returns status dict; raises ValueError if record creation is disallowed.

    Guard may be called from all new-record entry points. Existing drafts should
    be permitted through their existing ownership / review checks.
    """
    if not enabled():
        return None
    exam_no = str(exam_no or '').strip().upper()
    if not exam_no:
        raise ValueError('缺少 EXAMNO，無法確認檢驗項目執行資格。')
    source = os.environ.get('PHYON_EXAMITEM_SOURCE', 'lims').strip().lower()
    if source == 'lims':
        status = _lims_status(exam_no)
    elif source == 'csv':
        status = _csv_status(root, exam_no)
    else:
        raise ValueError('PHYON_EXAMITEM_SOURCE 設定錯誤，僅允許 lims 或 csv。')
    if status['HALTED'] == '1':
        raise ValueError('此檢驗項目已停用（EXAMITEM.HALTED=1），不得新建紀錄。')
    if status['VERIFIED'] == '0' and status['EXECUTABLE'] != '1':
        raise ValueError('此非認證檢驗項目未核准執行（EXECUTABLE=0）。')
    return status
