"""Discard only the owner's unlinked microbiology drafts; preserve the JSON audit trail."""
import json
from sqlalchemy import update
from models import AnalysisWorkDraft
from analysis.analysis_work_identity import validate_work_id


def discard_bio_draft(db, actor, method, work_id, revision):
    if not actor or method not in {"E202", "E230", "E215"}:
        raise PermissionError("沒有暫存刪除權限。")
    if type(revision) is not int or revision < 0:
        raise ValueError("暫存版本不符。")
    work_id = validate_work_id(work_id)
    model = AnalysisWorkDraft
    conditions = (model.work_id == work_id, model.owner_user_id == actor,
                  model.method_code == method, model.work_status == "EDITING",
                  model.formal_analysis_id.is_(None), model.revision == revision)
    row = db.query(model).filter(*conditions).first()
    if row is None:
        return False
    state = json.loads(row.state_json)
    if not isinstance(state, dict) or state.get("formal_analysis_id") or state.get(
            "e215_format" if method == "E215" else "membrane_format") != 1:
        return False
    result = db.execute(update(model).where(*conditions).values(
        work_status="DISCARDED", revision=revision+1).execution_options(synchronize_session=False))
    if result.rowcount != 1:
        return False
    db.flush()
    return True
