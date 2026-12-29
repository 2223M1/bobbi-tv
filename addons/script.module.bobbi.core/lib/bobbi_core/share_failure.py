"""Closed share-failure value contracts; no owner, cache, or network work."""
import hashlib
import json
import math
import re
import time
import sqlite3

PERMANENT = frozenset(('share_revoked', 'identity_changed'))
TUPLE_FIELDS = ('locator', 'guid', 'title', 'size', 'media')
MAX_PROOFS = 128


def account_scope(client=None, include_signed_out=False, timeout=.2, *, reader=None):
    if client is not None:
        scope = getattr(client, 'account_scope', None)
    elif reader is not None:
        try:
            scope = reader.account_scope(timeout=timeout)
        except (AttributeError, ImportError, OSError, ValueError, RuntimeError, TypeError):
            return None
    else:
        return None
    if (type(scope) is dict
            and (scope.get('authenticated') is True and type(scope.get('account_id')) is str and scope['account_id']
                 or include_signed_out and scope.get('authenticated') is False and scope.get('account_id') == '')
            and type(scope.get('epoch')) is int and scope['epoch'] >= 0):
        return scope
    return None


def _scope_key(scope):
    return hashlib.sha256(json.dumps([scope['account_id'], scope['epoch']],
        separators=(',', ':'), ensure_ascii=True).encode()).hexdigest()


def record_result(db, selected, scope, started, code=''):
    """One bounded overlay in the existing catalog DB, never a playback gate.

    Keep success ordering receipts too: an older in-flight failure may not
    overwrite a newer successful explicit retry. No account credentials/URLs.
    """
    if not scope or code and code not in PERMANENT:
        return
    db.execute('CREATE TABLE IF NOT EXISTS share_outcomes ('
        'account TEXT, tuple_key TEXT, started REAL, expires REAL, code TEXT, PRIMARY KEY(account,tuple_key))')
    with db:
        db.execute('DELETE FROM share_outcomes WHERE expires < ?', (time.time(),))
        db.execute('INSERT INTO share_outcomes VALUES(?,?,?,?,?) ON CONFLICT(account,tuple_key) DO UPDATE SET '
            'started=excluded.started, expires=excluded.expires, code=excluded.code '
            'WHERE excluded.started > share_outcomes.started',
            (_scope_key(scope), tuple_hash(selected), started, time.time()+21600, code))
        db.execute('DELETE FROM share_outcomes WHERE rowid IN '
            '(SELECT rowid FROM share_outcomes ORDER BY started DESC LIMIT -1 OFFSET 1024)')


def known_result(db, selected, scope):
    if not scope:
        return ''
    try:
        row = db.execute('SELECT code FROM share_outcomes WHERE account=? AND tuple_key=? AND expires>?',
            (_scope_key(scope), tuple_hash(selected), time.time())).fetchone()
        return row[0] if row and row[0] in PERMANENT else ''
    except sqlite3.OperationalError:
        return ''  # Legacy database or optional metadata busy, not a new failure.


def card_state(db, selected, scope):
    """Ordered display observation, not a playback grant or a stored account.

    An observed empty value can clear an older failure. Unavailable reads have
    no authority to clear anything; late observations cannot undo newer ones.
    """
    if not scope:
        return {}
    observed = time.perf_counter_ns()
    try:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='share_outcomes' AND type='table'").fetchone()
        row = db.execute('SELECT code FROM share_outcomes WHERE account=? AND tuple_key=? AND expires>?',
            (_scope_key(scope), tuple_hash(selected), time.time())).fetchone() if exists else None
    except sqlite3.Error:
        return {}
    return dict(account=_scope_key(scope), epoch=scope['epoch'], tuple=tuple_hash(selected),
                observed=observed, code=row[0] if row and row[0] in PERMANENT else '')


def valid_card_state(value):
    return (type(value) is dict and set(value) == {'account', 'epoch', 'tuple', 'observed', 'code'}
        and all(type(value[key]) is str and re.fullmatch('[0-9a-f]{64}', value[key]) for key in ('account', 'tuple'))
        and type(value['epoch']) is int and value['epoch'] >= 0
        and type(value['observed']) in (int, float) and math.isfinite(value['observed']) and value['observed'] > 0
        and type(value['code']) is str and value['code'] in PERMANENT | {''})


def resolution_state(selected, scope, code, observed):
    """Display-only receipt from the resolver's frozen account, never live IPC."""
    if (type(scope) is not dict or scope.get('authenticated') is not True
            or type(scope.get('account_id')) is not str or not scope['account_id']
            or type(scope.get('epoch')) is not int or scope['epoch'] < 0
            or code not in PERMANENT):
        return {}
    return dict(account=_scope_key(scope), epoch=scope['epoch'], tuple=tuple_hash(selected),
                observed=observed, code=code)


def card_tuple(card, media):
    return dict(locator=card['url'], guid=card['guid'], title=card['title'], size=card['size'], media=media)


def matches_card(row, media, scope, code):
    """Match a display receipt to one authenticated catalogue file and generation."""
    state = getattr(row, 'shareState', None)
    if (not valid_card_state(state) or not scope or scope.get('authenticated') is not True
            or state['epoch'] != scope.get('epoch') or not scope.get('account_id')
            or state['account'] != _scope_key(scope) or state['code'] != code
            or getattr(row, 'shareFailure', '') != code):
        return False
    return state['tuple'] == tuple_hash(card_tuple(vars(row), media))


def recovery_hint(scope, selection):
    """Opaque cursor for a confirmed manual re-search. Never a failure receipt."""
    if (not scope or scope.get('authenticated') is not True or not scope.get('account_id')
            or type(scope.get('epoch')) is not int or not isinstance(selection, str)
            or not re.fullmatch('[a-f0-9]{64}', selection)):
        return ''
    return hashlib.sha256((_scope_key(scope) + selection).encode('ascii')).hexdigest()


def tuple_hash(selected):
    return hashlib.sha256(json.dumps([selected[key] for key in TUPLE_FIELDS],
        ensure_ascii=True, separators=(',', ':'), allow_nan=False).encode('ascii')).hexdigest()


def failure_value(error):
    # Do not infer a typed failure from exception names, text, or server bodies.
    from bobbi_catalog.api import ShareError
    if not isinstance(error, ShareError):
        return None
    value = dict(code=error.code if error.code in ShareError.CODES else 'invalid_response',
        http_status=error.http_status if type(error.http_status) is int and 100 <= error.http_status <= 599 else None,
        api_code=error.api_code if type(error.api_code) is int and 0 <= error.api_code <= 9999999999 else None,
        invalidation_failed=getattr(error, 'invalidation_failed', False) is True)
    proof = getattr(error, 'checked_proof', None)
    if (type(proof) is dict and set(proof) == {'checked_at', 'checked_account'}
            and type(proof['checked_at']) in (int, float) and math.isfinite(proof['checked_at'])
            and proof['checked_at'] > 0 and type(proof['checked_account']) is str
            and re.fullmatch('[0-9a-f]{64}', proof['checked_account'])):
        value['checked_proof'] = dict(proof)
    state = getattr(error, 'share_state', None)
    if valid_card_state(state) and state['code'] == value['code']:
        value['share_state'] = dict(state)
    return value


def failure_error(value):
    from bobbi_catalog.api import ShareError
    error = ShareError(value['code'], value['http_status'], value['api_code'])
    error.invalidation_failed = value['invalidation_failed']
    if 'checked_proof' in value:
        error.checked_proof = dict(value['checked_proof'])
    if valid_card_state(value.get('share_state')):
        error.share_state = dict(value['share_state'])
    return error


def proofs(value):
    if type(value) is not list or not 1 <= len(value) <= MAX_PROOFS:
        raise ValueError('SHARE_PROOFS_INVALID')
    result = {}
    for item in value:
        if (type(item) is not dict or set(item) != {'tuple_sha256', 'checked_at'}
                or type(item['tuple_sha256']) is not str
                or not re.fullmatch('[0-9a-f]{64}', item['tuple_sha256'])
                or item['tuple_sha256'] in result
                or type(item['checked_at']) not in (int, float)
                or not math.isfinite(item['checked_at']) or item['checked_at'] <= 0):
            raise ValueError('SHARE_PROOFS_INVALID')
        result[item['tuple_sha256']] = item['checked_at']
    return result


def message(code, *, english=False):
    if english:
        return {'login_required': '115 sign-in expired. Sign in again in Cloud accounts & CD2.',
                'share_unavailable': 'This share is temporarily unavailable. Retry or choose another source.',
                'share_revoked': 'This share was revoked. Choose another source.',
                'identity_changed': 'The shared file changed. Refresh and select the source again.',
                'refresh_required': 'Refresh the sources and select the 115 share again.',
                'network': '115 is unreachable. Retry or choose another source.',
                'network_timeout': 'The 115 share timed out. Retry or choose another source.',
                'deadline': 'The 115 share timed out. Retry or choose another source.'}.get(code, 'This 115 share is unavailable. Retry or choose another source.')
    return {
        'login_required': '115 登录已失效，请到“网盘账号与 CD2”重新登录。',
        'share_unavailable': '这个分享暂时无法访问，请选择其他来源或稍后重试。',
        'share_revoked': '这个分享已被取消，请选择其他来源。',
        'identity_changed': '分享文件已变化，请刷新片源后重新选择。',
        'refresh_required': '请刷新片源后重新选择 115 分享文件。',
        'network': '115 分享网络暂时不可用，请稍后重试或选择其他片源。',
        'network_timeout': '115 分享请求超时，请稍后重试或选择其他片源。',
        'deadline': '115 分享请求超时，请稍后重试或选择其他片源。',
    }.get(code, '115 分享暂时无法播放，请重试或选择其他片源。')
