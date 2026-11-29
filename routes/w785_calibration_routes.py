"""W785 calibration library entry point. Calibration capture is NOT QA/QC approval."""
import secrets
from flask import Blueprint, render_template, request, redirect, url_for, flash, session, abort
from auth_session import login_required, get_current_user
from flask import current_app
from services.w785_basic_integration import selected_context, assert_same_instrument
from services.w785_calculation_void_service import void_calculation_snapshot
import os
from services.w785_calculation_service import (load_method, load_mapping, calculate, save_snapshot, list_snapshots, W785CalculationError)
from services.w785_calibration_service import (W785Error, prepare_calibration,
    save_calibration, list_calibrations, get_calibration)

w785_calibration_bp = Blueprint('w785_calibration_bp', __name__)


def _csrf():
    if not session.get('w785_calibration_csrf'):
        session['w785_calibration_csrf'] = secrets.token_urlsafe(32)
    return session['w785_calibration_csrf']


def _check_csrf():
    if not secrets.compare_digest(str(request.form.get('csrf_token') or ''), _csrf()):
        abort(403)


@w785_calibration_bp.route('/analysis/w785/calibrations', methods=['GET'])
@login_required
def index():
    context = selected_context()
    # Model and instrument are always sourced from Basic Info, never query strings.
    items = list_calibrations(context['instrument_model'], context['instrument_id'])
    return render_template('methods/w785_calibrations.html', calibrations=items,
                           snapshots=[], selected=None, model=context['instrument_model'],
                           instrument_id=context['instrument_id'],
                           csrf_token=_csrf(), active_page='analysis_method')


@w785_calibration_bp.route('/analysis/w785/calibrations/import', methods=['POST'])
@login_required
def import_calibration():
    _check_csrf()
    context = selected_context()
    actor = get_current_user() or {}
    user_id = actor.get('user_id') or actor.get('employee_id')
    if not user_id:
        abort(403)
    standards = request.files.getlist('standards')
    icv = request.files.get('icv')
    try:
        if not 2 <= len(standards) <= 12:
            raise W785Error('請選擇 2～12 個標準檔。')
        entries = [(f.filename or 'unnamed.XLS', f.read(1024 * 1024 + 1)) for f in standards]
        icv_entry = (icv.filename, icv.read(1024 * 1024 + 1)) if icv and icv.filename else None
        payload = prepare_calibration(entries, icv_entry)
        key = save_calibration(payload, context['instrument_model'], context['instrument_id'], user_id)
        flash('檢量線原始資料已儲存；尚未完成曲線及 QA/QC 有效性審核。', 'success')
        return redirect(url_for('w785_calibration_bp.detail', calibration_id=key))
    except W785Error as exc:
        flash(str(exc), 'warning')
        return redirect(url_for('w785_calibration_bp.index'))


@w785_calibration_bp.route('/analysis/w785/calibrations/<calibration_id>', methods=['GET'])
@login_required
def detail(calibration_id):
    context = selected_context()
    try:
        item = get_calibration(calibration_id)
    except W785Error:
        abort(404)
    assert_same_instrument(item, context)
    return render_template('methods/w785_calibrations.html', calibrations=[], selected=item,
                           snapshots=list_snapshots(calibration_id),
                           model=context['instrument_model'], instrument_id=context['instrument_id'],
                           csrf_token=_csrf(), active_page='analysis_method')


@w785_calibration_bp.route('/analysis/w785/calibrations/<calibration_id>/choose', methods=['POST'])
@login_required
def choose(calibration_id):
    _check_csrf()
    context = selected_context()
    try:
        item = get_calibration(calibration_id)
    except W785Error:
        abort(404)
    assert_same_instrument(item, context)
    session['w785_selected_calibration_id'] = item['calibration_id']
    session['w785_selected_instrument_id'] = context['instrument_id']
    flash('已選用本儀器檢量線供後續草稿使用；正式樣品分析尚未開放。', 'success')
    return redirect(url_for('w785_calibration_bp.detail', calibration_id=calibration_id))


@w785_calibration_bp.route('/analysis/w785/calibrations/<calibration_id>/calculate', methods=['POST'])
@login_required
def calculate_calibration(calibration_id):
    _check_csrf()
    context = selected_context()
    actor = get_current_user() or {}
    user_id = actor.get('user_id') or actor.get('employee_id')
    if not user_id:
        abort(403)
    try:
        item = get_calibration(calibration_id)
    except W785Error:
        abort(404)
    assert_same_instrument(item, context)
    try:
        root = current_app.root_path
        method = load_method(os.path.join(root, 'data', 'Phyon_Method_Settings.csv'))
        mapping = load_mapping(os.path.join(root, 'data', 'Phyon_W785_Compound_Map.csv'))
        # The ICV nominal follows the method setting, not the operator's free input.
        icv_nominal = str(method.get('ICV_SPIKE_CONC') or '').strip()
        if not icv_nominal:
            raise W785CalculationError('W785 方法設定缺少 ICV_SPIKE_CONC。')
        result = calculate(item['payload'], method, mapping, icv_nominal)
        key, created = save_snapshot(calibration_id, result, str(user_id))
        flash(('試算版本已儲存：' if created else '相同輸入的試算版本已存在：') + key + '。尚未核定。', 'success')
    except (W785Error, W785CalculationError, OSError) as exc:
        flash(str(exc), 'warning')
    return redirect(url_for('w785_calibration_bp.detail', calibration_id=calibration_id))

# W785 Stage04: sample batch capture. Reuse the registered W785 Blueprint.
# The Basic Info instrument is the sole authority, never a request parameter.
@w785_calibration_bp.route('/analysis/w785/samples', methods=['GET'])
@login_required
def samples_index():
    from services.w785_sample_service import list_batches
    context = selected_context()
    actor = get_current_user() or {}
    user_id = actor.get('user_id') or actor.get('employee_id')
    if not user_id:
        abort(403)
    calibrations = list_calibrations(context['instrument_model'], context['instrument_id'])
    batches = list_batches(context['instrument_id'], user_id)
    return render_template('methods/w785_samples.html', instrument=context,
        calibrations=calibrations, batches=batches, batch=None,
        selected_calibration_id=session.get('w785_selected_calibration_id')
            if session.get('w785_selected_instrument_id') == context['instrument_id'] else None,
        csrf_token=_csrf(), active_page='analysis_method')


@w785_calibration_bp.route('/analysis/w785/samples/import', methods=['POST'])
@login_required
def samples_import():
    import json
    from services.w785_sample_service import W785SampleError, inspect_uploads, save_batch
    _check_csrf()
    context = selected_context()
    actor = get_current_user() or {}
    user_id = actor.get('user_id') or actor.get('employee_id')
    if not user_id:
        abort(403)
    try:
        calibration_id = str(request.form.get('calibration_id') or '').strip()
        calibration = get_calibration(calibration_id)
        assert_same_instrument(calibration, context)
        uploaded = request.files.getlist('sample_files')
        if not 1 <= len(uploaded) <= 100:
            raise W785SampleError('請選擇 1～100 份 Agilent 樣品／品管檔。')
        entries = [(f.filename or '', f.read(1024 * 1024 + 1)) for f in uploaded]
        previews = inspect_uploads(entries)
        raw_factors = str(request.form.get('file_factors_json') or '')
        # Never trust client-provided Sample ID; factor rows are index+filename-bound.
        config = json.loads(raw_factors)
        if not isinstance(config, list) or len(config) != len(previews):
            raise W785SampleError('每份檔案必須指定一個稀釋倍數。')
        factors = []
        for p, c in zip(previews, config):
            if not isinstance(c, dict) or set(c) != {'filename', 'factor'} or c['filename'] != p['filename']:
                raise W785SampleError('檔案順序或稀釋倍數已改變，請重新選擇檔案。')
            factors.append(c['factor'])
        batch_id = save_batch(previews, factors, context, calibration, str(user_id),
                              request.form.get('batch_label'))
        flash('已儲存全部原始檔及稀釋倍數（試算草稿，未核定）。', 'success')
        return redirect(url_for('w785_calibration_bp.samples_detail', batch_id=batch_id))
    except (W785Error, W785SampleError, ValueError, TypeError, json.JSONDecodeError) as exc:
        flash('樣品匯入失敗：' + str(exc), 'warning')
        return redirect(url_for('w785_calibration_bp.samples_index'))


@w785_calibration_bp.route('/analysis/w785/samples/<batch_id>', methods=['GET'])
@login_required
def samples_detail(batch_id):
    from services.w785_sample_service import W785SampleError, get_batch
    context = selected_context()
    actor = get_current_user() or {}
    user_id = actor.get('user_id') or actor.get('employee_id')
    if not user_id:
        abort(403)
    try:
        batch = get_batch(batch_id, context['instrument_id'], user_id)
    except W785SampleError:
        abort(404)
    from services.w785_result_service import list_calibration_snapshots, list_results
    trial_options = list_calibration_snapshots(batch['calibration_id'])
    trial_history = list_results(batch_id, str(user_id))
    from services.w785_report_selection import compound_key, default_selected, get_saved
    saved = get_saved(trial_history, str(user_id))
    for history in trial_history:
        for file in history['result'].get('files') or []:
            for row in file.get('results') or []:
                row['report_selection_key'] = compound_key(row)
                row['report_default_selected'] = default_selected(file, row)
                row['report_selected'] = saved.get((str(history['result_id']), str(file['file_id']),
                    row['report_selection_key']), row['report_default_selected'])
    return render_template('methods/w785_samples.html', instrument=context,
        calibrations=[], batches=[], batch=batch, selected_calibration_id=None,
        trial_options=trial_options, trial_history=trial_history,
        csrf_token=_csrf(), active_page='analysis_method')


# Stage05A: read-only source + immutable non-releasable sample calculation snapshots.
@w785_calibration_bp.route('/analysis/w785/samples/<batch_id>/calculate', methods=['POST'])
@login_required
def samples_calculate(batch_id):
    from services.w785_sample_service import get_batch, W785SampleError
    from services.w785_result_service import (_snapshot, calculate_batch, save_result,
                                               W785ResultError)
    _check_csrf()
    context = selected_context()
    actor = get_current_user() or {}
    user_id = str(actor.get('user_id') or actor.get('employee_id') or '').strip()
    if not user_id:
        abort(403)
    try:
        batch = get_batch(batch_id, context['instrument_id'], user_id)
    except W785SampleError:
        abort(404)
    try:
        snapshot_id = str(request.form.get('calibration_snapshot_id') or '').strip()
        if not snapshot_id:
            raise W785ResultError('請選擇已保存的檢量線試算版本。')
        snapshot = _snapshot(batch['calibration_id'], snapshot_id)
        # CSV-based QC source; never LIMS query or method-global MDL guess.
        from flask import current_app
        import os
        form = session.get('basic_info_form') or {}
        year = str(form.get('ctrl_year') or '').strip()
        category = str(form.get('category') or '').strip().upper()
        result = calculate_batch(batch, snapshot, snapshot_id,
            control_csv=os.path.join(current_app.root_path, 'data', 'Phyon_Control_' + year + '.csv') if year.isdigit() and len(year) == 4 else None,
            compound_csv=os.path.join(current_app.root_path, 'data', 'Phyon_W785_Compound_Map.csv'),
            ctrl_year=year, category=category)
        ident, created = save_result(batch_id, snapshot_id, result, user_id)
        flash('樣品試算快照已儲存（未核定）。' if created else '此批次與檢量線的計算內容未變，沿用既有試算版本（未新增）。', 'success')
    except (W785ResultError, ValueError) as exc:
        flash('試算未完成：' + str(exc), 'warning')
    return redirect(url_for('w785_calibration_bp.samples_detail', batch_id=batch_id))


# Stage05B: soft-delete test-only sample batches. Source bytes and snapshots remain
# auditable; CSRF, current Basic Info instrument, ownership and status are checked.
@w785_calibration_bp.route('/analysis/w785/samples/<batch_id>/delete', methods=['POST'])
@login_required
def samples_delete(batch_id):
    from services.w785_batch_delete_service import soft_delete_batch, W785BatchDeleteError
    _check_csrf()
    context = selected_context()
    actor = get_current_user() or {}
    user_id = str(actor.get('user_id') or actor.get('employee_id') or '').strip()
    if not user_id:
        abort(403)
    try:
        soft_delete_batch(batch_id, context['instrument_id'], user_id,
                          request.form.get('confirm_batch_id'))
        flash('樣品批次已從工作清單移除；原始檔、試算版本及刪除稽核紀錄均保留。', 'success')
    except W785BatchDeleteError as exc:
        flash('無法刪除批次：' + str(exc), 'warning')
    return redirect(url_for('w785_calibration_bp.samples_index'))


# Stage05G7: per-file, per-analyte inclusion selection; never alters a trial snapshot.
@w785_calibration_bp.route('/analysis/w785/samples/<batch_id>/report-select', methods=['POST'])
@login_required
def samples_report_select(batch_id):
    from services.w785_sample_service import get_batch, W785SampleError
    from services.w785_result_service import result_table
    from services.w785_report_selection import (compound_key, default_selected,
        update_selection, W785SelectionError)
    from database import SessionLocal
    from sqlalchemy import select, and_
    import json
    _check_csrf()
    context=selected_context()
    actor=get_current_user() or {}
    user_id=str(actor.get('user_id') or actor.get('employee_id') or '').strip()
    if not user_id:
        abort(403)
    try:
        get_batch(batch_id, context['instrument_id'], user_id)
    except W785SampleError:
        abort(404)
    result_id=str(request.form.get('result_id') or '').strip()
    file_id=str(request.form.get('file_id') or '').strip()
    visible=set(request.form.getlist('visible'))
    selected=set(request.form.getlist('selected'))
    if not result_id or not file_id or not visible or not selected.issubset(visible):
        abort(400)
    db=SessionLocal()
    try:
        row=db.execute(select(result_table.c.PAYLOAD).where(and_(
            result_table.c.RESULT_ID==result_id,
            result_table.c.BATCH_ID==batch_id,
            result_table.c.CREATED_BY==user_id))).first()
        if row is None:
            abort(404)
        snapshot=json.loads(bytes(row[0]).decode('utf-8'))
    finally:
        db.close()
    file=next((f for f in snapshot.get('files') or [] if str(f.get('file_id'))==file_id),None)
    if file is None:
        abort(404)
    verified=[]
    for detail in file.get('results') or []:
        if not ((detail.get('rt_min') is not None and detail['rt_min']>0)
                or (detail.get('rt_sec') is not None and detail['rt_sec']>0)):
            continue
        key=compound_key(detail)
        verified.append((key, detail.get('examno'), default_selected(file,detail)))
    if visible != {entry[0] for entry in verified}:
        abort(400)
    try:
        changed=update_selection(result_id,file_id,user_id,verified,selected,
                                 request.form.get('reason'))
    except W785SelectionError as exc:
        flash('選擇未保存：'+str(exc),'warning')
    else:
        flash('出具選擇已保存（修改 '+str(changed)+' 項）；不代表品質核定。','success')
    return redirect(url_for('w785_calibration_bp.samples_detail',batch_id=batch_id))


@w785_calibration_bp.route('/analysis/w785/calibrations/<calibration_id>/versions/<snapshot_id>/void', methods=['POST'])
@login_required
def void_calculation_version(calibration_id, snapshot_id):
    _check_csrf()
    context = selected_context()
    actor = get_current_user() or {}
    user_id = str(actor.get('user_id') or actor.get('employee_id') or '').strip()
    if not user_id:
        abort(403)
    try:
        item = get_calibration(calibration_id)
    except W785Error:
        abort(404)
    assert_same_instrument(item, context)
    try:
        void_calculation_snapshot(calibration_id, snapshot_id, user_id,
                                  str(request.form.get('reason') or '').strip())
        flash('已作廢計算版次，原始快照與操作紀錄完整保留。', 'success')
    except (ValueError, W785CalculationError) as exc:
        flash('無法作廢計算版次：' + str(exc), 'warning')
    return redirect(url_for('w785_calibration_bp.detail', calibration_id=calibration_id))
