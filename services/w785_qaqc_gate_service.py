"""Stage06B.4F Gate R1: read-only control-limit projection; never authorizes release."""
from collections import Counter
from copy import deepcopy
from math import isfinite
from services.w785_sequence_service import calculation_view, calculation_membership
from services.w785_raw_revision_service import source_matches
from services.w785_rt_review import rt_review, diagnostic, reference_ranges
from services.w785_rt_technical_service import TECH, RULE, item_key
from services.w785_quality_service import monitor_checks, monitor_usage

PASS, FAIL, PENDING, NA = '符合', '不符合', '待確認', '不適用'


def number(value):
    try:
        v = float(value)
        return v if isfinite(v) else None
    except (TypeError, ValueError, OverflowError):
        return None


def gate_state(states):
    states = list(states)
    if FAIL in states:
        return FAIL
    if not states or any(s not in (PASS, '警告', NA, TECH) for s in states):
        return PENDING
    if TECH in states: return TECH
    return NA if all(s == NA for s in states) else PASS


def _scope_names(result, source, view):
    """Batch-wide union of required category and actually selected extra TARGETs."""
    from services.w785_report_selection import compound_key
    selection=view.get('report_selection')
    expected={r['compound'] for r in source.get('results',[]) if r['role']=='TARGET'}
    if not isinstance(selection,dict) or not selection.get('result_id') or not isinstance(selection.get('effective'),dict):
        return None
    required=set(selection.get('required') or ())
    if not required or not required.issubset(expected): return None
    names=set(required)
    for f in result.get('files') or []:
        if f.get('role')!='SAMPLE': continue
        for d in f.get('results') or []:
            if d.get('role')!='TARGET': continue
            k=(selection['result_id'],str(f['file_id']),compound_key(d))
            if k not in selection['effective']: return None
            if selection['effective'][k] is True:
                if d['compound'] not in expected: return None
                names.add(d['compound'])
    return names


def _point_state(f, expected, names, ccv, fresh):
    rows=[d for d in f.get('results',[]) if d.get('role')=='TARGET']
    if (not fresh or not ccv.get('fresh') or str(f['file_id']) not in ccv.get('checks',{})
            or len(rows)!=62 or {d['compound'] for d in rows}!=expected):
        return PENDING
    scoped=[d for d in rows if d['compound'] in names]
    if len(scoped)!=len(names): return PENDING
    if any(d.get('status')=='CCV_POINT_FAIL' for d in scoped): return FAIL
    return PASS if all(d.get('status')=='CCV_POINT_PASS' and d.get('rt_status')=='PASS' and d.get('check_pass') is True for d in scoped) else PENDING


def _scoped_check(check, expected, names, role):
    rows=check.get('rows') or []
    keys=[r.get('compound') for r in rows]
    scoped=[r for r in rows if r.get('compound') in names]
    if len(keys)!=62 or set(keys)!=expected or len(set(keys))!=62 or len(scoped)!=len(names):
        return scoped,PENDING,False
    states=[r.get('state') if r.get('state')!=NA or role=='MSD' else PENDING for r in scoped]
    return scoped,gate_state(states),True


OUTSIDE = '範圍外／管制資料未備齊'


def _annual_reason(r):
    """Differentiate current configuration from an actual saved-data mismatch."""
    if not r.get('examno'):
        return '本年度類別未建立管制資料' if r.get('annual_match')=='not_listed' else '檢項代碼未能唯一對照'
    if not r.get('confirmed'):
        return '年度管制資料尚未確認' + ('；MDL 未設定' if number(r.get('mdl')) is None else '')
    if number(r.get('mdl')) is None:
        return 'MDL 未設定或單位無法換算'
    mdl,qdl,upper=(number(r.get(k)) for k in ('mdl','qdl','upper'))
    if qdl is None or upper is None or not 0<mdl<=qdl<=upper:
        return 'MDL、QDL 或定量上限不合理'
    return ''


def _outside_setup(result, view, names):
    """Only explicitly recognized setup gaps; never excuse bad measurements.
    A missing/ambiguous mapping, bad numeric limit, or changed saved MDL is
    a real review task, even outside scope. Scope must be verified by caller.
    """
    annual={}; checks={}
    if names is None or not view.get('digest'):
        return annual,checks
    files=[f for f in result.get('files',[]) if f.get('role')!='BFB']
    by_id={str(f['file_id']):f for f in files}
    fresh=result.get('qaqc_point_rule_version')=='06B.4B' and result.get('rt_sample_digits')==3
    if not fresh: return annual,checks
    controls=view.get('rows') or []
    if len(controls)!=62 or len({r['compound'] for r in controls})!=62: return annual,checks
    def measurement(f,n,r):
        ds=[d for d in f.get('results',[]) if d.get('role')=='TARGET' and d.get('compound')==n]
        if len(ds)!=1: return False
        d=ds[0]
        a=number(d.get('area')); v=number(d.get('original_solution_ug_l'))
        if d.get('examno')!=r.get('examno') or number(d.get('mdl_ug_l'))!=number(r.get('mdl')) or number(d.get('qdl_ug_l'))!=number(r.get('qdl')):
            return False
        return bool(a is not None and (a==0 and d.get('rt_status')=='NOT_DETECTED' and d.get('status') in ('NON_DETECT','BK_NONDETECT_PROVISIONAL','BK_MDL_PENDING') or a>0 and d.get('rt_status')=='PASS' and v is not None and 0<=v<=number(r.get('upper'))))
    for r in controls:
        n=r['compound']
        if n in names or (not r.get('examno') and r.get('annual_match')!='not_listed'): continue
        mdl,qdl,upper=(number(r.get(k)) for k in ('mdl','qdl','upper'))
        if qdl is None or upper is None or not 0<qdl<=upper: continue
        # Only absent/unconfirmed MDL; invalid numeric relationships remain pending.
        absent=mdl is None and r.get('mdl') is None
        unconfirmed=not r.get('confirmed')
        if mdl is not None and not 0<mdl<=qdl: continue
        # Annual data checks compare identity and limit values, not signal quality.
        matched=bool(files)
        for f in files:
            ds=[d for d in f.get('results',[]) if d.get('role')=='TARGET' and d.get('compound')==n]
            matched=matched and len(ds)==1 and ds[0].get('examno')==r.get('examno') and number(ds[0].get('mdl_ug_l'))==mdl and number(ds[0].get('qdl_ug_l'))==qdl
        if (absent or unconfirmed) and matched:
            annual[n]=_annual_reason(r)
        for ident,f in by_id.items():
            role=f.get('role')
            if role in ('BK','ICBK','CCBK'): role='BK'
            if role not in ('BK','QC','DUP','MS','MSD'): continue
            c=((view.get('blank_qc') if role in ('BK','QC') else view.get('repeat')) or {}).get(ident) or {}
            rs=c.get('rows') or []
            if len(rs)!=62 or len({x.get('name') for x in rs})!=62 or {x.get('compound') for x in rs}!={x['compound'] for x in controls}: continue
            rr=next(x for x in rs if x.get('compound')==n)
            if rr.get('state')!=PENDING: continue
            if role in ('BK','QC'):
                if number(f.get('factor'))!=1 or not measurement(f,n,r): continue
                if rr.get('note')!='管制資料待核對': continue
                if role=='QC' and (rr.get('nd') or number(rr.get('nominal')) is None or number(rr.get('nominal'))<=0): continue
                if role=='BK' and n not in annual: continue
            else:
                refs=c.get('refs') or {}
                needed=('SAMPLE','MS') if role=='MS' else ('SAMPLE','DUP','MS','MSD')
                # Do not downgrade a missing or invalid reference, or raw RT failure.
                base=f.get('base_sample_id'); factor=number(f.get('factor'))
                if not base or factor is None or factor<1: continue
                valid=True
                for k in needed:
                    ref=refs.get(k) or {}; rf=by_id.get(str(ref.get('file_id')))
                    if not rf or rf.get('role')!=k or rf.get('base_sample_id')!=base or number(rf.get('factor'))!=factor or not measurement(rf,n,r):
                        valid=False; break
                if not valid or str((refs.get(role) or {}).get('file_id'))!=ident: continue
                # A missing spike amount is never a scope exception.
                sp=c.get('spike') or {}
                v=number(sp.get('value') if sp else (view.get('method') or {}).get('MS_SPIKE_CONC'))
                if v is None or not 0<v<=1000000 or (sp and not sp.get('revision')): continue
                if any('舊' in str(m.get('note','')) or '歸屬' in str(m.get('note','')) for m in (rr.get('parent') or {},rr.get('duplicate') or {},rr.get('measurement') or {},rr.get('ms_measurement') or {},rr.get('msd_measurement') or {})): continue
                if n not in annual and (rr.get('rpd') if role=='DUP' else rr.get('recovery')) is None: continue
            if n in annual or (r.get('confirmed') and mdl is not None and rr.get('control') is None):
                # Missing role-specific limits are informational only if they are
                # the sole gap and a confirmed annual MDL exists.
                if n not in annual and role not in ('BK','QC') and rr.get('note') not in ('','ND 不扣除','扣除原樣參考濃度','添加回收管制限值待核對','依 MS／MSD 回收率計算 RPD；回收率符合性另見 MS／MSD'): continue
                checks.setdefault(ident,{})[n]=annual.get(n) or role+' 管制限值未設定或尚未備齊'
    return annual,checks


def evaluate_gate(batch, result, source, calibration, view):
    # Full-method evidence remains independently evaluated and retained.
    # Scope is never inferred when selection projection is unavailable.
    names=_scope_names(result,source,view)
    full=_evaluate_gate(batch,result,source,calibration,deepcopy(view),None)
    seq=calculation_view(result,batch['sequence'])
    annual_info,check_info=_outside_setup(result,view,names) if seq['valid'] and seq['frozen'] and not batch['sequence']['invalid_count'] else ({},{})
    display_view=deepcopy(view)
    display=_evaluate_gate(batch,result,source,calibration,display_view,None,annual_info,check_info) if annual_info or check_info else full
    if names is None:
        gate=_evaluate_gate(batch,result,source,calibration,view,None)
    else:
        gate=_evaluate_gate(batch,result,source,calibration,view,names)
    gate.update(scope_valid=names is not None,scope_names=sorted(names or ()),
                full_state=full['state'],full_ready=full['ready'],full_sections=full['sections'],
                scoped_ready=gate['ready'])
    gate.update(full_display_sections=display['sections'],full_display_state=display['state'])
    view['qaqc_annual_info']=annual_info
    view['qaqc_check_info']=check_info
    view['qaqc_check_full_display']=display_view.get('qaqc_check_scope',{})
    # Formal release remains closed; do not conflate scope success and full QAQC.
    gate['ready']=gate['ready'] and full['ready']
    return gate


def _evaluate_gate(batch, result, source, calibration, view, scoped_names=None, annual_info=None, check_info=None):
    annual_info=annual_info or {}; check_info=check_info or {}
    sections = {}
    summaries = {}
    rt_details=[]
    annual_affected={}
    # Read-only selection projection; missing storage is never interpreted as deselection.
    from services.w785_report_selection import compound_key, default_selected
    selection=view.get('report_selection')
    selection_ok=_scope_names(result,source,view) is not None
    selected_rows={}; sample_groups={}; excluded_count=0; active_tech=set()
    def selected(f,d):
        if not selection_ok: return True
        return selection['effective'].get((selection['result_id'],str(f['file_id']),compound_key(d)),True) is True
    # Default full-scope path preserves original scientific checks.
    scoped=scoped_names is not None
    view['qaqc_scope_names']=sorted(scoped_names or ())
    view['qaqc_scope_valid']=scoped
    view['qaqc_point_scope']={}
    view['qaqc_check_scope']={}
    view['qaqc_scope_missing']=sum(not r.get('confirmed') or r.get('mdl') is None for r in view.get('rows',[]) if not scoped or r.get('compound') in scoped_names)
    technical=view.get('rt_technical') or {}
    reviewed=technical.get('items') or {}
    approved_keys=set(technical.get('approved') or ())
    # Display projection only: original result and original RT flags are unchanged.
    for ident, check in (view.get('blank_qc') or {}).items():
        for row in check.get('rows',[]):
            key=item_key(ident,row.get('compound'))
            if key in approved_keys and row.get('state')==PENDING and row.get('concentration_state')==PASS and row.get('rt_status')=='FAIL':
                row['state']=TECH
                if not scoped or row.get('compound') in scoped_names: active_tech.add(key)
                row['note']='空白濃度符合；低濃度已確認（原始 R.T. 超限保留）'
        if any(r.get('state')==TECH for r in check.get('rows',[])):
            check['state']=gate_state(r['state'] for r in check['rows'])
    def summary(key,label,state,note=""):
        summaries.setdefault(key,[]).append(dict(label=label,state=state if state in (PASS,FAIL,PENDING,NA,TECH,"警告") else PENDING,note=note))
    def add(key, label, state, note='', info=False):
        state = PASS if state == '警告' else state if state in (PASS, FAIL, PENDING, NA, TECH) else PENDING
        sections.setdefault(key, []).append(dict(label=label, state=NA if info else state, note=note, informational=info))

    files = result.get('files') or []
    raw = batch.get('files') or []
    raw_by = {str(f['file_id']): f for f in raw}
    measured = {str(f['file_id']): f for f in files}
    seq = calculation_view(result, batch['sequence'])
    fresh = result.get('qaqc_point_rule_version') == '06B.4B' and result.get('rt_sample_digits') == 3
    identity = bool(files) and len(raw_by) == len(raw) == len(measured) == len(files) and set(raw_by) == set(measured)
    if identity:
        identity = all(all(f.get(k)==raw_by[i].get(k) for k in ('role','source_sample_id','base_sample_id','filename')) and number(f.get('factor'))==number(raw_by[i].get('dilution_factor')) and number(f.get('factor')) is not None for i,f in measured.items())
    frozen = seq['valid'] and seq['frozen'] and not batch['sequence']['invalid_count'] and result.get('sequence_membership') == calculation_membership(batch['sequence'])
    add('快照及歸屬','原始量測、試算版本及子批次', PASS if identity and frozen and fresh else PENDING, '須為完整且一致的最新規則快照')
    approved = source.get('_source_review_status') == 'APPROVED'
    scope=source.get('_source_approval_scope') or {}
    if approved:
        add('檢量線核定範圍','個別核定清單',PASS if scope.get('valid') and selection_ok and set(scoped_names if scoped else selection['required']).issubset(set(scope.get('eligible',[]))) else PENDING,'出具範圍含未核定化合物或核定範圍待核對；必要品管仍須完整核對')
    bound = source_matches(source, calibration['payload']) and source.get('acquisition_mode') in ('SCAN','SIM') and source.get('acquisition_mode') == calibration.get('acquisition_mode')
    add('快照及歸屬','檢量線核定及原始來源', PASS if approved and bound else PENDING, '目前檢量線須已核定，且來源／模式一致')
    add('快照及歸屬','正式樣品存在',PASS if any(f['role']=='SAMPLE' for f in files) else PENDING)
    if not selection_ok: add('出具結果完整性','2-3 出具設定',PENDING,'出具設定無法讀取；保留原查核，不排除任何量測')
    ccv = view.get('ccv') or {}; bfb = view.get('bfb') or {}
    summary('BFB','12小時涵蓋',bfb.get('state'))
    for r in bfb.get('rows',[]):
        add('BFB',r['sample'],r['state'],r.get('note',''))
    for w in bfb.get('warnings',[]): add('BFB','來源核對',PENDING,w)
    summary('CCV／CCC 時間','全批時間涵蓋',ccv.get('time_state'))
    for r in ccv.get('intervals',[]):
        a=r.get('previous') or {}; b=r.get('following') or {}
        add('CCV／CCC 時間',a.get('sample','缺少')+' → '+b.get('sample','缺少'),r['time_state'],r.get('note',''))
    for r in ccv.get('coverage',[]):
        if r['role']!='CCC': add('CCV／CCC 時間',r['sample'],r['time_state'],r.get('note',''))
    controls = view.get('rows') or []
    by_compound = {r['compound']:r for r in controls}
    expected = {r['compound'] for r in source.get('results',[]) if r['role']=='TARGET'}
    monitors = {(r['compound'],r['role']) for r in source.get('results',[]) if r['role'] in ('IS','SS')}
    cal_by={r['compound']:r for r in source.get('results',[])}
    complete = len(expected)==62 and len(controls)==62 and set(by_compound)==expected and bool(view.get('digest'))
    add('年度管制及 MDL／QDL','62項年度對照',PASS if complete else PENDING)
    for r in controls:
        if scoped and r['compound'] not in scoped_names: continue
        mdl,qdl,upper=(number(r.get(k)) for k in ('mdl','qdl','upper'))
        valid = r.get('confirmed') and r.get('examno') and mdl is not None and qdl is not None and upper is not None and 0<mdl<=qdl<=upper
        add('年度管制及 MDL／QDL',str(r.get('examno') or '')+' '+r['name'], PASS if valid else PENDING, '' if valid else _annual_reason(r), info=not valid and r['compound'] in annual_info)
    usage=monitor_usage(files,selection if selection_ok else None)
    monitor_excluded=[]; monitor_blockers=[]; monitor_all=[]
    for f in files:
        role=f['role']; ident=str(f['file_id']); sample=f['source_sample_id']
        if role=='BFB': continue
        ds=f.get('results') or []
        monitor=monitor_checks(f,monitors,identity and frozen and fresh)
        # Only a complete, positively failed, unused ordinary sample may be
        # excluded from the operational monitor gate; preserve raw evidence.
        unused=(identity and frozen and fresh and selection_ok and usage[ident]=='未採用'
                and monitor['complete'] and monitor['state']=='不符合' and
                all(s in (PASS,FAIL) for s in monitor['items'].values()))
        monitor_all.append(monitor['state'])
        if monitor['state']!='符合':
            entry=dict(sample=sample,state=monitor['state'],usage=usage[ident],
                       items=[name for (name,kind),st in monitor['items'].items() if st!='符合'])
            (monitor_excluded if unused else monitor_blockers).append(entry)
        for (name,kind), st in monitor['items'].items():
            add('IS／SS 及 R.T.',sample+' / '+name,st,
                '未採用，原始異常保留' if unused else usage[ident],info=unused and st==FAIL)
        if not monitor['complete']: add('IS／SS 及 R.T.',sample,PENDING,'內標／擬標清單不完整')
        targets=[d for d in ds if d.get('role')=='TARGET']
        counts=Counter(d.get('compound') for d in targets)
        if len(targets)!=62 or set(counts)!=expected or any(n!=1 for n in counts.values()):
            add('年度管制及 MDL／QDL',sample,PENDING,'TARGET 清單缺漏／重複')
        for d in targets:
            r=by_compound.get(d.get('compound')) or {}
            valid=(r.get('confirmed') and r.get('examno') and d.get('examno')==r['examno'] and number(r.get('mdl')) is not None and number(r.get('qdl')) is not None and number(d.get('mdl_ug_l'))==number(r['mdl']) and number(d.get('qdl_ug_l'))==number(r['qdl']))
            if not valid and (not scoped or d.get('compound') in scoped_names): annual_affected.setdefault(str(d.get('compound')),[]).append(sample)
            if role=='SAMPLE':
                group=str(f.get('base_sample_id') or '')
                sample_groups.setdefault(group,set()).add(d.get('compound'))
                chosen=selected(f,d)
                if chosen:
                    selected_rows.setdefault((group,d.get('compound')),[]).append((f,d,r))
                else:
                    excluded_count+=1
            else: chosen=not scoped or d.get('compound') in scoped_names
            if role in ('SAMPLE','BK','ICBK','CCBK'):
                rt=rt_review(d,r,role)
                if rt in ('LOW_LEVEL_REVIEW','FAIL','DATA_PENDING'):
                    cal=cal_by.get(d.get('compound')) or {}
                    isname=d.get('internal_standard')
                    matches=[x for x in ds if x.get('role')=='IS' and x.get('compound')==isname]
                    diag=diagnostic(d,cal,matches[0] if len(matches)==1 else {},cal_by.get(isname) or {})
                    rt_range,rrt_range=reference_ranges(cal,cal_by.get(isname) or {})
                    key=item_key(ident,d.get('compound'))
                    technical_item=reviewed.get(key) or {}
                    if chosen or key in approved_keys:
                        rt_details.append(dict(selected=chosen,file_id=ident,key=key,sample=sample,compound=d.get('compound'),role=role,raw=d.get('rt_status'),value=d.get('original_solution_ug_l'),qdl=r.get('qdl'),classification=rt,technical=technical_item,rt_range=rt_range,rrt_range=rrt_range,**{k:diag.get(k) for k in ('rt','mean','shift','rrt','rrt_cal','is_shift','corrected_shift')}))
                    if role=='SAMPLE' and chosen:
                        if key in approved_keys: active_tech.add(key)
                        state=TECH if rt=='LOW_LEVEL_REVIEW' and key in approved_keys else FAIL if rt=='FAIL' else PENDING
                        note=('低於 QDL，已確認；原始 R.T. 超限保留' if state==TECH else '低於 QDL，保留 R.T. 超限；正式出具前須技術確認' if rt=='LOW_LEVEL_REVIEW' else '達 QDL 且 R.T. 超限；另核對定量上限' if rt=='FAIL' else '定性／定量資料待核對')
                        add('SAMPLE R.T.',sample+' / '+str(d.get('compound')),state,note)
                elif role=='SAMPLE' and chosen:
                    add('SAMPLE R.T.',sample+' / '+str(d.get('compound')),PASS if rt in ('PASS','ND') else PENDING,'定性／定量界限待核對' if rt not in ('PASS','ND') else '')
        if role in ('CCV','CCC'):
            point=_point_state(f,expected,scoped_names,ccv,fresh) if scoped else (ccv.get('checks') or {}).get(ident,{}).get('point')
            view['qaqc_point_scope'][ident]=point
            add('CCV／CCC 濃度',sample,point)
            if number(f.get('factor'))!=1: add('CCV／CCC 濃度',sample,PENDING,'品管倍數非1')
            for d in targets:
                if scoped and d.get('compound') not in scoped_names: continue
                if d.get('status')!='CCV_POINT_PASS' or d.get('rt_status')!='PASS' or d.get('check_pass') is not True:
                    add('CCV／CCC 濃度',sample+' / '+d['compound'],FAIL if d.get('status')=='CCV_POINT_FAIL' else PENDING)
        if role in ('BK','ICBK','CCBK','QC','DUP','MS','MSD'):
            key='BK' if role in ('BK','ICBK','CCBK') else role
            check=(view.get('blank_qc') if key in ('BK','QC') else view.get('repeat')) or {}
            check=check.get(ident) or {}
            rows=check.get('rows') or []
            if scoped:
                rows,check_state,valid_rows=_scoped_check(check,expected,scoped_names,key)
            else:
                check_state=check.get('state')
                valid_rows=len(rows)==62 and len({r.get('name') for r in rows})==62
            infos=check_info.get(ident,{})
            if valid_rows and infos:
                projected=gate_state(NA if r.get('compound') in infos else (PENDING if r.get('state')==NA and key!='MSD' else r.get('state')) for r in rows)
                # Do not discard an independent aggregate failure.
                check_state=FAIL if check_state==FAIL else '警告' if projected==PASS and any(r.get('state')=='警告' for r in rows) else projected
            view['qaqc_check_scope'][ident]=check_state if valid_rows else PENDING
            if not valid_rows:
                add(key,sample,PENDING,'須有62項唯一明細及完整範圍對照')
            else:
                summary(key,sample,check_state,'品管總判定與明細待核對')
            for r in rows:
                st=r.get('state')
                if st==NA and key!='MSD': st=PENDING
                add(key,sample+' / '+r['name'],st,infos.get(r.get('compound')) or r.get('note',''),info=valid_rows and st==PENDING and r.get('compound') in infos)
            if key in ('MS','MSD'):
                spike=check.get('spike') or {}
                v=number(spike.get('value') if spike else (view.get('method') or {}).get('MS_SPIKE_CONC'))
                if v is None or not 0<v<=1000000 or (spike and not spike.get('revision')):
                    add(key,sample,PENDING,'MS／MSD 共用添加量缺漏或無效')
        if role not in ('SAMPLE','CCV','CCC','BK','ICBK','CCBK','QC','DUP','MS','MSD'):
            add('必要品管配置',sample,PENDING,'尚無此量測角色的 Gate 規則')
    if selection_ok:
        # Required coverage is the verified published category scope, not all 62.
        # Manual additional selections remain subject to all individual checks.
        for group in sample_groups:
            if not group: add('出具結果完整性','原樣識別',PENDING,'缺少原樣識別')
            missing=sorted(str(n) for n in selection['required'] if not selected_rows.get((group,n)))
            if missing:
                add('出具結果完整性',group,PENDING,'必要出具測項尚無量測選擇')
                sections['出具結果完整性'][-1]['affected']=missing
            else: add('出具結果完整性',group,PASS)
        for (group,name), entries in selected_rows.items():
            if len(entries)!=1:
                add('出具結果完整性',group+' / '+str(name),PENDING,'同一原樣化合物有多筆出具選擇，請保留一筆')
            if not scope.get('valid') or name not in scope.get('eligible',[]):
                add('出具結果完整性',group+' / '+str(name),PENDING,'化合物檢量線尚未核定')
            for f,d,r in entries:
                label=f['source_sample_id']+' / '+str(name)
                if (selection['result_id'],str(f['file_id']),compound_key(d)) in selection.get('conflicts',set()):
                    add('出具定量範圍',label,PENDING,'其他稀釋量測有檢出或未解決異常，請核對後選擇適當結果')
                rt=rt_review(d,r,'SAMPLE')
                v=number(d.get('original_solution_ug_l')); hi=number(r.get('upper'))
                if number(f.get('factor')) is None or number(f.get('factor'))<1: add('出具定量範圍',label,PENDING,'稀釋倍數待核對')
                elif rt=='LIMIT_PENDING': add('出具定量範圍',label,PENDING,'定量界限或檢項待核對')
                elif rt!='ND' and (v is None or hi is None or v<0): add('出具定量範圍',label,PENDING,'測定液濃度或定量上限待核對')
                elif rt!='ND' and v>hi: add('出具定量範圍',label,FAIL,'測定液濃度超過檢量線最大有效點，請選擇適當稀釋量測')
                else: add('出具定量範圍',label,PASS)
            # Multiple selected measurements remain available for future final result
            # selection; no automatic averaging or arbitrary winner.
    if 'SAMPLE R.T.' not in sections: summary('SAMPLE R.T.','無需查核的出具量測',NA)
    for name,samples in annual_affected.items():
        if name in annual_info: continue
        r=by_compound.get(name) or {}
        label=str(r.get('examno') or '')+' '+str(r.get('name') or name)
        items=sections.setdefault('年度管制及 MDL／QDL',[])
        existing=next((x for x in items if x['label']==label and x['state']==PENDING),None)
        note='受影響量測 '+str(len(samples))+' 筆；請核對檢項與年度限值，若計算使用的資料不同，確認正確資料後重新計算'
        if existing: existing['note']+='；'+note; existing['affected']=samples
        else: add('年度管制及 MDL／QDL',label,PENDING,note); items[-1]['affected']=samples
    # R1 conservative configuration follows agreed 10-sample sequence. CCC is optional;
    # MSD is required as a file only if the actual duplicate basis requires it.
    for g in seq['groups']:
        fs=g['files']; name=g['name']; roles=Counter(f['role'] for f in fs)
        if not roles['SAMPLE']: add('必要品管配置',name,PENDING,'缺少正式樣品')
        for role in ('BK','QC','DUP','MS'):
            add('必要品管配置',name+' / '+role,PASS if roles[role] else PENDING,'每子批次須有此品管')
        ccvs={str(f['file_id']) for f in fs if f['role']=='CCV'}|{str(x['file']['file_id']) for x in g['shared'] if x['file']['role']=='CCV'}
        add('必要品管配置',name+' / CCV',PASS if len(ccvs)>=2 else PENDING,'須有起始及終止 CCV（含共用參照）')
        repeats=[f for f in fs if f['role'] in ('DUP','MS','MSD')]
        repeat_checks=view.get('repeat') or {}
        for f in repeats:
            c=repeat_checks.get(str(f['file_id'])) or {}; refs=c.get('refs') or {}
            required=['SAMPLE','DUP','MS']
            if f['role']=='MSD' or any(r.get('basis')=='MS／MSD' and (not scoped or r.get('compound') in scoped_names) for r in c.get('rows',[])): required.append('MSD')
            ids={str(x['file_id']) for x in fs}
            ok=all(refs.get(k) and str(refs[k]['file_id']) in ids for k in required) and refs.get(f['role']) and str(refs[f['role']]['file_id'])==str(f['file_id'])
            # Verify same frozen subgroup/base/factor and unique role; never
            # substitute a recommended measurement of a different dilution.
            if ok:
                factor=number(f.get('factor')); base=f.get('base_sample_id')
                for role in required:
                    candidates=[x for x in fs if x.get('role')==role and x.get('base_sample_id')==base and number(x.get('factor'))==factor]
                    ok=bool(ok and base and factor is not None and factor>=1 and len(candidates)==1
                            and str(candidates[0]['file_id'])==str(refs[role]['file_id']))
            add('必要品管配置',name+' / '+f['source_sample_id'],PASS if ok else PENDING,'同子批次、同原樣、同倍數的必要量測須唯一配對')
    view['qaqc_parent_refs']={}
    for ident,check in (view.get('repeat') or {}).items():
        refs=check.get('refs') or {}
        parent=refs.get('SAMPLE')
        if parent and parent.get('file_id'):
            # Reference is only labelled after the same original/factor identity is checked.
            target=measured.get(str(ident)); p=measured.get(str(parent['file_id']))
            if target and p and p.get('role')=='SAMPLE' and p.get('base_sample_id') and p.get('base_sample_id')==target.get('base_sample_id') and number(p.get('factor'))==number(target.get('factor')) and number(p.get('factor')) is not None and number(p.get('factor'))>=1:
                if any(sum(str(x['file_id'])==str(p['file_id']) for x in g['files'])==1 and any(str(x['file_id'])==str(ident) for x in g['files']) and sum(x.get('role')=='SAMPLE' and x.get('base_sample_id')==p['base_sample_id'] and number(x.get('factor'))==number(p['factor']) for x in g['files'])==1 for g in seq['groups']):
                    view['qaqc_parent_refs'][str(p['file_id'])]=parent
    output=[]
    for key in dict.fromkeys(list(sections)+list(summaries)):
        items=sections.get(key,[])
        agg=summaries.get(key,[])
        detail_state=gate_state(x['state'] for x in items)
        aggregate_state=gate_state(x['state'] for x in agg) if agg else detail_state
        state=gate_state([detail_state,aggregate_state]) if items else aggregate_state
        issues=[x for x in items if x['state'] in (FAIL,PENDING)]
        # If the aggregate is worse than the detailed evidence, retain its unexplained blocker.
        if aggregate_state==FAIL and detail_state!=FAIL or aggregate_state==PENDING and detail_state in (PASS,NA,TECH):
            issues.extend(x for x in agg if x['state'] in (FAIL,PENDING))
        output.append(dict(name=key,state=state,count=len(items),issues=issues,outside=[x for x in items if x.get('informational')],
                           detail_items=items,aggregate_items=agg))
    hidden={'快照及歸屬','檢量線核定範圍','BFB','IS／SS 及 R.T.'}
    prerequisites=[x for x in output if x['name'] in hidden]
    visible=[x for x in output if x['name'] not in hidden]
    state=gate_state(x['state'] for x in output)
    # Preserve the actual aggregate TECH status. Confirmed low-level exceptions
    # qualify for report submission, not unreviewed formal release. Keep the
    # separate strict ready flag unchanged; the report service checks every section.
    return dict(state=state,ready=state==PASS and not active_tech,sections=visible,
        prerequisites=prerequisites,prerequisite_state=gate_state(x['state'] for x in prerequisites),
        monitor_excluded=monitor_excluded,monitor_blockers=monitor_blockers,monitor_all_state=gate_state(monitor_all),
        rule="06B.5A",read_only=True,rt_details=rt_details,tech_count=len(approved_keys),excluded_count=excluded_count,selection_ok=selection_ok)
