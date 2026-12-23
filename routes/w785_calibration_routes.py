"""W785 calibration library entry point. Calibration capture is NOT QA/QC approval."""
import secrets
from flask import Blueprint, render_template, request, redirect, url_for, flash, session, abort
from auth_session import login_required, get_current_user, can_review_analysis
from flask import current_app
from services.w785_basic_integration import selected_context, assert_same_instrument
from services.w785_calculation_void_service import void_calculation_snapshot
import os
from datetime import datetime
from services.w785_calculation_service import (load_method, load_mapping, calculate, save_snapshot, list_snapshots, W785CalculationError)
from services.w785_calibration_service import (W785Error, prepare_calibration,
    save_calibration, list_calibrations, get_calibration)

w785_calibration_bp = Blueprint('w785_calibration_bp', __name__)

from sqlalchemy.exc import DBAPIError
from services.w785_transaction import W785TransactionError


@w785_calibration_bp.errorhandler(W785TransactionError)
def _w785_transaction_error(exc):
    return str(exc), 409


@w785_calibration_bp.errorhandler(DBAPIError)
def _w785_database_error(exc):
    current_app.logger.error('W785 database operation failed: %s', type(exc.orig).__name__)
    return 'W785 資料庫作業未完成，請重新整理；如仍有問題請洽管理人員。', 409


def _w785_local_minute(value):
    """Display UTC audit timestamps in Taiwan time; never modify stored values."""
    if value is None:
        return '—'
    from datetime import timezone, timedelta
    if not isinstance(value, datetime):
        return '時間待核對'
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M')


def _w785_document_revision(value):
    """Normalize a simple numeric revision for printing, without changing CSV."""
    import re
    revision = str(value).strip()
    if re.fullmatch(r'[0-9]+(?:\.[0-9]{1,2})?', revision):
        whole, _, fraction = revision.partition('.')
        return whole + '.' + fraction.ljust(2, '0')
    return revision


def _csrf():
    if not session.get('w785_calibration_csrf'):
        session['w785_calibration_csrf'] = secrets.token_urlsafe(32)
    return session['w785_calibration_csrf']


def _check_csrf():
    if not secrets.compare_digest(str(request.form.get('csrf_token') or ''), _csrf()):
        abort(403)


def _decorate_calibration_review_status(items):
    """Read-only snapshot review state shared by calibration and sample selectors.

    Raw calibration STATUS is import state, not scientific review approval.
    """
    from sqlalchemy import select, func
    from database import SessionLocal
    from services.w785_calculation_service import calculation_table
    db = SessionLocal()
    try:
        counts = db.execute(select(
            calculation_table.c.CALIBRATION_ID,
            calculation_table.c.STATUS,
            func.count().label('n')).where(
            calculation_table.c.CALIBRATION_ID.in_(
                [c['calibration_id'] for c in items] or ['__none__']))
            .group_by(calculation_table.c.CALIBRATION_ID,
                      calculation_table.c.STATUS)).all()
    finally:
        db.close()
    by_id = {}
    for calibration_id, status, count in counts:
        by_id.setdefault(calibration_id, {})[status] = int(count)
    for c in items:
        states = by_id.get(c['calibration_id'], {})
        c['active_snapshot_count'] = states.get('CALCULATED_UNAPPROVED', 0)
        c['voided_snapshot_count'] = states.get('VOIDED', 0)
        c['under_review_count'] = states.get('UNDER_REVIEW', 0)
        c['approved_count'] = states.get('APPROVED', 0)
        c['revocation_pending_count'] = states.get('REVOCATION_PENDING', 0)
        c['revoked_count'] = states.get('REVOKED', 0)
        c['rejected_count'] = states.get('REJECTED', 0)
        if c['revocation_pending_count']:
            label = '撤銷審核中'
        elif c['approved_count']:
            label = '已核定'
        elif c['under_review_count']:
            label = '審核中'
        elif c['active_snapshot_count']:
            label = '已計算（待送審）'
        elif c['revoked_count']:
            label = '已撤銷核定'
        elif c['rejected_count']:
            label = '已退回'
        else:
            label = '待計算／待重新計算'
        c['review_status_label'] = label


@w785_calibration_bp.route('/analysis/w785/calibrations', methods=['GET'])
@login_required
def index():
    context = selected_context()
    # Model and instrument are always sourced from Basic Info, never query strings.
    items = list_calibrations(context['instrument_model'], context['instrument_id'])
    _decorate_calibration_review_status(items)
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
    mode = str(request.form.get('acquisition_mode') or '').strip().upper()
    try:
        if mode not in ('SCAN', 'SIM'):
            raise W785Error('請選擇 SCAN 或 SIM 模式。')
        if not icv or not icv.filename:
            raise W785Error('ICV 第二來源標準檔必填，資料不完整，無法建立檢量線。')
        if len(standards) != 6:
            raise W785Error('W785 檢量線須提供完整 STD1～STD6 六個標準檔。')
        entries = [(f.filename or 'unnamed.XLS', f.read(1024 * 1024 + 1)) for f in standards]
        icv_entry = (icv.filename, icv.read(1024 * 1024 + 1))
        payload = prepare_calibration(entries, icv_entry)
        root = current_app.root_path
        method = load_method(os.path.join(root, 'data', 'Phyon_Method_Settings.csv'))
        mapping = load_mapping(os.path.join(root, 'data', 'Phyon_W785_Compound_Map.csv'))
        # Fail closed on incomplete inputs, even when the operator bypasses HTML.
        calculate(payload, method, mapping, str(method.get('ICV_SPIKE_CONC') or '').strip())
        # Check the same instrument / acquisition date / mode before creating
        # a new source record. Cross-process uniqueness also requires a DB index
        # (created by the guarded local SQLite installer).
        from services.w785_calibration_service import _agilent_datetime
        cal_date = _agilent_datetime(payload['standards'][0]['header']['acquire time']).date()
        current = list_calibrations(context['instrument_model'], context['instrument_id'])
        duplicate = next((c for c in current
            if str(c.get('acquisition_mode') or '').upper() == mode
            and str(c.get('calibrated_at') or '')[:10] == cal_date.isoformat()), None)
        if duplicate:
            raise W785Error('此儀器 ' + cal_date.isoformat() + ' 的 ' + mode
                + ' 檢量線已存在；請回到清單操作原紀錄。')
        key = save_calibration(payload, context['instrument_model'], context['instrument_id'], user_id, mode)
        flash(mode + ' 檢量線原始資料已完整保存；請檢視並建立試算版本。', 'success')
        return redirect(url_for('w785_calibration_bp.detail', calibration_id=key))
    except (W785Error, W785CalculationError, OSError) as exc:
        flash('無法建立檢量線：' + str(exc), 'warning')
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
    from services.w785_calibration_review_service import list_review_events, review_readiness, stored_scope
    entries = list_snapshots(calibration_id)
    # Read-only mapping info; the published CSV is the only RF point authority.
    mapping = load_mapping(os.path.join(current_app.root_path, 'data', 'Phyon_W785_Compound_Map.csv'))
    rf_settings_locked = any(v['status'] in ('UNDER_REVIEW', 'APPROVED', 'REVOCATION_PENDING') for v in entries)
    review_events = list_review_events(calibration_id)
    for entry in entries:
        entry['review_readiness'] = (review_readiness(calibration_id, entry['snapshot_id'])
            if entry['status'] in ('CALCULATED_UNAPPROVED', 'UNDER_REVIEW') else None)
        entry['approval_scope'] = stored_scope(entry['result'], entry['input_sha256'], [e for e in review_events if e['snapshot_id']==entry['snapshot_id']]) if entry['status'] in ('APPROVED','REVOCATION_PENDING','REVOKED') else None
        requests = [e for e in review_events if e['snapshot_id'] == entry['snapshot_id'] and e['event'] == 'REVOKE_REQUEST']
        entry['revocation_requested_by'] = requests[0]['actor_id'] if requests else None
    actor = get_current_user() or {}
    from services.w785_raw_revision_service import history
    raw_history = history(calibration_id)
    return render_template('methods/w785_calibrations.html', calibrations=[], selected=item, raw_history=raw_history,
        snapshots=entries, rf_settings_locked=rf_settings_locked,
        local_minute=_w785_local_minute,
        mapping_sha256=mapping.source_sha256, review_events=review_events,
        reviewer_allowed=can_review_analysis(),
        current_actor=str(actor.get('user_id') or actor.get('employee_id') or ''),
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
        from services.w785_calibration_review_service import W785ReviewError
        if any(v['status'] in ('UNDER_REVIEW','APPROVED','REVOCATION_PENDING') for v in list_snapshots(calibration_id)):
            raise W785CalculationError('已有審核中或已核定版本，禁止重新建立試算版本。')
        # No client-controlled inclusion flags. Every point is derived from the
        # exact published CSV, and saved in the immutable calculation snapshot.
        if request.form.getlist('rf_target_key') or request.form.getlist('include_std1'):
            raise W785CalculationError('舊版標準點勾選表單已停用，請重新整理頁面。')
        result = calculate(item['payload'], method, mapping, icv_nominal)
        result['acquisition_mode'] = item['acquisition_mode']
        if item['payload'].get('raw_revision_id'):
            result['raw_revision_id'] = item['payload']['raw_revision_id']
        key, created = save_snapshot(calibration_id, result, str(user_id))
        flash('檢量線計算紀錄已建立（待送審）。' if created else '檢量線已重新計算並保存於同一筆紀錄（內容未變時不重複新增）。', 'success')
    except (W785Error, W785CalculationError, OSError) as exc:
        flash(str(exc), 'warning')
    return redirect(url_for('w785_calibration_bp.detail', calibration_id=calibration_id))

# W785 Stage04: sample batch capture. Reuse the registered W785 Blueprint.
# The Basic Info instrument is the sole authority, never a request parameter.
@w785_calibration_bp.route('/analysis/w785/samples', methods=['GET'])
@login_required
def samples_index():
    return _samples_index_view(False)


@w785_calibration_bp.route('/analysis/w785/samples/calculations', methods=['GET'])
@login_required
def samples_calculation_index():
    return _samples_index_view(True)


def _samples_index_view(calculation_page):
    from services.w785_sample_service import list_batches
    context = selected_context()
    actor = get_current_user() or {}
    user_id = actor.get('user_id') or actor.get('employee_id')
    if not user_id:
        abort(403)
    calibrations = list_calibrations(context['instrument_model'], context['instrument_id'])
    _decorate_calibration_review_status(calibrations)
    batches = list_batches(context['instrument_id'], user_id)
    return render_template('methods/w785_samples.html', instrument=context,
        calibrations=calibrations, batches=batches, batch=None,
        calculation_page=calculation_page, local_minute=_w785_local_minute,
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
    return _samples_detail_view(batch_id, False)


@w785_calibration_bp.route('/analysis/w785/samples/<batch_id>/calculation', methods=['GET'])
@login_required
def samples_calculation_detail(batch_id):
    return _samples_detail_view(batch_id, True)


def _current_sample_result(histories, result_id):
    """One current record. Ambiguous timestamps are read-only."""
    return bool(histories and str(histories[0]['result_id'])==str(result_id)
                and histories[0].get('status')=='SAMPLE_CALCULATED_UNAPPROVED'
                and (len(histories)==1 or histories[0]['created_at']>histories[1]['created_at']))


def _samples_detail_view(batch_id, calculation_page):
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
    try:
        calibration = get_calibration(batch['calibration_id'])
    except W785Error:
        abort(404)
    assert_same_instrument(calibration, context)
    if calculation_page and batch['status'] in ('UNDER_REVIEW','APPROVED'):
        from services.w785_report_review_service import active_id
        ident=active_id(batch_id,context['instrument_id'],str(user_id))
        if not ident: abort(409)
        return redirect(url_for('w785_calibration_bp.sample_report_review_detail',submission_id=ident))
    if not calculation_page:
        return render_template('methods/w785_samples.html', instrument=context,
            calibrations=[calibration], batches=[], batch=batch, selected_calibration_id=None,
            calculation_page=False, local_minute=_w785_local_minute,
            csrf_token=_csrf(), active_page='analysis_method')
    from services.w785_result_service import list_calibration_snapshots, list_results
    trial_options = list_calibration_snapshots(batch['calibration_id'])
    # list_results returns newest first; only project the current trial on 2-3.
    # All historical rows remain unchanged and accessible to audit workflows.
    histories = list_results(batch_id, str(user_id))
    requested=request.args.get('result_id')
    trial_history=[h for h in histories if str(h['result_id'])==requested] if requested else histories[:1]
    if requested and not trial_history: abort(404)
    history_read_only=batch['status']!='RAW_CAPTURE_UNVERIFIED' or bool(trial_history and not _current_sample_result(histories,trial_history[0]['result_id']))
    from services.w785_report_selection import compound_key, default_selected, get_saved
    from services.w785_report_recommendation import project, display_summary
    from services.w785_result_service import _semantic_hash
    saved = get_saved(trial_history, str(user_id))
    from services.w785_result_display_preference import get_preferences, W785DisplayPreferenceError
    # A display preference never changes the immutable scientific snapshot.
    display_preferences = get_preferences([str(h['result_id']) for h in trial_history], str(user_id))
    from services.w785_sample_record_view import decorate_history
    for history in trial_history:
        try:
            if _semantic_hash(history['result'])!=history['input_sha256']:
                raise ValueError('試算快照雜湊不符。')
            plan=project(current_app.root_path,batch,history['result_id'],history['result'],saved)
            history['report_plan']=plan
        except (ValueError,KeyError,TypeError,OSError) as exc:
            plan=None
            history['report_plan_error']=str(exc)
        try:
            decorate_history(history, batch)
        except (ValueError, KeyError, TypeError) as exc:
            history['record_error'] = str(exc)
        for file in history['result'].get('files') or []:
            file['nd_dilute_mdl'] = display_preferences.get((str(history['result_id']), str(file['file_id'])), False)
            for row in file.get('results') or []:
                row['report_selection_key'] = compound_key(row)
                key=(str(history['result_id']),str(file['file_id']),row['report_selection_key'])
                row['report_default_selected'] = plan['defaults'][key] if plan else False
                row['report_selected'] = plan['effective'][key] if plan else saved.get(key,False)
                row['report_note'] = plan['notes'][key] if plan else '出具範圍待核對'
                row['report_scope_required'] = bool(plan and row.get('compound') in plan['required'])
                row['report_blocked'] = bool(plan and key in plan['blocked'])
        history['report_summary'] = display_summary(history['result'], plan)
        from services.w785_sequence_service import calculation_view
        history['sequence_view'] = calculation_view(history['result'], batch['sequence'])
    return render_template('methods/w785_samples.html', instrument=context,
        calibrations=[calibration], batches=[], batch=batch, selected_calibration_id=None,
        calculation_page=True, local_minute=_w785_local_minute,
        trial_options=trial_options, trial_history=trial_history, histories=histories, history_read_only=history_read_only,
        csrf_token=_csrf(), active_page='analysis_method')


# Stage06A: read-only sequence print view; same actor/instrument guard as details.
@w785_calibration_bp.route('/analysis/w785/samples/<batch_id>/sequence/print', methods=['GET'])
@login_required
def samples_sequence_print(batch_id):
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
    # Resolve the display name from this batch's actual calibration, not a
    # session selection, a UUID, or a hard-coded example.
    calibration_label = '檢量線資料待核對'
    try:
        calibration = get_calibration(batch['calibration_id'])
    except W785Error:
        calibration = None
    if calibration is not None:
        assert_same_instrument(calibration, context)
        date = str(calibration.get('calibrated_at') or '')[:10]
        mode = str(calibration.get('acquisition_mode') or 'UNKNOWN')
        model = str(calibration.get('instrument_model') or '')
        if date and model:
            calibration_label = date + '｜' + mode + '｜' + model
    # Use the shared report setting loader; never substitute another document.
    from services.report_setting_service import load_report_setting
    from datetime import timedelta
    try:
        setting, error = load_report_setting({'REPORT_CODE': 'W785_SEQUENCE'})
        if error or not setting:
            raise ValueError(error or '缺少 W785_SEQUENCE 報表設定。')
        required = ('COMPANY_NAME', 'FORM_TITLE', 'DOC_NO', 'REVISION', 'ISSUE_DATE', 'EFFECTIVE_DATE')
        if any(not str(setting.get(k) or '').strip() for k in required):
            raise ValueError('W785_SEQUENCE 文件管制欄位不完整。')
        effective = str(setting['EFFECTIVE_DATE']).strip()
        try:
            effective_date = datetime.strptime(effective, '%Y-%m-%d').date()
        except ValueError:
            # Existing CSV files may contain Excel's slash date format.
            effective_date = datetime.strptime(effective, '%Y/%m/%d').date()
        if effective_date > (datetime.utcnow() + timedelta(hours=8)).date():
            raise ValueError('W785_SEQUENCE 文件尚未生效。')
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        return render_template('methods/w785_sequence_print_error.html',
                               error_message=str(exc), batch_id=batch_id), 422
    # Encode all characters as CSS escapes, including quotes and markup.
    # This is a CSS string, not HTML or user-controlled CSS syntax.
    def css_string(value):
        return '"' + ''.join('\\%06x' % ord(c) for c in str(value)) + '"'
    header_css = {
        'company': css_string(setting['COMPANY_NAME']),
        'document': css_string(setting['DOC_NO'] + ' 版次：' + setting['REVISION']),
        'issue': css_string('發行日期：' + setting['ISSUE_DATE']),
    }
    return render_template('methods/w785_sequence_print.html', batch=batch,
                           instrument=context, calibration_label=calibration_label,
                           report_setting=setting, header_css=header_css)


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
        from services.w785_qaqc_inventory import capture_spike_default
        try:
            result['ms_spike_default']=capture_spike_default(os.path.join(current_app.root_path,'data'))
        except (OSError, ValueError, UnicodeError) as exc:
            raise W785ResultError('MS／MSD 方法預設添加量無法核對：'+str(exc))
        ident, created = save_result(batch_id, snapshot_id, result, user_id)
        if created:
            flash('樣品試算快照已儲存（未核定）。','success')
        else:
            from services.w785_result_service import list_results
            if _current_sample_result(list_results(batch_id,user_id),ident):
                flash('計算內容未變，沿用現行紀錄（未新增）。','success')
            else:
                flash('計算內容與歷史紀錄相同，未新增或切換現行紀錄；請核對計算條件。','warning')
    except (W785ResultError, ValueError) as exc:
        flash('試算未完成：' + str(exc), 'warning')
    return redirect(url_for('w785_calibration_bp.samples_calculation_detail', batch_id=batch_id))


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
    from services.w785_result_service import result_table, _semantic_hash, list_results
    from services.w785_transaction import W785TransactionError
    from services.w785_report_selection import (compound_key, default_selected,
        update_selection, W785SelectionError, get_saved)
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
        batch=get_batch(batch_id, context['instrument_id'], user_id)
    except W785SampleError:
        abort(404)
    result_id=str(request.form.get('result_id') or '').strip()
    file_id=str(request.form.get('file_id') or '').strip()
    visible=set(request.form.getlist('visible'))
    selected=set(request.form.getlist('selected'))
    if not result_id or not file_id or not visible or not selected.issubset(visible):
        abort(400)
    if not _current_sample_result(list_results(batch_id,user_id),result_id): abort(409)
    db=SessionLocal()
    try:
        row=db.execute(select(result_table.c.PAYLOAD,result_table.c.INPUT_SHA256).where(and_(
            result_table.c.RESULT_ID==result_id,
            result_table.c.BATCH_ID==batch_id,
            result_table.c.CREATED_BY==user_id))).first()
        if row is None:
            abort(404)
        snapshot=json.loads(bytes(row[0]).decode('utf-8'))
        if _semantic_hash(snapshot)!=row[1]: abort(409)
    finally:
        db.close()
    file=next((f for f in snapshot.get('files') or [] if str(f.get('file_id'))==file_id),None)
    if file is None:
        abort(404)
    from services.w785_bfb_coverage_service import legacy_bfb
    if file.get('role') == 'BFB' or legacy_bfb(file):
        abort(403)
    from services.w785_report_recommendation import project
    try:
        plan=project(current_app.root_path,batch,result_id,snapshot,get_saved([{'result_id':result_id}],user_id))
    except (ValueError,KeyError,TypeError,OSError) as exc:
        flash('出具範圍待核對：'+str(exc),'warning')
        return redirect(url_for('w785_calibration_bp.samples_calculation_detail',batch_id=batch_id))
    if request.form.get('report_plan_token')!=plan['token']:
        flash('出具範圍或選擇已變更，請重新確認。','warning')
        return redirect(url_for('w785_calibration_bp.samples_calculation_detail',batch_id=batch_id))
    verified=[]
    for detail in file.get('results') or []:
        # Only TARGET has a report-selection checkbox. Include all TARGET rows,
        # even if R.T. is absent/zero (e.g. Area=0 nondetect); never silently
        # drop an analyte from the server-side validation set.
        if str(detail.get('role') or '').strip().upper() != 'TARGET':
            continue
        key=compound_key(detail)
        verified.append((key, detail.get('examno'), plan['effective'][(result_id,file_id,key)]))
    if visible != {entry[0] for entry in verified}:
        abort(400)
    if any((result_id,file_id,k) in plan['blocked'] for k in selected):
        flash('IS／SS 不符合或待核對，禁止選擇該量測出具。','warning')
        return redirect(url_for('w785_calibration_bp.samples_calculation_detail',batch_id=batch_id))
    try:
        changed=update_selection(result_id,file_id,user_id,verified,selected,
                                 request.form.get('reason'),recommendation=plan['defaults'],expected_saved={k:v for k,v in plan['saved'].items() if k[0]==result_id})
    except (W785SelectionError,W785TransactionError) as exc:
        flash('選擇未保存：'+str(exc),'warning')
    else:
        flash('出具選擇已保存（修改 '+str(changed)+' 項）；不代表品質核定。','success')
    return redirect(url_for('w785_calibration_bp.samples_calculation_detail',batch_id=batch_id))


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


# Stage05G9L: independent, audit-logged display preference for each diluted SAMPLE file.
@w785_calibration_bp.route('/analysis/w785/samples/<batch_id>/display-preference', methods=['POST'])
@login_required
def samples_display_preference(batch_id):
    from services.w785_sample_service import get_batch, W785SampleError
    from services.w785_result_service import result_table, list_results
    from services.w785_transaction import W785TransactionError
    from services.w785_result_display_preference import save_preference, W785DisplayPreferenceError
    from database import SessionLocal
    from sqlalchemy import select, and_
    import json
    _check_csrf()
    context = selected_context()
    actor = get_current_user() or {}
    user_id = str(actor.get('user_id') or actor.get('employee_id') or '').strip()
    if not user_id:
        abort(403)
    try:
        get_batch(batch_id, context['instrument_id'], user_id)
    except W785SampleError:
        abort(404)
    result_id = str(request.form.get('result_id') or '').strip()
    file_id = str(request.form.get('file_id') or '').strip()
    requested = request.form.get('nd_dilute_mdl')
    if requested not in ('0', '1') or not result_id or not file_id:
        abort(400)
    if not _current_sample_result(list_results(batch_id,user_id),result_id): abort(409)
    db = SessionLocal()
    try:
        row = db.execute(select(result_table.c.PAYLOAD).where(and_(
            result_table.c.RESULT_ID == result_id,
            result_table.c.BATCH_ID == batch_id,
            result_table.c.CREATED_BY == user_id))).first()
        if row is None:
            abort(404)
        snapshot = json.loads(bytes(row[0]).decode('utf-8'))
    finally:
        db.close()
    file = next((f for f in snapshot.get('files') or [] if str(f.get('file_id')) == file_id), None)
    if file is None:
        abort(404)
    try:
        factor = float(file.get('factor'))
    except (TypeError, ValueError):
        abort(409)
    if str(file.get('role') or '').upper() != 'SAMPLE' or not (factor > 1):
        abort(403)
    try:
        changed = save_preference(result_id, file_id, user_id, requested == '1')
        flash('MDL／QDL 稀釋換算顯示設定已保存（不改動計算快照）。' if changed else '顯示偏好未改變。', 'success')
    except (W785DisplayPreferenceError,W785TransactionError) as exc:
        flash(str(exc), 'warning')
    return redirect(url_for('w785_calibration_bp.samples_calculation_detail', batch_id=batch_id) + '#w785s-trial')


# Stage05H1: independent calibration review state and audit. Never modifies sample snapshots.
@w785_calibration_bp.route('/analysis/w785/calibrations/<calibration_id>/versions/<snapshot_id>/review', methods=['POST'])
@login_required
def review_calibration_version(calibration_id, snapshot_id):
    _check_csrf()
    context = selected_context()
    try:
        item = get_calibration(calibration_id)
    except W785Error:
        abort(404)
    assert_same_instrument(item, context)
    from services.w785_calibration_review_service import transition, W785ReviewError
    actor = get_current_user() or {}
    actor_id = str(actor.get('user_id') or actor.get('employee_id') or '').strip()
    if not actor_id:
        abort(403)
    action = str(request.form.get('action') or '').strip().upper()
    if action not in ('SUBMIT', 'APPROVE', 'REJECT', 'REVOKE_REQUEST', 'REVOKE_APPROVE', 'REVOKE_REJECT'):
        abort(400)
    if action in ('APPROVE', 'REJECT', 'REVOKE_APPROVE', 'REVOKE_REJECT') and not can_review_analysis():
        abort(403)
    try:
        state = transition(calibration_id, snapshot_id, action, actor_id,
            actor.get('employee_name') or actor.get('user_id'),
            reviewer=can_review_analysis(), reason=request.form.get('reason'),
            expected_sha256=request.form.get('expected_sha256',''))
        flash({'UNDER_REVIEW':'檢量線版本已送審。',
               'APPROVED':'檢量線版本核定完成；樣品正式放行仍未啟用。',
               'REJECTED':'檢量線版本已退回，原因已保存。',
                'REVOCATION_PENDING':'已提出撤銷核定申請；此版本暫停正式使用。',
                'REVOKED':'核定已撤銷；原快照與歷程完整保留，可重新建立新版本。'}[state] if action != 'REVOKE_REJECT' else '撤銷申請已駁回，恢復原已核定狀態。', 'success')
    except (W785ReviewError, ValueError) as exc:
        flash('檢量線審核未完成：' + str(exc), 'warning')
    return redirect(url_for('w785_calibration_bp.detail', calibration_id=calibration_id) + '#w785-overview')


@w785_calibration_bp.route('/analysis/w785/calibrations/<calibration_id>/revise-source', methods=['POST'])
@login_required
def revise_source(calibration_id):
    from services.w785_raw_revision_service import revise
    _check_csrf()
    context=selected_context()
    actor=get_current_user() or {}
    actor_id=str(actor.get('user_id') or actor.get('employee_id') or '')
    try:
        item=get_calibration(calibration_id)
        assert_same_instrument(item,context)
        uploads={}
        for slot in ['std'+str(i) for i in range(1,7)]+['icv']:
            f=request.files.get(slot)
            if f and f.filename:
                uploads[slot]=(f.filename,f.read(1024*1024+1))
        root=current_app.root_path
        method=load_method(os.path.join(root,'data','Phyon_Method_Settings.csv'))
        mapping=load_mapping(os.path.join(root,'data','Phyon_W785_Compound_Map.csv'))
        revise(calibration_id,actor_id,request.form.get('reason'),request.form.get('expected_raw'),request.form.get('expected_snapshot'),uploads,method,mapping)
        flash('原始資料修正及重新計算完成，請重新送審。','success')
    except (W785Error,W785CalculationError,OSError,ValueError) as exc:
        flash('原始資料修正未完成：'+str(exc),'warning')
    return redirect(url_for('w785_calibration_bp.detail',calibration_id=calibration_id)+'#w785-overview')


# Stage06B.3A: read-only IS/SS monitoring, same ownership and instrument guards.
@w785_calibration_bp.route('/analysis/w785/samples/quality', methods=['GET'])
@login_required
def samples_quality_index():
    from services.w785_sample_service import list_batches
    context = selected_context()
    actor = get_current_user() or {}
    user_id = str(actor.get('user_id') or actor.get('employee_id') or '').strip()
    if not user_id:
        abort(403)
    return render_template('methods/w785_quality.html', instrument=context,
        batches=list_batches(context['instrument_id'], user_id), batch=None,
        nav_cal_id=None, local_minute=_w785_local_minute, active_page='analysis_method')


@w785_calibration_bp.route('/analysis/w785/samples/<batch_id>/quality/print', methods=['GET'], defaults={'print_view': True}, endpoint='samples_quality_print')
@w785_calibration_bp.route('/analysis/w785/samples/<batch_id>/quality', methods=['GET'])
@login_required
def samples_quality_detail(batch_id, print_view=False):
    from services.w785_sample_service import get_batch, W785SampleError
    from services.w785_result_service import list_results
    from services.w785_calculation_service import calculation_table
    from services.w785_quality_service import quality_view
    from database import SessionLocal
    from sqlalchemy import select
    import hashlib, json
    context = selected_context()
    actor = get_current_user() or {}
    user_id = str(actor.get('user_id') or actor.get('employee_id') or '').strip()
    if not user_id:
        abort(403)
    try:
        batch = get_batch(batch_id, context['instrument_id'], user_id)
        calibration = get_calibration(batch['calibration_id'])
    except (W785SampleError, W785Error):
        abort(404)
    assert_same_instrument(calibration, context)
    if batch['status'] in ('UNDER_REVIEW','APPROVED') and request.method=='GET':
        from services.w785_report_review_service import active_id
        ident=active_id(batch_id,context['instrument_id'],user_id)
        if not ident: abort(409)
        if not print_view: return redirect(url_for('w785_calibration_bp.sample_report_review_detail',submission_id=ident))
        if request.args.get('check')=='1': return {'ok':True},200
        return redirect(url_for('w785_calibration_bp.sample_report_document',submission_id=ident,kind='quality'))
    histories = list_results(batch_id, user_id)
    requested = request.args.get('result_id')
    history = next((h for h in histories if str(h['result_id']) == requested), None) if requested else (histories[0] if histories else None)
    if requested and history is None:
        abort(404)
    history_read_only=bool(history and not _current_sample_result(histories,history['result_id']))
    source = None
    if history:
        result = history['result']
        db = SessionLocal()
        try:
            row = db.execute(select(calculation_table).where(
                calculation_table.c.CALIBRATION_ID == batch['calibration_id'],
                calculation_table.c.SNAPSHOT_ID == result.get('calibration_snapshot_id'))).mappings().first()
            if row:
                raw = bytes(row['PAYLOAD'])
                digest = hashlib.sha256(raw).hexdigest()
                if digest == row['INPUT_SHA256'] == result.get('calibration_snapshot_sha256'):
                    source = json.loads(raw.decode('utf-8'))
        finally:
            db.close()
    if history:
        from services.w785_result_service import _semantic_hash
        if (_semantic_hash(history['result']) != history['input_sha256'] or
                history['result'].get('batch_id') != batch_id or
                history['result'].get('calibration_id') != batch['calibration_id'] or
                history['result'].get('instrument_id') != context['instrument_id']):
            source=None
    plan=None
    if history and source:
        from services.w785_report_selection import get_saved
        from services.w785_report_recommendation import project
        from sqlalchemy.exc import SQLAlchemyError
        try:
            plan=project(current_app.root_path,batch,history['result_id'],history['result'],get_saved([history],user_id))
        except (SQLAlchemyError,ValueError,KeyError,TypeError,OSError):
            plan=None
    view = quality_view(batch, history['result'] if history else {}, source, plan)
    from services.w785_bfb_service import read_checks
    from services.w785_bfb_coverage_service import eligible_role, coverage, legacy_bfb
    from database import DATABASE_TYPE
    mode = calibration.get('acquisition_mode', 'UNKNOWN')
    bfb = read_checks(batch_id)
    bfb_view = coverage(batch, mode, bfb)
    bfb_ids = {str(f['file_id']) for f in batch['files'] if eligible_role(mode, f['role'])}
    primary_ids = [r['file_id'] for g in view['groups'] for r in g['rows']
                   if not r['shared'] and r['raw_exists'] and r['file_id'] in bfb_ids]
    if print_view:
        from services.report_setting_service import load_report_setting
        from datetime import timedelta
        # Printing is read-only and uses exactly the same saved result as 2-4.
        try:
            setting, error = load_report_setting({'REPORT_CODE': 'W785_QUALITY'})
            if error or not setting:
                raise ValueError(error or '缺少 W785_QUALITY 報表設定。')
            required = ('COMPANY_NAME','FORM_TITLE','DOC_NO','REVISION','ISSUE_DATE','EFFECTIVE_DATE')
            if any(not str(setting.get(k) or '').strip() for k in required):
                raise ValueError('W785_QUALITY 文件管制欄位不完整。')
            effective = str(setting['EFFECTIVE_DATE']).strip()
            try:
                effective_date = datetime.strptime(effective, '%Y-%m-%d').date()
            except ValueError:
                effective_date = datetime.strptime(effective, '%Y/%m/%d').date()
            if effective_date > (datetime.utcnow()+timedelta(hours=8)).date():
                raise ValueError('W785_QUALITY 文件尚未生效。')
            if history_read_only: raise ValueError('歷史計算紀錄僅供查閱，不得列印現行作業紀錄。')
            if not history or not source:
                raise ValueError('請選擇具有可核對檢量線快照的樣品試算版本。')
            if bfb is None:
                raise ValueError('BFB 資料表尚未初始化。')
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            if request.args.get('check') == '1':
                return {'ok': False, 'message': str(exc)}, 422
            flash(str(exc), 'warning')
            return redirect(url_for('w785_calibration_bp.samples_quality_detail', batch_id=batch_id,
                **({'result_id': str(history['result_id'])} if history else {})))
        if request.args.get('check') == '1':
            return {'ok': True}, 200
        setting = dict(setting)
        setting['REVISION'] = _w785_document_revision(setting['REVISION'])
        def css_string(value):
            return '"' + ''.join('\\%06x' % ord(c) for c in str(value)) + '"'
        header_css = {'company':css_string(setting['COMPANY_NAME']),
                      'document':css_string(setting['DOC_NO']+' 版次：'+setting['REVISION']),
                      'issue':css_string('發行日期：'+setting['ISSUE_DATE'])}
        label = str(calibration.get('calibrated_at') or '')[:10]+'｜'+str(calibration.get('acquisition_mode') or 'UNKNOWN')+'｜'+str(calibration.get('instrument_model') or '')
        return render_template('methods/w785_quality_print.html', error_message=None,
            batch=batch, instrument=context, history=history, quality=view, bfb=bfb, bfb_ids=bfb_ids, bfb_view=bfb_view,
            report_setting=setting, header_css=header_css, calibration_label=label,
            local_minute=_w785_local_minute)
    bfb_editable = (not history_read_only and bfb is not None and DATABASE_TYPE in ('sqlite', 'firebird') and batch['status'] == 'RAW_CAPTURE_UNVERIFIED'
                    and bool(bfb_ids) and len(primary_ids)==len(bfb_ids) and set(primary_ids)==bfb_ids
                    and not any(legacy_bfb(f) for f in batch['files']))
    return render_template('methods/w785_quality.html', instrument=context, batch=batch,
        histories=histories, history=history, history_read_only=history_read_only, quality=view, nav_cal_id=batch['calibration_id'],
        bfb=bfb, bfb_editable=bfb_editable, bfb_ids=bfb_ids, bfb_view=bfb_view, csrf_token=_csrf(),
        local_minute=_w785_local_minute, active_page='analysis_method')


@w785_calibration_bp.route('/analysis/w785/samples/<batch_id>/quality/bfb', methods=['POST'])
@login_required
def samples_bfb_save(batch_id):
    from services.w785_sample_service import get_batch, W785SampleError
    from services.w785_bfb_service import save_checks, BFBError
    from services.w785_result_service import list_results
    _check_csrf()
    context = selected_context()
    actor = get_current_user() or {}
    user_id = str(actor.get('user_id') or actor.get('employee_id') or '').strip()
    if not user_id: abort(403)
    try:
        batch = get_batch(batch_id, context['instrument_id'], user_id)
        assert_same_instrument(get_calibration(batch['calibration_id']), context)
    except (W785SampleError, W785Error):
        abort(404)
    result_id = request.form.get('result_id') or ''
    histories=list_results(batch_id,user_id)
    # BFB is batch-level, and may be saved before any sample calculation exists.
    if (histories or result_id) and not _current_sample_result(histories,result_id):
        abort(409)
    ids = request.form.getlist('file_id')
    if len(ids) != len(set(ids)): abort(400)
    submitted = {}
    for ident in ids:
        values = request.form.getlist('bfb_'+ident)
        revisions = request.form.getlist('rev_'+ident)
        if len(values)!=1 or len(revisions)!=1: abort(400)
        submitted[ident]=(values[0],revisions[0])
    try:
        n=save_checks(batch_id,context['instrument_id'],user_id,submitted,request.form.get('reason'))
        flash('BFB 確認已保存（異動 %d 筆）；涵蓋結果依已保存確認重新評估。' % n,'success')
    except BFBError as exc:
        flash(str(exc),'warning')
    return redirect(url_for('w785_calibration_bp.samples_quality_detail',batch_id=batch_id,**({'result_id':result_id} if result_id else {})))


# Stage06A8: read-only calibration print, pinned to exact scientific bytes.
@w785_calibration_bp.route('/analysis/w785/calibrations/<calibration_id>/versions/<snapshot_id>/print/<kind>', methods=['GET'])
@login_required
def calibration_print(calibration_id, snapshot_id, kind):
    import hashlib, json
    from datetime import timedelta
    from sqlalchemy import select
    from database import SessionLocal
    from services.w785_calculation_service import calculation_table
    from services.report_setting_service import load_report_setting
    codes = {'rf':'W785_CAL_RF','rt':'W785_CAL_RT','icv':'W785_CAL_CHECK'}
    if kind not in codes: abort(404)
    context = selected_context()
    actor = get_current_user() or {}
    if not (actor.get('user_id') or actor.get('employee_id')): abort(403)
    try:
        item = get_calibration(calibration_id)
    except W785Error:
        abort(404)
    assert_same_instrument(item, context)
    try:
        db = SessionLocal()
        try:
            row = db.execute(select(calculation_table).where(calculation_table.c.CALIBRATION_ID==calibration_id, calculation_table.c.SNAPSHOT_ID==snapshot_id)).mappings().first()
            if not row: raise ValueError('找不到指定計算版本。')
            raw = bytes(row['PAYLOAD'])
            digest = hashlib.sha256(raw).hexdigest()
            if digest != row['INPUT_SHA256'] or digest != request.args.get('sha') or row['STATUS'] != request.args.get('status'):
                raise ValueError('計算版本或審核狀態已變更，請重新整理。')
            if row['STATUS'] not in ('CALCULATED_UNAPPROVED','UNDER_REVIEW','APPROVED','REJECTED','REVOCATION_PENDING','REVOKED'):
                raise ValueError('此狀態不可列印。')
            snapshot = {k.lower():v for k,v in row.items() if k != 'PAYLOAD'}
            result = json.loads(raw.decode('utf-8'))
        finally:
            db.close()
        if result.get('format_version',0)<3 or (result.get('scientific_rounding') or {}).get('rt_mean_digits')!=3 or len(result.get('results') or [])!=65 or any(len(r.get('points') or [])!=6 for r in result['results']):
            raise ValueError('快照資料不完整或為舊版精度，請核對計算紀錄。')
        from services.w785_raw_revision_service import source_matches
        if not source_matches(result,item['payload']):
            raise ValueError('快照與目前原始資料不符，請核對修正歷程。')
        if kind=='icv' and any(not r.get('icv') or 'area' not in r['icv'] for r in result['results']):
            raise ValueError('ICV 快照資料不完整。')
        setting,error=load_report_setting({'REPORT_CODE':codes[kind]})
        if error or not setting: raise ValueError(error or '缺少報表設定。')
        if any(not str(setting.get(k) or '').strip() for k in ('COMPANY_NAME','FORM_TITLE','DOC_NO','REVISION','ISSUE_DATE','EFFECTIVE_DATE')):
            raise ValueError('文件管制欄位不完整。')
        effective=datetime.strptime(setting['EFFECTIVE_DATE'].strip().replace('/','-'),'%Y-%m-%d').date()
        if effective>(datetime.utcnow()+timedelta(hours=8)).date(): raise ValueError('文件尚未生效。')
    except (OSError,ValueError,TypeError,KeyError) as exc:
        if request.args.get('check')=='1': return {'ok':False,'message':str(exc)},422
        flash(str(exc),'warning')
        return redirect(url_for('w785_calibration_bp.detail',calibration_id=calibration_id)+'#w785-'+kind)
    if request.args.get('check')=='1': return {'ok':True},200
    def css_string(value):
        return '"'+''.join('\\%06x'%ord(c) for c in str(value))+'"'
    header_css={'company':css_string(setting['COMPANY_NAME']),'document':css_string(setting['DOC_NO']+' 版次：'+setting['REVISION']),'issue':css_string('發行日期：'+setting['ISSUE_DATE'])}
    from services.w785_calibration_review_service import read_approved_scope
    scope = read_approved_scope(calibration_id,snapshot_id,digest,result) if snapshot['status'] in ('APPROVED','REVOCATION_PENDING','REVOKED') else None
    return render_template('methods/w785_calibration_print.html',approval_scope=scope,kind=kind,selected=item,snapshot=snapshot,result=result,report_setting=setting,header_css=header_css,local_minute=_w785_local_minute)


@w785_calibration_bp.route('/analysis/w785/samples/<batch_id>/calculation/<result_id>/<file_id>/print', methods=['GET'])
@login_required
def sample_record_print(batch_id, result_id, file_id):
    if request.args.get('check')=='1':
        return {'ok':False,'message':'檢驗紀錄請至 2-6 列印並送審。'},422
    abort(409,description='檢驗紀錄請至 2-6 列印並送審。')


# Stage06B.4A: read-only control inventory; no approval or database writes.
@w785_calibration_bp.route('/analysis/w785/samples/report', methods=['GET'], defaults={'report_view': True}, endpoint='samples_report_index')
@w785_calibration_bp.route('/analysis/w785/samples/qaqc', methods=['GET'])
@login_required
def samples_qaqc_index(report_view=False):
    from services.w785_sample_service import list_batches
    context=selected_context()
    actor=get_current_user() or {}
    user_id=str(actor.get('user_id') or actor.get('employee_id') or '').strip()
    if not user_id: abort(403)
    template = 'methods/w785_report_preview.html' if report_view else 'methods/w785_qaqc.html'
    return render_template(template,instrument=context,batch=None,batches=list_batches(context['instrument_id'],user_id),review_queue=[],nav_cal_id=None,active_page='analysis_method')


def _report_actor():
    context=selected_context()
    actor=get_current_user() or {}
    user_id=str(actor.get('user_id') or actor.get('employee_id') or '').strip()
    if not user_id: abort(403)
    return context,user_id


def _report_settings():
    from services.report_setting_service import load_report_setting
    from services.w785_report_review_service import canonical,sha
    from datetime import timedelta
    output={}
    for code in ('W785_SAMPLE_RESULT','W785_QUALITY'):
        setting,error=load_report_setting({'REPORT_CODE':code})
        if error or not setting: raise ValueError(error or '缺少報表設定：'+code)
        if any(not str(setting.get(k) or '').strip() for k in ('COMPANY_NAME','FORM_TITLE','DOC_NO','REVISION','ISSUE_DATE','EFFECTIVE_DATE')):
            raise ValueError('文件管制欄位不完整：'+code)
        if datetime.strptime(str(setting['EFFECTIVE_DATE']).strip().replace('/','-'),'%Y-%m-%d').date()>(datetime.utcnow()+timedelta(hours=8)).date():
            raise ValueError('文件尚未生效：'+code)
        setting=dict(setting); setting['REVISION']=_w785_document_revision(setting['REVISION'])
        output[code]=setting
    return output,sha(canonical(output))


def _report_label(calibration):
    return str(calibration.get('calibrated_at') or '')[:10]+'｜'+str(calibration.get('acquisition_mode') or 'UNKNOWN')+'｜'+str(calibration.get('instrument_model') or '')


def _render_frozen_reports(data,context):
    from services.w785_bfb_coverage_service import eligible_role
    settings,digest=_report_settings()
    batch=data['batch']; history=data['history']; source=data['source']; view=data['view']
    label=_report_label(data['calibration'])
    def header(setting):
        def css_string(value):
            return '"' + ''.join('\\%06x' % ord(c) for c in str(value)) + '"'
        return dict(company=css_string(setting['COMPANY_NAME']),document=css_string(setting['DOC_NO']+' 版次：'+setting['REVISION']),issue=css_string('發行日期：'+setting['ISSUE_DATE']))
    def report(samples):
        s=settings['W785_SAMPLE_RESULT']
        return render_template('methods/w785_report_print.html',error_message=None,report_setting=s,header_css=header(s),
            batch=batch,instrument=context,calibration_label=label,samples=samples,is_concentration=source.get('is_concentration_ug_l'),submitted_record=True)
    s=settings['W785_QUALITY']
    common=dict(error_message=None,report_setting=s,header_css=header(s),batch=batch,instrument=context,
                history=history,calibration_label=label,local_minute=_w785_local_minute,submitted_record=True)
    bfb_ids={str(f['file_id']) for f in batch['files'] if eligible_role(data['calibration'].get('acquisition_mode','UNKNOWN'),f['role'])}
    documents=dict(all=report(data['samples']),single={x['sample_id']:report([x]) for x in data['samples']},
        quality=render_template('methods/w785_quality_print.html',quality=data['quality'],bfb=data['bfb'],
            bfb_ids=bfb_ids,bfb_view=view['bfb'],**common),
        qaqc=render_template('methods/w785_qaqc_print.html',view=view,print_all=False,**common),
        qaqc_all=render_template('methods/w785_qaqc_print.html',view=view,print_all=True,**common))
    return documents,digest


@w785_calibration_bp.route('/analysis/w785/samples/<batch_id>/report',methods=['GET'],endpoint='samples_report_detail')
@login_required
def sample_report_preview(batch_id):
    from services.w785_report_review_service import project, active_id, listing
    from services.w785_sample_service import get_batch,W785SampleError
    context,actor=_report_actor()
    try: batch=get_batch(batch_id,context['instrument_id'],actor)
    except W785SampleError: abort(404)
    ident=active_id(batch_id,context['instrument_id'],actor)
    if ident:
        return redirect(url_for('w785_calibration_bp.sample_report_review_detail',submission_id=ident))
    if batch['status']!='RAW_CAPTURE_UNVERIFIED': abort(409)
    data=dict(batch=batch,history=None,view=None,samples=[],print_token=None,blockers=[],calibration={})
    error=None; setting_token=None
    try:
        data=project(current_app.root_path,batch_id,context,actor,request.args.get('result_id'))
        _,setting_token=_report_settings()
        _,ready=listing(context['instrument_id'],actor,False)
        if not ready: data['blockers'].append('送審資料表尚未初始化，請洽管理人員。')
    except (ValueError,TypeError,KeyError,OSError) as exc:
        error=str(exc)
    from flask import make_response
    response = make_response(render_template('methods/w785_report_preview.html',instrument=context,batch=batch,
        history=data['history'],view=data['view'],samples=data['samples'],error=error,blockers=data['blockers'],
        calibration_label=_report_label(data['calibration']), print_token=data['print_token'],setting_token=setting_token,
        csrf_token=_csrf(),nav_cal_id=batch['calibration_id'],active_page='analysis_method'))
    response.headers['Cache-Control'] = 'no-store'
    return response


@w785_calibration_bp.route('/analysis/w785/samples/<batch_id>/report/submit',methods=['POST'])
@login_required
def sample_report_submit(batch_id):
    from services.w785_report_review_service import submit
    _check_csrf()
    context,actor=_report_actor()
    result_id=str(request.form.get('result_id') or '')
    if not result_id: abort(400)
    try:
        ident=submit(current_app.root_path,batch_id,context,actor,result_id,request.form.get('expected'),
            lambda data:_render_frozen_reports(data,context),request.form.get('setting_token'))
    except (ValueError,TypeError,KeyError,OSError) as exc:
        flash(str(exc),'warning')
        if request.headers.get('X-W785-Submit') == '1':
            from flask import jsonify
            return jsonify(ok=False),409
        return redirect(url_for('w785_calibration_bp.samples_report_detail',batch_id=batch_id),code=303)
    flash('已送審，整批檢驗紀錄已鎖定。','success')
    detail_url = url_for('w785_calibration_bp.sample_report_review_detail',submission_id=ident)
    print_url = url_for('w785_calibration_bp.sample_report_document',submission_id=ident,kind='all')
    if request.headers.get('X-W785-Submit') == '1':
        from flask import jsonify
        return jsonify(ok=True, review_url=detail_url, print_url=print_url)
    return redirect(detail_url,code=303)


@w785_calibration_bp.route('/analysis/w785/samples/<batch_id>/report/print',methods=['GET'],endpoint='samples_report_print')
@login_required
def sample_report_legacy_print(batch_id):
    # The historical draft GET endpoint must never bypass submission.
    from services.w785_report_review_service import active_id
    context,actor=_report_actor()
    ident=active_id(batch_id,context['instrument_id'],actor)
    if not ident: abort(409,description='請先完成 2-6 列印並送審。')
    return redirect(url_for('w785_calibration_bp.sample_report_review_detail',submission_id=ident))


@w785_calibration_bp.route('/analysis/w785/samples/report/reviews',methods=['GET'])
@login_required
def sample_report_reviews():
    from services.w785_report_review_service import listing
    context,actor=_report_actor()
    rows,ready=listing(context['instrument_id'],actor,can_review_analysis())
    return render_template('methods/w785_report_review.html',instrument=context,rows=rows,ready=ready,
        submission=None,active_page='analysis_method',nav_cal_id=None,local_minute=_w785_local_minute)


def _read_submission(submission_id):
    from services.w785_report_review_service import read
    from services.w785_basic_integration import preview_enabled
    if not preview_enabled(): abort(403)
    user=get_current_user() or {}
    actor=str(user.get('user_id') or user.get('employee_id') or '').strip()
    if not actor: abort(403)
    # Instrument is bound to the stored, verified submission, never the request.
    try: row,doc,history=read(submission_id,None,actor,can_review_analysis())
    except PermissionError: abort(403)
    except ValueError: abort(409,description='送審定稿不存在或證據待核對。')
    context={'instrument_id':row['instrument_id']}
    return context,actor,row,doc,history


@w785_calibration_bp.route('/analysis/w785/samples/report/reviews/<submission_id>',methods=['GET'])
@login_required
def sample_report_review_detail(submission_id):
    from services.w785_report_review_service import review_time_evidence, correction_context
    from flask import make_response
    context,actor,row,doc,history=_read_submission(submission_id)
    independent=can_review_analysis() and actor!=row['owner_id']
    last_decision=next((e for e in reversed(history) if e['action'] in ('APPROVE','REJECT','REOPEN')),None)
    can_correct=False
    correction_error=None
    if row['status']=='REJECTED' and actor==row['owner_id']:
        try:
            correction_context(submission_id,actor)
            can_correct=True
        except (ValueError,TypeError,KeyError,PermissionError) as exc:
            correction_error=str(exc)
    response=make_response(render_template('methods/w785_report_review.html',instrument=context,submission=row,record=doc,events=history,
        last_decision=last_decision,can_correct=can_correct,correction_error=correction_error,
        time_evidence=review_time_evidence(doc['evidence']),
        can_review=independent and row['status']=='UNDER_REVIEW',
        can_reopen=independent and row['status']=='APPROVED',
        is_owner=actor==row['owner_id'],csrf_token=_csrf(),local_minute=_w785_local_minute,
        can_return_w785=(str((session.get('basic_info_form') or {}).get('method_code') or '').upper()=='W785'
            and str((session.get('basic_info_form') or {}).get('instrument_id') or '')==row['instrument_id']),
        active_page='analysis_records',nav_cal_id=None))
    response.headers['Cache-Control']='no-store'
    return response


@w785_calibration_bp.route('/analysis/w785/samples/report/reviews/<submission_id>/correct',methods=['POST'])
@login_required
def sample_report_correct(submission_id):
    from services.w785_report_review_service import correction_context
    _check_csrf()
    _,actor,row,_,_=_read_submission(submission_id)
    if actor!=row['owner_id']: abort(403)
    try:
        saved=correction_context(submission_id,actor)
        calibration=get_calibration(saved['calibration_id'])
    except (ValueError,TypeError,KeyError,W785Error) as exc:
        flash('無法進入修正：'+str(exc),'warning')
        return redirect(url_for('w785_calibration_bp.sample_report_review_detail',submission_id=submission_id),code=303)
    except PermissionError:
        abort(403)
    # Restore only trusted database-derived context. Reuse the same live
    # method/instrument CSV validation as normal Basic Info entry.
    previous=session.get('basic_info_form')
    form=dict(ctrl_year=saved['ctrl_year'],category=saved['category'],
        exam_name='揮發性有機化合物',method_code='W785',
        instrument_id=saved['instrument_id'],instrument_model=saved['instrument_model'],
        analysis_start_date=saved['analysis_start_date'],analysis_end_date=saved['analysis_end_date'],
        form_date='',selected_exam_no='',wavelength='')
    session['basic_info_form']=form
    try:
        context=selected_context()
        assert_same_instrument(calibration,context)
        if (context['instrument_id']!=saved['instrument_id']
                or context['instrument_model'].strip().casefold()!=saved['instrument_model'].strip().casefold()):
            abort(409,description='原批次儀器與目前設備設定不符。')
    except Exception:
        if previous is None:
            session.pop('basic_info_form',None)
        else:
            session['basic_info_form']=previous
        raise
    form['instrument_model']=context['instrument_model']
    session['basic_info_form']=form
    session['w785_selected_calibration_id']=saved['calibration_id']
    session['w785_selected_instrument_id']=context['instrument_id']
    flash('已恢復原 W785 批次，可進行修正。','success')
    return redirect(url_for('w785_calibration_bp.samples_calculation_detail',batch_id=saved['batch_id']),code=303)


@w785_calibration_bp.route('/analysis/w785/samples/report/reviews/<submission_id>/document/<kind>',methods=['GET'])
@login_required
def sample_report_document(submission_id,kind):
    from flask import make_response
    context,actor,row,doc,history=_read_submission(submission_id)
    if row['status'] not in ('UNDER_REVIEW','APPROVED'): abort(409,description='已退回或封存定稿不得補印。')
    if kind=='single':
        html=doc['documents']['single'].get(request.args.get('sample_id',''))
    elif kind in ('all','quality','qaqc','qaqc_all'):
        html=doc['documents'][kind]
    else: abort(404)
    if not html: abort(404)
    electronic=request.args.get('review')=='1'
    if electronic:
        # Presentation only. Persisted HTML and SHA-256 remain untouched.
        style='<style>.actions{display:none!important}body{max-width:none!important;padding:8px!important} </style>'
        html=html.replace('</head>',style+'</head>',1)
    response=make_response(html)
    response.headers['Cache-Control']='no-store'
    if electronic:
        response.headers['Content-Security-Policy']="default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'self'; sandbox"
    return response


@w785_calibration_bp.route('/analysis/w785/samples/report/reviews/<submission_id>/decision',methods=['POST'])
@login_required
def sample_report_decision(submission_id):
    from services.w785_report_review_service import review
    _check_csrf()
    if not can_review_analysis(): abort(403)
    context,actor,row,doc,history=_read_submission(submission_id)
    if actor==row['owner_id']: abort(403)
    try:
        review(submission_id,context['instrument_id'],actor,True,request.form.get('action'),
               request.form.get('expected'),request.form.get('reason'))
        flash('審核結果已保存。' if request.form.get('action')=='APPROVE' else '已退回原分析人員修正，舊定稿及審核歷程保留。','success')
    except (ValueError,TypeError,KeyError) as exc:
        flash(str(exc),'warning')
    return redirect(url_for('w785_calibration_bp.sample_report_review_detail',submission_id=submission_id))


@w785_calibration_bp.route('/analysis/w785/samples/<batch_id>/qaqc/print', methods=['GET'], defaults={'print_view': True}, endpoint='samples_qaqc_print')
@w785_calibration_bp.route('/analysis/w785/samples/<batch_id>/qaqc', methods=['GET','POST'])
@login_required
def samples_qaqc_detail(batch_id, print_view=False):
    from services.w785_sample_service import get_batch,W785SampleError
    from services.w785_result_service import list_results,_semantic_hash,_snapshot
    from services.w785_qaqc_inventory import inventory
    context=selected_context()
    actor=get_current_user() or {}
    user_id=str(actor.get('user_id') or actor.get('employee_id') or '').strip()
    if not user_id: abort(403)
    requested=request.form.get('result_id') if request.method=='POST' else request.args.get('result_id')
    if print_view and (not requested or request.args.get('scope', 'report') not in ('report','all')):
        abort(400, description='請從目前 2-5 計算紀錄選擇列印範圍。')
    owner=user_id
    try:
        batch=get_batch(batch_id,context['instrument_id'],owner)
    except W785SampleError: abort(404)
    try:
        calibration=get_calibration(batch['calibration_id'])
        assert_same_instrument(calibration,context)
    except W785Error: abort(404)
    if batch['status'] in ('UNDER_REVIEW','APPROVED') and request.method=='GET':
        from services.w785_report_review_service import active_id
        ident=active_id(batch_id,context['instrument_id'],user_id)
        if not ident: abort(409)
        if not print_view: return redirect(url_for('w785_calibration_bp.sample_report_review_detail',submission_id=ident))
        if request.args.get('check')=='1': return {'ok':True},200
        return redirect(url_for('w785_calibration_bp.sample_report_document',submission_id=ident,kind=('qaqc_all' if request.args.get('scope')=='all' else 'qaqc')))
    histories=list_results(batch_id,owner)
    if owner!=user_id: histories=[h for h in histories if str(h['result_id'])==requested]
    if request.method=='POST':
        _check_csrf()
        if not requested: abort(400)
    history=next((h for h in histories if str(h['result_id'])==requested),None) if requested else (histories[0] if histories else None)
    if requested and not history: abort(404)
    history_read_only=bool(history and not _current_sample_result(histories,history['result_id']))
    if (request.method=='POST' or print_view) and history_read_only: abort(409)
    view=None; error=None
    if history:
        try:
            result=history['result']
            if _semantic_hash(result)!=history['input_sha256'] or result.get('batch_id')!=batch_id or result.get('calibration_id')!=batch['calibration_id'] or result.get('instrument_id')!=context['instrument_id']:
                raise ValueError('樣品快照雜湊或歸屬不符。')
            source=_snapshot(batch['calibration_id'],result['calibration_snapshot_id'])
            if source['_source_snapshot_sha256']!=result.get('calibration_snapshot_sha256'): raise ValueError('檢量線快照雜湊不符。')
            from services.w785_spike_settings import read_settings, save_setting
            from database import DATABASE_TYPE
            settings=read_settings(str(history['result_id']))
            editable=(not history_read_only and owner==user_id and settings is not None and DATABASE_TYPE in ('sqlite', 'firebird') and batch['status']=='RAW_CAPTURE_UNVERIFIED' and history['status']=='SAMPLE_CALCULATED_UNAPPROVED')
            view=inventory(batch,result,source,os.path.join(current_app.root_path,'data'),settings)
            view['spike_ready']=settings is not None
            view['spike_editable']=editable
            if request.method=='POST':
                ms_id=str(request.form.get('ms_file_id') or '')
                check=view['repeat'].get(ms_id)
                if not editable or not check or not check['spike_editable'] or not check['refs']['MS'] or check['refs']['MS']['file_id']!=ms_id:
                    abort(403)
                if request.form.get('expected_sha')!=history['input_sha256']: abort(409)
                save_setting(batch_id,context['instrument_id'],user_id,str(history['result_id']),history['input_sha256'],ms_id,request.form.get('spike'),request.form.get('revision',''),request.form.get('reason'))
                flash('MS／MSD 共用添加量已保存。','success')
                return redirect(url_for('w785_calibration_bp.samples_qaqc_detail',batch_id=batch_id,result_id=history['result_id'])+'#spike-'+ms_id)
            from services.w785_ccv_screen import ccv_screen
            view['ccv']=ccv_screen(batch,result,source)
            from services.w785_bfb_service import read_checks
            from services.w785_bfb_coverage_service import coverage
            mode=calibration.get('acquisition_mode','UNKNOWN')
            if source.get('acquisition_mode') != mode:
                mode='UNKNOWN'
            view['bfb']=coverage(batch,mode,read_checks(batch_id))
            from services.w785_rt_technical_service import projection
            view['rt_technical']=projection(batch,result,source,calibration,view,history,os.path.join(current_app.root_path,'data'),user_id,can_review_analysis())
            from services.w785_qaqc_gate_service import evaluate_gate
            # Same persisted owner/result choices as 2-3; never trust browser inputs.
            from services.w785_report_selection import get_saved
            from sqlalchemy.exc import SQLAlchemyError
            try:
                from services.w785_report_recommendation import recommendations
                view['report_selection']=recommendations(current_app.root_path,history['result_id'],result,source,
                    view['rows'],get_saved([history],owner),view.get('digest'))
            except (SQLAlchemyError, ValueError, OSError, KeyError, TypeError) as exc:
                view['report_selection']=None
                view['report_selection_error']=str(exc)
            view['gate']=evaluate_gate(batch,result,source,calibration,view)
        except (ValueError,KeyError,TypeError,OSError) as exc:
            error=str(exc)
            if request.method=='POST':
                flash(error,'warning')
                return redirect(url_for('w785_calibration_bp.samples_qaqc_detail',batch_id=batch_id,result_id=history['result_id']))
            view=None
    if request.method=='POST': abort(400)
    if print_view:
        from services.report_setting_service import load_report_setting
        from datetime import timedelta
        try:
            if not history or not view or not view.get('gate'):
                raise ValueError(error or '請先完成樣品計算並取得 QA/QC 查核資料。')
            if not _current_sample_result(list_results(batch_id, owner), history['result_id']):
                raise ValueError('目前計算紀錄已變更，請重新整理 2-5。')
            setting, setting_error = load_report_setting({'REPORT_CODE': 'W785_QUALITY'})
            if setting_error or not setting:
                raise ValueError(setting_error or '缺少 W785_QUALITY 報表設定。')
            required = ('COMPANY_NAME','FORM_TITLE','DOC_NO','REVISION','ISSUE_DATE','EFFECTIVE_DATE')
            if any(not str(setting.get(k) or '').strip() for k in required):
                raise ValueError('W785_QUALITY 文件管制欄位不完整。')
            effective = str(setting['EFFECTIVE_DATE']).strip()
            try:
                effective_date = datetime.strptime(effective, '%Y-%m-%d').date()
            except ValueError:
                effective_date = datetime.strptime(effective, '%Y/%m/%d').date()
            if effective_date > (datetime.utcnow()+timedelta(hours=8)).date():
                raise ValueError('W785_QUALITY 文件尚未生效。')
            requested_all = request.args.get('scope','report') == 'all'
            if not requested_all and not view['gate'].get('scope_valid'):
                raise ValueError('出具範圍待核對，請先確認 2-3；如需保留查核資料請選擇全測項列印。')
            setting = dict(setting)
            setting['REVISION'] = _w785_document_revision(setting['REVISION'])
        except (OSError, ValueError, AttributeError, TypeError, KeyError) as exc:
            return render_template('methods/w785_qaqc_print.html', error_message=str(exc),
                batch=batch, history=history), 422
        def css_string(value):
            return '"' + ''.join('\\%06x' % ord(c) for c in str(value)) + '"'
        header_css = {'company':css_string(setting['COMPANY_NAME']),
                      'document':css_string(setting['DOC_NO']+' 版次：'+setting['REVISION']),
                      'issue':css_string('發行日期：'+setting['ISSUE_DATE'])}
        label = str(calibration.get('calibrated_at') or '')[:10]+'｜'+str(calibration.get('acquisition_mode') or 'UNKNOWN')+'｜'+str(calibration.get('instrument_model') or '')
        return render_template('methods/w785_qaqc_print.html', error_message=None,
            batch=batch, instrument=context, history=history, view=view, report_setting=setting,
            header_css=header_css, calibration_label=label, print_all=requested_all,
            local_minute=_w785_local_minute)
    return render_template('methods/w785_qaqc.html',instrument=context,batch=batch,histories=histories,history=history,history_read_only=history_read_only,view=view,error=error,rt_review_only=(owner!=user_id),nav_cal_id=batch['calibration_id'],local_minute=_w785_local_minute,csrf_token=_csrf(),active_page='analysis_method')


@w785_calibration_bp.route('/analysis/w785/samples/<batch_id>/qaqc/rt-review',methods=['POST'])
@login_required
def samples_rt_review(batch_id):
    from services.w785_rt_technical_service import transition, WRITE_ACTIONS
    _check_csrf()
    context=selected_context()
    actor=get_current_user() or {}
    user_id=str(actor.get('user_id') or actor.get('employee_id') or '').strip()
    if not user_id: abort(403)
    action=str(request.form.get('rt_action') or '').upper()
    result_id=str(request.form.get('result_id') or '').strip()
    if not result_id or action not in WRITE_ACTIONS: abort(400)
    reviewer=can_review_analysis()
    try:
        count=transition(batch_id,result_id,context['instrument_id'],user_id,reviewer,action,
            request.form.getlist('rt_item'),request.form.get('reason'),request.form.get('evidence_reference'),
            request.form.getlist('rt_checks'),os.path.join(current_app.root_path,'data'))
        flash(('已保存確認' if action=='CONFIRM' else '已撤銷確認')+'（'+str(count)+' 項）。','success')
    except (ValueError,KeyError,TypeError,OSError) as exc:
        flash('技術確認未完成：'+str(exc),'warning')
    return redirect(url_for('w785_calibration_bp.samples_qaqc_detail',batch_id=batch_id,result_id=result_id)+'#rt-technical')
