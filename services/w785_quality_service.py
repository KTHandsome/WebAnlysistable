"""Read-only projection; no new scientific decisions or writes."""
from services.w785_sequence_service import calculation_view, calculation_membership
from services.w785_rt_review import number


def monitor_checks(file, expected, ready):
    """One calibration-area / absolute RT / SS authority shared across views."""
    expected=set(expected)
    rows=[d for d in file.get("results",[]) if d.get("role") in ("IS","SS")]
    complete=(len(expected)==3 and sum(k=="IS" for _,k in expected)==1 and
              len(rows)==3 and {(d.get("compound"),d.get("role")) for d in rows}==expected)
    items={}
    for name,kind in sorted(expected):
        matches=[d for d in rows if d.get("compound")==name and d.get("role")==kind]
        d=matches[0] if len(matches)==1 else {}
        state="待確認"
        if ready and complete:
            if d.get("status") in ("IS_FAIL","SS_FAIL","NON_DETECT") or d.get("rt_status")=="FAIL": state="不符合"
            elif d.get("status")==kind+"_PASS" and d.get("rt_status")=="PASS": state="符合"
        items[(name,kind)]=state
    states=list(items.values())
    state="不符合" if "不符合" in states else "符合" if complete and states and all(x=="符合" for x in states) else "待確認"
    return dict(state=state,items=items,complete=complete)



def monitor_usage(files, plan):
    """Conservative usage projection. QAQC references never follow report dilution."""
    from services.w785_report_selection import compound_key
    effective=(plan or {}).get('effective')
    rid=(plan or {}).get('result_id')
    valid=isinstance(effective,dict) and bool(rid) and bool((plan or {}).get('required'))
    if valid:
        valid=all((rid,str(f['file_id']),compound_key(d)) in effective
                  for f in files if f.get('role')=='SAMPLE'
                  for d in f.get('results',[]) if d.get('role')=='TARGET')
    repeat=[f for f in files if f.get('role') in ('DUP','MS','MSD')]
    usage={}
    for f in files:
        fid=str(f['file_id']); role=f.get('role')
        if role=='BFB': usage[fid]='BFB'; continue
        if role!='SAMPLE': usage[fid]='必要品管'; continue
        base=f.get('base_sample_id'); factor=number(f.get('factor'))
        # If pairing metadata is incomplete, do not waive a potential reference.
        reference=any((not base or not r.get('base_sample_id') or base==r.get('base_sample_id')) and
                      (factor is None or number(r.get('factor')) is None or factor==number(r.get('factor')))
                      for r in repeat)
        chosen=valid and any(effective.get((rid,fid,compound_key(d))) is True
                             for d in f.get('results',[]) if d.get('role')=='TARGET')
        usage[fid]=('出具及品管參考' if chosen else '品管參考原樣') if reference else (
            '出具量測' if chosen else '未採用' if valid else '出具選擇待核對')
    return usage


def quality_view(batch, result, source, plan=None):
    raw = {str(f['file_id']): f for f in batch['sequence']['raw_files']}
    measured = result.get('files') or []
    by_id = {str(f['file_id']): f for f in measured}
    warnings = []
    method = (source or {}).get('method_snapshot') or {}
    compounds = [{'compound': d['compound'], 'role': d['role']} for d in (source or {}).get('results', []) if d['role'] in ('IS','SS')]
    if not compounds:
        seen = set()
        for f in measured:
            for d in f.get('results', []):
                k = (d.get('role'), d.get('compound'))
                if k[0] in ('IS','SS') and k not in seen:
                    seen.add(k); compounds.append({'role': k[0], 'compound': k[1]})
    compounds.sort(key=lambda d: d['role'] != 'IS')
    if not source:
        warnings.append('未取得雜湊相符的檢量線快照；不確認管制限值或合格狀態。')
    if not measured:
        warnings.append('尚未建立樣品試算；全部原始量測列為待評估。')
    complete = len(by_id) == len(measured) and set(by_id) == set(raw)
    if measured and not complete:
        warnings.append('原始檔與試算檔不一致，保留所有檔案，不推定合格。')
    if complete and measured:
        view = calculation_view(result, batch['sequence'])
    elif not measured:
        view = calculation_view({'files': [dict(f) for f in raw.values()]}, batch['sequence'])
    else:
        view = {'valid':False,'frozen':False,'warnings':[], 'groups':[{'name':'未分組／待核對','files':list(raw.values()) + [f for f in measured if str(f['file_id']) not in raw],'shared':[], 'sample_count':None}]}
    warnings.extend(view['warnings'])
    if not view['valid']:
        warnings.append('子批次歸屬待核對。')
    elif not view['frozen']:
        warnings.append('子批次依目前原始資料重建，非計算當時保存的歸屬。')
    expected={(c['compound'],c['role']) for c in compounds}
    identity=complete and all(all(f.get(k)==raw[str(f['file_id'])].get(k) for k in ('role','source_sample_id','base_sample_id','filename')) and number(f.get('factor'))==number(raw[str(f['file_id'])].get('dilution_factor')) and number(f.get('factor')) is not None for f in measured)
    ready=bool(source and measured and identity and view['valid'] and view['frozen'] and not batch['sequence']['invalid_count'] and result.get('sequence_membership')==calculation_membership(batch['sequence']) and result.get('qaqc_point_rule_version')=='06B.4B' and result.get('rt_sample_digits')==3)
    def row(f, shared=False, owner=None):
        ident = str(f['file_id']); orig = raw.get(ident, {}); calc = by_id.get(ident, {})
        cells = []
        tune_only = orig.get('role') == 'BFB'
        checked=monitor_checks(calc,expected,ready)
        for c in compounds:
            if tune_only:
                cells.append(dict(rt=None, area=None, ratio=None, concentration=None, flag='不適用'))
                continue
            matches = [d for d in calc.get('results', []) if d.get('compound') == c['compound'] and d.get('role') == c['role']]
            d = matches[0] if len(matches)==1 else {}
            flag=checked['items'].get((c['compound'],c['role']),'待確認')
            if flag=='待確認': flag='待評估'
            cells.append(dict(rt=d['rt_sec']/60 if d.get('rt_sec') is not None else None, area=d.get('area'), ratio=calc.get('is_area_cal_percent') if c['role']=='IS' else d.get('ss_recovery_pct'), concentration=d.get('original_solution_ug_l'), flag=flag))
        flag=checked['state'] if checked['state']!='待確認' else '待評估'
        if tune_only: flag='不適用'
        return dict(file_id=ident, raw_exists=bool(orig), raw_role=orig.get("role"), sample=f.get('source_sample_id'), base=f.get('base_sample_id'), filename=f.get('filename'), role=f.get('role'), factor=orig.get('dilution_factor',f.get('factor')), time=orig.get('time_display','—'), cells=cells, flag=flag, shared=shared, owner=owner)
    usage=monitor_usage(measured,plan)
    groups=[]; all_rows=[]
    for g in view['groups']:
        rows=[row(f) for f in g['files']]; all_rows.extend(rows)
        rows.extend(row(ref['file'],True,ref['owner']) for ref in g['shared'])
        for r in rows:
            r['usage']=usage.get(r['file_id'],'出具選擇待核對')
        rows.sort(key=lambda x:(x['time'],x['filename'] or ''))
        groups.append(dict(name=g['name'], rows=rows, count=len(g['files']), sample_count=g.get('sample_count')))
    standards=[]
    if source:
        details={(d['role'],d['compound']):d for d in source.get('results',[])}
        for i in range(max([len(details[(c['role'],c['compound'])].get('points',[])) for c in compounds] or [0])):
            cells=[]; level=None
            for c in compounds:
                d=details[(c['role'],c['compound'])]; pts=d.get('points',[]); p=pts[i] if i<len(pts) else {}; level=p.get('base_level_ug_l',level)
                rf=d.get('rf_mean'); parent=p.get('internal_standard_area'); area=p.get('area'); cis=source.get('is_concentration_ug_l')
                conc=area/parent*cis/rf if c['role']=='SS' and area is not None and parent and cis and rf else None
                cells.append(dict(rt=p['rt_sec']/60 if p.get('rt_sec') is not None else None,area=area,ratio=None,concentration=conc,flag='—'))
            standards.append(dict(sample='STD%d (%s µg/L)'%(i+1,level),cells=cells))
    issues=[r for r in all_rows if r['flag'] in ('不符合','待評估')]
    sample_groups={}
    for r in all_rows:
        if r['raw_role']=='SAMPLE':
            key=r['base'] or r['file_id']
            sample_groups.setdefault(key,[]).append(r)
    sample_summary=[]
    for key,rows in sample_groups.items():
        good=[r for r in rows if r['flag']=='符合' and number(r['factor']) is not None and number(r['factor'])>=1]
        minimum=min((number(r['factor']) for r in good),default=None)
        sample_summary.append(dict(sample=key,count=len(rows),passed=len(good),minimum=minimum))
        for r in rows:
            r['alternative']=any(x['file_id']!=r['file_id'] for x in good)
    return dict(sample_summary=sample_summary,compounds=compounds,groups=groups,standards=standards,warnings=warnings,method=method,
                count=len(all_rows), passed=sum(r['flag']=='符合' for r in all_rows),
                failed=sum(r['flag']=='不符合' for r in all_rows),pending=sum(r['flag']=='待評估' for r in all_rows),
                na=sum(r['flag']=='不適用' for r in all_rows),issues=issues)
