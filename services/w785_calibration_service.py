"""W785 Stage 01: immutable Agilent text report capture and database-backed calibrations.

No calibration regression, QA/QC approval or LIMS writes are performed here.
Python 3.8 / SQLAlchemy 2.0 compatible. Works with the application's SessionLocal bind.
"""
import hashlib
import base64
import json
import re
import uuid
from datetime import datetime, timedelta
from sqlalchemy import Column, DateTime, LargeBinary, MetaData, String, Table, select, and_
from database import SessionLocal

metadata = MetaData()
calibration_table = Table(
    "PHYON_W785_CALIBRATION", metadata,
    Column("CALIBRATION_ID", String(36), primary_key=True),
    Column("METHOD_CODE", String(16), nullable=False),
    Column("INSTRUMENT_MODEL", String(80), nullable=False),
    Column("INSTRUMENT_ID", String(80), nullable=False),
    Column("CALIBRATED_AT", DateTime, nullable=False),
    Column("CREATED_AT", DateTime, nullable=False),
    Column("CREATED_BY", String(80), nullable=False),
    Column("STATUS", String(24), nullable=False),
    Column("DATA_SHA256", String(64), nullable=False),
    Column("PAYLOAD", LargeBinary, nullable=False),
)

mode_table = Table(
    'PHYON_W785_CALIBRATION_MODE_KEY', metadata,
    Column('INSTRUMENT_ID', String(80), primary_key=True),
    Column('CALIBRATION_DATE', String(10), primary_key=True),
    Column('ACQUISITION_MODE', String(4), primary_key=True),
    Column('CALIBRATION_ID', String(36), nullable=False),
)

ALLOWED_MODES = ('SCAN', 'SIM')


def ensure_mode_schema():
    """Explicit SQLite-only migration. Never invoke during web requests."""
    db = SessionLocal()
    try:
        if db.get_bind().dialect.name != 'sqlite':
            raise W785Error('模式唯一性表目前僅支援開發 SQLite，禁止在 Firebird 執行。')
        mode_table.create(bind=db.get_bind(), checkfirst=True)
    finally:
        db.close()


def acquisition_mode(record):
    """Legacy records remain UNKNOWN; never guess their instrument acquisition mode."""
    value = str((record.get('payload') or {}).get('acquisition_mode') or '').strip().upper()
    return value if value in ALLOWED_MODES else 'UNKNOWN'


class W785Error(ValueError):
    pass


def ensure_schema():
    """Explicit migration step; never create production tables during GET/POST."""
    db = SessionLocal()
    try:
        calibration_table.create(bind=db.get_bind(), checkfirst=True)
    finally:
        db.close()


def decode_file(blob, filename):
    if not isinstance(blob, bytes) or not blob or len(blob) > 1024 * 1024:
        raise W785Error(filename + "：檔案不得為空白，且不可超過 1 MB。")
    for encoding in ("utf-8-sig", "cp950", "utf-16"):
        try:
            text = blob.decode(encoding)
            if "Sample Report" in text and "Peak No." in text:
                return text
        except UnicodeError:
            continue
    raise W785Error(filename + "：不是支援的 Agilent Sample Report 文字格式。")


def parse_agilent_report(blob, filename, preserve_bytes=False):
    text = decode_file(blob, filename)
    info = {}
    for line in text.splitlines():
        match = re.match(r"^\s*(Sample ID|operator|Instrument|Acquire Time|Data File|Calibration|Inj\. Sample):\s*;(.*)$", line, re.I)
        if match:
            info[match.group(1).lower()] = match.group(2).strip()
    needed = ("sample id", "acquire time", "data file", "calibration")
    if any(not info.get(k) for k in needed):
        raise W785Error(filename + "：缺少必要報表表頭。")
    if info["calibration"].upper() != "ISTD":
        raise W785Error(filename + "：僅支援 ISTD 格式。")
    peaks = []
    for line in text.splitlines():
        if not re.match(r"^\s*\d+\s*;", line):
            continue
        parts = [part.strip() for part in line.split(";")]
        if len(parts) != 8:
            raise W785Error(filename + "：Peak 明細欄位數不正確。")
        try:
            peak_no = int(parts[0])
            ion = int(parts[4])
            area = int(parts[5])
            amount = float(parts[6])
        except ValueError:
            raise W785Error(filename + "：Peak 數值格式不正確。")
        if peak_no < 1 or ion <= 0 or area < 0 or not (0 <= amount < 1e12):
            raise W785Error(filename + "：Peak 數值超出合理範圍。")
        if parts[7].lower() not in ("ug/l", "µg/l", "μg/l"):
            raise W785Error(filename + "：僅接受 µg/L 單位。")
        peaks.append({"peak_no": peak_no, "compound": parts[1], "rt_raw": parts[2],
                      "result_type": parts[3], "quant_ion": ion, "area": area,
                      "amount_ug_l": amount, "unit": parts[7]})
    if not peaks or len(peaks) > 500 or len(peaks) != len({p['peak_no'] for p in peaks}):
        raise W785Error(filename + "：Peak 明細不存在、重複或過多。")
    if len(peaks) != len({(p['compound'].casefold(), p['quant_ion']) for p in peaks}):
        raise W785Error(filename + "：化合物／定量離子組合重複。")
    report = {"filename": filename, "sha256": hashlib.sha256(blob).hexdigest(),
              "header": info, "peaks": peaks, "raw_text": text}
    if preserve_bytes:
        report["raw_bytes_b64"] = base64.b64encode(blob).decode("ascii")
    return report


def prepare_calibration(uploaded_standards, uploaded_icv):
    if len(uploaded_standards) < 2 or len(uploaded_standards) > 12:
        raise W785Error("請提供 2～12 個不同濃度標準檔；本次範例為 STD1～STD6 六點。")
    reports, levels = [], set()
    seen_hash = set()
    for filename, blob in uploaded_standards:
        report = parse_agilent_report(blob, filename, preserve_bytes=True)
        if report['sha256'] in seen_hash:
            raise W785Error("標準檔重複：" + filename)
        seen_hash.add(report['sha256'])
        sample_id = report['header']['sample id']
        match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(?:ppb|ug/l|µg/l|μg/l)\s*", sample_id, re.I)
        if match is None:
            raise W785Error(filename + "：Sample ID『" + sample_id + "』無法識別標準濃度。")
        nominal = float(match.group(1))
        if nominal <= 0 or nominal in levels:
            raise W785Error(filename + "：標準濃度不可為 0 或重複。")
        levels.add(nominal)
        report['nominal_level_ug_l'] = nominal
        reports.append(report)
    reports.sort(key=lambda r: r['nominal_level_ug_l'])
    expected = {(p['compound'].casefold(), p['quant_ion']) for p in reports[0]['peaks']}
    for r in reports[1:]:
        if {(p['compound'].casefold(), p['quant_ion']) for p in r['peaks']} != expected:
            raise W785Error(r['filename'] + "：化合物／定量離子清單與其他標準不一致。")
    icv = None
    if uploaded_icv:
        filename, blob = uploaded_icv
        icv = parse_agilent_report(blob, filename, preserve_bytes=True)
        if {(p['compound'].casefold(), p['quant_ion']) for p in icv['peaks']} != expected:
            raise W785Error(filename + "：ICV 化合物／定量離子清單與標準不一致。")
        if icv['sha256'] in seen_hash:
            raise W785Error("ICV 與標準檔重複。")
    payload = {"format_version": 1, "method": "W785", "standards": reports,
               "icv_reference": icv, "compound_count": len(expected),
               "calculation_status": "RAW_CAPTURE_ONLY",
               "notice": "尚未實作正式內標準品相對感應因子、檢量線模型及方法核定流程"}
    return payload


def _safe_name(value, label):
    value = str(value or '').strip()
    if not value or len(value) > 80 or any(ord(c) < 32 for c in value):
        raise W785Error(label + "不可空白、過長或含控制字元。")
    return value


MONTHS = {name: index for index, name in enumerate(
    ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'), 1)}


def _agilent_datetime(value):
    """Parse English Agilent month labels independent of Windows system locale."""
    match = re.fullmatch(r'\s*(\d{1,2})\s+([A-Za-z]{3})\s+(\d{4})\s+(\d{1,2}):(\d{2})\s*(am|pm)\s*',
                         str(value), re.I)
    if not match:
        raise W785Error('標準檔分析時間格式無法辨識。')
    day, month, year, hour, minute, meridiem = match.groups()
    month_number = MONTHS.get(month.title())
    hour = int(hour)
    if not month_number or not 1 <= hour <= 12:
        raise W785Error('標準檔分析時間格式無法辨識。')
    return datetime(int(year), month_number, int(day), (hour % 12) + (12 if meridiem.lower() == 'pm' else 0), int(minute))


def save_calibration(payload, instrument_model, instrument_id, actor, mode):
    instrument_model = _safe_name(instrument_model, "儀器型號")
    instrument_id = _safe_name(instrument_id, "儀器編號")
    actor = _safe_name(actor, "操作者")
    mode = str(mode or '').strip().upper()
    if mode not in ALLOWED_MODES:
        raise W785Error('請選擇 SCAN 或 SIM 模式。')
    if not payload.get('icv_reference'):
        raise W785Error('ICV 第二來源標準檔為必填，不能建立不完整檢量線。')
    payload = dict(payload, acquisition_mode=mode)
    calibrated_at = _agilent_datetime(payload['standards'][0]['header']['acquire time'])
    hash_text = '|'.join(r['sha256'] for r in payload['standards'])
    hash_text += '|' + (payload['icv_reference']['sha256'] if payload['icv_reference'] else '')
    digest = hashlib.sha256(hash_text.encode('ascii')).hexdigest()
    calibration_id = str(uuid.uuid4())
    db = SessionLocal()
    try:
        from services.w785_transaction import database_kind
        database_kind(db.get_bind())
        with db.begin():
            # An explicit schema migration is mandatory. No silent database writes.
            from services.w785_transaction import missing_tables
            if missing_tables(db, mode_table):
                raise W785Error('尚未初始化 W785 SCAN/SIM 唯一性資料表，請先執行遷移。')
            # Reject legacy same-day rows with unknown modes until manually resolved.
            all_existing = db.execute(select(calibration_table).where(and_(
                calibration_table.c.METHOD_CODE == 'W785',
                calibration_table.c.INSTRUMENT_ID == instrument_id,
                calibration_table.c.CALIBRATED_AT >= datetime.combine(calibrated_at.date(), datetime.min.time()),
                calibration_table.c.CALIBRATED_AT < datetime.combine(
                    calibrated_at.date() + timedelta(days=1),
                    datetime.min.time())))).mappings().all()
            for row in all_existing:
                previous = json.loads(bytes(row['PAYLOAD']).decode('utf-8'))
                old_mode = str(previous.get('acquisition_mode') or '').strip().upper()
                if old_mode not in ALLOWED_MODES:
                    raise W785Error('同日仍有未標記 SCAN/SIM 的舊檢量線；請先查核或清理測試資料。')
                if old_mode == mode:
                    raise W785Error('同日同儀器已存在 ' + mode + ' 檢量線，不可重複建立。')
            # SHA-256 identifies the source data, but mode is part of calibration identity.
            # Do not reject a DIFFERENT mode solely because the trial uploads are identical.
            # Preserve the original raw-data SHA-256 for audit; never falsify its digest.
            same_source_rows = db.execute(select(
                calibration_table.c.CALIBRATION_ID, calibration_table.c.PAYLOAD).where(and_(
                    calibration_table.c.METHOD_CODE == 'W785',
                    calibration_table.c.INSTRUMENT_ID == instrument_id,
                    calibration_table.c.DATA_SHA256 == digest))).all()
            for previous_id, previous_payload in same_source_rows:
                previous_data = json.loads(bytes(previous_payload).decode('utf-8'))
                previous_mode = str(previous_data.get('acquisition_mode') or '').strip().upper()
                if previous_mode not in ALLOWED_MODES:
                    raise W785Error('相同原始檔已有未標記 SCAN/SIM 的舊檢量線，請先查核來源。')
                if previous_mode == mode:
                    raise W785Error('同一模式的這組檢量線已匯入該儀器，編號：' + previous_id)
            # Database PRIMARY KEY guarantees race-safe mode uniqueness in both databases.
            try:
                db.execute(mode_table.insert().values(INSTRUMENT_ID=instrument_id,
                    CALIBRATION_DATE=calibrated_at.date().isoformat(),
                    ACQUISITION_MODE=mode, CALIBRATION_ID=calibration_id))
            except Exception as exc:
                from sqlalchemy.exc import IntegrityError
                if isinstance(exc, IntegrityError):
                    raise W785Error('同日同儀器的 ' + mode + ' 檢量線已存在，請勿重複建立。') from exc
                raise
            db.execute(calibration_table.insert().values(
                CALIBRATION_ID=calibration_id, METHOD_CODE='W785',
                INSTRUMENT_MODEL=instrument_model, INSTRUMENT_ID=instrument_id,
                CALIBRATED_AT=calibrated_at, CREATED_AT=datetime.utcnow(),
                CREATED_BY=actor, STATUS='IMPORTED_UNVERIFIED', DATA_SHA256=digest,
                PAYLOAD=json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')))
    finally:
        db.close()
    return calibration_id


def list_calibrations(instrument_model=None, instrument_id=None):
    db = SessionLocal()
    try:
        statement = select(calibration_table).where(calibration_table.c.METHOD_CODE == 'W785')
        if instrument_model:
            statement = statement.where(calibration_table.c.INSTRUMENT_MODEL == instrument_model)
        if instrument_id:
            statement = statement.where(calibration_table.c.INSTRUMENT_ID == instrument_id)
        statement = statement.order_by(calibration_table.c.CALIBRATED_AT.desc())
        records = db.execute(statement).mappings().all()
        result = []
        for row in records:
            item = {k.lower(): v for k, v in row.items() if k != 'PAYLOAD'}
            item['acquisition_mode'] = acquisition_mode({'payload': json.loads(bytes(row['PAYLOAD']).decode('utf-8'))})
            result.append(item)
        return result
    finally:
        db.close()


def get_calibration(calibration_id, db=None):
    own_db = db is None
    db = SessionLocal() if own_db else db
    try:
        row = db.execute(select(calibration_table).where(calibration_table.c.CALIBRATION_ID == calibration_id)).mappings().first()
        if not row:
            raise W785Error("找不到指定檢量線。")
        metadata_row = {k.lower(): v for k, v in row.items() if k != 'PAYLOAD'}
        metadata_row['payload'] = json.loads(bytes(row['PAYLOAD']).decode('utf-8'))
        metadata_row['acquisition_mode'] = acquisition_mode(metadata_row)
        return metadata_row
    finally:
        if own_db: db.close()
