"""W785 method: immutable annual control CSV is the ONLY MDL/EXAMNO source.
Name mapping is language translation only. A pending translation is never a verified join.
"""
import csv
import math
from pathlib import Path


def _norm(value):
    return ''.join(str(value or '').strip().casefold().split())


def _ug_l(value, unit):
    try:
        v=float(str(value).strip())
    except (TypeError,ValueError):
        return None
    if not math.isfinite(v) or v <= 0:
        return None
    u=_norm(unit).replace('μ','µ')
    if u=='mg/l':return v*1000
    if u in ('µg/l','ug/l'):return v
    return None


def build_control_lookup(control_csv,compound_csv,year,category):
    """Return all TARGET matches including those with no MDL; strict 1:1 match.

    Verified translations only: REVIEW_STATUS=APPROVED. No EXAMNO stored
    in mapping is required, and an old fixed LIMS_EXAMNO is ignored.
    """
    year=str(year or '').strip()
    category=str(category or '').strip().upper()
    if not (len(year)==4 and year.isdigit() and category):return {}
    with Path(compound_csv).open(encoding='utf-8-sig',newline='') as f:
        mappings=list(csv.DictReader(f))
    with Path(control_csv).open(encoding='utf-8-sig',newline='') as f:
        controls=[r for r in csv.DictReader(f)
                  if str(r.get('CTRL_YEAR') or '').strip()==year
                  and str(r.get('CATEGORY_CODE') or '').strip().upper()==category
                  and str(r.get('EM_NUM') or '').strip().upper()=='W785']
    out={}
    for m in mappings:
        if str(m.get('COMPOUND_ROLE') or '').strip().upper()!='TARGET':continue
        if str(m.get('ACTIVE') or '').strip().upper() not in ('Y','1','TRUE'):continue
        if str(m.get('REVIEW_STATUS') or '').strip().upper()!='APPROVED':continue
        english=_norm(m.get('AGILENT_NAME'))
        chinese=_norm(m.get('CHINESE_NAME'))
        if not english or not chinese or english in out:continue
        matches=[r for r in controls if chinese in (_norm(r.get('EXAMNAME')),_norm(r.get('EXALIAS')))]
        # Do not silently prefer a candidate when 2 W785 rows have same Chinese name.
        if len(matches)!=1:continue
        r=matches[0]
        examno=str(r.get('EXAMNO') or '').strip()
        if not examno:continue
        out[english]={
            'examno':examno,
            'chinese_name':str(m.get('CHINESE_NAME') or '').strip(),
            'mdl_ug_l':_ug_l(r.get('DETECT_LIMITED'),r.get('CTRL_UNIT')),
            'qdl_ug_l':_ug_l(r.get('QDL'),r.get('CTRL_UNIT')),
            'mdl_source_value':str(r.get('DETECT_LIMITED') or '').strip(),
            'mdl_source_unit':str(r.get('CTRL_UNIT') or '').strip(),
            'year':year,'category':category,
            'source':Path(control_csv).name
        }
    return out


def build_mdl_lookup(control_csv,compound_csv,year,category):
    # Legacy entrypoint; preserves existing callers, now EXAMNO can be returned
    # independently of a missing MDL.
    return build_control_lookup(control_csv,compound_csv,year,category)
