"""Account-bound history visibility for the TV, directories and idle metadata reads."""


def file_owner(record):
    from lib.cinema.focus_anchor import opaque
    ref = record['file_ref']
    return 'Bobbi.Rail.Account.' + ref['provider'], opaque(ref['account_id'])


def owner_visible(owner, scopes):
    # Snapshot each owner once before pagination. The live node.visible
    # condition still hides cards if the owner changes after this read.
    prop, token = owner
    if prop not in scopes:
        import xbmcgui
        try:
            scopes[prop] = xbmcgui.Window(10000).getProperty(prop)
        except RuntimeError:
            scopes[prop] = ''
    return scopes[prop] == token


def visible_history(rows, *, scopes=None):
    deps = None
    if scopes is None:
        scopes = {}
    for row in rows:
        data = row[1]
        if '_file_record' in data:
            if owner_visible(file_owner(data['_file_record']), scopes):
                yield row, None  # _file_item attaches the matching live gate.
            continue
        if '_account' not in data:
            yield row, None
            continue
        account = data['_account']
        if not isinstance(account, dict):
            continue
        if deps is None:
            from bobbi_core.account_scope import AccountError, validate_snapshot
            from bobbi_platform.catalog_routes import scope_key
            from lib.cinema.focus_anchor import opaque
            deps = (AccountError, validate_snapshot, scope_key, opaque)
        AccountError, validate_snapshot, scope_key, opaque = deps
        try:
            provider = account.get('provider', '115')
            if 'provider' not in account:
                token = opaque(validate_snapshot(account, authenticated=True))
            else:
                token = scope_key(account)
                if provider == '115':
                    provider = '115.personal'
        except (AccountError, KeyError, ValueError, TypeError):
            continue  # Never show a card with an unknown owner.
        prop = 'Bobbi.Rail.Scope.' + provider
        if owner_visible((prop, token), scopes):
            yield row, 'String.IsEqual(Window(Home).Property(%s),%s)' % (prop, token)
