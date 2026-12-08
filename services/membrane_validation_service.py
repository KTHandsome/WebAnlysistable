"""Chronology and 22-26h incubation checks; holding >24h is advisory."""
import re
from datetime import datetime,timedelta
from services.membrane_dates_service import normalize_data

def validate_times(data,form=None,strict=False):
    data=normalize_data(data);results=[]
    from services.bio_batch_service import batch_groups
    groups=batch_groups(data, membrane=True, require_nonempty=strict)
    def parse(value,pattern,fmt,label,issues):
        if not isinstance(value,str) or not value:
            issues.append(label+'尚未填寫。');return None
        try:
            if not re.fullmatch(pattern,value):raise ValueError()
            return datetime.strptime(value,fmt)
        except ValueError:
            issues.append(label+'格式或日期無效。');return None
    def stamp(value,label,issues):return parse(value,r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}','%Y-%m-%dT%H:%M',label,issues)
    for i,batch in enumerate(data.get('batches',[])):
        issues=[];warnings=[];sample_warnings=[]
        analysis=parse(batch.get('inspection_date'),r'\d{4}-\d{2}-\d{2}','%Y-%m-%d','檢驗分析日期',issues)
        start=stamp(batch.get('start'),'培養開始日期時間',issues)
        end=stamp(batch.get('end'),'培養結束日期時間',issues)
        if start and end and not timedelta(hours=22)<=end-start<=timedelta(hours=26):
            issues.append('培養開始至結束須介於22～26小時（含邊界）。')
        if not groups[i]:issues.append('尚未加入樣品，空批次不可正式儲存或匯出。')
        for row in groups[i]:
            name=row.get('number') or row.get('sid') or '未命名樣品'
            sampled=stamp(row.get('sampled_at'),name+'：採樣日期時間',issues)
            received=stamp(row.get('received_at'),name+'：收檢日期時間',issues)
            for earlier,later,message in [(sampled,received,'收檢不可早於採樣'),(received,start,'培養開始不可早於收檢'),(sampled,start,'培養開始不可早於採樣')]:
                if earlier and later and later<earlier:issues.append(name+'：'+message+'日期時間。')
            if sampled and start and start-sampled>timedelta(hours=24) and '樣品過時效' not in str(row.get('lims_note2') or ''):
                hours=(start-sampled).total_seconds()/3600
                message=name+'：採樣至培養開始為{:.2f}小時，超過24小時；請確認並於備註說明記錄。'.format(hours)
                warnings.append(message)
                sample_warnings.append(dict(sid=row.get('sid'),message=message))
        results.append(dict(batch=i,issues=issues,warnings=warnings,sample_warnings=sample_warnings,passed=not issues))
    if strict:
        errors=['批次'+str(r['batch']+1)+'：'+v for r in results for v in r['issues']]
        if errors:raise ValueError('\n'.join(errors))
    return results
