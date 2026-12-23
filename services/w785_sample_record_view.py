"""Read-only presentation of saved sample results; no scientific recalculation."""
import hashlib
import json
import math
from decimal import Decimal, ROUND_HALF_UP
from sqlalchemy import select
from database import SessionLocal
from services.w785_calculation_service import calculation_table
from services.w785_result_service import _semantic_hash


def decorate_history(history, batch, db=None):
    result = history['result']
    if _semantic_hash(result) != history['input_sha256']:
        raise ValueError('樣品快照雜湊不符或為舊版，請核對。')
    if result.get('batch_id') != batch['batch_id'] or result.get('calibration_id') != batch['calibration_id']:
        raise ValueError('樣品快照歸屬不符。')
    own_db = db is None
    db = SessionLocal() if own_db else db
    try:
        row = db.execute(select(calculation_table).where(
            calculation_table.c.CALIBRATION_ID == batch['calibration_id'],
            calculation_table.c.SNAPSHOT_ID == result.get('calibration_snapshot_id'))).mappings().first()
        if not row: raise ValueError('找不到原檢量線快照。')
        raw = bytes(row['PAYLOAD'])
        if hashlib.sha256(raw).hexdigest() != row['INPUT_SHA256'] or row['INPUT_SHA256'] != result.get('calibration_snapshot_sha256'):
            raise ValueError('檢量線快照雜湊不符。')
        cal = json.loads(raw.decode('utf-8'))
    finally:
        if own_db: db.close()
    mapping = {d['compound'].casefold(): d for d in cal['results']}
    # Display-only limits from the same immutable calibration used for the sample.
    # Do not substitute current CSV settings or re-evaluate saved IS status.
    is_limits = None
    try:
        method = cal['method_snapshot']
        is_source = mapping[str(method['W785_IS_COMPOUND_NAME']).strip().casefold()]
        areas = [float(p['area']) for p in is_source['points']]
        lo = float(method['W785_IS_AREA_CAL_MIN_PCT'])
        hi = float(method['W785_IS_AREA_CAL_MAX_PCT'])
        if (is_source['role'] == 'IS' and areas and
                all(math.isfinite(v) and v > 0 for v in areas) and
                math.isfinite(lo) and math.isfinite(hi) and 0 < lo <= hi):
            mean = sum(areas) / len(areas)
            is_limits = dict(mean=mean, min_pct=lo, max_pct=hi,
                             low=mean*lo/100, high=mean*hi/100)
    except (KeyError, TypeError, ValueError, OverflowError, ZeroDivisionError):
        pass
    rawfiles = {str(f['file_id']): f for f in batch['files']}
    for f in result['files']:
        rawfile = rawfiles.get(str(f['file_id']))
        if not rawfile: raise ValueError('原始量測歸屬不符。')
        f['record_date'] = rawfile.get('acquire_time')
        f['record_is_conc'] = cal.get('is_concentration_ug_l')
        f['record_is_limits'] = is_limits
        for d in f['results']:
            source = mapping.get(d['compound'].casefold())
            if not source or source['role'] != d['role']: raise ValueError('化合物快照對照不符。')
            d['record_rf'] = source.get('rf_mean') if d['role'] != 'IS' else None
            d['record_name'] = ('Fluorobenzene (IS)' if d['role']=='IS' else (d.get('chinese_name') or source.get('chinese_name') or d.get('linked_chinese_name') or d['compound']))
            d['record_rt'] = str((Decimal(str(d['rt_sec'])) / Decimal(60)).quantize(Decimal('0.001'), rounding=ROUND_HALF_UP)) if d.get('rt_sec') is not None else '—'
        f['results'].sort(key=lambda d: d['role'] != 'IS')
