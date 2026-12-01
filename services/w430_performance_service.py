"""Read-only W430 PFM evaluation against the ACTIVE release."""
import math
from services.basic_info_validation_service import parse_basic_info_date


def w430_pfm_display_name(sample_id):
    # Display the original measurement label; never swap the two distinct checks.
    return sample_id


def apply_w430_performance(analysis, preview, form, lookup):
    results = []
    for row in preview["rows"]:
        if row["role"] not in {"MAX_ABS", "CELL_CHECK", "PFM"}:
            continue
        item = {"sample_id": row["sample_id"], "analysis_datetime": row["measured_at"],
                "display_sample_id": w430_pfm_display_name(row["sample_id"]),
                "signal": row["absorbance"], "signal_field": "ABSORBANCE",
                "control": {}, "status": "UNDETERMINED", "message": ""}
        results.append(item)
        try:
            if row["role"] == "PFM":
                # Compatibility with previously imported generic PFM previews.
                if str(row["sample_id"]).strip().upper() == "PFM":
                    monitor_item = "MAX_ABS"
                else:
                    raise ValueError("無法辨認 PFM 的查核項目。")
            else:
                monitor_item = row["role"]
            day = parse_basic_info_date(form.get("analysis_start_date"), "分析起始日期")
            control = lookup(instrument_id=form.get("instrument_id"),
                             monitor_item=monitor_item, performance_type="CAL_HIGH_SIGNAL",
                             analysis_date=day)
            item["control"] = control
            if any(control.get(k) is None for k in ("lower_limit", "upper_limit")):
                raise ValueError("查核上下限未完整設定。")
            lower, upper = float(control["lower_limit"]), float(control["upper_limit"])
            signal = float(row["absorbance"])
            if not all(math.isfinite(v) for v in (lower, upper, signal)) or lower > upper:
                raise ValueError("查核數值或上下限無效。")
            item["status"] = "PASS" if lower <= signal <= upper else "FAIL"
        except Exception as exc:
            item["message"] = str(exc)
    analysis["prm_results"] = results
