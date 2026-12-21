"""Administrative scope editor, independent of W785 calculation."""
import secrets
import time
import io
from flask import Blueprint,current_app,render_template,request,session,abort,redirect,url_for,send_file,flash
from auth_session import login_required,can_manage_performance_control,get_current_user
from services import w785_report_scope_service as svc

bp=Blueprint('w785_report_scope_bp',__name__)
CSRF='w785_scope_csrf'; STAGE='w785_scope_stage'

def permission():
    if not can_manage_performance_control(): abort(403)
    actor=str((get_current_user() or {}).get('user_id') or '').strip()
    if not actor: abort(403)
    return actor

@bp.app_context_processor
def scope_access():
    allowed=bool(get_current_user() and can_manage_performance_control())
    if allowed: session.setdefault(CSRF,secrets.token_urlsafe(32))
    return dict(w785_scope_allowed=allowed,w785_scope_csrf=session.get(CSRF,""))

@bp.route('/w785-report-scope',methods=['GET','POST'])
@login_required
def editor():
    actor=permission(); root=current_app.root_path
    session.setdefault(CSRF,secrets.token_urlsafe(32))
    try:
        raw,targets,rows,events=svc.load(root)
        preview=None; error=None
        if request.method=='POST':
            if not secrets.compare_digest(session[CSRF],request.form.get('csrf','')): abort(403)
            action=request.form.get('action')
            if action=='publish':
                stage=session.get(STAGE) or {}
                if stage.get('actor')!=actor or not stage.get('token') or not secrets.compare_digest(stage['token'],request.form.get('token','')) or time.time()-stage.get('time',0)>3600:
                    raise svc.ScopeError('預覽已失效，請重新驗證。')
                # Compact 62x3 bits in signed session; no file staging necessary.
                ids=sorted(targets)
                if stage.get('ids_sha')!=svc.sha('\n'.join(ids).encode()): raise svc.ScopeError('化合物主檔已變更。')
                bits=stage['bits']; candidate={cid:dict(zip(svc.FIELDS,[cid]+list(bits[i*3:i*3+3]))) for i,cid in enumerate(ids)}
                changed=svc.publish(root,svc.encode(candidate),stage['base'],actor)
                session.pop(STAGE,None)
                flash('出具範圍正式發布成功。' if changed else '設定無變更。','success')
                return redirect(url_for('.editor'))
            if action=='import':
                f=request.files.get('scope_csv')
                if not f or not f.filename.lower().endswith('.csv'): raise svc.ScopeError('請選擇 CSV。')
                candidate=svc.parse(f.stream.read(svc.MAX_BYTES+1),targets)
            elif action=='preview':
                if request.form.get('base')!=svc.sha(raw): raise svc.ScopeError('設定已變更，請重新開啟。')
                candidate={cid:dict(zip(svc.FIELDS,[cid]+['1' if request.form.get(cid+'_'+k)=='1' else '0' for k in svc.FIELDS[1:]])) for cid in targets}
                candidate=svc.parse(svc.encode(candidate),targets)
            else: raise svc.ScopeError('未知操作。')
            ids=sorted(targets); token=secrets.token_urlsafe(24)
            session[STAGE]=dict(actor=actor,token=token,time=int(time.time()),base=svc.sha(raw),ids_sha=svc.sha('\n'.join(ids).encode()),bits=''.join(candidate[cid][k] for cid in ids for k in svc.FIELDS[1:]))
            preview=dict(token=token,changes=svc.changes(rows,candidate)); rows=candidate
        return render_template('w785_report_scope.html',active_page='control',rows=rows,targets=targets,fields=svc.FIELDS[1:],base=svc.sha(raw),csrf=session[CSRF],preview=preview,events=list(reversed(events)))
    except (ValueError,OSError,KeyError) as exc:
        return render_template('w785_report_scope.html',active_page='control',error=str(exc)),400

@bp.route('/w785-report-scope/export')
@login_required
def export():
    permission(); raw,_,_,_=svc.load(current_app.root_path)
    return send_file(io.BytesIO(raw),mimetype='text/csv',as_attachment=True,download_name='Phyon_W785_Report_Scope.csv',max_age=0)
