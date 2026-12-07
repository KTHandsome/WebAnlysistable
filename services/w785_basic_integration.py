"""Stage03A: W785 basic-info instrument binding, testing-only until method approved."""
import csv
import os
from flask import current_app, session


def preview_enabled():
    from database import DATABASE_TYPE
    db_type = str(DATABASE_TYPE).strip().lower()
    if db_type == "firebird":
        return os.environ.get("PHYON_W785_ENABLE") == "1"
    return (os.environ.get("PHYON_ENABLE_DEV_LOGIN") == "1"
            and db_type == "sqlite")


def method_setting():
    path = os.path.join(current_app.root_path, "data", "Phyon_Method_Settings.csv")
    with open(path, encoding="utf-8-sig", newline="") as handle:
        matches = [r for r in csv.DictReader(handle)
                   if str(r.get("METHOD_CODE") or "").strip().upper() == "W785"]
    if len(matches) != 1:
        raise ValueError("W785 方法設定必須只有一筆。")
    method = matches[0]
    if (str(method.get("IMPORT_TYPE") or "").strip().upper() != "AGILENT_GCMS_XLS"
            or str(method.get("ANALYSIS_MODE") or "").strip().upper() != "MULTI_ANALYTE"
            or str(method.get("DATA_ENTRY_MODE") or "").strip().upper() != "IMPORT"):
        raise ValueError("W785 方法設定的分析模式或匯入格式不正確。")
    if not preview_enabled() and str(method.get("ACTIVE") or "").strip().upper() != "Y":
        raise ValueError("W785 尚未開放正式使用。")
    return method


def selected_context():
    """Never accept instrument or model from URL/body for authorization."""
    from flask import abort
    if not preview_enabled():
        abort(403, description="W785 入口尚未開放。")
    form = session.get("basic_info_form") or {}
    if str(form.get("method_code") or "").strip().upper() != "W785":
        abort(403, description="請先於分析基本資料選擇 W785。")
    try:
        method_setting()
    except (OSError, ValueError):
        abort(409, description="W785 方法設定尚未完成。")
    root = current_app.root_path
    relation_path = os.path.join(root, "data", "Phyon_Method_Instrument.csv")
    instrument_path = os.path.join(root, "data", "Phyon_Instrument_Settings.csv")
    try:
        with open(relation_path, encoding="utf-8-sig", newline="") as fh:
            allowed = {str(r.get("LABPARTID") or "").strip().upper()
                       for r in csv.DictReader(fh)
                       if str(r.get("METHOD_CODE") or "").strip().upper() == "W785"}
        with open(instrument_path, encoding="utf-8-sig", newline="") as fh:
            instruments = [r for r in csv.DictReader(fh)
                           if str(r.get("LABPARTID") or "").strip().upper() in allowed]
    except OSError:
        abort(409, description="W785 方法與儀器對照檔不存在。")
    selected = str(form.get("instrument_id") or "").strip()
    matches = [r for r in instruments if str(r.get("LABPARTID") or "").strip().upper() == selected.upper()]
    if len(matches) != 1:
        abort(403, description="基本資料尚未選擇有效的 W785 儀器。")
    instrument = matches[0]
    model = str(instrument.get("MODAL") or "").strip()
    if not model:
        abort(409, description="儀器型號未設定。")
    return {"instrument_id": str(instrument["LABPARTID"]).strip(), "instrument_model": model}


def assert_same_instrument(record, context):
    if str(record.get("instrument_id") or "").strip().upper() != context["instrument_id"].upper():
        from flask import abort
        abort(403, description="檢量線不屬於基本資料選定的儀器。")
    if str(record.get("instrument_model") or "").strip().casefold() != context["instrument_model"].casefold():
        from flask import abort
        abort(409, description="檢量線所記錄的儀器型號與目前設備主檔不符。")
