"""Shared VOC/SVOC compound-map CSV import. No instrument calculations are changed here."""
import csv
import hashlib
import io
import os
import re
import tempfile
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

REQUIRED = {'METHOD_CODE','COMPOUND_ID','AGILENT_NAME','COMPOUND_ROLE',
            'IS_COMPOUND_ID','NIEA_ORDER','ACTIVE','REVIEW_STATUS',
            'CAL_START_STD','CAL_CONC_FACTOR'}
OPTIONAL_KNOWN = {'CHINESE_NAME','ENGLISH_NAME','CAS_NO','LIMS_EXAMNO','REMARK'}
ALLOWED_METHODS = {'W785','M711','W803','M703'}
MAX_BYTES = 512 * 1024
MAX_ROWS = 500

class CompoundMapError(ValueError):
    pass


def _parse(raw):
    if not raw or len(raw)>MAX_BYTES:
        raise CompoundMapError('CSV 為空白或超過 512 KB。')
    try:
        value=raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        raise CompoundMapError('CSV 必須為 UTF-8 編碼。')
    if '\x00' in value:
        raise CompoundMapError('CSV 含有非法字元。')
    reader=csv.DictReader(io.StringIO(value, newline=''))
    fields=reader.fieldnames or []
    if len(fields)!=len(set(fields)) or any(not f or f!=f.strip() for f in fields):
        raise CompoundMapError('CSV 欄位有重複、空白或前後空格。')
    missing=REQUIRED-set(fields)
    if missing:
        raise CompoundMapError('CSV 缺少欄位：'+', '.join(sorted(missing)))
    if len(fields)>60:
        raise CompoundMapError('CSV 欄位數過多。')
    rows=list(reader)
    if not 1<=len(rows)<=MAX_ROWS:
        raise CompoundMapError('CSV 化合物筆數須為 1～500。')
    if any(None in r or any(v is None for v in r.values()) for r in rows):
        raise CompoundMapError('CSV 欄位數與資料不一致。')
    return fields, rows


def validate(raw, method=None):
    fields, rows=_parse(raw)
    methods={str(r.get('METHOD_CODE') or '').strip().upper() for r in rows}
    if len(methods)!=1:
        raise CompoundMapError('一份 CSV 只能包含一種 METHOD_CODE。')
    m=next(iter(methods))
    if m not in ALLOWED_METHODS:
        raise CompoundMapError('目前僅接受 W785／M711／W803／M703；其他方法請先建立專屬驗證規則。')
    if method and m!=method:
        raise CompoundMapError('選取方法與 CSV METHOD_CODE 不一致。')
    ids=set(); names=set(); orders=set(); is_ids=set(); errors=[]
    for lineno,r in enumerate(rows,2):
        cid=str(r['COMPOUND_ID']).strip()
        name=str(r['AGILENT_NAME']).strip()
        role=str(r['COMPOUND_ROLE']).strip().upper()
        parent=str(r['IS_COMPOUND_ID']).strip()
        start=str(r['CAL_START_STD']).strip()
        factor=str(r['CAL_CONC_FACTOR']).strip()
        order=str(r['NIEA_ORDER']).strip()
        active=str(r['ACTIVE']).strip().upper()
        review=str(r['REVIEW_STATUS']).strip().upper()
        if not cid or len(cid)>80 or cid in ids: errors.append(f'第 {lineno} 列：COMPOUND_ID 空白、重複或過長')
        if not name or len(name)>200 or name.casefold() in names: errors.append(f'第 {lineno} 列：AGILENT_NAME 空白、重複或過長')
        if role not in {'IS','SS','TARGET'}:errors.append(f'第 {lineno} 列：COMPOUND_ROLE 無效')
        if active not in {'Y','N'}:errors.append(f'第 {lineno} 列：ACTIVE 只能是 Y／N')
        if review not in {'PENDING','APPROVED','REJECTED'}:errors.append(f'第 {lineno} 列：REVIEW_STATUS 無效')
        if not order.isascii() or not order.isdecimal() or int(order or 0)<1 or order in orders:
            errors.append(f'第 {lineno} 列：NIEA_ORDER 須為不重複正整數')
        if not start.isascii() or not start.isdecimal() or not 1<=int(start or 0)<=6:
            errors.append(f'第 {lineno} 列：CAL_START_STD 須為 1～6')
        try:
            mult=Decimal(factor)
            if not mult.is_finite() or mult<=0 or mult>100:raise InvalidOperation()
        except (InvalidOperation,ValueError):
            errors.append(f'第 {lineno} 列：CAL_CONC_FACTOR 須為有效正數（上限 100）')
        if role=='IS':
            if parent: errors.append(f'第 {lineno} 列：IS 不可再指定 IS_COMPOUND_ID')
            is_ids.add(cid)
        elif not parent:
            errors.append(f'第 {lineno} 列：{role} 必須指定 IS_COMPOUND_ID')
        if role in ('IS','SS') and start!='1':
            errors.append(f'第 {lineno} 列：IS／SS 預設須從 STD1 開始')
        if len(errors)>25:break
        ids.add(cid);names.add(name.casefold());orders.add(order)
    for lineno,r in enumerate(rows,2):
        if str(r.get('COMPOUND_ROLE') or '').strip().upper()!='IS' and str(r.get('IS_COMPOUND_ID') or '').strip() not in is_ids:
            errors.append(f'第 {lineno} 列：IS_COMPOUND_ID 找不到本方法的 IS 化合物')
        if len(errors)>25:break
    if m=='W785':
        # Existing W785 parser and calculation assume precisely one IS and 65 compounds.
        if len(rows)!=65 or sum(r['COMPOUND_ROLE'].strip().upper()=='IS' for r in rows)!=1 or sum(r['COMPOUND_ROLE'].strip().upper()=='SS' for r in rows)!=2:
            errors.append('W785 現階段須維持 65 項（1 IS、2 SS），不得直接改變檢量線物種清單')
        if any(r.get('CAL_START_STD') not in ('1','2') for r in rows if r.get('COMPOUND_ROLE')=='TARGET'):
            errors.append('W785 TARGET 目前只允許從 STD1 或 STD2 起算')
    if errors:
        raise CompoundMapError('；'.join(errors[:15]))
    return {'method':m,'fields':fields,'rows':rows,'count':len(rows),'sha256':hashlib.sha256(raw).hexdigest()}


def target_path(root,method):
    if method not in ALLOWED_METHODS:
        raise CompoundMapError('不支援的分析方法。')
    return Path(root)/'data'/('Phyon_'+method+'_Compound_Map.csv')


def diff(candidate,current_bytes):
    if not current_bytes:
        return {'added':[r['AGILENT_NAME'] for r in candidate['rows']], 'removed':[], 'modified':[], 'unchanged':[], 'before_sha':None}
    # Legacy W785 map lacks new standard columns; normalize new columns for comparison.
    _,old_rows=_parse_legacy(current_bytes)
    old={str(x.get('COMPOUND_ID') or '').strip():x for x in old_rows}
    new={str(x.get('COMPOUND_ID') or '').strip():x for x in candidate['rows']}
    added=[new[k]['AGILENT_NAME'] for k in sorted(new.keys()-old.keys())]
    removed=[old[k].get('AGILENT_NAME',k) for k in sorted(old.keys()-new.keys())]
    modified=[];unchanged=[]
    for k in sorted(new.keys()&old.keys()):
        a={f:str(new[k].get(f,'')).strip() for f in candidate['fields'] if f!='METHOD_CODE'}
        b={f:str(old[k].get(f,('1' if f in ('CAL_START_STD','CAL_CONC_FACTOR') else ''))).strip() for f in candidate['fields'] if f!='METHOD_CODE'}
        (modified if a!=b else unchanged).append(new[k]['AGILENT_NAME'])
    return {'added':added,'removed':removed,'modified':modified,'unchanged':unchanged,'before_sha':hashlib.sha256(current_bytes).hexdigest()}


def _parse_legacy(raw):
    try:v=raw.decode('utf-8-sig')
    except UnicodeDecodeError:raise CompoundMapError('現有設定 CSV 編碼無法辨識。')
    reader=csv.DictReader(io.StringIO(v,newline=''))
    if not reader.fieldnames or 'COMPOUND_ID' not in reader.fieldnames:
        raise CompoundMapError('現有設定 CSV 缺少 COMPOUND_ID。')
    return reader.fieldnames,list(reader)


def write_atomic(path, content):
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,temp=tempfile.mkstemp(prefix='.compound-map-',suffix='.tmp',dir=str(path.parent))
    try:
        with os.fdopen(fd,'wb') as f:
            f.write(content);f.flush();os.fsync(f.fileno())
        os.replace(temp,str(path))
    finally:
        if os.path.exists(temp):os.remove(temp)
