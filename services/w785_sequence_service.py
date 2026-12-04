"""W785 Stage06A: deterministic, read-only analysis sequence projection.
No QA/QC coverage decision, no database writes, no change to snapshot order.
"""
import re
from datetime import datetime
from collections import Counter

MONTHS = {m: i for i, m in enumerate('Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.lower().split(), 1)}
LIMIT = 10
PARENT_ROLES = ('SAMPLE', 'DUP', 'MS', 'MSD')


def parse_acquire_time(raw):
    """Agilent instrument local time, English month names, 12-hour clock."""
    m = re.fullmatch(r'\s*(\d{1,2})\s+([A-Za-z]{3})\s+(\d{4})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([ap]m)\s*', str(raw or ''), re.I)
    if not m:
        raise ValueError('無法辨識 Acquire Time：' + str(raw or ''))
    d, mon, year, hour, minute, second, period = m.groups()
    h = int(hour)
    if mon.lower() not in MONTHS or not 1 <= h <= 12:
        raise ValueError('Acquire Time 日期或小時不正確：' + str(raw))
    return datetime(int(year), MONTHS[mon.lower()], int(d), h % 12 + (12 if period.lower() == 'pm' else 0), int(minute), int(second or 0))


def _fmt(dt):
    return dt.strftime('%Y-%m-%d %H:%M:%S') if dt is not None else '—'


def build_sequence(files):
    """One primary owner per file. Shared closing CCV is a display-only reference.
    First acquisition of each distinct SAMPLE defines its group. Parent QA and
    dilution measurements always stay with their parent even if acquired late.
    A BK in the boundary gap starts the following group; latest preceding CCV
    in that gap is shown in both groups without duplicating source data.
    """
    valid, invalid, warnings = [], [], []
    for f in files:
        item = dict(f)
        try:
            item['_dt'] = parse_acquire_time(item.get('acquire_time'))
            item['time_display'] = _fmt(item['_dt'])
            valid.append(item)
        except (ValueError, TypeError):
            item['time_display'] = str(item.get('acquire_time') or '—')
            invalid.append(item)
    valid.sort(key=lambda f: (f['_dt'], f.get('filename',''), f.get('file_id','')))
    invalid.sort(key=lambda f: (f.get('filename',''), f.get('file_id','')))
    if invalid:
        warnings.append('有 %d 份時間無法解析；不產生推定批次，請核對原始資料。' % len(invalid))
    if any(n > 1 for n in Counter(f['_dt'] for f in valid).values()):
        warnings.append('有相同 Acquire Time；同時刻以檔名及檔案 ID 穩定排序，實際先後待確認。')
    parents, first = {}, []
    for i, f in enumerate(valid):
        if f['role'] == 'SAMPLE' and f['base_sample_id'] not in parents:
            parents[f['base_sample_id']] = len(first) // LIMIT
            first.append(i)
    total = len({f['base_sample_id'] for f in files if f['role'] == 'SAMPLE'})
    result = dict(version='06B.2', sample_count=total, file_count=len(files),
                  qa_count=sum(f['role'] != 'SAMPLE' for f in files), groups=[], warnings=warnings,
                  raw_files=valid + invalid, invalid_count=len(invalid),
                  date=valid[0]['_dt'].date().isoformat() if valid and not invalid else '—',
                  start=_fmt(valid[0]['_dt']) if valid and not invalid else '—',
                  end=_fmt(valid[-1]['_dt']) if valid and not invalid else '—')
    if invalid or not valid:
        return result
    count = max(1, (len(first) + LIMIT - 1) // LIMIT)
    if not first:
        warnings.append('未找到正式樣品；僅列出品管量測，不能視為完整分析批次。')
    starts, shared = [0], {}
    for g in range(1, count):
        prev, nxt = first[g * LIMIT - 1], first[g * LIMIT]
        gap = list(range(prev + 1, nxt))
        bks = [i for i in gap if valid[i]['role'] == 'BK']
        boundary = bks[-1] if bks else nxt
        starts.append(boundary)
        ccv = [i for i in gap if i < boundary and valid[i]['role'] == 'CCV']
        if ccv:
            shared[g] = ccv[-1]
        if not bks or not ccv:
            warnings.append('BATCH%d／BATCH%d 邊界缺少可辨識的 BK 或 CCV；依正式樣品數暫分，涵蓋待核對。' % (g, g+1))
        if len(bks) > 1:
            warnings.append('BATCH%d 邊界有多筆 BK，暫以最後一筆 BK 為分界，待核對。' % (g+1))
    owned = [[] for _ in range(count)]
    for i, f in enumerate(valid):
        chronological = max(g for g, start in enumerate(starts) if start <= i)
        group = chronological
        if f['role'] in PARENT_ROLES:
            parent = parents.get(f['base_sample_id'])
            if parent is None:
                warnings.append('找不到 %s 對應正式樣品；暫依時間列示。' % f['source_sample_id'])
            else:
                group = parent
                if group != chronological:
                    warnings.append('%s 的量測跨子批次時間分界；保留於原樣批次，實際時間不變。' % f['source_sample_id'])
        owned[group].append(i)
    for g, indices in enumerate(owned):
        refs = set([shared[g]]) if g in shared else set()
        all_indices = sorted(set(indices) | refs)
        if not all_indices:
            continue
        counts = Counter(valid[i]['base_sample_id'] for i in indices if valid[i]['role'] == 'SAMPLE')
        seen = set()
        rows = []
        for i in all_indices:
            f = valid[i]
            role, base = f['role'], f['base_sample_id']
            if role == 'SAMPLE' and base in seen:
                continue
            if role == 'SAMPLE':
                seen.add(base)
            rows.append(dict(number=len(rows)+1, time=f['time_display'], role=role,
                             sample_id=base if role == 'SAMPLE' else f['source_sample_id'],
                             source_sample_id=f['source_sample_id'], filename=f['filename'], file_id=f['file_id'],
                             measurement_count=counts[base] if role == 'SAMPLE' else 1,
                             shared=(i in refs and i not in indices)))
        result['groups'].append(dict(name='BATCH%d' % (g+1), sample_count=len(counts),
            file_count=len(indices), qa_count=sum(valid[i]['role'] != 'SAMPLE' for i in indices),
            start=valid[all_indices[0]]['time_display'], end=valid[all_indices[-1]]['time_display'],
            date=valid[all_indices[0]]['_dt'].date().isoformat(), rows=rows,
            owned_file_ids=[str(valid[i]['file_id']) for i in indices],
            shared_file_ids=[str(valid[i]['file_id']) for i in sorted(refs-set(indices))]))
    if any(a['end'] > b['start'] for a,b in zip(result['groups'], result['groups'][1:])):
        warnings.append('子批次量測時間有重疊（可能為延後稀釋或品管量測）；不可由時間範圍直接推定 CCV 涵蓋。')
    return result


def calculation_membership(sequence):
    """JSON-only projection; all primary owners, including omitted dilution rows."""
    return dict(version=sequence['version'], warnings=list(sequence['warnings']),
                invalid_count=sequence['invalid_count'], groups=[
        {k: g[k] for k in ('name','sample_count','file_count','qa_count','date','start','end','owned_file_ids','shared_file_ids')}
        for g in sequence['groups']])


def calculation_view(result, sequence):
    """Never mutate saved data. Legacy projections are explicitly not frozen evidence."""
    frozen = result.get('sequence_membership')
    membership = frozen if frozen is not None else calculation_membership(sequence)
    files = result.get('files') or []
    by_id = {str(f['file_id']): f for f in files}
    groups = membership.get('groups') or []
    owners = [i for g in groups for i in g['owned_file_ids']]
    valid = (len(by_id)==len(files) and len(owners)==len(set(owners))
             and set(owners)==set(by_id) and bool(groups)
             and all(i in by_id and by_id[i]['role']=='CCV' and i not in g['owned_file_ids']
                     for g in groups for i in g['shared_file_ids']))
    if not valid:
        return dict(frozen=False, valid=False, warnings=membership.get('warnings',[]),
                    groups=[dict(name='未分組／待核對', files=files, shared=[], sample_count=None)])
    owner_by_id = {i:g['name'] for g in groups for i in g['owned_file_ids']}
    return dict(frozen=frozen is not None, valid=True, warnings=membership.get('warnings',[]), groups=[
        dict(g, files=[by_id[i] for i in g['owned_file_ids']],
             shared=[dict(file=by_id[i], owner=owner_by_id[i]) for i in g['shared_file_ids']]) for g in groups])
