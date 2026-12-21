"""06B.4F BFB R2: mode-specific evidence and forward coverage of raw acquisitions.
No database access, no chemical calculation, no formal approval.
"""
from collections import defaultdict
from services.w785_sequence_service import parse_acquire_time

LIMIT_SECONDS = 12 * 3600
VALUES = {'PASS', 'FAIL', 'NONE', 'PENDING'}


def is_bfb_name(sample_id):
    value = str(sample_id or '').strip().upper()
    return value.startswith('BFB') or value.endswith('BFB')


def eligible_role(mode, role):
    return (mode == 'SCAN' and role in ('CCV', 'CCC')) or (mode == 'SIM' and role == 'BFB')


def legacy_bfb(file):
    return file.get('role') != 'BFB' and is_bfb_name(file.get('source_sample_id'))


def coverage(batch, mode, checks):
    """Use each raw file once, not subbatch display references or selection state.
    A confirmed Pass starts a window, Fail/Pending invalidate certainty, None does
    not renew it. A same-time tune and another acquisition cannot establish order.
    A later Pass cannot retrospectively cover earlier measurements.
    """
    files = batch.get('files') or []
    warnings = []
    if mode not in ('SCAN', 'SIM'):
        warnings.append('檢量線模式待核對，不推定 BFB 查核來源。')
    if checks is None:
        warnings.append('BFB 資料表尚未初始化。')
    if any(legacy_bfb(f) for f in files):
        warnings.append('舊版批次含未正確分類的 BFB；保留歷史快照，請另建批次重新匯入核對。')
    if any(f.get('role') == 'BFB' and mode == 'SCAN' for f in files):
        warnings.append('SCAN 批次有獨立 BFB，與本版模式規則不符，須核對。')
    ids = [str(f['file_id']) for f in files]
    if len(ids) != len(set(ids)):
        warnings.append('原始量測識別重複。')
    times = defaultdict(list)
    for f in files:
        try:
            times[parse_acquire_time(f.get('acquire_time'))].append(f)
        except (ValueError, TypeError):
            warnings.append('Acquire Time 無法解析：' + str(f.get('filename') or ''))
    valid = not warnings
    rows = []
    reference = None
    blocked = '待確認'
    reason = '缺少前一筆已確認 Pass 的 BFB'
    for dt, group in sorted(times.items()):
        group.sort(key=lambda f: str(f['file_id']))
        candidates = [f for f in group if eligible_role(mode, f.get('role'))]
        ambiguous = bool(candidates) and len(group) > 1
        if ambiguous:
            reference = None
            blocked = '待確認'
            reason = 'BFB 查核與其他量測同時刻，實際先後待核對'
        for f in group:
            ident = str(f['file_id'])
            node = eligible_role(mode, f.get('role'))
            value = (checks or {}).get(ident, {}).get('value', 'PENDING') if node else None
            if node and value not in VALUES:
                value = 'PENDING'
            time = dt.isoformat(sep=' ')
            if node and not ambiguous:
                if value == 'PASS':
                    reference = dict(file_id=ident, sample=f['source_sample_id'], time=time, dt=dt)
                    blocked = None
                    reason = ''
                elif value == 'FAIL':
                    reference = None
                    blocked = '不符合'
                    reason = '最近 BFB Fail，須重新取得 Pass'
                elif value == 'PENDING':
                    reference = None
                    blocked = '待確認'
                    reason = '最近 BFB 尚未確認'
                # NONE means not executed; retain previous evidence without renewal.
            elapsed = (dt - reference['dt']).total_seconds() if reference else None
            state = blocked or ('符合' if elapsed is not None and 0 <= elapsed <= LIMIT_SECONDS else '不符合')
            note = reason if blocked else ('超過12小時' if state == '不符合' else '')
            if not valid:
                state = '待確認'
                note = '批次原始資料或 BFB 設定待核對'
            rows.append(dict(file_id=ident, sample=f['source_sample_id'], filename=f.get('filename'),
                role=f['role'], time=time, node=node, value=value,
                previous={k:v for k,v in reference.items() if k != 'dt'} if reference else None,
                elapsed_seconds=elapsed, elapsed_hours=elapsed/3600 if elapsed is not None else None,
                state=state, note=note))
    states = [r['state'] for r in rows]
    overall = ('待確認' if not valid else '不符合' if '不符合' in states else
               '符合' if states and all(v == '符合' for v in states) else '待確認')
    return dict(mode=mode, state=overall, rows=rows, warnings=warnings, hours=12,
                passed=sum(v=='符合' for v in states), failed=sum(v=='不符合' for v in states),
                pending=sum(v=='待確認' for v in states) + len(files)-len(rows))
