"""W785 Stage04: traceable Agilent multi-file sample batch capture (no result release).

Capture all original peak rows per file and bind each file to exactly one dilution
factor.  A batch can contain repeated underlying sample IDs at different factors.
No LIMS matching, analyte-specific selection, or quantitative QA/QC occurs here.
"""
import json
import math
import re
import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import Column, DateTime, ForeignKey, LargeBinary, MetaData, String, Table, UniqueConstraint, select
from database import SessionLocal
from services.w785_calibration_service import W785Error, parse_agilent_report
from services.w785_sequence_service import parse_acquire_time, build_sequence

metadata = MetaData()
batch_table = Table(
    'PHYON_W785_SAMPLE_BATCH', metadata,
    Column('BATCH_ID', String(36), primary_key=True),
    Column('METHOD_CODE', String(16), nullable=False),
    Column('INSTRUMENT_ID', String(80), nullable=False),
    Column('INSTRUMENT_MODEL', String(80), nullable=False),
    Column('CALIBRATION_ID', String(36), nullable=False),
    Column('BATCH_LABEL', String(100), nullable=False),
    Column('CREATED_BY', String(80), nullable=False),
    Column('CREATED_AT', DateTime, nullable=False),
    Column('STATUS', String(28), nullable=False),
)
file_table = Table(
    'PHYON_W785_SAMPLE_FILE', metadata,
    Column('FILE_ID', String(36), primary_key=True),
    Column('BATCH_ID', String(36), nullable=False),
    Column('INSTRUMENT_ID', String(80), nullable=False),
    Column('FILENAME', String(255), nullable=False),
    Column('SOURCE_SAMPLE_ID', String(150), nullable=False),
    Column('BASE_SAMPLE_ID', String(150), nullable=False),
    Column('ROLE', String(20), nullable=False),
    Column('DILUTION_FACTOR', String(40), nullable=False),
    Column('SOURCE_FACTOR', String(40), nullable=True),
    Column('FACTOR_SOURCE', String(24), nullable=False),
    Column('SHA256', String(64), nullable=False),
    Column('ACQUIRE_TIME', String(80), nullable=False),
    Column('PEAK_COUNT', String(10), nullable=False),
    Column('RAW_FILE', LargeBinary, nullable=False),
    Column('PAYLOAD', LargeBinary, nullable=False),
    UniqueConstraint('BATCH_ID', 'SHA256', name='UQ_W785_BATCH_SHA'),
)

class W785SampleError(W785Error):
    pass


def ensure_schema():
    """Explicit schema initialization, never implicitly invoked during a request."""
    db = SessionLocal()
    try:
        bind = db.get_bind()
        batch_table.create(bind=bind, checkfirst=True)
        file_table.create(bind=bind, checkfirst=True)
    finally:
        db.close()


def parse_sample_identity(raw):
    """Extract role and *factor from actual Agilent Sample ID (not uploaded filename)."""
    raw = str(raw or '').strip()
    if not raw or len(raw) > 150:
        raise W785SampleError('Agilent Sample ID 不可空白或過長。')
    up = raw.upper()
    from services.w785_bfb_coverage_service import is_bfb_name
    if is_bfb_name(raw):
        return {'source_sample_id': raw, 'base_sample_id': up, 'role': 'BFB', 'source_factor': None}
    # Exact instrument check labels are NOT normal field samples.
    for role in ('CCV', 'CCC', 'ICV', 'QC', 'BK', 'CCBK', 'ICBK'):
        if re.fullmatch(role + r'[0-9]*', up):
            return {'source_sample_id': raw, 'base_sample_id': up, 'role': role,
                    'source_factor': None}
    suffix = re.search(r'(MSD|DUP|MS)$', raw, re.IGNORECASE)
    role = suffix.group(1).upper() if suffix else 'SAMPLE'
    core = raw[:-len(suffix.group(1))] if suffix else raw
    match = re.fullmatch(r'(.+?)\*([0-9]+(?:\.[0-9]+)?)', core)
    if match:
        parent, factor = match.groups()
        if not parent.strip():
            raise W785SampleError('樣品原始編號不正確。')
        factor = normalize_factor(factor)
    else:
        parent, factor = core, None
    parent = parent.strip()
    if not parent or len(parent) > 150:
        raise W785SampleError('樣品原始編號不正確。')
    return {'source_sample_id': raw, 'base_sample_id': parent.upper(),
            'role': role, 'source_factor': factor}


def normalize_factor(raw):
    try:
        d = Decimal(str(raw).strip())
    except (InvalidOperation, TypeError):
        raise W785SampleError('稀釋倍數必須是有效數字。')
    if not d.is_finite() or d < 1 or d > 1000000:
        raise W785SampleError('稀釋倍數須介於 1～1,000,000。')
    return format(d.normalize(), 'f')


def inspect_uploads(uploaded):
    """Inputs [(filename, bytes)], returning parsed previews; no database writes."""
    if not 1 <= len(uploaded) <= 100:
        raise W785SampleError('每次請選擇 1～100 份 Agilent 報表。')
    previews, sha_set = [], set()
    for name, blob in uploaded:
        if not name or len(name) > 255 or not name.lower().endswith(('.xls', '.txt')):
            raise W785SampleError('僅接受 Agilent .XLS 或 .TXT 報表。')
        report = parse_agilent_report(blob, name)
        try:
            parse_acquire_time(report['header']['acquire time'])
        except ValueError as exc:
            raise W785SampleError(name + '：' + str(exc)) from exc
        sha = report['sha256']
        if sha in sha_set:
            raise W785SampleError('同一次上傳含有重複原始檔：' + name)
        sha_set.add(sha)
        for peak in report['peaks']:
            try:
                rt = float(peak['rt_raw'])
            except (ValueError, TypeError):
                raise W785SampleError(name + '：滯留時間不是有效毫秒數值。')
            if not math.isfinite(rt) or rt < 0:
                raise W785SampleError(name + '：滯留時間不可為負數或非有限值。')
        identity = parse_sample_identity(report['header']['sample id'])
        # Full source peaks are retained even when analyte list differs from calibration.
        previews.append({'filename': name, 'blob': blob, 'report': report,
                         'identity': identity, 'suggested_factor': identity['source_factor'] or '1'})
    return previews


def build_record(preview, user_factor):
    factor = normalize_factor(user_factor)
    identity = preview['identity']
    source_factor = identity['source_factor']
    if identity['role'] == 'BFB' and factor != '1':
        raise W785SampleError('獨立 BFB 不適用稀釋倍數，請設定為 1。')
    return {'filename': preview['filename'], 'source_sample_id': identity['source_sample_id'],
            'base_sample_id': identity['base_sample_id'], 'role': identity['role'],
            'dilution_factor': factor, 'source_factor': source_factor,
            'factor_source': 'MANUAL_OVERRIDE' if source_factor and factor != source_factor else
                             ('SAMPLE_ID' if source_factor else 'OPERATOR_INPUT'),
            'report': preview['report'], 'blob': preview['blob']}


def save_batch(previews, factors, instrument, calibration, actor, label):
    if len(previews) != len(factors):
        raise W785SampleError('匯入檔數與倍數設定數量不同。')
    if not actor:
        raise W785SampleError('未取得操作者識別。')
    if (str(calibration.get('instrument_id') or '').upper() != str(instrument['instrument_id']).upper()
            or str(calibration.get('instrument_model') or '').casefold() != str(instrument['instrument_model']).casefold()):
        raise W785SampleError('檢量線與分析基本資料所選儀器不一致。')
    label = str(label or '').strip() or 'W785 樣品批次'
    if len(label) > 100 or any(ord(c) < 32 for c in label):
        raise W785SampleError('批次名稱格式不正確。')
    rows = [build_record(p, f) for p, f in zip(previews, factors)]
    batch_id = str(uuid.uuid4())
    db = SessionLocal()
    try:
        with db.begin():
            from services.w785_transaction import lock_write
            lock_write(db, calibration_id=calibration['calibration_id'])
            db.execute(batch_table.insert().values(
                BATCH_ID=batch_id, METHOD_CODE='W785',
                INSTRUMENT_ID=instrument['instrument_id'],
                INSTRUMENT_MODEL=instrument['instrument_model'],
                CALIBRATION_ID=calibration['calibration_id'], BATCH_LABEL=label,
                CREATED_BY=str(actor), CREATED_AT=datetime.utcnow(),
                STATUS='RAW_CAPTURE_UNVERIFIED'))
            for row in rows:
                report = row['report']
                db.execute(file_table.insert().values(
                    FILE_ID=str(uuid.uuid4()), BATCH_ID=batch_id,
                    INSTRUMENT_ID=instrument['instrument_id'],
                    FILENAME=row['filename'], SOURCE_SAMPLE_ID=row['source_sample_id'],
                    BASE_SAMPLE_ID=row['base_sample_id'], ROLE=row['role'],
                    DILUTION_FACTOR=row['dilution_factor'], SOURCE_FACTOR=row['source_factor'],
                    FACTOR_SOURCE=row['factor_source'], SHA256=report['sha256'],
                    ACQUIRE_TIME=report['header']['acquire time'], PEAK_COUNT=str(len(report['peaks'])),
                    RAW_FILE=row['blob'],
                    PAYLOAD=json.dumps(report, ensure_ascii=False, separators=(',', ':')).encode('utf-8')))
    finally:
        db.close()
    return batch_id


def list_batches(instrument_id, actor):
    db = SessionLocal()
    try:
        rows = db.execute(select(batch_table).where(
            batch_table.c.INSTRUMENT_ID == instrument_id,
            batch_table.c.CREATED_BY == str(actor),
            batch_table.c.STATUS != 'DELETED').order_by(batch_table.c.CREATED_AT.desc())).mappings().all()
        items = [{k.lower(): v for k, v in row.items()} for row in rows]
        # Select metadata only; never load raw blobs for the history table.
        for item in items:
            cols = [file_table.c[k] for k in ('FILE_ID','FILENAME','SOURCE_SAMPLE_ID','BASE_SAMPLE_ID','ROLE','ACQUIRE_TIME')]
            records = db.execute(select(*cols).where(file_table.c.BATCH_ID == item['batch_id'])).mappings().all()
            seq = build_sequence([{k.lower(): v for k,v in f.items()} for f in records])
            item.update(sequence_date=seq['date'], sequence_start=seq['start'], sequence_end=seq['end'],
                        sequence_count=len(seq['groups']), sample_count=seq['sample_count'],
                        sequence_invalid=seq['invalid_count'])
        return items
    finally:
        db.close()


def get_batch(batch_id, instrument_id, actor, db=None):
    own_db = db is None
    db = SessionLocal() if own_db else db
    try:
        row = db.execute(select(batch_table).where(
            batch_table.c.BATCH_ID == batch_id,
            batch_table.c.INSTRUMENT_ID == instrument_id,
            batch_table.c.CREATED_BY == str(actor),
            batch_table.c.STATUS != 'DELETED')).mappings().first()
        if row is None:
            raise W785SampleError('找不到此儀器與目前使用者的樣品批次。')
        files = db.execute(select(file_table).where(file_table.c.BATCH_ID == batch_id)
                           .order_by(file_table.c.ACQUIRE_TIME, file_table.c.FILENAME)).mappings().all()
        output = {k.lower(): v for k, v in row.items()}
        output['files'] = []
        for f in files:
            item = {k.lower(): v for k, v in f.items() if k not in ('PAYLOAD', 'RAW_FILE')}
            report = json.loads(bytes(f['PAYLOAD']).decode('utf-8'))
            item['peaks'] = [{
                'compound': p['compound'], 'rt_raw': p['rt_raw'],
                'rt_sec': (float(p['rt_raw']) / 1000.0) if float(p['rt_raw']) > 0 else None,
                'area': p['area'], 'quant_ion': p['quant_ion']
            } for p in report['peaks']]
            output['files'].append(item)
        # Preserve original file ordering for calculation snapshot compatibility.
        # The independent sequence and raw-data browser use parsed acquisition time.
        output['sequence'] = build_sequence(output['files'])
        groups = {}
        for item in output['sequence']['raw_files']:
            groups.setdefault(item['base_sample_id'], []).append(item)
        output['groups'] = [{'base_sample_id': k, 'files': v} for k, v in groups.items()]
        return output
    finally:
        if own_db: db.close()
