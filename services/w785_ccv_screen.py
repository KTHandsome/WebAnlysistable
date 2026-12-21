"""06B.4F preflight: read-only CCV/CCC chronology, not batch release."""
from collections import Counter
from math import isfinite
from services.w785_sequence_service import parse_acquire_time, calculation_view


def positive(v):
    try:
        n=float(v)
        return n if isfinite(n) and n>0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def ccv_screen(batch, result, source):
    method=source.get('method_snapshot') or {}
    hours=positive(method.get('W785_CCV_MAX_HOURS'))
    expected={d['compound'] for d in source.get('results',[]) if d['role']=='TARGET'}
    expected_monitor={(d['compound'],d['role']) for d in source.get('results',[]) if d['role'] in ('IS','SS')}
    raw={str(f['file_id']):f for f in batch['files']}
    files=result.get('files') or []
    view=calculation_view(result,batch['sequence'])
    if not view['valid'] or not view['frozen'] or set(raw)!={str(f['file_id']) for f in files} or len(raw)!=len(files):
        raise ValueError('原始量測／子批次歸屬不完整。')
    if len(expected)!=62 or len(expected_monitor)!=3 or not hours:
        raise ValueError('CCV 管制設定或化合物清單不完整。')
    # The interval limit may be stricter in a saved method, never above 12 hours.
    hours=min(hours,12.0)
    fresh=result.get('qaqc_point_rule_version')=='06B.4B' and result.get('rt_sample_digits')==3
    ordered=[]
    for f in files:
        orig=raw[str(f['file_id'])]
        if any(f.get(k)!=orig.get(k) for k in ('role','base_sample_id','source_sample_id')):
            raise ValueError('原始量測識別不符。')
        if f['role'] != 'BFB':
            ordered.append((parse_acquire_time(orig['acquire_time']),f))
    ordered.sort(key=lambda x:(x[0],str(x[1]['file_id'])))
    counts=Counter(t for t,f in ordered)
    node_times={t for t,f in ordered if f['role'] in ('CCV','CCC')}
    def point_state(f):
        rows=[r for r in f['results'] if r.get('role')=='TARGET']
        if not fresh or len(rows)!=len(expected) or {r['compound'] for r in rows}!=expected: return '待確認'
        if any(r.get('status')=='CCV_POINT_FAIL' for r in rows): return '不符合'
        if not all(r.get('status')=='CCV_POINT_PASS' and r.get('rt_status')=='PASS' and r.get('check_pass') is True for r in rows): return '待確認'
        return '符合'
    def monitor_state(f):
        from services.w785_quality_service import monitor_checks
        return monitor_checks(f,expected_monitor,fresh)['state']
    checks={str(f['file_id']):dict(point=point_state(f),monitor=monitor_state(f)) for _,f in ordered if f['role'] in ('CCV','CCC')}
    nodes=[(t,f) for t,f in ordered if f['role'] in ('CCV','CCC')]
    ccvs=[(t,f) for t,f in nodes if f['role']=='CCV']
    def label(item):
        if item is None: return None
        t,f=item
        return dict(sample=f['source_sample_id'],filename=f['filename'],file_id=f['file_id'],role=f['role'],time=t.isoformat(sep=' '),**checks[str(f['file_id'])])
    def quality_state(before,after):
        if not before or not after or not fresh: return '待確認'
        states=[x[k] for x in (before,after) for k in ('point','monitor')]
        if '不符合' in states: return '不符合'
        return '符合' if all(v=='符合' for v in states) else '待確認'
    def interval(before,after,tail_time=None):
        prev,nxt=label(before),label(after)
        ambiguous=any(x and counts[x[0]]>1 for x in (before,after))
        # A missing closing node is not an observed interval. Measure elapsed
        # time to the actual last measurement (or the individual coverage row).
        tail_elapsed=before is not None and after is None and tail_time is not None and tail_time>before[0]
        seconds=(after[0]-before[0]).total_seconds() if before and after else (tail_time-before[0]).total_seconds() if tail_elapsed else None
        gap=seconds/3600 if seconds is not None else None
        state='待確認'; note=''
        if tail_elapsed:
            if seconds>hours*3600: state='不符合'; note='缺少後續查核，已超過時間上限'
            elif ambiguous or (tail_time in node_times and counts[tail_time]>1): note='缺少後續查核；同時刻待核對'
            else: note='缺少後續查核，尚未超過時間上限'
        elif not before or not after: note='缺少起始或終止 CCV'
        elif ambiguous: note='同時刻待核對'
        elif seconds>hours*3600: state='不符合'; note='相鄰查核間隔超限'
        else: state='符合'
        return dict(previous=prev,following=nxt,gap=gap,time_state=state,quality_state=quality_state(prev,nxt),ambiguous=ambiguous,note=note,tail_elapsed=tail_elapsed,tail_time=tail_time.isoformat(sep=' ') if tail_elapsed else None)
    intervals=[interval(a,b) for a,b in zip(nodes,nodes[1:])]
    # A CCC extends a CCV-bracketed run; it does not replace either terminal CCV.
    if not nodes:
        intervals.append(interval(None,None))
    else:
        if nodes[0][1]['role']!='CCV' or ordered[0][0]<nodes[0][0]: intervals.insert(0,interval(None,nodes[0]))
        if nodes[-1][1]['role']!='CCV' or ordered[-1][0]>nodes[-1][0]: intervals.append(interval(nodes[-1],None,ordered[-1][0]))
        if len(ccvs)<2 and len(nodes)==1 and nodes[0][1]['role']=='CCV' and len(intervals)==0: intervals.append(interval(nodes[0],None))
    coverage=[]
    for t,f in ordered:
        if f['role']=='CCV': continue
        before=next((x for x in reversed(nodes) if x[0]<t),None)
        after=next((x for x in nodes if x[0]>t),None)
        row=interval(before,after,t if after is None else None)
        ambiguous=(t in node_times and counts[t]>1) or row['ambiguous']
        time_state=row['time_state']; note=row['note']
        if f['role']=='CCC':
            time_state='不適用'; note='CCC 為查核節點，見上方相鄰間隔'
        elif ambiguous and time_state!='不符合':
            time_state='待確認'; note='同時刻待核對'
        elif not row['tail_elapsed'] and time_state!='不符合' and (not ccvs or not ccvs[0][0]<t<ccvs[-1][0]):
            time_state='待確認'; note='缺少前後 CCV 涵蓋'
        coverage.append(dict(row,sample=f['source_sample_id'],role=f['role'],filename=f['filename'],time=t.isoformat(sep=' '),time_state=time_state,note=note,ambiguous=ambiguous))
    states=[r['time_state'] for r in intervals]+[r['time_state'] for r in coverage if r['role']!='CCC']
    total='不符合' if '不符合' in states else '符合' if states and all(v=='符合' for v in states) else '待確認'
    return dict(fresh=fresh,checks=checks,coverage=coverage,intervals=intervals,time_state=total,hours=hours)
