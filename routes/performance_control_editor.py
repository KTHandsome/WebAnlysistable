# -*- coding: utf-8 -*-
"""Performance V3: web-based staged edits, existing coordinated release only.

No direct updates to ACTIVE data; the existing CSV/JSONL/DB coordinator is the
sole publication path. Designed for Python 3.8 and the current SQLite DEV.
"""
import csv
import hashlib
import io
import secrets
from pathlib import Path
from decimal import Decimal, InvalidOperation
from flask import current_app, render_template, request, session, redirect, url_for
from sqlalchemy import select
from auth_session import login_required, can_manage_performance_control, get_current_user
from database import SessionLocal
from models import PerformanceImportHistory
from services.performance_import_service import parse_performance_csv
from services.performance_release_service import (
    inspect_performance_release_ready,
    release_performance_csv_to_database,
    PerformanceReleaseNeedsReview,
)

DRAFT_KEY = 'performance_v3_editor_draft'
TOKEN_KEY = 'performance_v3_editor_csrf'
FIELDS = ('REFERENCE_VALUE', 'LOWER_LIMIT', 'UPPER_LIMIT', 'CONTROL_VERSION', 'NOTES')
NUMERIC_FIELDS = ('REFERENCE_VALUE', 'LOWER_LIMIT', 'UPPER_LIMIT')


def _paths():
    root = Path(current_app.root_path)
    official = root / 'data' / 'Phyon_Instrument_Performance_Control.csv'
    backups = root / 'data' / 'backups' / 'performance_control'
    return official, backups, backups / 'performance_publish_log.jsonl', backups / 'db_imports'


def _read_csv(content):
    text = content.decode('utf-8-sig')
    reader = csv.DictReader(io.StringIO(text, newline=''))
    names = reader.fieldnames or []
    if not names or 'CONTROL_ID' not in names or len(names) != len(set(names)):
        raise ValueError('正式 CSV 標題無效。')
    rows = list(reader)
    if not rows or any(None in r for r in rows):
        raise ValueError('正式 CSV 資料無效。')
    return names, rows


def _format_csv(names, rows):
    out = io.StringIO(newline='')
    writer = csv.DictWriter(out, fieldnames=names, lineterminator='\n')
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode('utf-8-sig')


def _number(v, name, optional=False):
    val = str(v or '').strip()
    if not val and optional:
        return ''
    try:
        d = Decimal(val)
        if not d.is_finite():
            raise ValueError()
    except (InvalidOperation, ValueError):
        raise ValueError('{} 必須是有限數值。'.format(name))
    if len(val) > 40:
        raise ValueError('{} 長度超過限制。'.format(name))
    return val


def _validated_changes(form):
    control_id = str(form.get('control_id') or '').strip()
    if not control_id or len(control_id) > 100:
        raise ValueError('缺少有效 CONTROL_ID。')
    changes = {}
    for key in NUMERIC_FIELDS:
        changes[key] = _number(form.get(key), key, optional=(key == 'REFERENCE_VALUE'))
    lower = Decimal(changes['LOWER_LIMIT'])
    upper = Decimal(changes['UPPER_LIMIT'])
    if lower > upper:
        raise ValueError('下限不可大於上限。')
    version = str(form.get('CONTROL_VERSION') or '').strip()
    if not version or len(version) > 50:
        raise ValueError('請輸入 1～50 字的管制版本。')
    changes['CONTROL_VERSION'] = version
    notes = str(form.get('NOTES') or '').strip()
    if len(notes) > 2000:
        raise ValueError('備註最多 2000 字。')
    changes['NOTES'] = notes
    return control_id, changes


def _candidate(baseline_bytes, draft):
    names, rows = _read_csv(baseline_bytes)
    by_id = {r['CONTROL_ID']: r for r in rows}
    if len(by_id) != len(rows):
        raise ValueError('正式 CSV CONTROL_ID 重複。')
    for cid, fields in draft.items():
        if cid not in by_id:
            raise ValueError('管制項目已不存在：{}'.format(cid))
        row = by_id[cid]
        if str(row.get('ENABLED', '')).upper() != 'Y':
            # Still allowed to edit disabled rows, but no new missing limits.
            pass
        row.update(fields)
    content = _format_csv(names, rows)
    parsed = parse_performance_csv(content)
    if len(parsed) != len(rows) or len({r['control_id'] for r in parsed}) != len(rows):
        raise ValueError('候選資料完整性驗證失敗。')
    for item in parsed:
        if item['effective_from'] > item['effective_to']:
            raise ValueError('生效期間錯誤：{}'.format(item['control_id']))
        if item['enabled']:
            lo, hi = item['lower_limit'], item['upper_limit']
            if lo is None or hi is None or lo > hi:
                raise ValueError('啟用項目管制界線錯誤：{}'.format(item['control_id']))
    return content, rows


def register_performance_editor(blueprint):
    @blueprint.route('/performance-control-editor', methods=['GET', 'POST'], endpoint='performance_editor')
    @login_required
    def performance_editor():
        if not can_manage_performance_control():
            return '沒有 Performance 管制管理權限。', 403
        if TOKEN_KEY not in session:
            session[TOKEN_KEY] = secrets.token_hex(24)
        message, error, preview, done = None, None, None, None
        official, backup_folder, log_path, archive_dir = _paths()
        rows = []
        try:
            if not official.is_file():
                raise ValueError('找不到正式 Performance CSV。')
            baseline = official.read_bytes()
            base_hash = hashlib.sha256(baseline).hexdigest()
            names, rows = _read_csv(baseline)
            current = session.get(DRAFT_KEY) or {}
            if current.get('base_sha') != base_hash:
                current = {'base_sha': base_hash, 'changes': {}}
                session[DRAFT_KEY] = current
            if request.method == 'POST':
                if not secrets.compare_digest(str(request.form.get('csrf_token') or ''), session[TOKEN_KEY]):
                    raise ValueError('表單權杖已失效，請重新整理頁面。')
                action = str(request.form.get('action') or '')
                if action == 'discard':
                    current['changes'] = {}
                    session[DRAFT_KEY] = current
                    message = '已清除本次編輯草稿，正式資料未變動。'
                elif action == 'stage':
                    cid, changes = _validated_changes(request.form)
                    found = next((row for row in rows if row['CONTROL_ID'] == cid), None)
                    if found is None:
                        raise ValueError('查無管制項目：{}'.format(cid))
                    if all(str(found.get(k) or '').strip() == changes[k] for k in FIELDS):
                        current['changes'].pop(cid, None)
                        message = '此項目未變更，已自草稿移除。'
                    else:
                        current['changes'][cid] = changes
                        message = '已加入草稿：{}。尚未正式發布。'.format(cid)
                    session[DRAFT_KEY] = current
                elif action == 'publish':
                    staged = current.get('changes') or {}
                    if not staged:
                        raise ValueError('沒有待發布的修改。')
                    # No publication unless the existing release is fully consistent.
                    inspect_performance_release_ready(official, log_path, archive_dir, SessionLocal)
                    candidate, _ = _candidate(baseline, staged)
                    if hashlib.sha256(candidate).hexdigest() == base_hash:
                        raise ValueError('沒有實際變更，無須發布。')
                    user = get_current_user() or {}
                    actor = str(user.get('user_id') or '').strip()
                    if not actor:
                        raise ValueError('無法取得管理員帳號。')
                    result = release_performance_csv_to_database(
                        file_bytes=candidate,
                        original_filename='Performance_WebEditor_V3.csv',
                        published_by=actor,
                        save_path=official,
                        backup_folder=backup_folder,
                        log_path=log_path,
                        archive_dir=archive_dir,
                        session_factory=SessionLocal,
                    )
                    session.pop(DRAFT_KEY, None)
                    done = '正式發布成功：{} 筆，ACTIVE 批次 {}。'.format(result['record_count'], result['import_id'])
                    names, rows = _read_csv(official.read_bytes())
                    current = {'base_sha': hashlib.sha256(official.read_bytes()).hexdigest(), 'changes': {}}
                else:
                    raise ValueError('未知的管理操作。')
            draft = current.get('changes') or {}
            if draft:
                candidate, changed_rows = _candidate(official.read_bytes(), draft)
                originals = {r['CONTROL_ID']: r for r in rows}
                preview = []
                for r in changed_rows:
                    cid = r['CONTROL_ID']
                    if cid in draft:
                        changes = [(k, originals[cid].get(k), r.get(k)) for k in FIELDS
                                   if str(originals[cid].get(k) or '').strip() != str(r.get(k) or '').strip()]
                        if changes:
                            preview.append({'id': cid, 'changes': changes})
        except PerformanceReleaseNeedsReview as exc:
            error = '發布中途失敗：{}，PENDING={}；請停止重試並核對發布狀態。'.format(exc.stage, exc.pending_import_id)
        except Exception as exc:
            error = str(exc)
            current_app.logger.warning('Performance Editor: %s', exc)
        selected_id = (request.values.get('control_id') or '')
        if not selected_id and rows:
            selected_id = rows[0].get('CONTROL_ID', '')
        selected = next((r for r in rows if r.get('CONTROL_ID') == selected_id), rows[0] if rows else None)
        staged_selected = ((session.get(DRAFT_KEY) or {}).get('changes') or {}).get(selected_id, {})
        return render_template('performance_control_editor.html', rows=rows,
                               selected=selected, selected_values=dict(selected or {}, **staged_selected),
                               preview=preview, message=message, error=error, done=done,
                               csrf=session[TOKEN_KEY], active_sha=hashlib.sha256(official.read_bytes()).hexdigest() if official.is_file() else '')
