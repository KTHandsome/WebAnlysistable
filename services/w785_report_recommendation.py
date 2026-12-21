"""Shared provisional recommendation for 2-3 and 2-5; no scientific snapshot writes."""
from collections import defaultdict
import hashlib
import json
from pathlib import Path
from services.w785_report_scope_service import load, CATEGORIES, sha
from services.w785_rt_review import number, rt_review
from services.w785_quality_service import monitor_checks
from services.w785_report_selection import compound_key, default_selected

LABELS = {'D':'飲用水', 'G':'地下水', 'W':'水質水量類'}

def norm(s):
    return ''.join(str(s or '').casefold().split())

def scope(root, result, source):
    category = str((result.get('control_context') or {}).get('category') or '').upper()
    if category not in CATEGORIES:
        raise ValueError('試算水質類別未設定或不支援。')
    raw, targets, rows, _ = load(root)
    aliases = {norm(r['AGILENT_NAME']): cid for cid,r in targets.items()}
    names = [r['compound'] for r in source.get('results',[]) if r.get('role')=='TARGET']
    if len(aliases)!=62 or len(names)!=62 or len(set(map(norm,names)))!=62 or set(map(norm,names))!=set(aliases):
        raise ValueError('出具範圍與檢量線 TARGET 無法唯一配對。')
    required = {n for n in names if rows[aliases[norm(n)]][CATEGORIES[category]]=='1'}
    return required, category, sha(raw)

def recommendations(root, result_id, result, source, controls, saved, control_digest=None):
    required, category, version=scope(root,result,source)
    by_name={r['compound']:r for r in controls}
    if len(by_name)!=62 or len(controls)!=62 or not required.issubset(by_name) or not control_digest:
        raise ValueError('年度管制及檢量線對照不完整，無法推薦。')
    approve=source.get('_source_approval_scope') or {}
    eligible=set(approve.get('eligible') or ()) if approve.get('valid') and source.get('_source_review_status')=='APPROVED' else set()
    monitors={(r['compound'],r['role']) for r in source.get('results',[]) if r.get('role') in ('IS','SS')}
    fresh=result.get('qaqc_point_rule_version')=='06B.4B' and result.get('rt_sample_digits')==3
    groups=defaultdict(list); group_files=defaultdict(set); defaults={}; effective={}; notes={}; conflicts=set(); reasons={}; blocked=set()
    for f in result.get('files',[]):
        fid=str(f['file_id']); group=str(f.get('base_sample_id') or '').strip()
        if f.get('role')=='SAMPLE': group_files[group].add(fid)
        factor=number(f.get('factor'))
        monitor_ok=monitor_checks(f,monitors,fresh)['state']=='符合' if f.get('role')=='SAMPLE' else False
        for d in f.get('results',[]):
            key=(str(result_id),fid,compound_key(d))
            if key in defaults: raise ValueError('量測化合物識別重複。')
            name=d.get('compound')
            if f.get('role')!='SAMPLE' or d.get('role')!='TARGET':
                defaults[key]=default_selected(f,d)
                notes[key]=''
                continue
            defaults[key]=False
            if not monitor_ok: blocked.add(key)
            r=by_name.get(name) or {}
            rt=rt_review(d,r,'SAMPLE')
            v=number(d.get('original_solution_ug_l')); q=number(r.get('qdl')); hi=number(r.get('upper'))
            rank=None
            good=group and name in eligible and factor is not None and factor>=1 and monitor_ok
            if good and v is not None and q is not None and hi is not None and q<=v<=hi and rt=='PASS': rank=0
            elif good and v is not None and q is not None and 0<=v<q and rt=='PASS': rank=1
            elif good and v is not None and q is not None and 0<=v<q and rt=='LOW_LEVEL_REVIEW': rank=2
            elif good and rt=='ND': rank=3
            detected=number(d.get('area'))
            groups[(group,name)].append((key,rank,factor,detected,rt,v,q,hi))
            if not group: reason='原樣識別待核對'
            elif name not in eligible: reason='化合物檢量線尚未核定'
            elif factor is None or factor<1: reason='稀釋倍數待核對'
            elif rt=='LIMIT_PENDING': reason='檢項／MDL／QDL 待核對'
            elif not monitor_ok: reason='IS／SS 品質待核對或不符合'
            elif detected is None or detected<0: reason='訊號面積待核對'
            elif v is not None and hi is not None and v>hi and detected>0: reason='超過檢量線最大有效點'
            elif rt=='FAIL': reason='有效濃度 R.T. 不符合'
            elif rt=='DATA_PENDING': reason='定性／定量資料待核對'
            else: reason='無有效量測' if rank is None else ''
            reasons[key]=reason
            notes[key]='非本類別預設出具項目' if name not in required else '非推薦量測'
    for (group,name), entries in groups.items():
        # A high or uncertain positive peak cannot be hidden by a low/ND alternative.
        uncertain=any(a is None or (a>0 and (rt not in ('PASS','LOW_LEVEL_REVIEW') or v is None or hi is None or v>hi or rank is None))
                      for _,rank,_,a,rt,v,q,hi in entries)
        signal=any(a is None or a!=0 for _,_,_,a,_,_,_,_ in entries)
        missing_files={e[0][1] for e in entries}!=group_files[group]
        # ND fallback is allowed only when all measurements have verified ND,
        # valid monitoring and limits. Never hide a missing row or positive peak.
        all_nd=not missing_files and all(e[1]==3 and e[3]==0 and e[4]=='ND' for e in entries)
        for key,rank,_,_,rt,v,q,_ in entries:
            if (rt=='ND' and not all_nd) or (v is not None and q is not None and v<q and uncertain):
                conflicts.add(key)
        if name not in required: continue
        candidates=[e for e in entries if e[1] is not None and (e[1]==0 or (not uncertain and (e[1]!=3 or all_nd)))]
        # Prefer quantitative result, then least diluted low result or verified ND.
        if candidates:
            winner=min(candidates,key=lambda e:(e[1],e[2]))
            defaults[winner[0]]=True
            notes[winner[0]]=('推薦：有效定量','推薦：低於 QDL','推薦：待 R.T. 確認','推薦：原樣未檢出' if winner[2]==1 else '推薦：最低倍數未檢出')[winner[1]]
        else:
            for e in entries:
                key,rank,_,_,rt,_,_,_=e
                reason=reasons[key]
                if not reason:
                    if missing_files: reason='其他量測缺少此化合物'
                    elif rank==3 and signal: reason='其他稀釋量測有檢出或訊號異常'
                    elif rank==3 and not all_nd: reason='其他量測未能確認未檢出'
                    elif uncertain: reason='其他稀釋量測有未解決異常'
                    else: reason='無可自動推薦的有效量測'
                notes[key]='待選擇：'+reason
    effective.update({k:saved.get(k,v) for k,v in defaults.items()})
    # Explicit manual inclusion supersedes implicit choices within the same group.
    # Multiple explicit choices are preserved so Gate can identify duplicates.
    for entries in groups.values():
        explicit=[e[0] for e in entries if saved.get(e[0]) is True and e[0] not in blocked]
        if explicit:
            for e in entries:
                if e[0] not in saved: effective[e[0]]=False
        for e in entries:
            if e[0] in blocked:
                effective[e[0]]=False
                notes[e[0]]=('原人工選擇已阻擋：' if saved.get(e[0]) is True else '不可出具：')+'IS／SS 不符合或待核對'
            elif e[0] in saved: notes[e[0]]='人工選擇' if saved[e[0]] else '人工取消'
            elif defaults[e[0]] and not effective[e[0]]: notes[e[0]]='其他量測已人工選擇'
    # Bind displayed form to current configuration and selection projection.
    token=hashlib.sha256(json.dumps(['B5A',version,category,control_digest,source.get('_source_approval_scope'),
            sorted(required),sorted(blocked),sorted((list(k),v) for k,v in defaults.items()),
            sorted((list(k),v) for k,v in saved.items() if k in defaults)],sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    return dict(result_id=str(result_id),saved=saved,defaults=defaults,effective=effective,notes=notes,
                required=required,category=category,label=LABELS[category],scope_sha=version,token=token,conflicts=conflicts,blocked=blocked)

def project(root,batch,result_id,result,saved):
    from services.w785_result_service import _snapshot
    from services.w785_qaqc_inventory import inventory
    source=_snapshot(batch['calibration_id'],result['calibration_snapshot_id'])
    if source['_source_snapshot_sha256']!=result.get('calibration_snapshot_sha256'):
        raise ValueError('檢量線快照雜湊不符。')
    view=inventory(batch,result,source,Path(root)/'data',{})
    return recommendations(root,result_id,result,source,view['rows'],saved,view.get('digest'))


def display_summary(result, plan):
    """Read-only per-original projection of effective selections, never a re-selection.

    Called after record/display decoration so the template can use exactly the
    same concentration macro as the measurement detail. QAQC and IS/SS are
    not sample-report rows. No arbitrary winner for duplicate selections.
    """
    if not plan:
        return []
    required=set(plan['required'])
    groups={}
    for f in result.get('files') or []:
        if f.get('role')!='SAMPLE':
            continue
        base=str(f.get('base_sample_id') or '').strip()
        fid=str(f['file_id'])
        # No guessing from filename: an unidentified original is separate and pending.
        gid=('base',base) if base else ('missing',fid)
        g=groups.setdefault(gid,dict(sample_id=base or str(f.get('source_sample_id') or fid),
            identity_ok=bool(base),files=[],selected=defaultdict(list),available=set(),diagnostics=defaultdict(set)))
        g['files'].append(f)
        for d in f.get('results') or []:
            if d.get('role')!='TARGET':
                continue
            name=d['compound']
            g['available'].add(name)
            key=(plan['result_id'],fid,compound_key(d))
            note=plan['notes'].get(key,'')
            if note.startswith('待選擇：'):
                g['diagnostics'][name].add(note.split('：',1)[1])
            elif note.startswith('不可出具：') or note.startswith('原人工選擇已阻擋：'): g['diagnostics'][name].add(note)
            elif note=='人工取消': g['diagnostics'][name].add('人工取消選擇')
            if plan['effective'].get(key) is True:
                g['selected'][name].append(dict(file=f,row=d,note=plan['notes'].get(key,''),
                    conflict=key in plan['conflicts'],manual=plan['saved'].get(key) is True))
    out=[]
    for g in groups.values():
        selected=g.pop('selected')
        available=g.pop('available')
        diagnostics=g.pop('diagnostics')
        rows=[]; unique=missing=duplicate=extra=0
        # Include every required target even if absent; also show manually selected extras.
        for name in sorted(required,key=str.casefold)+sorted(set(selected)-required,key=str.casefold):
            entries=selected.get(name,[])
            is_required=name in required
            if is_required:
                if len(entries)==1: unique+=1
                elif entries: duplicate+=1
                else: missing+=1
            else: extra+=1
            state=('重複選擇' if len(entries)>1 else
                   ('尚未選擇' if name in available else '缺少量測') if not entries else '已選擇')
            rows.append(dict(compound=name,required=is_required,entries=entries,state=state,reason='；'.join(sorted(diagnostics.get(name,()))) if not entries else ''))
        g.update(rows=rows,required_count=len(required),unique=unique,missing=missing,
                 duplicate=duplicate,extra=extra,extra_duplicates=sum(not r['required'] and len(r['entries'])>1 for r in rows),
                 complete=bool(g['identity_ok'] and unique==len(required) and
                    not any(len(r['entries'])>1 for r in rows)))
        out.append(g)
    return out
