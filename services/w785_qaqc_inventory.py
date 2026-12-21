"""Stage 06B.4A: read-only current control inventory, NOT QA/QC approval."""
import csv, io, hashlib, math
from pathlib import Path
from services.w785_mdl_lookup import _norm, _ug_l, _name_key, resolve_control_rows
from services.w785_sequence_service import calculation_view
from services.w785_repeat_checks import build_repeat_checks
from services.w785_rt_review import rt_review

ROLES = ('CCC','CCV','BK','QC','DUP','MS','MSD')
def number(v):
    try:
        n=float(v)
        return n if math.isfinite(n) else None
    except (ValueError, TypeError):
        return None

def warning_range(control, lower, upper):
    if control is None or lower is None or upper is None:
        return None
    return [lower, upper] if control[0] <= lower <= upper <= control[1] else None


def classify(value, control, warning):
    if value is None or control is None:
        return '待確認'
    if not control[0] <= value <= control[1]:
        return '不符合'
    if warning is None:
        return '符合'
    return '符合' if warning[0] <= value <= warning[1] else '警告'


def blank_qc_rows(file, rows, fresh):
    role = 'QC' if file.get('role') == 'QC' else 'BK'
    by_name = {}
    for d in file.get('results', []):
        if d.get('role') == 'TARGET':
            by_name.setdefault(d.get('compound'), []).append(d)
    output = []
    for r in rows:
        matches = by_name.get(r['compound'], [])
        d = matches[0] if len(matches) == 1 else {}
        area = number(d.get('area'))
        solution = number(d.get('original_solution_ug_l'))
        control = r['ranges'][role]
        warning = r['warning_ranges'].get(role)
        nominal = r['nominal'].get(role)
        state = '待確認'
        note = ''
        recovery = None
        nd = (area == 0 and d.get('rt_status') == 'NOT_DETECTED' and d.get('status') in ('NON_DETECT','BK_NONDETECT_PROVISIONAL','BK_MDL_PENDING'))
        if not fresh:
            note = '舊計算紀錄，請重新計算'
        elif len(matches) != 1 or area is None or area < 0:
            note = '量測明細缺漏或重複'
        elif number(file.get('factor')) != 1:
            note = '品管稀釋倍數非 1，待核對配製基礎'
        elif control is None:
            note = '管制資料待核對'
        elif role == 'BK':
            rt_check=rt_review(d,r,file.get('role'))
            if rt_check=='LIMIT_PENDING' or (not nd and (solution is None or solution<0 or area<=0)):
                note='MDL／QDL 或定量資料待核對'
            elif not nd and solution >= control[1]:
                state='不符合'; note='空白濃度達到或超過管制上限（R.T. 獨立查核）'
            elif rt_check=='DATA_PENDING':
                note='定性／R.T. 資料待核對；空白濃度另判'
            elif rt_check=='FAIL':
                state='不符合'; note='有效濃度 R.T. 超限；空白濃度另判'
            elif rt_check=='LOW_LEVEL_REVIEW':
                state='待確認'; note='空白濃度符合；低於 QDL 且 R.T. 超限，定性技術評估待確認'
            elif rt_check in ('PASS','ND'):
                state='符合'
        elif not nd and (d.get('rt_status') != 'PASS' or solution is None or solution < 0 or area == 0):
            state = '不符合' if d.get('rt_status') == 'FAIL' else '待確認'
            note = 'R.T. 或定量資料待核對'
        elif nd:
            state = '不符合'; note = 'QC 未檢出，不視為定量零'
        elif nominal is None or nominal <= 0:
            note = '添加量待核對'
        else:
            recovery = 100 * solution / nominal
            state = classify(recovery, control, warning)
            if warning is None: note = '警告界限缺漏或不合理（不影響管制判定）'
        output.append(dict(compound=r['compound'],rt_status=d.get('rt_status','NOT_EVALUATED'), concentration_state=('符合' if nd or (solution is not None and solution>=0 and solution<control[1]) else '不符合' if solution is not None and solution>=control[1] else '待確認') if role=='BK' and fresh and control is not None and len(matches)==1 and number(file.get('factor'))==1 and rt_review(d,r,file.get('role'))!='LIMIT_PENDING' and area is not None and area>=0 and (nd or area>0) else '待確認',name=r['name'], examno=r['examno'], area=area, solution=solution, nd=nd, mdl=r['mdl'], nominal=nominal, control=control, warning=warning, recovery=recovery, state=state, note=note))
    states=[r['state'] for r in output]
    overall=next((v for v in ('不符合','待確認','警告') if v in states), '符合' if len(states)==62 else '待確認')
    return dict(rows=output,state=overall)


def capture_spike_default(directory):
    from services.w785_spike_settings import normalize
    raw=(Path(directory)/'Phyon_Method_Settings.csv').read_bytes()
    candidates=[r for r in csv.DictReader(io.StringIO(raw.decode('utf-8-sig'))) if r.get('METHOD_CODE')=='W785' and r.get('EXAMNO')=='W785-PENDING']
    if len(candidates)!=1: raise ValueError('W785 設定筆數不符')
    return dict(value=normalize(candidates[0].get('MS_SPIKE_CONC')),method_sha256=hashlib.sha256(raw).hexdigest())


def inventory(batch, result, source, directory, spikes=None):
    context=result.get('control_context') or {}
    year=str(context.get('year') or '')
    category=str(context.get('category') or '').upper()
    warnings=[]
    controls=[]; digest=None
    if len(year)==4 and year.isascii() and year.isdigit() and category:
        path=Path(directory)/('Phyon_Control_'+year+'.csv')
        try:
            raw=path.read_bytes()
            digest=hashlib.sha256(raw).hexdigest()
            controls=[r for r in csv.DictReader(io.StringIO(raw.decode('utf-8-sig'))) if r.get('CTRL_YEAR')==year and str(r.get('CATEGORY_CODE','')).upper()==category and str(r.get('EM_NUM','')).upper()=='W785']
        except (OSError,UnicodeError,csv.Error) as exc:
            warnings.append('年度管制檔無法讀取：'+str(exc))
    else:
        warnings.append('快照缺少年度或類別。')
    method=dict(source.get('method_snapshot') or {})
    from services.w785_spike_settings import normalize
    # New sample snapshots pin the default. Legacy drafts retain their former
    # live projection, explicitly labelled; never invent historical preparation.
    default_source='分析方法預設添加量（計算時保存）'
    try:
        if 'ms_spike_default' in result:
            pin=result['ms_spike_default']
            if not isinstance(pin,dict) or not isinstance(pin.get('method_sha256'),str) or len(pin['method_sha256'])!=64 or any(c not in '0123456789abcdef' for c in pin['method_sha256']):
                raise ValueError('添加量快照格式不符')
            method['MS_SPIKE_CONC']=normalize(pin.get('value'))
        else:
            default_source='現行方法預設添加量（舊計算紀錄）'
            method['MS_SPIKE_CONC']=capture_spike_default(directory)['value']
    except (OSError, ValueError, UnicodeError, csv.Error) as exc:
        default_source='方法預設值待核對'
        warnings.append('MS／MSD 預設添加量無法核對：'+str(exc))
        method['MS_SPIKE_CONC']=''

    # Same strict resolver as sample calculations; names and approval state
    # come from the immutable calibration snapshot, not a live master rewrite.
    resolved=resolve_control_rows(
        [(d.get('compound'), d.get('chinese_name')) for d in source.get('results',[])
         if d.get('role')=='TARGET' and str(d.get('mapping_status','')).upper()=='APPROVED'],
        controls)
    rows=[]
    for d in source.get('results',[]):
        if d.get('role')!='TARGET': continue
        name=d.get('chinese_name') or ''
        r=resolved.get(_norm(d.get('compound')), {}) if str(d.get('mapping_status','')).upper()=='APPROVED' else {}
        # Only an approved unique translation with zero candidates in a readable
        # nonempty category can be called not listed. Ambiguity remains a review task.
        name_key=_name_key(name)
        not_listed=bool(controls and name_key and str(d.get('mapping_status','')).upper()=='APPROVED'
            and sum(_norm(x.get('compound'))==_norm(d.get('compound')) for x in source.get('results',[]) if x.get('role')=='TARGET')==1
            and not any(name_key in (_name_key(x.get('EXAMNAME')),_name_key(x.get('EXALIAS'))) for x in controls))
        annual_match='matched' if r else 'not_listed' if not_listed else 'unresolved'
        confirmed=r.get('CONFIRMED')=='1'
        mdl=_ug_l(r.get('DETECT_LIMITED'),r.get('CTRL_UNIT'))
        factor=number(d.get('concentration_multiplier'))
        limits={}
        for role, key in [('CCC','CCV_SPIKE_CONC'),('CCV','CCV_SPIKE_CONC'),('QC','QC_SPIKE_CONC'),('MS','MS_SPIKE_CONC'),('MSD','MS_SPIKE_CONC')]:
            v=number(method.get(key)); limits[role]=v*factor if v is not None and v>0 and factor is not None and factor>0 else None
        error=number(method.get('W785_CCV_ERROR_MAX_PCT'))
        bk=number(method.get('W785_BK_MDL_MULTIPLIER'))
        dc=number(r.get('DC_UCL'))
        qc=[number(r.get('QC_LCL')),number(r.get('QC_UCL'))]
        spike=[number(r.get('SPIKE_LCL')),number(r.get('SPIKE_UCL'))]
        ranges={'CCC':[-error,error] if error is not None and error>0 else None,'CCV':[-error,error] if error is not None and error>0 else None,'BK':[0,mdl*bk] if confirmed and mdl is not None and bk is not None and bk>0 else None,'DUP':[0,dc] if confirmed and r.get('DC')=='1' and dc is not None and dc>0 else None}
        for role,vals,flag in [('QC',qc,'QC'),('MS',spike,'SPIKE'),('MSD',spike,'SPIKE')]:
            ranges[role]=vals if confirmed and r.get(flag)=='1' and all(v is not None for v in vals) and 0<=vals[0]<vals[1] else None
        warning_ranges={'DUP':warning_range(ranges['DUP'],0,number(r.get('DC_UWL'))),'QC':warning_range(ranges['QC'],number(r.get('QC_LWL')),number(r.get('QC_UWL'))),'MS':warning_range(ranges['MS'],number(r.get('SPIKE_LWL')),number(r.get('SPIKE_UWL'))),'MSD':warning_range(ranges['MSD'],number(r.get('SPIKE_LWL')),number(r.get('SPIKE_UWL')))}
        valid_points=[number(pt.get('nominal_ug_l')) for pt in d.get('points',[]) if all(number(pt.get(k)) is not None and number(pt.get(k))>0 for k in ('nominal_ug_l','area','rf'))]
        rows.append(dict(annual_match=annual_match,qdl=min(valid_points) if valid_points else None,upper=max(valid_points) if valid_points else None,warning_ranges=warning_ranges,name=name or d.get('compound'),compound=d.get('compound'),examno=r.get('EXAMNO'),confirmed=confirmed,mdl=mdl,factor=factor,nominal=limits,ranges=ranges,source_status='已確認' if confirmed else '待核對',warning_limits={k:r.get(k) for k in ('DC_UWL','QC_LWL','QC_UWL','SPIKE_LWL','SPIKE_UWL')}))
    view=calculation_view(result,batch['sequence'])
    warnings.extend(view['warnings'])
    if not view['valid'] or not view['frozen']: warnings.append('子批次歸屬未核對。')
    if len(rows)!=62: warnings.append('TARGET 清單數量不是 62，請核對。')
    groups=[]
    for g in view['groups']:
        files=[dict(f,shared=False) for f in g['files']]+[dict(x['file'],shared=True) for x in g['shared']]
        groups.append(dict(name=g['name'],sample_count=g.get('sample_count'),files=[f for f in files if f.get('role') in ROLES or f.get('role') in ('ICBK','CCBK')]))
    fresh=result.get('qaqc_point_rule_version')=='06B.4B' and result.get('rt_sample_digits')==3 and view['valid'] and view['frozen']
    checks={str(f['file_id']):blank_qc_rows(f,rows,fresh) for f in result.get('files',[]) if f.get('role') in ('BK','ICBK','CCBK','QC')}
    repeat=build_repeat_checks(view['groups'],rows,fresh,number,classify,spikes)
    return dict(spike_default_source=default_source,repeat=repeat,blank_qc=checks,rows=rows,groups=groups,warnings=warnings,year=year,category=category,digest=digest,method=method,missing=sum(not r['confirmed'] or r['mdl'] is None for r in rows))
