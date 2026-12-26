"""Read-only 115 share browsing. Only a verified selection enters the existing loopback stream."""
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from time import monotonic

from bobbi_core.library_contract import VIDEO_EXTENSIONS

_PAGE = 12


@dataclass(frozen=True, repr=False)
class _SelectedFile:
    request_id: str
    share: dict
    row: dict
    key: str

    def resolve(self, client):
        # The official endpoint must return the exact FID, name and byte size.
        return client.resolve(self.share, self.row, monotonic() + 8)


def registration(value):
    """Only host-local objects carry a private selection. IPC dictionaries stay catalog-checked."""
    if type(value) is _SelectedFile:
        return dict(request_id=value.request_id, locator='paste115:' + value.key, guid=value.key,
                    title=value.row['name'], size=value.row['size'], media=value.key, _paste=value)
    from bobbi_core.share_stream import checked
    return checked(value)


def _key(share, parent, row):
    identity = [share['code'], parent, row['fid'], row['name'], row['size']]
    return sha256(json.dumps(identity, separators=(',', ':')).encode()).hexdigest()


def _allowed(row):
    return (not re.search(r'[/\\\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]', row['name'])
            and (row['is_dir'] or 0 < row['size'] <= 512 * 1024**3
                 and row['name'].lower().endswith(tuple(VIDEO_EXTENSIONS))))


def dispatch(body, accounts, streams, current):
    """Bind one page or exact file to the original 115 account. Never copy a share to the drive."""
    from bobbi_catalog.api import Client
    required = {'account', 'share', 'parent', 'offset'}
    selecting = set(body) == required | {'choice', 'request_id'}
    if not selecting and set(body) != required:
        raise ValueError('SHARE_FIELDS')
    share, parent, offset = body['share'], body['parent'], body['offset']
    if (type(share) is not dict or set(share) != {'code', 'password'}
            or type(share['code']) is not str or not re.fullmatch('s[a-z0-9]{5,40}', share['code'])
            or type(share['password']) is not str or not re.fullmatch('[A-Za-z0-9]{0,12}', share['password'])
            or type(parent) is not str or not re.fullmatch('[0-9]{1,32}', parent)
            or type(offset) is not int or not 0 <= offset <= 100000 or offset % _PAGE
            or selecting and (type(body['choice']) is not str or not re.fullmatch('[0-9a-f]{64}', body['choice'])
                              or type(body['request_id']) is not str or not re.fullmatch('[0-9a-f]{32}', body['request_id']))):
        raise ValueError('SHARE_FIELDS')
    account = accounts.require_current(body['account'])
    client = Client(session=accounts.credentials(account), account_scope=account)
    def cancelled():
        return not current() or not accounts.is_current(account)
    page = client.list_directory(share, parent, offset, _PAGE, monotonic() + 7, cancelled, fresh=True)
    if cancelled():
        raise ValueError('SHARE_SELECTION_CHANGED')
    entries = [row for row in page['rows'] if _allowed(row)]
    if selecting:
        matches = [row for row in entries if not row['is_dir'] and _key(share, parent, row) == body['choice']]
        if len(matches) != 1:
            raise ValueError('SHARE_SELECTION_CHANGED')
        selected = _SelectedFile(body['request_id'], dict(share), dict(matches[0]), body['choice'])
        return streams().register(selected, account=account)
    rows = [dict(fid=row['fid'], directory=row['is_dir'], title=row['name'][:180],
                 key=_key(share, parent, row), size=row['size']) for row in entries]
    total = page.get('total')
    more = offset + _PAGE < total if total is not None else len(page['rows']) == _PAGE
    result = dict(rows=rows, next_offset=offset + _PAGE if more and offset + _PAGE <= 100000 else None)
    return accounts.run_if_current(account, lambda: result)
