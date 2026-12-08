"""Read-only LIMS candidate lookup and verified append, shared by BIO methods."""


def index_rows(rows):
    result = {}
    for raw in rows or []:
        row = dict(raw)
        sid = str(row.get('sid') or '').strip()
        name = str(row.get('number') or '').strip()
        if not sid or not name or sid.startswith(('MANUAL-', 'BLANK-')):
            raise ValueError('LIMS 樣品識別碼或編號無效。')
        row.update(sid=sid, number=name)
        if sid in result and result[sid] != row:
            raise ValueError('LIMS 樣品資料有歧義：'+name)
        result[sid] = row
    return result


def query_page(loader, item, form, user, start, logger):
    from datetime import date
    if not isinstance(start, str):
        raise ValueError('請輸入有效的收樣起日。')
    try:
        date.fromisoformat(start)
    except ValueError:
        raise ValueError('請輸入有效的收樣起日。')
    page = loader(item, form, user, {'lookup':'1', 'received_from':start}, logger)
    if page.get('error') or page.get('rows') is None:
        raise ValueError(page.get('error') or '無法取得 LIMS 樣品資料。')
    return dict(page, rows=list(index_rows(page['rows']).values()))


def append_lookup(saved_page, saved_sids, selected_sids, loader, item, form, user, start, logger):
    """Keep previously selected metadata; requery only when a new SID is selected.

    Previously displayed but unselected candidates are not authorization evidence.
    """
    prior = index_rows((saved_page or {}).get('rows'))
    old = set(saved_sids)
    if not old.issubset(prior):
        raise ValueError('原暫存的 LIMS 樣品資料不完整。')
    missing = [sid for sid in selected_sids if sid not in old]
    page = dict(saved_page or {})
    if missing:
        fresh = query_page(loader, item, form, user, start, logger)
        candidates = index_rows(fresh['rows'])
        for sid in missing:
            if sid not in candidates:
                raise ValueError('樣品未在最新 LIMS 查詢清單內：'+sid)
            prior[sid] = candidates[sid]
        page.update(start=fresh['start'], end=fresh['end'], error=None, test_employee=fresh.get('test_employee'))
    rows = [prior[sid] for sid in selected_sids]
    names = [row['number'].upper() for row in rows]
    if len(names) != len(set(names)):
        raise ValueError('LIMS 樣品編號重複，請檢查。')
    return dict(page, rows=rows, manual=False)
