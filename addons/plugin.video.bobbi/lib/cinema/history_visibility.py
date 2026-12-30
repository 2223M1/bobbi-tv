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


def verified_local_bt(key, data):
    from lib.cinema.frontend_contract import history_digest, history_owner_prefix, history_torrent_identity
    if (data.get('resolved_backend') != 'local_torrserver'
            or any(data.get(k) for k in ('_pan_file', '_owned_source', '_share', 'direct_cloud_key',
                                         'direct_cloud_required', 'prepared_resource_id'))):
        return False
    identity = history_torrent_identity(data)
    return (identity and data.get('_bt_history_key') == history_digest(identity)
            and isinstance(key, str) and key.startswith(history_owner_prefix(data)))


def visible_history(rows, *, scopes=None):
    deps = None
    root = None
    if scopes is None:
        scopes = {}
    for row in rows:
        data = row[1]
        if '_file_record' in data:
            if owner_visible(file_owner(data['_file_record']), scopes):
                yield row, None  # _file_item attaches the matching live gate.
            continue
        if '_account' not in data:
            if '_bt_history_key' not in data and '_episode_history_key' not in data:
                yield row, None  # A damaged bound record cannot become public.
            continue
        account = data['_account']
        if not isinstance(account, dict):
            continue
        if deps is None:
            from bobbi_core.account_scope import validate_snapshot
            from bobbi_platform.catalog_routes import scope_key
            from lib.cinema.focus_anchor import GUEST_BT_SCOPE, guest_bt_scope, opaque
            deps = (validate_snapshot, scope_key, opaque, GUEST_BT_SCOPE, guest_bt_scope)
        validate_snapshot, scope_key, opaque, guest_prop, guest_scope = deps
        try:
            provider = account.get('provider', '115')
            if 'provider' not in account and account.get('authenticated') is False:
                from bobbi_platform.paths import profile_root
                if not verified_local_bt(row[0], data):
                    continue
                root = root or profile_root()
                token = guest_scope(root, validate_snapshot(account))
                prop = guest_prop
            elif 'provider' not in account:
                token = opaque(validate_snapshot(account, authenticated=True))
                prop = 'Bobbi.Rail.Scope.115'
            else:
                token = scope_key(account)
                if provider == '115':
                    provider = '115.personal'
                prop = 'Bobbi.Rail.Scope.' + provider
        except (KeyError, ValueError, TypeError, OSError, RuntimeError):
            continue  # Never show a card with an unknown owner.
        if owner_visible((prop, token), scopes):
            yield row, 'String.IsEqual(Window(Home).Property(%s),%s)' % (prop, token)
