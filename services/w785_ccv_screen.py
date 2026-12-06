"""06B.4B: read-only CCV chronology screening, not batch release."""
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
    low=positive(method.get('W785_IS_AREA_CCV_MIN_PCT'))
    high=positive(method.get('W785_IS_AREA_CCV_MAX_PCT'))
    expected={d['compound'] for d in source.get('results',[]) if d['role']=='TARGET'}
    expected_monitor={(d['compound'],d['role']) for d in source.get('results',[]) if d['role'] in ('IS','SS')}
    raw={str(f['file_id']):f for f in batch['files']}
    files=result.get('files') or []
    view=calculation_view(result,batch['sequence'])
    if not view['valid'] or not view['frozen'] or set(raw)!={str(f['file_id']) for f in files} or len(raw)!=len(files):
        raise ValueError('原始量測／子批次歸屬不完整。')
    if len(expected)!=62 or len(expected_monitor)!=3 or not hours or not low or not high or low>high:
        raise ValueError('CCV 管制設定或化合物清單不完整。')
    fresh=result.get('qaqc_point_rule_version')=='06B.4B' and result.get('rt_sample_digits')==3
    ordered=[]
    for f in files:
        orig=raw[str(f['file_id'])]
        if any(f.get(k)!=orig.get(k) for k in ('role','base_sample_id','source_sample_id')):
            raise ValueError('原始量測識別不符。')
        ordered.append((parse_acquire_time(orig['acquire_time']),f))
    ordered.sort(key=lambda x:(x[0],str(x[1]['file_id'])))
    counts=Counter(t for t,f in ordered)
    def point_state(f):
        rows=[r for r in f['results'] if r.get('role')=='TARGET']
        if not fresh or len(rows)!=len(expected) or {r['compound'] for r in rows}!=expected: return '待確認'
        if any(r.get('status')=='CCV_POINT_FAIL' for r in rows): return '不符合'
        if not all(r.get('status')=='CCV_POINT_PASS' and r.get('rt_status')=='PASS' and r.get('check_pass') is True for r in rows): return '待確認'
        return '符合'
    def monitor_state(f):
        rows=[r for r in f['results'] if r.get('role') in ('IS','SS')]
        if len(rows)!=len(expected_monitor) or {(r['compound'],r['role']) for r in rows}!=expected_monitor: return '待確認'
        if any(r.get('status') in ('IS_FAIL','SS_FAIL','NON_DETECT') or r.get('rt_status')=='FAIL' for r in rows): return '不符合'
        return '符合' if fresh and all(r.get('status')==r['role']+'_PASS' and r.get('rt_status')=='PASS' for r in rows) else '待確認'
    checks={str(f['file_id']):dict(point=point_state(f),monitor=monitor_state(f)) for _,f in ordered if f['role'] in ('CCV','CCC')}
    ccvs=[(t,f) for t,f in ordered if f['role']=='CCV']
    def label(item):
        if item is None: return None
        t,f=item
        return dict(sample=f['source_sample_id'],filename=f['filename'],file_id=f['file_id'],time=t.isoformat(sep=' '),**checks[str(f['file_id'])])
    coverage=[]
    for t,f in ordered:
        if f['role']=='CCV': continue
        before=next((x for x in reversed(ccvs) if x[0]<t),None)
        after=next((x for x in ccvs if x[0]>t),None)
        ambiguous=counts[t]>1 or any(x and counts[x[0]]>1 for x in (before,after))
        gap=(after[0]-before[0]).total_seconds()/3600 if before and after else None
        prev=label(before); nxt=label(after)
        ratio=None; area_state='待確認'; time_state='待確認'
        if fresh and not ambiguous and before:
            area=positive(f.get('is_area')); ref=positive(before[1].get('is_area'))
            if area is not None and ref is not None:
                ratio=100*area/ref
                if prev['point']==prev['monitor']=='符合': area_state='符合' if low<=ratio<=high else '不符合'
        if fresh and not ambiguous and before and after:
            if gap>hours: time_state='不符合'
            elif any(x['point']=='不符合' or x['monitor']=='不符合' for x in (prev,nxt)): time_state='不符合'
            elif all(x['point']==x['monitor']=='符合' for x in (prev,nxt)): time_state='符合'
        coverage.append(dict(sample=f['source_sample_id'],role=f['role'],filename=f['filename'],time=t.isoformat(sep=' '),previous=prev,following=nxt,gap=gap,ratio=ratio,area_state=area_state,time_state=time_state,ambiguous=ambiguous))
    return dict(fresh=fresh,checks=checks,coverage=coverage,hours=hours,low=low,high=high)
