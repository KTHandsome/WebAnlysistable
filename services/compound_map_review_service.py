"""Stage05H-MAP3: independently reviewed W785 IS/SS compound identities.

The CSV is the active configuration. This workflow alone can transition PENDING to
APPROVED, after explicit operator confirmation. Audit JSONL plus immutable CSV
backup are written before returning success. No Firebird or LIMS integration.
"""
import csv
import hashlib
import io
import json
import os
from datetime import datetime
from pathlib import Path

from services.compound_map_import_service import validate, target_path, write_atomic

class CompoundReviewError(ValueError):
    pass

REVIEW_ROLES = {'IS', 'SS'}
REQUIRED_W785 = {
    'Fluorobenzene': ('IS', '', '1', '1'),
    '4-Bromofluorobenzene': ('SS', 'W785-001', '1', '1'),
    '1,2-Dichlorobenzene-D4': ('SS', 'W785-001', '1', '1'),
}


def current(root):
    path = target_path(root, 'W785')
    if not path.is_file():
        raise CompoundReviewError('找不到已發布 W785 化合物設定 CSV。')
    raw = path.read_bytes()
    try:
        data = validate(raw, 'W785')
    except ValueError as exc:
        raise CompoundReviewError(str(exc))
    return path, raw, data


def review_rows(root):
    _, raw, data = current(root)
    rows = []
    for r in data['rows']:
        if r['COMPOUND_ROLE'].strip().upper() in REVIEW_ROLES:
            rows.append({k: str(v or '').strip() for k, v in r.items()})
    return {'rows': rows, 'sha256': hashlib.sha256(raw).hexdigest(),
            'pending': sum(r['REVIEW_STATUS'].upper() == 'PENDING' for r in rows)}


def _assert_review_identity(rows):
    by_name = {r['AGILENT_NAME']: r for r in rows}
    if len(by_name) != len(rows):
        raise CompoundReviewError('化合物名稱重複。')
    for name, (role, parent, start, factor) in REQUIRED_W785.items():
        r = by_name.get(name)
        if r is None or (r['COMPOUND_ROLE'].strip().upper(), r['IS_COMPOUND_ID'].strip(),
                         r['CAL_START_STD'].strip(), r['CAL_CONC_FACTOR'].strip()) != (role, parent, start, factor):
            raise CompoundReviewError(name + ' 的 IS／SS 身分、內標對應或標準點設定不符合確認規則。')
    if any(r['COMPOUND_ROLE'].strip().upper() in REVIEW_ROLES and r['AGILENT_NAME'] not in REQUIRED_W785 for r in rows):
        raise CompoundReviewError('發現未定義的 IS／SS，禁止確認。')
    xy = by_name.get('m-Xylene & p-Xylene')
    if not xy or xy['COMPOUND_ROLE'].strip().upper() != 'TARGET' or xy['CAL_CONC_FACTOR'].strip() not in ('2', '2.0'):
        raise CompoundReviewError('m-Xylene & p-Xylene 濃度倍率須為 2。')


def approve(root, compound_id, expected_sha, actor, actor_name, reason):
    """Update one identity under lock; return updated SHA. Lock is Windows+Linux compatible via O_EXCL.

    Pending status never changes by importing a CSV; this workflow validates the
    just-read authoritative published bytes and preserves the complete audit trail.
    """
    actor = str(actor or '').strip()
    if not actor or len(actor) > 80:
        raise CompoundReviewError('無有效的操作者識別。')
    actor_name = str(actor_name or actor)[:120]
    reason = str(reason or '').strip()
    if len(reason) < 4 or len(reason) > 500:
        raise CompoundReviewError('確認依據須為 4～500 字。')
    expected_sha = str(expected_sha or '').strip()
    if len(expected_sha) != 64:
        raise CompoundReviewError('CSV 版本識別不完整，請重新載入。')
    folder = Path(root) / 'backups'
    folder.mkdir(parents=True, exist_ok=True)
    lockpath = folder / '.W785_Compound_Review.lock'
    try:
        lock_fd = os.open(str(lockpath), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise CompoundReviewError('另一筆化合物確認正在執行，請稍後重新整理；如鎖定檔殘留請管理員檢查。')
    try:
        with os.fdopen(lock_fd, 'w', encoding='utf-8') as h:
            h.write(actor + '\n')
        path, before, data = current(root)
        old_hash = hashlib.sha256(before).hexdigest()
        if old_hash != expected_sha:
            raise CompoundReviewError('已發布 CSV 在畫面開啟後變更，請重新整理。')
        _assert_review_identity(data['rows'])
        row = next((r for r in data['rows'] if r['COMPOUND_ID'].strip() == compound_id), None)
        if row is None or row['AGILENT_NAME'] not in REQUIRED_W785 or row['COMPOUND_ROLE'].strip().upper() not in REVIEW_ROLES:
            raise CompoundReviewError('僅可確認 W785 已定義的 IS／SS 化合物。')
        if row['REVIEW_STATUS'].strip().upper() != 'PENDING':
            raise CompoundReviewError('該化合物已非待核定，請重新整理。')
        row['REVIEW_STATUS'] = 'APPROVED'
        buffer = io.StringIO(newline='')
        writer = csv.DictWriter(buffer, fieldnames=data['fields'], lineterminator='\r\n')
        writer.writeheader(); writer.writerows(data['rows'])
        after = buffer.getvalue().encode('utf-8-sig')
        validate(after, 'W785')
        new_hash = hashlib.sha256(after).hexdigest()
        timestamp = datetime.utcnow().strftime('%Y%m%d_%H%M%S_%f')
        backup_path = folder / ('W785_Compound_Review_' + timestamp + '.csv')
        with open(backup_path, 'xb') as h:
            h.write(before); h.flush(); os.fsync(h.fileno())
        event = {'time_utc': datetime.utcnow().isoformat() + 'Z',
                 'method': 'W785', 'event': 'APPROVE_COMPOUND_IDENTITY',
                 'compound_id': compound_id, 'compound_name': row['AGILENT_NAME'],
                 'role': row['COMPOUND_ROLE'], 'is_compound_id': row['IS_COMPOUND_ID'],
                 'cal_start_std': row['CAL_START_STD'], 'cal_conc_factor': row['CAL_CONC_FACTOR'],
                 'actor_id': actor, 'actor_name': actor_name, 'reason': reason,
                 'before_sha256': old_hash, 'after_sha256': new_hash,
                 'backup': str(backup_path)}
        audit_path = folder / 'W785_Compound_Review_Audit.jsonl'
        # Write audit before publishing new CSV; on a write failure the CSV stays untouched.
        # Preserve a complete, append-only event even if the final atomic replacement fails.
        with open(audit_path, 'a', encoding='utf-8') as h:
            h.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + '\n')
            h.flush(); os.fsync(h.fileno())
        write_atomic(path, after)
        return new_hash
    except OSError as exc:
        raise CompoundReviewError('確認流程存檔失敗，請管理員核對正式 CSV 與稽核紀錄：' + str(exc))
    finally:
        lockpath.unlink(missing_ok=True)


def evidence(root, compound_id):
    """Find audit evidence for approved IS/SS, independent of CSV-supplied status."""
    p = Path(root) / 'backups' / 'W785_Compound_Review_Audit.jsonl'
    if not p.is_file():
        return False
    try:
        with open(p, 'r', encoding='utf-8') as h:
            for line in h:
                item = json.loads(line)
                if (item.get('method') == 'W785' and item.get('event') == 'APPROVE_COMPOUND_IDENTITY'
                        and item.get('compound_id') == compound_id and item.get('actor_id')
                        and item.get('after_sha256') and item.get('reason')):
                    return True
    except (OSError, ValueError):
        return False
    return False
