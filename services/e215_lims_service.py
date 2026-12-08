"""Export selected Coliform or E. coli results from the E215 formal snapshot."""
import re
from exports.lims_export_model import LimsAnalysisRow, LimsQcRow, LimsExportData
from exports.lims_excel_exporter import build_lims_excel
from exports.w434_lims_mapper import _build_batch_no


def build_coliform_lims(record, state, template_path):
    exam = str(record.exam_no or "").strip()
    supported = {prefix + code for prefix in ("D-", "W-", "G-") for code in ("E21501", "E21502")}
    if exam not in supported:
        raise ValueError("不支援此 E215 檢測項目的 LIMS 匯出。")
    target = "E. coli" if exam.endswith("E21502") else "Coliform"
    from services.e215_validation_service import validate_batches
    validate_batches(state["e215_batches"], include_ecoli=target == "E. coli")
    analysis_date = str(record.analysis_start_date or "").strip()
    data = LimsExportData()
    seen = set()
    sids = state["data"]["samples"]
    from services.bio_batch_service import batch_groups
    groups = batch_groups(state["data"], require_nonempty=True)
    if len(groups) != len(state["e215_batches"]):
        raise ValueError("正式紀錄批次數不符。")
    lookup = {row["sid"]: row["number"] for row in state["lookup"]["rows"]}
    offset = 0
    for index, batch in enumerate(state["e215_batches"], 1):
        source_batch = state["data"]["batches"][index-1]
        if len(batch["rows"]) != len(groups[index-1])+1:
            raise ValueError("正式紀錄批次樣品數不符。")
        if "batch_id" in source_batch and (batch.get("batch_id") != source_batch["batch_id"] or batch.get("sample_ids") != groups[index-1]):
            raise ValueError("正式紀錄批次歸屬不符。")
        batch_no = _build_batch_no(analysis_date, exam, index)
        # validate_batches has already validated the selected target's blank.
        # The numeric zero is an import convention, not a change to the report.
        blank = batch["rows"][0]
        lines = blank.get("lines") or []
        if len(lines)!=1 or str(lines[0].get("factor"))!="1" or lines[0].get("selected") is not True:
            raise ValueError("批次{}：實驗室空白倍數無效。".format(index))
        outputs = [out for out in lines[0].get("outputs", []) if out.get("analyte")==target]
        if len(outputs)!=1 or str(outputs[0].get("report", "")).strip()!="<1":
            raise ValueError("批次{}：實驗室空白未通過驗證，不能匯出 LIMS。".format(index))
        offset_count = 2 if target == "E. coli" else 0
        tray = blank.get("tray")
        counts = lines[0].get("counts") or []
        relevant = counts[offset_count:offset_count+(2 if tray=="97" else 1)]
        if (tray not in {"51", "97"} or len(relevant)!=(2 if tray=="97" else 1)
                or any(not re.fullmatch(r"0+", str(value)) for value in relevant)):
            raise ValueError("批次{}：實驗室空白陽性孔數非0或資料不完整，不能匯出 LIMS。".format(index))
        data.qc_rows.append(LimsQcRow(analysis_date=analysis_date,
            analyst=record.analyst_employee_id or "", exam_no=exam, instrument_id="",
            blank_result=0, batch_no=batch_no, remark="實驗室空白：<1 MPN/100 mL"))
        for row in batch["rows"][1:]:  # formal snapshot starts each batch with its lab blank
            if offset >= len(sids):
                raise ValueError("正式紀錄樣品明細不完整。")
            sample = lookup[sids[offset]].strip()
            offset += 1
            if sample != row["sample_id"] or sample.upper() in seen or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", sample):
                raise ValueError("樣品編號不符、格式無效或重複。")
            seen.add(sample.upper())
            selected = [line for line in row["lines"] if line["selected"]]
            if len(selected) != 1:
                raise ValueError("每筆樣品須有一個選定的報告倍數。")
            values = [out["report"] for out in selected[0]["outputs"] if out["analyte"] == target]
            if len(values) != 1 or not re.fullmatch(r"[<>]?[0-9]+(?:\.[0-9]+)?(?:E\+[0-9]+)?", values[0]):
                raise ValueError("選定的 {} 報告值無效。".format(target))
            data.analysis_rows.append(LimsAnalysisRow(sample_id=sample, exam_no=exam,
                result=values[0], batch_no=batch_no))
    if not data.analysis_rows or offset != len(sids):
        raise ValueError("正式紀錄樣品明細不完整。")
    return build_lims_excel(template_path, data,
        analyst_id=record.analyst_employee_id or "", analyst_name=record.analyst_name or "",
        analysis_method=record.method_name or "", analysis_date=analysis_date)
