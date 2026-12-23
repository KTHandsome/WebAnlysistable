"""W785 06B5C-1B: ephemeral projection of the current selected results.

No writes, no recalculation of concentration, no release decision. Every
numeric row refers to a single selected original measurement and its own IS.
"""
from math import isfinite
from decimal import Decimal, ROUND_HALF_UP


def number(value):
    try:
        n = float(value)
        return n if isfinite(n) else None
    except (TypeError, ValueError, OverflowError):
        return None


def norm(value):
    return str(value or '').strip().casefold()


def preview_rows(summary, source, sequence, gate, technical, parse_time):
    if not sequence.get('valid') or not sequence.get('frozen'):
        raise ValueError('子批次歸屬尚未確認，請返回 2-3 核對。')
    targets = [r for r in source['results'] if r.get('role') == 'TARGET']
    order = {r['compound']: i for i, r in enumerate(targets, 1)}
    if len(order) != len(targets) or not order:
        raise ValueError('檢量線化合物對照無法唯一識別。')
    cal = {r['compound']: r for r in targets}
    owners, position = {}, {}
    for g in sequence['groups']:
        for f in g['files']:
            fid = str(f['file_id'])
            if fid in owners:
                raise ValueError('量測子批次歸屬重複。')
            owners[fid] = g['name']
            position[fid] = len(position)
    approved = set(technical.get('approved') or ())
    confirmed = {(str(d['file_id']), d['compound']) for d in gate.get('rt_details', [])
                 if d.get('role') == 'SAMPLE' and d.get('selected') and
                 d.get('classification') == 'LOW_LEVEL_REVIEW' and d.get('key') in approved}
    output = []
    for sample in summary:
        fs = sample['files']
        if not fs or any(f.get('role') != 'SAMPLE' or str(f['file_id']) not in owners for f in fs):
            raise ValueError('正式樣品量測歸屬不明。')
        ids = {str(f['file_id']) for f in fs}
        names = {owners[i] for i in ids}
        if len(names) != 1 or not sample.get('identity_ok'):
            raise ValueError('原樣識別或子批次歸屬不一致。')
        times = []
        for f in fs:
            times.append(parse_time(f.get('record_date')))
        rows = []
        for item in sorted(sample['rows'], key=lambda r: (order.get(r['compound'], 10**9), r['compound'])):
            name = item['compound']
            if name not in cal:
                raise ValueError('出具化合物不在原檢量線快照內。')
            entries = item['entries']
            row = dict(number=order[name], name=cal[name].get('chinese_name') or name,
                       compound=name, required=item['required'], state=item['state'],
                       reason=item.get('reason') or '', valid=False, choices=[e['file'].get('source_sample_id') for e in entries])
            if len(entries) != 1:
                # Never choose arbitrarily or display a fabricated numerical result.
                rows.append(row)
                continue
            entry = entries[0]
            f, d = entry['file'], entry['row']
            fid = str(f['file_id'])
            if fid not in ids or f.get('role') != 'SAMPLE' or d.get('role') != 'TARGET' or d.get('compound') != name:
                raise ValueError('出具量測與原樣／化合物不一致。')
            if sum(x.get('role') == 'TARGET' and x.get('compound') == name for x in f['results']) != 1:
                raise ValueError('選定量測內的化合物明細重複或缺漏。')
            parent_name = norm(d.get('internal_standard'))
            matches = [x for x in f['results'] if parent_name and x.get('role') == 'IS' and norm(x.get('compound')) == parent_name]
            parent = matches[0] if len(matches) == 1 else {}
            factor, as_area, is_area, rf = (number(v) for v in (f.get('factor'),d.get('area'),parent.get('area'),d.get('record_rf')))
            rt, is_rt = number(d.get('rt_sec')), number(parent.get('rt_sec'))
            rrt = None
            if rt is not None and rt > 0 and is_rt is not None and is_rt > 0 and is_area is not None and is_area > 0:
                rrt = str((Decimal(str(rt)) / Decimal(str(is_rt))).quantize(Decimal('0.001'), rounding=ROUND_HALF_UP))
            # An existing nondetect may have no sample/solution concentration or target RT.
            nd = as_area == 0 and d.get('status') == 'NON_DETECT' and d.get('rt_status') == 'NOT_DETECTED'
            solution = number(d.get('original_solution_ug_l'))
            concentration = number(d.get('concentration_ug_l'))
            problems = []
            if factor is None or factor < 1: problems.append('稀釋倍數待核對')
            if is_area is None or is_area <= 0 or is_rt is None or is_rt <= 0: problems.append('內標明細待核對')
            if as_area is None or as_area < 0 or (not nd and (as_area == 0 or rt is None or rt <= 0 or solution is None or solution < 0 or concentration is None or concentration < 0)):
                problems.append('原始測定資料待核對')
            if rf is None or rf <= 0: problems.append('RF 待核對')
            if not d.get('examno'): problems.append('檢項待對照')
            mdl, qdl = number(d.get('mdl_ug_l')), number(d.get('qdl_ug_l'))
            if mdl is None or qdl is None or not 0 < mdl <= qdl: problems.append('MDL／QDL 待核對')
            if entry.get('conflict'): problems.append('稀釋量測矛盾待核對')
            is_confirmed = (fid, name) in confirmed
            if not nd and (d.get('rt_status') not in ('PASS','FAIL') or (d.get('rt_status') == 'FAIL' and not is_confirmed)): problems.append('R.T. 待核對')
            row.update(file=f, target=d, parent=parent, name=d.get('record_name') or row['name'],
                       record_time=parse_time(f.get('record_date')).strftime('%Y-%m-%d %H:%M'),
                       examno=d.get('examno'), factor=factor, as_area=as_area, is_area=is_area,
                       rf=rf, solution=solution, rrt=rrt, rt_confirmed=is_confirmed,
                       problems=problems, valid=not problems, manual=entry.get('manual',False))
            rows.append(row)
        output.append(dict(sample_id=sample['sample_id'], subgroup=next(iter(names)), rows=rows,
                           measurement_count=len(fs), start=min(times).strftime('%Y-%m-%d %H:%M'),
                           end=max(times).strftime('%Y-%m-%d %H:%M'),
                           required_count=sample['required_count'], unique=sample['unique'],
                           missing=sample['missing'], duplicate=sample['duplicate'],extra=sample['extra'],
                           extra_duplicates=sample['extra_duplicates'],
                           row_issues=sum(not r['valid'] for r in rows),
                           position=min(position[i] for i in ids)))
    return sorted(output, key=lambda x:x['position'])
