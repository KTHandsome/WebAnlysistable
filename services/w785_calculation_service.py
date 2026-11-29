"""W785 Stage 02B: reproducible, unapproved RF/RT/ICV calculations.

The source Agilent reports remain untouched.  Nominal levels come from the method
CSV, never from the Agilent instrument's calculated Amount column.  RT is ms.
"""
import csv
import hashlib
import json
import math
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from statistics import mean, stdev
from datetime import datetime
import uuid

from sqlalchemy import Column, DateTime, LargeBinary, MetaData, String, Table, select
from database import SessionLocal

class W785CalculationError(ValueError):
    pass

meta = MetaData()
calculation_table = Table(
    'PHYON_W785_CALC_SNAPSHOT', meta,
    Column('SNAPSHOT_ID', String(36), primary_key=True),
    Column('CALIBRATION_ID', String(36), nullable=False),
    Column('CREATED_AT', DateTime, nullable=False),
    Column('CREATED_BY', String(80), nullable=False),
    Column('INPUT_SHA256', String(64), nullable=False),
    Column('STATUS', String(32), nullable=False),
    Column('PAYLOAD', LargeBinary, nullable=False),
)

def ensure_calculation_schema():
    db = SessionLocal()
    try:
        calculation_table.create(bind=db.get_bind(), checkfirst=True)
    finally:
        db.close()

def _decimal(raw, label):
    try:
        val = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError, TypeError):
        raise W785CalculationError(label + ' 不是真實有效數值。')
    if not val.is_finite():
        raise W785CalculationError(label + ' 必須是有限數值。')
    return val

def _positive(raw, label):
    value = _decimal(raw, label)
    if value <= 0:
        raise W785CalculationError(label + ' 必須大於 0。')
    return value

def _key(value):
    return str(value or '').strip().casefold()

def load_method(path):
    with open(path, 'r', encoding='utf-8-sig', newline='') as handle:
        rows = [r for r in csv.DictReader(handle) if _key(r.get('METHOD_CODE')) == 'w785']
    if len(rows) != 1:
        raise W785CalculationError('方法設定必須恰有一筆 W785。')
    return rows[0]

def load_mapping(path):
    with open(path, 'r', encoding='utf-8-sig', newline='') as handle:
        rows = list(csv.DictReader(handle))
    mapping = {}
    for row in rows:
        name = _key(row.get('AGILENT_NAME'))
        if not name or name in mapping:
            raise W785CalculationError('W785 化合物名稱空白或重複。')
        mapping[name] = row
    return mapping

def _peaks(report):
    result = {}
    for peak in report.get('peaks') or []:
        key = _key(peak.get('compound'))
        if not key or key in result:
            raise W785CalculationError('Agilent 報表存在重複或空白化合物名稱。')
        rt = _positive(peak.get('rt_raw'), key + ' R.T.(ms)')
        area = _positive(peak.get('area'), key + ' Area')
        result[key] = {'rt_sec': rt / Decimal('1000'), 'area': area,
                       'quant_ion': peak.get('quant_ion')}
    return result

def _fixed_round(value, digits):
    """Scientific-value rounding before downstream computation (decimal HALF_UP)."""
    return Decimal(str(value)).quantize(Decimal('1').scaleb(-digits), rounding=ROUND_HALF_UP)

def _round_display(value, decimals):
    return format(value, '.' + str(decimals) + 'f') if value is not None else '—'

def calculate(payload, method, mapping, icv_nominal_ug_l=None):
    standards = payload.get('standards') or []
    levels = [_positive(n, 'CALIBRATION_VALUES') for n in str(method.get('CALIBRATION_VALUES') or '').split('|')]
    if len(levels) < 5 or len(set(levels)) != len(levels):
        raise W785CalculationError('方法設定至少須有 5 個不重複的有效標準濃度。')
    if str(method.get('CALIBRATION_COUNT') or '') != str(len(levels)) or len(standards) != len(levels):
        raise W785CalculationError('標準檔數量與方法設定點數不同，需重新核對。')
    actual = [_positive(r.get('nominal_level_ug_l'), 'STD 標準濃度') for r in standards]
    if len(set(actual)) != len(actual) or set(actual) != set(levels):
        raise W785CalculationError('Agilent STD 與方法濃度序列不同；不可使用舊方法設定進行試算。')
    is_name = _key(method.get('W785_IS_COMPOUND_NAME'))
    if not is_name or is_name not in mapping or _key(mapping[is_name].get('COMPOUND_ROLE')) != 'is':
        raise W785CalculationError('方法指定的內標未在化合物主檔定義為 IS。')
    sample_volume = _positive(method.get('W785_SAMPLE_VOLUME_ML'), '標準液體積 mL')
    is_mass_ng = _positive(method.get('W785_IS_STOCK_UG_ML'), 'IS 中間液 µg/mL') * _positive(method.get('W785_IS_ADD_UL'), 'IS 添加 µL')
    ss_mass_ng = _positive(method.get('W785_SS_STOCK_UG_ML'), 'SS 中間液 µg/mL') * _positive(method.get('W785_SS_ADD_UL'), 'SS 添加 µL')
    is_conc = is_mass_ng / sample_volume  # ng/mL == ug/L
    ss_conc = ss_mass_ng / sample_volume
    rsd_limit = float(_positive(method.get('W785_RF_RSD_MAX_PCT'), 'RF RSD 界限'))
    if _key(method.get('W785_RF_RSD_LIMIT_OPERATOR')) != 'lt':
        raise W785CalculationError('目前僅支援 RF RSD 嚴格小於界限（LT）。')
    icv_limit = float(_positive(method.get('W785_ICV_ERROR_MAX_PCT'), 'ICV 界限'))
    sd_factor = float(_positive(method.get('W785_RT_SD_MULTIPLIER'), 'R.T. SD 係數'))
    fixed_tolerance = float(_positive(method.get('W785_RT_FIXED_TOLERANCE_MIN'), 'R.T. 固定允差'))
    digits = int(method.get('W785_RT_DISPLAY_DECIMALS') or 2)
    if digits < 0 or digits > 6:
        raise W785CalculationError('R.T. 顯示位數必須介於 0～6。')
    sorted_reports = [r for _, r in sorted(zip(actual, standards), key=lambda z: z[0])]
    peak_sets = [_peaks(r) for r in sorted_reports]
    expected_names = set(peak_sets[0])
    if any(set(p) != expected_names for p in peak_sets):
        raise W785CalculationError('STD 化合物清單不一致。')
    if expected_names != set(mapping):
        raise W785CalculationError('STD 與化合物對照主檔不一致；請先確認增刪項目。')
    icv_peaks = _peaks(payload['icv_reference']) if payload.get('icv_reference') else None
    if icv_peaks is not None and set(icv_peaks) != expected_names:
        raise W785CalculationError('ICV 化合物清單與 STD 不一致。')
    icv_level = _positive(icv_nominal_ug_l, 'ICV 配製濃度 µg/L') if icv_nominal_ug_l not in (None, '') else None
    if icv_peaks is not None and icv_level is None:
        raise W785CalculationError('已有 ICV 報表，請輸入第二來源標準品的實際配製濃度。')
    if icv_peaks is None and icv_level is not None:
        raise W785CalculationError('未上傳 ICV 原始檔，不可設定 ICV 濃度。')
    detail = []
    is_mean = float(mean([float(p[is_name]['area']) for p in peak_sets]))
    for name in sorted(expected_names, key=lambda k: int(mapping[k].get('NIEA_ORDER') or 9999)):
        map_row = mapping[name]
        role = str(map_row.get('COMPOUND_ROLE') or '').strip().upper()
        if role not in ('IS', 'SS', 'TARGET'):
            raise W785CalculationError('未知化合物分類：' + name)
        parent_id = str(map_row.get('IS_COMPOUND_ID') or '').strip()
        if role != 'IS':
            parents = [k for k, v in mapping.items() if str(v.get('COMPOUND_ID') or '').strip() == parent_id and _key(v.get('COMPOUND_ROLE')) == 'is']
            if len(parents) != 1:
                raise W785CalculationError(name + ' 未建立唯一內標對應。')
            parent = parents[0]
        else:
            parent = None
        rts_sec = [float(p[name]['rt_sec']) for p in peak_sets]
        rt_avg_min = mean(rts_sec) / 60.0
        rt_sd_min = stdev(rts_sec) / 60.0
        range3 = [rt_avg_min - sd_factor * rt_sd_min, rt_avg_min + sd_factor * rt_sd_min]
        # Procedure: round calibration mean RT to 0.01 min FIRST, then +/-0.03 min.
        rt_mean_rounded = _fixed_round(rt_avg_min, 2)
        fixed_decimal = Decimal(str(fixed_tolerance))
        range_fixed = [float(rt_mean_rounded-fixed_decimal), float(rt_mean_rounded+fixed_decimal)]
        rfs, point_rows = [], []
        for nominal, p in zip(sorted(levels), peak_sets):
            area = p[name]['area']
            parent_area = p[parent]['area'] if parent else None
            cs = nominal if role == 'TARGET' else (ss_conc if role == 'SS' else is_conc)
            rf = float(_fixed_round((area / parent_area) * (is_conc / cs), 3)) if parent else None
            if rf is not None:
                rfs.append(rf)
            point_rows.append({'nominal_ug_l': float(nominal), 'rt_sec': float(p[name]['rt_sec']),
                'area': int(area), 'internal_standard_area': int(parent_area) if parent_area is not None else None,
                'rf': rf})
        rf_mean = float(_fixed_round(mean(rfs), 3)) if rfs else None
        rf_rsd = (100.0 * stdev(rfs) / mean(rfs)) if rfs and mean(rfs) > 0 else None
        rf_pass = rf_rsd is not None and rf_rsd < rsd_limit
        icv = None
        if icv_peaks is not None:
            icv_area = icv_peaks[name]['area']
            rt_min = float(_fixed_round(float(icv_peaks[name]['rt_sec']) / 60.0, 2))
            icv = {'rt_sec': float(icv_peaks[name]['rt_sec']),
                   'area': int(icv_area),
                   'internal_standard_area': int(icv_peaks[parent]['area']) if parent else None,
                   'rt_display_min': format(rt_min, '.2f'),
                   'rt_in_3sd': range3[0] <= rt_min <= range3[1],
                   'rt_in_fixed': range_fixed[0] <= rt_min <= range_fixed[1]}
            if role != 'IS' and rf_mean is not None:
                icv_rf = float(_fixed_round((icv_area / icv_peaks[parent]['area']) * (is_conc / (icv_level if role == 'TARGET' else ss_conc)), 3))
                err = (icv_rf / rf_mean - 1.0) * 100.0
                # Quantified ICV concentration (mg/L) from the rounded mean RF.
                # As/Ais = RFmean * Cs/Cis; do NOT round concentration before the % comparison.
                calculated_ug_l = (float(icv_area) / float(icv_peaks[parent]['area'])) * float(is_conc) / rf_mean
                icv.update({'rf': icv_rf, 'relative_error_pct': err,
                            'calculated_concentration_mg_l': calculated_ug_l / 1000.0,
                            'concentration_relative_error_pct': (calculated_ug_l / float(icv_level) - 1.0) * 100.0 if role == 'TARGET' else None,
                            'pass': abs(err) <= icv_limit})
            elif role == 'IS':
                ratio = 100.0 * float(icv_area) / is_mean
                icv.update({'area_vs_cal_mean_pct': ratio,
                            'area_in_50_150': float(method['W785_IS_AREA_CAL_MIN_PCT']) <= ratio <= float(method['W785_IS_AREA_CAL_MAX_PCT'])})
        detail.append({'compound_id': map_row.get('COMPOUND_ID'), 'compound': map_row.get('AGILENT_NAME'),
                       'chinese_name': map_row.get('CHINESE_NAME') or '', 'role': role,
                       'mapping_status': map_row.get('REVIEW_STATUS') or '',
                       'internal_standard': mapping[parent]['AGILENT_NAME'] if parent else '',
                       'points': point_rows, 'rf_mean': rf_mean, 'rf_rsd_pct': rf_rsd,
                       'rf_pass': rf_pass if parent else None,
                       'rt_mean_sec': mean(rts_sec), 'rt_sd_sec': stdev(rts_sec),
                       'rt_mean_min': float(rt_mean_rounded), 'rt_mean_min_unrounded': rt_avg_min, 'rt_3sd_min': range3, 'rt_fixed_min': range_fixed,
                       'rt_display_min': _round_display(float(rt_mean_rounded), 2),
                       'rt_3sd_display': [_round_display(v, digits) for v in range3],
                       'rt_fixed_display': [_round_display(v, 2) for v in range_fixed],
                       'icv': icv})
    review_pending = [x['compound'] for x in detail if _key(x['mapping_status']) != 'approved']
    failures = [x['compound'] for x in detail if x['rf_pass'] is False or (x['icv'] and x['icv'].get('pass') is False)]
    return {'format_version': 2, 'status': 'CALCULATED_UNAPPROVED', 'approval_enabled': False,
            'notice': '試算結果，不代表核定或准予出具正式結果；化合物及內標對應仍待核定。',
            'method_snapshot': dict(method), 'mapping_snapshot': [dict(v) for v in mapping.values()],
            'icv_nominal_ug_l': float(icv_level) if icv_level is not None else None,
            'is_mass_ng': float(is_mass_ng), 'ss_mass_ng': float(ss_mass_ng),
            'is_concentration_ug_l': float(is_conc), 'ss_concentration_ug_l': float(ss_conc),
            'scientific_rounding': {'rf_digits': 3, 'rf_mean_digits': 3, 'rt_mean_digits': 2, 'rt_sample_digits': 2, 'rounding': 'ROUND_HALF_UP', 'rt_tolerance_min': 0.03}, 'rt_source_unit': 'ms', 'rt_stored_unit': 'sec', 'rt_display_unit': 'min',
            'standards_sha256': [r.get('sha256') for r in sorted_reports],
            'icv_sha256': (payload.get('icv_reference') or {}).get('sha256'),
            'results': detail, 'mapping_review_pending_count': len(review_pending),
            'rf_or_icv_failure_count': len(failures)}

def _stable_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)

def save_snapshot(calibration_id, calculated, actor):
    if not actor or len(str(actor)) > 80 or calculated.get('approval_enabled') is not False:
        raise W785CalculationError('未授權的試算快照。')
    payload = _stable_json(calculated).encode('utf-8')
    digest = hashlib.sha256(payload).hexdigest()
    db = SessionLocal()
    try:
        with db.begin():
            exists = db.execute(select(calculation_table.c.SNAPSHOT_ID).where(
                calculation_table.c.CALIBRATION_ID == calibration_id,
                calculation_table.c.INPUT_SHA256 == digest,
                calculation_table.c.STATUS == 'CALCULATED_UNAPPROVED')).first()
            if exists:
                return exists[0], False
            identifier = str(uuid.uuid4())
            db.execute(calculation_table.insert().values(SNAPSHOT_ID=identifier,
                CALIBRATION_ID=calibration_id, CREATED_AT=datetime.utcnow(),
                CREATED_BY=str(actor), INPUT_SHA256=digest,
                STATUS='CALCULATED_UNAPPROVED', PAYLOAD=payload))
        return identifier, True
    finally:
        db.close()

def list_snapshots(calibration_id):
    db = SessionLocal()
    try:
        rows = db.execute(select(calculation_table).where(
            calculation_table.c.CALIBRATION_ID == calibration_id,
            calculation_table.c.STATUS == 'CALCULATED_UNAPPROVED').order_by(calculation_table.c.CREATED_AT.desc())).mappings().all()
        return [{**{k.lower(): v for k,v in row.items() if k != 'PAYLOAD'},
                 'result': json.loads(bytes(row['PAYLOAD']).decode('utf-8'))} for row in rows]
    finally:
        db.close()
