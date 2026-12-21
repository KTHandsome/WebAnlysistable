"""Independent report scope; no calibration or result writes."""
import csv
import io
import json
import hashlib
import os
import tempfile
from pathlib import Path
from datetime import datetime
from contextlib import contextmanager
from services.compound_map_import_service import write_atomic

FIELDS = ('COMPOUND_ID', 'REPORT_DRINKING', 'REPORT_GROUNDWATER', 'REPORT_WATER')
CATEGORIES = {'D': FIELDS[1], 'G': FIELDS[2], 'W': FIELDS[3]}
MAX_BYTES = 65536

class ScopeError(ValueError):
    pass

def sha(raw):
    return hashlib.sha256(raw).hexdigest()

def path(root):
    return Path(root)/'data'/'Phyon_W785_Report_Scope.csv'

def master(root):
    with (Path(root)/'data'/'Phyon_W785_Compound_Map.csv').open(encoding='utf-8-sig', newline='') as f:
        rows = list(csv.DictReader(f))
    targets = {r['COMPOUND_ID']: r for r in rows if r['COMPOUND_ROLE']=='TARGET'}
    if len(rows)!=65 or len(targets)!=62 or sum(r['COMPOUND_ROLE']=='TARGET' for r in rows)!=62:
        raise ScopeError('化合物主檔結構異常。')
    return targets

def parse(raw, targets):
    if not raw or len(raw)>MAX_BYTES:
        raise ScopeError('CSV 空白或超過 64 KB。')
    try:
        reader=csv.DictReader(io.StringIO(raw.decode('utf-8-sig'), newline=''), strict=True)
        if tuple(reader.fieldnames or ())!=FIELDS:
            raise ScopeError('CSV 欄位不符，請先匯出範本。')
        rows={}
        for r in reader:
            cid=r.get('COMPOUND_ID')
            if cid not in targets or cid in rows or None in r or any(r.get(k) not in ('0','1') for k in FIELDS[1:]):
                raise ScopeError('化合物重複、不存在或勾選值不是 0／1。')
            rows[cid]=r
    except (UnicodeError,csv.Error) as exc:
        raise ScopeError('CSV 編碼或格式錯誤。') from exc
    if set(rows)!=set(targets):
        raise ScopeError('須完整包含62個 TARGET 化合物。')
    if any(not any(r[k]=='1' for r in rows.values()) for k in FIELDS[1:]):
        raise ScopeError('各水質類別至少需一個出具項目。')
    for k in FIELDS[1:]:
        if rows['W785-038'][k]!=rows['W785-039'][k]:
            raise ScopeError('二甲苯兩個定量化合物須同步設定。')
    return rows

def encode(rows):
    f=io.StringIO(newline=''); w=csv.DictWriter(f,fieldnames=FIELDS,lineterminator='\r\n'); w.writeheader()
    w.writerows(rows[k] for k in sorted(rows))
    return f.getvalue().encode('utf-8-sig')

def changes(old,new):
    return [(cid,k,old[cid][k],new[cid][k]) for cid in sorted(old) for k in FIELDS[1:] if old[cid][k]!=new[cid][k]]

def archive(root):
    return Path(root)/'backups'/'w785_report_scope'

@contextmanager
def locked(root):
    folder=archive(root); folder.mkdir(parents=True,exist_ok=True)
    with (folder/'publish.lock').open('a+b') as f:
        if os.name=='nt':
            import msvcrt
            f.seek(0,2)
            if f.tell()==0: f.write(b'0'); f.flush()
            f.seek(0); msvcrt.locking(f.fileno(),msvcrt.LK_LOCK,1)
        else:
            import fcntl
            fcntl.flock(f.fileno(),fcntl.LOCK_EX)
        try: yield
        finally:
            f.seek(0)
            if os.name=='nt': msvcrt.locking(f.fileno(),msvcrt.LK_UNLCK,1)
            else: fcntl.flock(f.fileno(),fcntl.LOCK_UN)

def history(root, current):
    events=[]
    for p in sorted(archive(root).glob('*.json')):
        event=json.loads(p.read_text(encoding='utf-8'))
        old=event['before_csv'].encode('utf-8'); new=event['after_csv'].encode('utf-8')
        if sha(old)!=event['before_sha'] or sha(new)!=event['after_sha'] or (events and events[-1]['after_sha']!=event['before_sha']):
            raise ScopeError('出具範圍歷程不一致，請管理員檢查。')
        events.append(event)
    if events and events[-1]['after_sha']!=sha(current):
        raise ScopeError('正式 CSV 與發布歷程不一致，請管理員檢查。')
    return events

def load(root):
    with locked(root):
        raw=path(root).read_bytes(); targets=master(root); rows=parse(raw,targets); events=history(root,raw)
        return raw,targets,rows,events

def publish(root, candidate, expected, actor):
    if not actor: raise ScopeError('缺少操作者。')
    with locked(root):
        before=path(root).read_bytes(); targets=master(root); old=parse(before,targets); events=history(root,before)
        if sha(before)!=expected: raise ScopeError('正式設定已更新，請重新預覽。')
        new=parse(candidate,targets); candidate=encode(new)
        if not changes(old,new): return False
        stamp=datetime.utcnow().strftime('%Y%m%d_%H%M%S_%f')
        if events and stamp<=events[-1]['version']: raise ScopeError('系統時間異常。')
        event=dict(version=stamp,time_utc=datetime.utcnow().isoformat()+'Z',actor=actor,before_sha=sha(before),after_sha=sha(candidate),before_csv=before.decode('utf-8'),after_csv=candidate.decode('utf-8'),changes=changes(old,new))
        record=archive(root)/(stamp+'.json')
        write_atomic(record,json.dumps(event,ensure_ascii=False,indent=2).encode('utf-8'))
        try: write_atomic(path(root),candidate)
        except Exception:
            if path(root).read_bytes()==before: record.unlink()
            raise
        return True

def required_ids(root, category):
    if category not in CATEGORIES: raise ScopeError('未知水質類別。')
    raw,_,rows,_=load(root)
    return {k for k,r in rows.items() if r[CATEGORIES[category]]=='1'},sha(raw)
