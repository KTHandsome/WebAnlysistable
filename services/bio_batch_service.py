"""Explicit batch membership for E202/E230/E215, with read-only legacy fallback."""
import re


def batch_groups(data, membrane=False, require_nonempty=False):
    """Return ordered groups of sample rows (membrane) or SIDs (E215).

    Explicit membership is authoritative; flat samples must be in exactly the
    same order. Reject partial/mixed metadata, duplicates, missing samples,
    invalid IDs and over-capacity batches. Legacy data retains 10-row slicing.
    """
    if not isinstance(data, dict):
        raise ValueError('批次資料格式錯誤。')
    samples, batches = data.get('samples'), data.get('batches')
    if not isinstance(samples, list) or not isinstance(batches, list) or len(samples)>500 or len(batches)>500:
        raise ValueError('樣品或批次資料格式錯誤（最多500筆／批）。')
    ids = [r.get('sid') if isinstance(r, dict) else None for r in samples] if membrane else samples
    if any(not isinstance(sid, str) or not sid or sid.startswith('BLANK-') for sid in ids) or len(set(ids)) != len(ids):
        raise ValueError('樣品識別碼無效或重複。')
    if any(not isinstance(b, dict) for b in batches):
        raise ValueError('批次格式錯誤。')
    explicit = any('batch_id' in b or 'sample_ids' in b for b in batches)
    if explicit:
        keys, groups = set(), []
        for b in batches:
            key, group = b.get('batch_id'), b.get('sample_ids')
            if not isinstance(key, str) or not re.fullmatch(r'B[1-9][0-9]{0,8}',key) or key in keys:
                raise ValueError('批次識別碼無效或重複。')
            keys.add(key)
            if not isinstance(group,list) or len(group)>10 or any(not isinstance(sid,str) for sid in group):
                raise ValueError('每批最多10筆樣品，批次歸屬須完整。')
            groups.append(group)
        if [sid for group in groups for sid in group] != ids:
            raise ValueError('批次歸屬與樣品清單不一致。')
    else:
        if len(batches)!=(len(ids)+9)//10:
            raise ValueError('舊版批次資料不符。')
        groups=[ids[i:i+10] for i in range(0,len(ids),10)]
    if require_nonempty and (not ids or any(not group for group in groups)):
        raise ValueError('請至少加入一筆樣品；空批次不可正式儲存或匯出，請先移入樣品或刪除空批次。')
    if membrane:
        by_id=dict(zip(ids,samples))
        return [[by_id[sid] for sid in group] for group in groups]
    return groups
