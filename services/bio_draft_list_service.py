"""Read-only personal draft list for E202/E230/E215; no writes or LIMS calls."""
import json
from models import AnalysisWorkDraft


def list_bio_drafts(db, actor, method):
    if not actor or method not in {"E202", "E230", "E215"}:
        raise ValueError("Invalid draft list scope")
    model = AnalysisWorkDraft
    rows = db.query(model.work_id, model.form_data_json, model.updated_at, model.revision).filter(
        model.owner_user_id == actor, model.method_code == method,
        model.work_status == "EDITING", model.formal_analysis_id.is_(None),
    ).order_by(model.updated_at.desc(), model.id.desc()).limit(50).all()
    result = []
    for work_id, form_text, updated, revision in rows:
        state_text = db.query(model.state_json).filter(
            model.work_id == work_id, model.owner_user_id == actor,
            model.method_code == method, model.work_status == "EDITING",
            model.formal_analysis_id.is_(None),
        ).scalar()
        if state_text is None:
            continue
        try:
            form = json.loads(form_text)
            state = json.loads(state_text)
            if not isinstance(form, dict) or not isinstance(state, dict):
                continue
            if state.get("e215_format" if method == "E215" else "membrane_format") != 1:
                continue
            samples = state["data"]["samples"]
            if not isinstance(samples, list):
                continue
        except (ValueError, TypeError, KeyError):
            continue
        result.append(dict(work_id=work_id, revision=revision, analysis_date=form.get("analysis_start_date", ""),
                           category=form.get("category", ""), exam_no=form.get("selected_exam_no", ""),
                           sample_count=len(samples), updated_at=str(updated or "")[:19]))
    return result
