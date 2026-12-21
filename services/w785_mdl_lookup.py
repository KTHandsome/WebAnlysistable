"""W785 method: immutable annual control CSV is the ONLY MDL/EXAMNO source.
Name mapping is language translation only. A pending translation is never a verified join.
"""
import csv
import math
import unicodedata
from collections import Counter
from pathlib import Path


def _norm(value):
    return ''.join(str(value or '').strip().casefold().split())


# Exact, method-specific synonyms, not substring or fuzzy matching.
# Keep compound identifiers/Agilent keys unchanged. No EXAMNO or numeric
# controls are embedded here; only verified chemical name equivalences.
_NAME_GROUPS = (
    ('三氯甲烷(氯仿)', '三氯甲烷', '氯仿'),
    ('間(對)-二甲苯', '間(對)二甲苯', '間與對二甲苯'),
    ('三溴甲烷(溴仿)', '三溴甲烷', '溴仿'),
    ('二氯二氟甲烷', '二氟二氯甲烷'),
    ('溴甲烷', '溴化甲烷'),
    ('三氯一氟甲烷', '三氯氟甲烷'),
    ('1,1-二甲基-乙基苯(第三丁基苯)', '1,1-二甲基-乙基苯', '第三丁基苯'),
    ('1-甲基-丙基苯(第二丁基苯)', '1-甲基-丙基苯', '第二丁基苯'),
    ('對-異丙基甲苯(4-異丙基甲苯)', '對-異丙基甲苯', '4-異丙基甲苯'),
    ('1,4-二氯苯', '對-二氯苯'),
    ('1,2-二氯苯', '鄰-二氯苯'),
    ('正丁基苯', '正-丁基苯', '正丁基苯(第一丁基苯)'),
)


def _name_norm(value):
    # NFKC only for human-readable Chinese names (e.g. full-width brackets).
    # Keep positional digits, hyphens, cis/trans and individual isomers.
    return _norm(unicodedata.normalize('NFKC', str(value or '')))


_NAME_KEYS = {}
for _group in _NAME_GROUPS:
    _canonical = _name_norm(_group[0])
    for _alias in _group:
        _alias = _name_norm(_alias)
        if _alias in _NAME_KEYS and _NAME_KEYS[_alias] != _canonical:
            raise ValueError('W785 chemical alias groups overlap')
        _NAME_KEYS[_alias] = _canonical


def _name_key(value):
    key = _name_norm(value)
    return _NAME_KEYS.get(key, key)


def resolve_control_rows(compounds, controls):
    """Resolve approved (Agilent name, Chinese name) pairs in one category/year.

    Caller selects approved active TARGET records and filters annual W785
    controls. Exact and explicit-alias matches compete equally; any ambiguity,
    missing EXAMNO, duplicated compound or reused EXAMNO stays unresolved.
    """
    compounds = [(_norm(english), _name_key(chinese)) for english, chinese in compounds]
    key_counts = Counter(english for english, _ in compounds)
    exam_counts = Counter(_norm(r.get('EXAMNO')) for r in controls)
    candidates = {}
    claims = Counter()
    for english, chinese in compounds:
        if not english or not chinese or key_counts[english] != 1:
            continue
        matches = [r for r in controls if chinese in
                   (_name_key(r.get('EXAMNAME')), _name_key(r.get('EXALIAS')))]
        claims.update({_norm(r.get('EXAMNO')) for r in matches})
        if len(matches) != 1:
            continue
        row = matches[0]
        exam = _norm(row.get('EXAMNO'))
        if exam and exam_counts[exam] == 1:
            candidates[english] = row
    # Prevent even different approved compound names from sharing a LIMS row.
    return {k: r for k, r in candidates.items() if claims[_norm(r.get('EXAMNO'))] == 1}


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
    eligible=[m for m in mappings
              if str(m.get('COMPOUND_ROLE') or '').strip().upper()=='TARGET'
              and str(m.get('ACTIVE') or '').strip().upper() in ('Y','1','TRUE')
              and str(m.get('REVIEW_STATUS') or '').strip().upper()=='APPROVED']
    resolved=resolve_control_rows(
        [(m.get('AGILENT_NAME'),m.get('CHINESE_NAME')) for m in eligible], controls)
    out={}
    for m in eligible:
        english=_norm(m.get('AGILENT_NAME'))
        r=resolved.get(english)
        if r is None:continue
        examno=str(r.get('EXAMNO') or '').strip()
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
