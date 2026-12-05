"""Read-only projection; no new scientific decisions or writes."""
from services.w785_sequence_service import calculation_view, calculation_membership


def quality_view(batch, result, source):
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
    def row(f, shared=False, owner=None):
        ident = str(f['file_id']); orig = raw.get(ident, {}); calc = by_id.get(ident, {})
        cells = []
        for c in compounds:
            matches = [d for d in calc.get('results', []) if d.get('compound') == c['compound'] and d.get('role') == c['role']]
            d = matches[0] if len(matches)==1 else {}
            status = d.get('status')
            flag = '待評估'
            if status in ('IS_FAIL','SS_FAIL','NON_DETECT') or d.get('rt_status') == 'FAIL': flag = '不符合'
            elif source and complete and status in ('IS_PASS','SS_PASS') and d.get('rt_status') == 'PASS': flag = '符合'
            cells.append(dict(rt=d['rt_sec']/60 if d.get('rt_sec') is not None else None, area=d.get('area'), ratio=calc.get('is_area_cal_percent') if c['role']=='IS' else d.get('ss_recovery_pct'), concentration=d.get('original_solution_ug_l'), flag=flag))
        flags = [x['flag'] for x in cells]
        flag = '不符合' if '不符合' in flags else ('符合' if flags and all(x=='符合' for x in flags) else '待評估')
        return dict(file_id=ident, raw_exists=bool(orig), raw_role=orig.get("role"), sample=f.get('source_sample_id'), filename=f.get('filename'), role=f.get('role'), factor=orig.get('dilution_factor',f.get('factor')), time=orig.get('time_display','—'), cells=cells, flag=flag, shared=shared, owner=owner)
    groups=[]; all_rows=[]
    for g in view['groups']:
        rows=[row(f) for f in g['files']]; all_rows.extend(rows)
        rows.extend(row(ref['file'],True,ref['owner']) for ref in g['shared'])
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
    return dict(compounds=compounds,groups=groups,standards=standards,warnings=warnings,method=method, count=len(all_rows), failed=sum(r['flag']=='不符合' for r in all_rows),pending=sum(r['flag']=='待評估' for r in all_rows))
