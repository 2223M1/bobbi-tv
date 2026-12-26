"""Host-owned Kodi directory handles. No drive path, marker or file grant in a URL."""
from collections import OrderedDict
from dataclasses import dataclass, replace
from uuid import uuid4
import re

from bobbi_core.catalog_query import opaque
from bobbi_core.file_ref import from_selected
from .pan_accounts import PROVIDERS, PanError, scope_key
from .pan_providers import descriptor
from .pan_stream import body as stream_body

PAGE_SIZE = 20


@dataclass(frozen=True)
class _Page:
    account: tuple
    parent: str
    title: str = ''
    page: int = 1
    cursor: str = None
    continuation: str = None
    revision: str = ''

    @property
    def cache_key(self):
        return self.account, self.parent, self.page, self.cursor, PAGE_SIZE


@dataclass(frozen=True)
class _File:
    page: _Page
    file_id: str
    guid: str


def _label(name):
    # Provider filenames can contain literal Kodi formatting or bidi controls.
    name = ''.join(c for c in name if c.isprintable())
    if len(name) > 112:
        name = name[:68] + '…' + name[-43:]
    return name.replace('[', '［').replace(']', '］')


def attach_progress(result, history):
    """Read one local snapshot. A changed file cannot inherit a progress label."""
    files = {item['id']: item for item in result.get('items', ()) if 'observation' in item}
    if not files:
        return
    try:
        for record in history.rows():
            row = files.get(record['id'])
            if (row and row['observation'] == opaque(record['file_ref'])
                    and record['completion_reason'] != 'NATURAL_EOF'
                    and 1 <= record['position'] < (record['duration'] or 864001)):
                row['position'] = int(record['position'])
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        pass  # History is optional for directory browsing.


class DriveDirectory:
    """One Host lifetime. Recheck the account at read, publish and playback."""
    def __init__(self, service):
        self.service = service
        self.nodes, self.tokens = OrderedDict(), {}

    def close(self):
        self.nodes.clear()
        self.tokens.clear()

    def _remember(self, node):
        token = self.tokens.get(node)
        if token is None:
            token = self.tokens[node] = uuid4().hex
        self.nodes[token] = node
        self.nodes.move_to_end(token)
        while len(self.nodes) > 2048:
            _, old = self.nodes.popitem(last=False)
            self.tokens.pop(old)
        return token

    def _get(self, token, kind=_Page):
        node = self.nodes.get(token) if type(token) is str else None
        if not isinstance(node, kind):
            raise PanError('PAN_PAGE_EXPIRED' if kind is _Page else 'PAN_PLAY_EXPIRED')
        page = node if kind is _Page else node.page
        expected = dict(page.account)
        self.service.accounts.require_current(expected)
        if page.revision and page.revision != self.service.directory_revision(expected, page.parent):
            raise PanError('PAN_PAGE_EXPIRED')
        self.nodes.move_to_end(token)
        return node

    def _roots(self):
        rows = []
        for provider, _ in PROVIDERS:
            expected = self.service.accounts.snapshot(provider)
            spec = descriptor(provider)
            if expected['authenticated'] and 'list_files' in spec.capabilities:
                entry = self._remember(_Page(scope_key(expected), spec.root))
                rows.append(dict(entry=entry, provider=provider))
        return dict(items=rows)

    def _prepare(self, node):
        # The cache still has to contain the exact original row at this location.
        key = node.page.cache_key
        cached = self.service.directory_cache.get(key)
        if cached is None:
            raise PanError('PAN_PLAY_EXPIRED')
        expected = dict(node.page.account)
        for item in cached[1]['items']:
            if item['file_id'] == node.file_id and not item['directory']:
                if stream_body(expected['provider'], item, uuid4().hex)['guid'] != node.guid:
                    raise PanError('PAN_FILE_CHANGED')
                return self.service.prepare_play(expected, item, directory_key=key)
        raise PanError('PAN_FILE_CHANGED')

    def _cards(self, page, result, operation, revision):
        expected = dict(page.account)
        provider = expected['provider']
        spec = descriptor(provider)
        rows = []
        if self.service.directory_revision(expected, page.parent) != revision:
            raise PanError('PAN_PAGE_EXPIRED')
        for raw in result['items']:
            name = _label(raw['name'])
            if raw['directory']:
                child = _Page(page.account, raw[spec.parent_field], name)
                rows.append(dict(name=name, directory=True, entry=self._remember(child)))
            elif 'personal_play' in spec.capabilities:
                try:
                    checked = stream_body(provider, raw, operation)
                    ref = from_selected(expected, raw, page.parent)
                except (ValueError, KeyError, TypeError):
                    continue  # No script, subtitle, or unsupported file masquerading as playable.
                entry = self._remember(_File(page, raw['file_id'], checked['guid']))
                rows.append(dict(name=name, directory=False, entry=entry, size=ref['size'],
                                 id=ref['id'], observation=opaque(ref)))
        more = ''
        if result.get('continuation'):
            following = replace(page, continuation=result['continuation'], revision=revision)
            more = self._remember(following)
        elif result.get('has_more'):
            marker = result.get('next_cursor') if spec.pagination == 'cursor' else None
            # China Mobile exposes both cursor and numbered directories.
            numbered = provider == '139' and 'next_cursor' not in result
            if spec.pagination == 'cursor' and not numbered and (not marker or marker == page.cursor):
                raise PanError('PAN_INCOMPLETE_PAGE')
            following = replace(page, page=page.page + 1, cursor=marker, continuation=None, revision=revision)
            more = self._remember(following)
        return dict(items=rows, expected=expected, title=page.title, page=page.page, more=more)

    def dispatch(self, body):
        service, fields = self.service, set(body)
        with service.lock:
            if service.closed:
                raise PanError('PAN_SERVICE_CLOSED')
            if not fields:
                return self._roots()
            if fields == {'play'}:
                return self._prepare(self._get(body['play'], _File))
            if fields == {'check'} and type(body['check']) is list and 1 <= len(body['check']) <= len(PROVIDERS):
                for token in body['check']:
                    self._get(token)
                return dict(current=True)
            page = self._get(body.get('entry'))
            if fields == {'entry'}:
                return dict(expected=dict(page.account), parent=page.parent)
            operation = body.get('operation_id')
            if (type(operation) is not str or not re.fullmatch('[0-9a-f]{32}', operation)
                    or fields - {'entry', 'operation_id', 'cancel'}):
                raise PanError('PAN_ROUTE_REJECTED')
            expected = dict(page.account)
            if body.get('cancel') is True:
                return service.cancel_operation(expected, operation)
            revision = service.directory_revision(expected, page.parent)
        result = service.list_files(expected, page.parent, page.page, page.cursor,
                                    continuation=page.continuation, operation_id=operation, size=PAGE_SIZE)
        with service.lock:
            if service.closed:
                raise PanError('PAN_SERVICE_CLOSED')
            return service.accounts.run_if_current(expected, lambda: self._cards(page, result, operation, revision))
