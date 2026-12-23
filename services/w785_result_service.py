"""W785 Stage05A: non-releasable per-file quantitative trial and quality flags.

Only measured peaks and immutable Stage02B calculation snapshots are used.  Never
selects an analyte-specific dilution, approves a calibration, or writes to LIMS.
"""
import csv
import hashlib
import json
import math
from decimal import Decimal, ROUND_HALF_UP
import uuid
from datetime import datetime
from sqlalchemy import Column, DateTime, LargeBinary, MetaData, String, Table, select
from database import SessionLocal
from services.w785_calculation_service import calculation_table, W785CalculationError
from services.w785_sample_service import get_batch, W785SampleError
from services.w785_mdl_lookup import build_control_lookup

meta = MetaData()
result_table = Table('PHYON_W785_SAMPLE_CALC_SNAPSHOT', meta,
    Column('RESULT_ID', String(36), primary_key=True),
    Column('BATCH_ID', String(36), nullable=False),
    Column('CALIBRATION_SNAPSHOT_ID', String(36), nullable=False),
    Column('INPUT_SHA256', String(64), nullable=False),
    Column('CREATED_BY', String(80), nullable=False),
    Column('CREATED_AT', DateTime, nullable=False),
    Column('STATUS', String(32), nullable=False),
    Column('PAYLOAD', LargeBinary, nullable=False))

class W785ResultError(ValueError):
    pass

def ensure_schema():
    db = SessionLocal()
    try:
        result_table.create(bind=db.get_bind(), checkfirst=True)
    finally:
        db.close()

def _finite_positive(value, label):
    try:
        n = float(value)
    except (TypeError, ValueError):
        raise W785ResultError(label + ' 不是數字。')
    if not math.isfinite(n) or n <= 0:
        raise W785ResultError(label + ' 須為正有限數字。')
    return n

def _rt_three(value):
    return float(Decimal(str(value)).quantize(Decimal('0.001'), rounding=ROUND_HALF_UP))

def _key(value):
    return str(value or '').strip().casefold()

def _control_key(value):
    # Identical normalization to services.w785_mdl_lookup._norm.
    # Do not alter calibration / peak-key semantics.
    return ''.join(str(value or '').strip().casefold().split())

def _snapshot(calibration_id, snapshot_id, db=None):
    own_db = db is None
    db = SessionLocal() if own_db else db
    try:
        row = db.execute(select(calculation_table).where(
            calculation_table.c.CALIBRATION_ID == calibration_id,
            calculation_table.c.SNAPSHOT_ID == snapshot_id)).mappings().first()
        if row is None or row['STATUS'] not in ('CALCULATED_UNAPPROVED', 'APPROVED'):
            raise W785ResultError('找不到此檢量線的有效試算版本。')
        raw=bytes(row['PAYLOAD'])
        if hashlib.sha256(raw).hexdigest()!=row['INPUT_SHA256']:
            raise W785ResultError('檢量線快照雜湊不符。')
        snapshot=json.loads(raw.decode('utf-8'))
        snapshot['_source_snapshot_sha256']=row['INPUT_SHA256']
        snapshot['_source_review_status']=row['STATUS']
        if row['STATUS']=='APPROVED':
            from services.w785_calibration_review_service import read_scope_in_session
            snapshot['_source_approval_scope']=read_scope_in_session(db,calibration_id,snapshot_id,row['INPUT_SHA256'],snapshot)
        return snapshot
    finally:
        if own_db: db.close()

def list_calibration_snapshots(calibration_id):
    db = SessionLocal()
    try:
        rows = db.execute(select(calculation_table.c.SNAPSHOT_ID, calculation_table.c.CREATED_AT, calculation_table.c.STATUS).where(
            calculation_table.c.CALIBRATION_ID == calibration_id,
            calculation_table.c.STATUS.in_(['CALCULATED_UNAPPROVED', 'APPROVED'])).order_by(
            calculation_table.c.CREATED_AT.desc())).all()
        return [{'id': row[0], 'created_at': row[1], 'status': row[2]} for row in rows]
    finally:
        db.close()

def _method_float(method, name):
    return _finite_positive(method.get(name), name)

def calculate_batch(batch, snapshot, snapshot_id, control_csv=None, compound_csv=None, ctrl_year=None, category=None):
    if snapshot.get('status') != 'CALCULATED_UNAPPROVED' or snapshot.get('approval_enabled') is not False:
        raise W785ResultError('檢量線試算快照狀態不符合要求。')
    details = snapshot.get('results') or []
    if not details:
        raise W785ResultError('檢量線未含化合物計算結果。')
    method = snapshot.get('method_snapshot') or {}
    is_name = _key(method.get('W785_IS_COMPOUND_NAME'))
    if not is_name:
        raise W785ResultError('缺少內標準品名稱。')
    is_conc = _finite_positive(snapshot.get('is_concentration_ug_l'), '內標濃度')
    ss_conc = _finite_positive(snapshot.get('ss_concentration_ug_l'), '擬似標準品濃度')
    ismin = _method_float(method, 'W785_IS_AREA_CAL_MIN_PCT')
    ismax = _method_float(method, 'W785_IS_AREA_CAL_MAX_PCT')
    ssmin = _method_float(method, 'W785_SS_RECOVERY_MIN_PCT')
    ssmax = _method_float(method, 'W785_SS_RECOVERY_MAX_PCT')
    ccv_error_limit = _finite_positive(method.get('W785_CCV_ERROR_MAX_PCT'), 'CCV 相對誤差上限')
    if not (ismin <= ismax and ssmin <= ssmax):
        raise W785ResultError('方法管制上下限設定錯誤。')
    by_compound = {}
    for d in details:
        k = _key(d.get('compound'))
        if not k or k in by_compound:
            raise W785ResultError('檢量線快照化合物名稱重複或空白。')
        by_compound[k] = d
    is_detail = by_compound.get(is_name)
    if not is_detail or is_detail.get('role') != 'IS':
        raise W785ResultError('無法辨認檢量線內標準品。')
    is_cal_areas = [_finite_positive(p['area'], '檢量線內標 Area') for p in is_detail['points']]
    is_cal_mean = sum(is_cal_areas)/len(is_cal_areas)
    control_lookup = {}
    if control_csv and compound_csv and ctrl_year and category:
        try:
            control_lookup = build_control_lookup(control_csv, compound_csv, ctrl_year, category)
        except (OSError, ValueError, csv.Error) as exc:
            raise W785ResultError('年度管制或化合物對照檔讀取失敗：' + str(exc))
    blank_multiplier = _finite_positive(method.get('W785_BK_MDL_MULTIPLIER') or '2', 'BK MDL 倍率')
    outputs = []
    missing_overall = set()
    files = batch.get('files') or []
    # RF/conc single-point checks do not imply that a valid pre/post/12h bracket exists.
    # Compare CCV area only when earlier or equal to the sample acquisition time;
    # Stage04 capture time is an unnormalized string, so CCV ordering remains
    # deliberately unassessed instead of lexicographic time comparisons.
    from services.w785_bfb_coverage_service import legacy_bfb
    if any(legacy_bfb(f) for f in files):
        raise W785ResultError('舊版批次含未正確分類的 BFB；原始紀錄保留，請另建批次重新匯入。')
    for f in files:
        if f['role'] == 'BFB':
            factor = _finite_positive(f['dilution_factor'], 'BFB 稀釋倍數')
            if factor != 1:
                raise W785ResultError('獨立 BFB 倍數須為 1。')
            outputs.append(dict(file_id=f['file_id'], filename=f['filename'],
                source_sample_id=f['source_sample_id'], base_sample_id=f['base_sample_id'],
                role='BFB', factor=factor, peak_count=len(f['peaks']),
                is_area=None, is_area_cal_percent=None, is_area_cal_pass=None,
                is_area_ccv_percent=None, is_area_ccv_pass=None,
                is_ccv_note='獨立 BFB 不適用一般定量及內標判定。',
                check_error_limit_pct=None, blank_mdl_status=None, results=[]))
            continue
        peaks = {}
        for p in f['peaks']:
            k = _key(p['compound'])
            if not k or k in peaks:
                raise W785ResultError('樣品檔含重複或空白化合物：' + f['filename'])
            peaks[k] = p
        factor = _finite_positive(f['dilution_factor'], '稀釋倍數')
        raw_is = peaks.get(is_name)
        is_area = float(raw_is['area']) if raw_is else None
        is_ratio = (100 * is_area / is_cal_mean) if is_area is not None else None
        is_pass = ismin <= is_ratio <= ismax if is_ratio is not None else None
        rows=[]
        quality_role = str(f.get('role') or '').strip().upper()
        for key, d in by_compound.items():
            link = control_lookup.get(_control_key(key))
            role = str(d.get('role') or '').upper()
            p=peaks.get(key)
            if p is None:
                missing_overall.add(d['compound'])
                rows.append(dict(compound=d['compound'], role=role, status='MISSING', concentration_ug_l=None,
                                 original_solution_ug_l=None, rt_status='NOT_EVALUATED', ss_recovery_pct=None,
                                 examno=link['examno'] if link else None,
                                 linked_chinese_name=link['chinese_name'] if link else None))
                continue
            area=float(p['area'])
            rt_sec=float(p['rt_sec']) if p['rt_sec'] is not None else None
            if not math.isfinite(area) or area < 0 or (rt_sec is not None and (not math.isfinite(rt_sec) or rt_sec < 0)):
                raise W785ResultError(f['filename']+' 的 Area 或 RT 不合法。')
            # Agilent nondetects routinely have Area=0 and RT=0; Stage04 maps RT=0 to None.
            rt_min=_rt_three(rt_sec/60.0) if rt_sec is not None else None
            r3=d.get('rt_3sd_min') or []
            rf=d.get('rt_fixed_min') or []
            r3ok=(rt_min is not None and len(r3)==2 and float(r3[0]) <= rt_min <= float(r3[1]))
            fixedok=(rt_min is not None and len(rf)==2 and float(rf[0]) <= rt_min <= float(rf[1]))
            rt_ok = bool(fixedok)  # Stage05G5: +/-0.03 min is the sole RT acceptance criterion
            parent = _key(d.get('internal_standard')) if role != 'IS' else None
            parent_area = float(peaks[parent]['area']) if parent and peaks.get(parent) else None
            mean_rf=d.get('rf_mean')
            solution=None
            concentration=None
            ss_recovery=None
            status='NOT_EVALUATED'
            if area == 0:
                status='NON_DETECT'
            elif role != 'IS' and parent_area is not None and parent_area > 0 and mean_rf is not None and float(mean_rf)>0:
                solution=(area / parent_area) * is_conc / float(mean_rf)
                if role=='TARGET':
                    concentration=solution * factor
                    status='TRIAL_ONLY' if rt_ok else 'RT_OUT_OF_RANGE'
                elif role=='SS':
                    ss_recovery=100.0*solution/ss_conc
                    status='SS_PASS' if ssmin <= ss_recovery <= ssmax and rt_ok else 'SS_FAIL'
            elif role=='IS':
                status='IS_PASS' if is_pass and rt_ok else 'IS_FAIL'
            elif area != 0:
                status='MISSING_IS_OR_RF'
            # Stage05G8: per-compound QDL equals the lowest VALID calibration level
            # from this immutable instrument-specific calibration snapshot.
            # Never multiply QDL by the sample dilution factor for the solution-level
            # classification.  A missing calibration point must not be guessed.
            calibration_qdl_ug_l = None
            if role == 'TARGET':
                qdl_candidates = []
                for cal_point in d.get('points') or []:
                    try:
                        nominal = float(cal_point.get('nominal_ug_l'))
                        standard_area = float(cal_point.get('area'))
                        point_rf = float(cal_point.get('rf'))
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if (math.isfinite(nominal) and nominal > 0 and
                            math.isfinite(standard_area) and standard_area > 0 and
                            math.isfinite(point_rf) and point_rf > 0):
                        qdl_candidates.append(nominal)
                if qdl_candidates:
                    calibration_qdl_ug_l = min(qdl_candidates)
            # Plain SAMPLE only: compare un-diluted solution against annual MDL and
            # calibration's first valid standard point QDL (not the annual QDL field).
            # Keep analytical failure (e.g. RT out of range) higher priority.
            concentration_class = None
            if role == 'TARGET' and quality_role == 'SAMPLE' and solution is not None:
                if link is not None:
                    mdl_value = link.get('mdl_ug_l')
                    qdl_value = calibration_qdl_ug_l
                    if mdl_value is not None and solution < mdl_value:
                        concentration_class = 'BELOW_MDL'
                        status = 'SAMPLE_BELOW_MDL'
                    elif qdl_value is not None and mdl_value is not None and qdl_value >= mdl_value and solution < qdl_value:
                        concentration_class = 'BELOW_QDL'
                        status = 'SAMPLE_BELOW_QDL'
                    elif mdl_value is not None and qdl_value is not None and qdl_value >= mdl_value:
                        concentration_class = 'ABOVE_QDL'
                        status = 'SAMPLE_ABOVE_QDL'
                    else:
                        concentration_class = 'LIMIT_PENDING'
                        status = 'SAMPLE_LIMIT_PENDING'
            # Stage05G7: classification uses instrument solution, never the dilution-adjusted sample.
            # RT errors remain priority in the visible status; limit_class stays independent.
            if role == 'TARGET' and quality_role == 'SAMPLE' and not rt_ok and area != 0:
                status = 'RT_OUT_OF_RANGE'
            check_relative_error = None
            check_nominal = None
            check_pass = None
            check_type = None
            if role == 'TARGET' and quality_role in ('CCV', 'CCC'):
                check_type = quality_role
                check_nominal = (_finite_positive(method.get('CCV_SPIKE_CONC'), 'CCV_SPIKE_CONC') *
                                 _finite_positive(d.get('concentration_multiplier'), d['compound']+' 濃度係數'))
                if solution is not None:
                    check_relative_error = 100.0 * (solution - check_nominal) / check_nominal
                    check_pass = abs(check_relative_error) <= ccv_error_limit
                    status = 'CCV_POINT_PASS' if check_pass and rt_ok else 'CCV_POINT_FAIL'
                elif area == 0:
                    status = 'CCV_POINT_FAIL'
                    check_pass = False
                else:
                    status = 'CCV_PENDING'
            elif role == 'TARGET' and quality_role in ('BK', 'ICBK', 'CCBK'):
                check_type = 'BLANK'
                # MDL must be backed by an approved per-analyte mapping; avoid
                # assuming universal MDL or treating a displayed trial as passed.
                mdlinfo = control_lookup.get(_control_key(key))
                if mdlinfo is not None and mdlinfo['mdl_ug_l'] is None:
                    mdlinfo = None
                if mdlinfo is not None:
                    limit = mdlinfo['mdl_ug_l'] * blank_multiplier
                    # An Area=0 nondetect is not an analytically proven zero.
                    # If a valid quantified concentration exists, compare it
                    # strictly against the blank criterion (no sample dilution).
                    if solution is not None:
                        check_nominal = limit
                        check_pass = solution < limit
                        status = 'BK_PASS' if check_pass else 'BK_FAIL'
                    else:
                        # A zero-area Agilent entry reports no integrated peak, not a
                        # quantified concentration of 0 ug/L.  Indicate a
                        # provisional blank-screen result while preserving
                        # check_pass=None and formal approval disabled.
                        status = 'BK_NONDETECT_PROVISIONAL' if area == 0 else 'BK_MDL_PENDING'
                else:
                    status = 'BK_MDL_PENDING'
            mdl_info = control_lookup.get(_control_key(key)) if role == 'TARGET' and quality_role in ('BK', 'ICBK', 'CCBK') else None
            rows.append(dict(compound=d['compound'], chinese_name=d.get('chinese_name') or '', role=role,
                area=area, rt_sec=rt_sec, rt_min=rt_min, rt_3sd_pass=r3ok, rt_fixed_pass=fixedok,
                rt_status=('NOT_DETECTED' if area == 0 else ('PASS' if rt_ok else 'FAIL')), internal_standard=d.get('internal_standard') or '',
                original_solution_ug_l=solution, concentration_ug_l=concentration,
                ss_recovery_pct=ss_recovery, status=status, calibration_rf_pass=d.get('rf_pass'),
                check_type=check_type, check_nominal_ug_l=check_nominal,
                check_error_pct=check_relative_error, check_pass=check_pass,
                mdl_ug_l=link.get('mdl_ug_l') if link else None,
                qdl_ug_l=calibration_qdl_ug_l if role == 'TARGET' else None,
                qdl_source='CALIBRATION_FIRST_LEVEL' if calibration_qdl_ug_l is not None else None,
                concentration_class=concentration_class,
                limit_basis='UNDILUTED_SOLUTION' if role == 'TARGET' and quality_role == 'SAMPLE' else None,
                blank_limit_ug_l=mdl_info['mdl_ug_l'] * blank_multiplier if mdl_info and mdl_info['mdl_ug_l'] is not None else None,
                mdl_examno=mdl_info['examno'] if mdl_info else None,
                examno=link['examno'] if link else None,
                linked_chinese_name=link['chinese_name'] if link else None,
                control_year=link['year'] if link else None,
                control_category=link['category'] if link else None,
                mdl_source_value=link['mdl_source_value'] if link else None,
                mdl_source_unit=link['mdl_source_unit'] if link else None,
                mdl_source=link['source'] if link else None))
        outputs.append(dict(file_id=f['file_id'], filename=f['filename'], source_sample_id=f['source_sample_id'],
            base_sample_id=f['base_sample_id'], role=f['role'], factor=factor, peak_count=len(peaks),
            is_area=is_area, is_area_cal_percent=is_ratio, is_area_cal_pass=is_pass,
            is_area_ccv_percent=None, is_area_ccv_pass=None,
            is_ccv_note='尚未完成最近有效 CCV 的時間配對；目前只顯示檢量線平均內標面積比較。',
            check_error_limit_pct=ccv_error_limit if quality_role in ('CCV','CCC') else None,
            blank_mdl_status='依年度管制逐項判定；未取得有效 MDL 的化合物仍待核對' if quality_role in ('BK','ICBK','CCBK') else None,
            results=rows))
    from services.w785_sequence_service import build_sequence, calculation_membership
    membership = calculation_membership(build_sequence(files))
    if not membership['groups']:
        raise W785ResultError('分析序列無法建立，請先核對原始分析時間。')
    return dict(format_version=3, qaqc_point_rule_version='06B.4B', rt_sample_digits=3, sequence_membership=membership, status='SAMPLE_CALCULATED_UNAPPROVED', approval_enabled=False,
        batch_id=batch['batch_id'], calibration_id=batch['calibration_id'],
        calibration_snapshot_id=snapshot_id, calibration_snapshot_status=snapshot.get('_source_review_status', snapshot['status']),
        calibration_snapshot_sha256=snapshot.get('_source_snapshot_sha256'),
        instrument_id=batch['instrument_id'], created_at=datetime.utcnow().isoformat(),
        control_context={'year':str(ctrl_year or ''),'category':str(category or ''),
            'control_file':str(control_csv or '' ).rsplit('/',1)[-1].rsplit('\\',1)[-1]},
        notice='CCV／CCC 單點依方法誤差及化合物濃度係數查核；BK 依年度管制 MDL 有效對照逐項試判。檢量線、CCV 時間涵蓋與其他品管仍未核定。',
        files=outputs, unmatched_compounds=sorted(missing_overall))

def _semantic_bytes(result):
    doc = dict(result)
    doc.pop('created_at', None)
    return json.dumps(doc, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':'), allow_nan=False).encode('utf-8')


def _semantic_hash(result):
    return hashlib.sha256(_semantic_bytes(result)).hexdigest()


def save_result(batch_id, calibration_snapshot_id, result, actor):
    if (not actor or result.get('approval_enabled') is not False
            or result.get('batch_id') != batch_id
            or result.get('calibration_snapshot_id') != calibration_snapshot_id):
        raise W785ResultError('試算結果狀態或歸屬不正確。')
    payload = json.dumps(result, ensure_ascii=False, sort_keys=True,
                         separators=(',', ':'), allow_nan=False).encode('utf-8')
    digest = _semantic_hash(result)
    ident = str(uuid.uuid4())
    db = SessionLocal()
    try:
        with db.begin():
            from services.w785_transaction import lock_write
            lock_write(db, calibration_id=result.get('calibration_id'), batch_id=batch_id, actor=actor)
            row = db.execute(select(calculation_table).where(calculation_table.c.SNAPSHOT_ID==calibration_snapshot_id,calculation_table.c.CALIBRATION_ID==result.get('calibration_id'))).mappings().first()
            if not row or row['STATUS'] not in ('CALCULATED_UNAPPROVED','APPROVED') or row['STATUS']!=result.get('calibration_snapshot_status') or row['INPUT_SHA256']!=result.get('calibration_snapshot_sha256') or hashlib.sha256(bytes(row['PAYLOAD'])).hexdigest()!=row['INPUT_SHA256']:
                raise W785ResultError('檢量線版本已變更，請重新試算。')
            # Compare semantic data; historical Stage05A/E stored timestamped hashes.
            # This also prevents new duplicates of older versions where all scientific
            # output is identical except the creation timestamp.
            rows = db.execute(select(result_table).where(
                result_table.c.BATCH_ID == batch_id,
                result_table.c.CALIBRATION_SNAPSHOT_ID == calibration_snapshot_id,
                result_table.c.CREATED_BY == str(actor)).order_by(
                result_table.c.CREATED_AT.desc())).mappings().all()
            for row in rows:
                old = json.loads(bytes(row['PAYLOAD']).decode('utf-8'))
                if _semantic_hash(old) == digest:
                    return str(row['RESULT_ID']), False
                # Legacy rows lack the new binding hash. Existing sample references
                # already prevent changes to the stable calibration snapshot.
                if 'calibration_snapshot_sha256' not in old:
                    comparable = dict(result)
                    comparable.pop('calibration_snapshot_sha256', None)
                    if _semantic_hash(old) == _semantic_hash(comparable):
                        return str(row['RESULT_ID']), False
            db.execute(result_table.insert().values(
                RESULT_ID=ident, BATCH_ID=batch_id,
                CALIBRATION_SNAPSHOT_ID=calibration_snapshot_id,
                INPUT_SHA256=digest, CREATED_BY=actor,
                CREATED_AT=datetime.utcnow(), STATUS='SAMPLE_CALCULATED_UNAPPROVED',
                PAYLOAD=payload))
    finally:
        db.close()
    return ident, True


def list_results(batch_id, actor, db=None):
    own_db = db is None
    db = SessionLocal() if own_db else db
    try:
        rows = db.execute(select(result_table).where(
            result_table.c.BATCH_ID == batch_id,
            result_table.c.CREATED_BY == actor).order_by(
            result_table.c.CREATED_AT.desc())).mappings().all()
        seen = set()
        outputs = []
        for row in rows:
            result = json.loads(bytes(row['PAYLOAD']).decode('utf-8'))
            fingerprint = (str(row['CALIBRATION_SNAPSHOT_ID']), _semantic_hash(result))
            if fingerprint in seen:
                continue  # Old duplicates remain in DB for audit; only show one.
            seen.add(fingerprint)
            outputs.append({**{k.lower(): v for k, v in row.items() if k != 'PAYLOAD'},
                            'result': result})
        return outputs
    finally:
        if own_db: db.close()
