"""R1.1 read-only RT diagnostic; not an authorization or method exemption."""
from math import isfinite

def number(v):
    try:
        n=float(v)
        return n if isfinite(n) else None
    except (TypeError,ValueError,OverflowError):
        return None

def rt_review(d, control, role):
    a,c,mdl,q,hi=(number(v) for v in (d.get('area'),d.get('original_solution_ug_l'),control.get('mdl'),control.get('qdl'),control.get('upper')))
    if not (control.get('confirmed') and control.get('examno') and d.get('examno')==control['examno'] and mdl is not None and q is not None and hi is not None and 0<mdl<=q<=hi and number(d.get('mdl_ug_l'))==mdl and number(d.get('qdl_ug_l'))==q):
        return 'LIMIT_PENDING'
    if a==0 and d.get('rt_status')=='NOT_DETECTED': return 'ND'
    if a is None or a<=0 or c is None or c<0: return 'DATA_PENDING'
    if d.get('rt_status')=='PASS': return 'PASS'
    if d.get('rt_status')!='FAIL' or number(d.get('rt_min')) is None or number(d.get('rt_min'))<=0: return 'DATA_PENDING'
    if role in ('SAMPLE','BK','ICBK','CCBK') and c<q: return 'LOW_LEVEL_REVIEW'
    return 'FAIL'

def diagnostic(d, cal, monitor, monitor_cal):
    t,mean,is_t,is_mean=(number(v) for v in (d.get('rt_min'),cal.get('rt_mean_min'),monitor.get('rt_min'),monitor_cal.get('rt_mean_min')))
    if t is None or t<=0 or mean is None or mean<=0: return {}
    out={'rt':t,'mean':mean,'shift':t-mean,'rrt':None,'rrt_cal':None,'is_shift':None,'corrected_shift':None}
    if is_t is not None and is_t>0 and is_mean is not None and is_mean>0 and number(monitor.get('area')) is not None and number(monitor.get('area'))>0:
        out.update(rrt=t/is_t,rrt_cal=mean/is_mean,is_shift=is_t-is_mean,corrected_shift=(t-mean)-(is_t-is_mean))
    return out


def reference_ranges(cal, monitor_cal):
    """Use frozen absolute limits and paired effective STD points, never ratio of means."""
    from statistics import mean, stdev
    fixed=cal.get('rt_fixed_min')
    rt=None; rrt=None
    if isinstance(fixed,(list,tuple)) and len(fixed)==2:
        lo,hi=map(number,fixed)
        if lo is not None and hi is not None and 0<lo<=hi: rt=[lo,hi]
    pts=cal.get('points') or []; ips=monitor_cal.get('points') or []
    ratios=[]
    if len(pts)!=6 or len(ips)!=6 or monitor_cal.get('role')!='IS': return rt,None
    for a,b in zip(pts,ips):
        if a.get('rf_included') is False: continue
        if a.get('rf_included') is not True: return rt,None
        x,y=number(a.get('rt_sec')),number(b.get('rt_sec'))
        level,ilevel=number(a.get('base_level_ug_l')),number(b.get('base_level_ug_l'))
        if (level is None or level<=0 or level!=ilevel or x is None or y is None or min(x,y)<=0
                or any(number(v) is None or number(v)<=0 for v in (a.get('area'),a.get('rf'),b.get('area')))):
            return rt,None
        ratios.append(x/y)
    if len(ratios)>=2 and len(ratios)==cal.get('rf_point_count'):
        m=mean(ratios); sd=stdev(ratios); rrt=[m-3*sd,m+3*sd]
    return rt,rrt
