"""Shared compound-map CSV validation, preview and administrative publication."""
import hashlib
import json
import os
import secrets
import time
from datetime import datetime
from pathlib import Path

from flask import Blueprint, current_app, flash, redirect, render_template, request, session, url_for
from auth_session import login_required, get_current_user, can_manage_performance_control
from services.compound_map_import_service import (
    CompoundMapError, MAX_BYTES, validate, diff, target_path, write_atomic,
    _parse_legacy,
)

compound_map_import_bp=Blueprint('compound_map_import_bp',__name__)
STAGE_KEY='compound_map_import_stage'
CSRF_KEY='compound_map_import_csrf'

@compound_map_import_bp.before_app_request
def seed_csrf():
    if request.path.endswith('-import'):
        session.setdefault(CSRF_KEY,secrets.token_urlsafe(32))


def _csrf():
    token=str(session.get(CSRF_KEY) or '')
    supplied=str(request.form.get('compound_map_csrf') or '')
    if not token or not secrets.compare_digest(token,supplied):
        raise CompoundMapError('驗證碼逾期，請重新整理檢紀資料管理頁面。')


def _stage_dir():
    path=Path(current_app.instance_path)/'compound_map_pending'
    path.mkdir(parents=True,exist_ok=True)
    return path


def _display(error=None,preview=None,success=None):
    return render_template('control_import.html',active_page='control',
                           compound_map_error_message=error,compound_map_success_message=success,
                           compound_map_preview=preview)


def _check_review_status(candidate,original):
    # Import alone must never grant previously unapproved chemical identity regulatory approval.
    old={}
    if original:
        _,rows=_parse_legacy(original)
        old={str(r.get('COMPOUND_ID') or '').strip():str(r.get('REVIEW_STATUS') or '').strip().upper() for r in rows}
    for r in candidate['rows']:
        identity=str(r.get('COMPOUND_ID') or '').strip()
        status=str(r.get('REVIEW_STATUS') or '').strip().upper()
        if status=='APPROVED' and old.get(identity)!='APPROVED':
            raise CompoundMapError(identity+'：不得利用 CSV 匯入將待核定化合物直接改為 APPROVED；請先完成化合物對照核定程序。')


@compound_map_import_bp.route('/compound-map-import',methods=['POST'])
@login_required
def compound_map_import():
    try:
        _csrf()
        user=get_current_user() or {}
        owner=str(user.get('user_id') or '').strip()
        if not owner:raise CompoundMapError('無法取得操作者帳號。')
        action=str(request.form.get('compound_map_action') or '').strip().lower()
        if action=='validate':
            uploaded=request.files.get('compound_map_csv_file')
            if not uploaded or not uploaded.filename or not uploaded.filename.lower().endswith('.csv'):
                raise CompoundMapError('請上傳化合物設定 CSV。')
            raw=uploaded.stream.read(MAX_BYTES+1)
            method=str(request.form.get('compound_map_method') or '').strip().upper()
            candidate=validate(raw,method)
            path=target_path(current_app.root_path,candidate['method'])
            before=path.read_bytes() if path.exists() else None
            _check_review_status(candidate,before)
            changes=diff(candidate,before)
            token=secrets.token_hex(24)
            staged=_stage_dir()/(token+'.csv')
            # Unique random filename; no user-supplied path.
            with open(staged,'xb') as h:h.write(raw)
            session[STAGE_KEY]={'token':token,'method':candidate['method'],'hash':candidate['sha256'],
                 'before':changes['before_sha'],'user':owner,'created':int(time.time())}
            return _display(preview=dict(method=candidate['method'],count=candidate['count'],
                sha256=candidate['sha256'],changes=changes,token=token),success='CSV 驗證通過；尚未正式發布。')
        if action=='publish':
            if not can_manage_performance_control():
                raise CompoundMapError('正式發布需要 MANAGE_PERFORMANCE_CONTROL 權限。')
            stage=session.get(STAGE_KEY) or {}
            token=str(request.form.get('compound_map_token') or '')
            if not stage or not token or not secrets.compare_digest(token,str(stage.get('token') or '')):
                raise CompoundMapError('待發布資料已失效，請重新驗證 CSV。')
            if int(time.time())-int(stage.get('created') or 0)>3600 or stage.get('user')!=owner:
                raise CompoundMapError('驗證資料超過 1 小時或使用者不符，請重新驗證。')
            staged=_stage_dir()/(token+'.csv')
            raw=staged.read_bytes()
            candidate=validate(raw,str(stage['method']))
            if not secrets.compare_digest(candidate['sha256'],str(stage['hash'])):
                raise CompoundMapError('待發布 CSV 的 SHA-256 不符。')
            path=target_path(current_app.root_path,candidate['method'])
            before=path.read_bytes() if path.exists() else None
            before_hash=hashlib.sha256(before).hexdigest() if before is not None else None
            if before_hash!=stage.get('before'):
                raise CompoundMapError('正式 CSV 在驗證後已變更，請重新驗證差異。')
            _check_review_status(candidate,before)
            # The current W785 calculation expects the same chemical identifiers and roles.
            # Block structural edits while the W785 schema/calculation is still specific to 65 items.
            if candidate['method']=='W785' and before:
                _,existing=_parse_legacy(before)
                oldmap={str(r.get('COMPOUND_ID') or '').strip():r for r in existing}
                newmap={str(r.get('COMPOUND_ID') or '').strip():r for r in candidate['rows']}
                # This stage only publishes new calibration-setting columns. All legacy
                # identity, parent mapping, review and reporting fields stay byte-for-byte
                # equivalent at the CSV-value level to avoid surprising active calculations.
                legacy_fields=[f for f in existing[0].keys() if f not in {'METHOD_CODE','CAL_START_STD','CAL_CONC_FACTOR'}]
                if oldmap.keys()!=newmap.keys() or any(
                    any(str(oldmap[k].get(f) or '').strip()!=str(newmap[k].get(f) or '').strip()
                        for f in legacy_fields) for k in oldmap):
                    raise CompoundMapError('本階段 W785 僅允許新增／修改 CAL_START_STD、CAL_CONC_FACTOR；既有對照、角色、核定及報告欄位須保持不變。')
            backup_dir=Path(current_app.root_path)/'backups'
            backup_dir.mkdir(parents=True,exist_ok=True)
            stamp=datetime.utcnow().strftime('%Y%m%d_%H%M%S_%f')
            backup=None
            if before is not None:
                backup=backup_dir/('CompoundMap_'+candidate['method']+'_'+stamp+'.csv')
                with open(backup,'xb') as f:f.write(before);f.flush();os.fsync(f.fileno())
            # Atomic replacement of canonical CSV; no DB alterations.
            write_atomic(path,raw)
            audit={'time_utc':datetime.utcnow().isoformat()+'Z','actor':owner,
                   'method':candidate['method'],'old_sha256':before_hash,
                   'new_sha256':candidate['sha256'],'backup':str(backup) if backup else None,
                   'count':candidate['count']}
            audit_path=backup_dir/'CompoundMap_Publish_Audit.jsonl'
            try:
                with open(audit_path,'a',encoding='utf-8') as f:
                    f.write(json.dumps(audit,ensure_ascii=False,sort_keys=True)+'\n');f.flush();os.fsync(f.fileno())
            except Exception:
                if before is None:
                    path.unlink(missing_ok=True)
                else:
                    write_atomic(path,before)
                raise CompoundMapError('發布歷程寫入失敗，已嘗試還原原設定；請聯絡管理員確認。')
            session.pop(STAGE_KEY,None)
            try:staged.unlink()
            except OSError:pass
            flash(candidate['method']+' 化合物設定正式發布成功；共 '+str(candidate['count'])+' 項，SHA-256：'+candidate['sha256'][:16]+'…','success')
            return redirect(url_for('control_import_bp.control_import'))
        raise CompoundMapError('無效操作。')
    except (CompoundMapError,OSError,KeyError,ValueError) as exc:
        return _display(error=str(exc)),400
    except Exception:
        current_app.logger.exception('Compound map import error')
        return _display(error='化合物設定匯入失敗，請查看伺服器錯誤記錄。'),500


# Stage05H-MAP3: Separate IS/SS identity review, not CSV import.
@compound_map_import_bp.route('/compound-map-review', methods=['GET'])
@login_required
def compound_map_review():
    from services.compound_map_review_service import review_rows, CompoundReviewError
    try:
        session.setdefault(CSRF_KEY, secrets.token_urlsafe(32))
        view = review_rows(current_app.root_path)
        return render_template(
            'control_import.html', active_page='control', compound_review=view)
    except CompoundReviewError as exc:
        return _display(error=str(exc)), 400


@compound_map_import_bp.route('/compound-map-review', methods=['POST'])
@login_required
def approve_compound_map_identity():
    from services.compound_map_review_service import approve, CompoundReviewError
    from flask import abort
    try:
        _csrf()
        if not can_manage_performance_control():
            abort(403)
        actor = get_current_user() or {}
        actor_id = str(actor.get('user_id') or actor.get('employee_id') or '').strip()
        if request.form.get('assert_verified') != 'yes':
            raise CompoundReviewError('請先確認已核對化合物身分與標準點資料。')
        compound_id = str(request.form.get('compound_id') or '').strip()
        sha = str(request.form.get('compound_sha256') or '').strip()
        result_sha = approve(current_app.root_path, compound_id, sha, actor_id,
                             actor.get('employee_name') or actor_id, request.form.get('review_reason'))
        flash('化合物身分確認完成：' + compound_id + '；新版 CSV SHA-256：' + result_sha[:16] + '…', 'success')
        return redirect(url_for('compound_map_import_bp.compound_map_review'))
    except CompoundReviewError as exc:
        flash('化合物對照未核定：' + str(exc), 'warning')
        return redirect(url_for('compound_map_import_bp.compound_map_review'))
