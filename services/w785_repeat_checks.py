"""06B.4DE read-only duplicate/spike projection; all concentrations are solution ug/L."""
import math

def build_repeat_checks(groups, rows, fresh, number, classify, spikes=None):
    spikes = spikes or {}
    def total(items):
        states=[r['state'] for r in items]
        return next((s for s in ('不符合','待確認','警告') if s in states), '符合' if len(states)==62 and '符合' in states else '不適用' if len(states)==62 and all(s=='不適用' for s in states) else '待確認')
    def measure(f,r):
        out=dict(value=None,kind='PENDING',note='缺少唯一量測')
        if not f: return out
        ds=[d for d in f.get('results',[]) if d.get('role')=='TARGET' and d.get('compound')==r['compound']]
        if len(ds)!=1:return out
        d=ds[0]; a=number(d.get('area')); v=number(d.get('original_solution_ug_l')); out['value']=v
        mdl=r['mdl']; q=r['qdl']; hi=r['upper']
        if not fresh: out['note']='舊計算紀錄或批次歸屬待核對'; return out
        if not r['examno']:
            out['note']='檢項代碼未能唯一對照'; return out
        if d.get('examno')!=r['examno'] or number(d.get('mdl_ug_l'))!=mdl or number(d.get('qdl_ug_l'))!=q:
            out['note']='計算使用的檢項或限值與目前資料不同，確認正確資料後重新計算'; return out
        if not r['confirmed']:
            out['note']='年度管制資料尚未確認' + ('；MDL 未設定' if mdl is None else ''); return out
        if mdl is None:
            out['note']='MDL 未設定或單位無法換算'; return out
        if q is None or hi is None or not 0<mdl<=q<=hi:
            out['note']='MDL、QDL 或定量上限不合理'; return out
        if a is None or a<0: return out
        if a==0 and d.get('rt_status')=='NOT_DETECTED' and d.get('status')=='NON_DETECT': out.update(kind='ND',note='');return out
        if d.get('rt_status')=='FAIL':out.update(kind='FAIL',note='R.T. 不符合');return out
        if a<=0 or d.get('rt_status')!='PASS' or v is None or v<0:out['note']='定量資料待核對';return out
        out.update(kind='ND' if v<mdl else 'LOW' if v<q else 'HIGH' if v>hi else 'VALID',note='超過檢量線上限' if v>hi else '')
        return out
    def recovery(f,r,parent,role,required=True, actual=None):
        m=measure(f,r); nominal=r['nominal'].get(role) if actual is None else actual*r['factor'] if r['factor'] is not None and r['factor']>0 else None; control=r['ranges'][role]; warning=r['warning_ranges'][role]
        out=dict(compound=r['compound'],name=r['name'],examno=r['examno'],parent=parent,measurement=m,nominal=nominal,deduct=None,recovery=None,control=control,warning=warning,state='待確認',note='')
        if not required:out.update(state='不適用',note='本化合物採原樣／DUP');return out
        if parent['kind']=='FAIL' or m['kind']=='FAIL':out.update(state='不符合',note='R.T. 不符合');return out
        if parent['kind'] not in ('ND','LOW','VALID'):out['note']=parent['note'] or '原樣待核對';return out
        if m['kind']!='VALID':out.update(state='不符合' if m['kind'] in ('ND','LOW') else '待確認',note=m['note'] or '添加樣品未達有效定量範圍');return out
        if nominal is None or nominal<=0:out['note']='添加量待核對';return out
        deduct=0 if parent['kind']=='ND' else parent['value']; rec=100*(m['value']-deduct)/nominal
        out.update(deduct=deduct,recovery=rec,state=classify(rec,control,warning),note='ND 不扣除' if parent['kind']=='ND' else '扣除原樣參考濃度' if parent['kind']=='LOW' else '')
        if rec<0:out.update(state='不符合',note='負回收率')
        elif control is None:out['note']='添加回收管制限值待核對'
        return out
    def rpd(a,b):return 200*abs(a-b)/(a+b) if a is not None and b is not None and a>=0 and b>=0 and a+b>0 else None
    checks={}
    for g in groups:
        fs=g['files']; sets={}
        for f in fs:
            if f.get('role') in ('SAMPLE','DUP','MS','MSD'):
                key=(f.get('base_sample_id'),number(f.get('factor')))
                sets.setdefault(key,{}).setdefault(f['role'],[]).append(f)
        for key, roles in sets.items():
            if not any(k in roles for k in ('DUP','MS','MSD')):continue
            def unique(role):
                candidates=roles.get(role,[])
                return candidates[0] if key[0] and key[1] is not None and key[1]>=1 and len(candidates)==1 else None
            s,d,m,t=[unique(k) for k in ('SAMPLE','DUP','MS','MSD')]
            ms_id=str(m['file_id']) if m else None
            saved=spikes.get(ms_id) if ms_id and s else None
            actual=number(saved['value']) if saved else None
            if saved and (actual is None or not 0<actual<=1000000 or not saved.get('revision')): actual=0
            outputs={k:[] for k in ('DUP','MS','MSD')}
            for r in rows:
                a,b=measure(s,r),measure(d,r)
                control=r['ranges']['DUP']; warning=r['warning_ranges']['DUP']; basis='待確認'; val=None; state='待確認'; note=''
                if 'FAIL' in (a['kind'],b['kind']):state='不符合';note='R.T. 不符合'
                elif a['kind']=='VALID' and b['kind']=='VALID':basis='原樣／DUP';val=rpd(a['value'],b['value']);state=classify(val,control,warning)
                elif a['kind'] in ('VALID','ND','LOW') and b['kind'] in ('VALID','ND','LOW'):basis='MS／MSD'
                else:note=a['note'] or b['note'] or '原樣／DUP 配對待確認'
                mr=recovery(m,r,a,'MS',actual=actual); tr=recovery(t,r,a,'MSD',required=basis!='原樣／DUP',actual=actual)
                if basis=='MS／MSD':
                    val=rpd(mr['recovery'],tr['recovery']); state=classify(val,control,warning)
                    # DUP assesses precision only; recovery limits belong to MS/MSD.
                    # Missing or invalid recovery values cannot produce a valid RPD.
                    note='依 MS／MSD 回收率計算 RPD；回收率符合性另見 MS／MSD'
                    if val is None:
                        note='MS／MSD 缺少有效回收率，RPD 待確認'
                elif basis=='待確認' and tr['state']!='不符合':tr.update(state='待確認',note='重複性計算依據待確認')
                outputs['DUP'].append(dict(compound=r['compound'],name=r['name'],examno=r['examno'],parent=a,duplicate=b,ms_measurement=mr['measurement'],msd_measurement=tr['measurement'],ms=mr['recovery'],msd=tr['recovery'],basis=basis,rpd=val,control=control,warning=warning,state=state,note=note))
                outputs['MS'].append(mr);outputs['MSD'].append(tr)
            refs={k:dict(sample=f['source_sample_id'],filename=f['filename'],file_id=str(f['file_id']),factor=number(f.get('factor')),base_sample_id=f.get('base_sample_id')) if f else None for k,f in zip(('SAMPLE','DUP','MS','MSD'),(s,d,m,t))}
            for role in outputs:
                for f in roles.get(role,[]):
                    items=outputs[role]
                    # Ambiguous source records never inherit another record's result.
                    checks[str(f['file_id'])]=dict(rows=items,state=total(items),refs=refs,spike=saved,spike_editable=bool(fresh and s and m and (not roles.get('MSD') or t)))
    return checks
