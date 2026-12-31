"""One live Plex TV link per host. Only display choices cross the local IPC.

Plex's short PIN flow uses a per-source client ID. Plex Home and resource
tokens stay in the host until selection. Only the chosen user's PMS token
is retained, so browsing and playback never depend on plex.tv or a relay.
"""
from contextlib import closing
import ipaddress
import re
from threading import Lock
from urllib.parse import urlsplit
from uuid import uuid4

from bobbi_core.library_contract import LibraryError, Source, server_location, validate_source
from .pan_accounts import PanError
from .pan_tokens import number, text
from .plex_metadata import ident, rows
from .server_http import PLEX_ACCOUNT, Session, token
from .server_plex import public_identity

_CLIENTS = 'https://clients.plex.tv'


def _display(value, default='Plex'):
    if type(value) is not str or re.search(r'[\x00-\x1f\x7f\[\]$\u202a-\u202e\u2066-\u2069]|://', value):
        return default
    return value[:64].strip() or default


def _choice(options, index):
    if type(index) is not int or not 0 <= index < len(options):
        raise PanError('PAN_ROUTE_REJECTED')
    return options[index]


def _connections(resource, requested):
    """Only plex.tv-authorized endpoints. A GDM hint may identify a local
    address behind a secure plex.direct URI but cannot redirect credentials.
    """
    for link in rows(resource, 'connections', 32):
        if link.get('relay') is not False:
            continue
        try:
            uri = server_location(link.get('uri'))
            origin = urlsplit(uri)
            if origin.path or not origin.hostname or origin.port == 0 or origin.scheme != link.get('protocol'):
                continue
            local = link.get('local') is True
            if origin.scheme == 'http':
                if not local or resource.get('httpsRequired') is True:
                    continue
                host = ipaddress.ip_address(origin.hostname)
                if not host.is_private or host.is_loopback or host.is_link_local or host.is_unspecified:
                    continue
            if requested and uri != requested:
                alias = urlsplit(requested)
                if (not local or origin.scheme != 'https' or not origin.hostname.endswith('.plex.direct')
                        or alias.path or alias.hostname != link.get('address') or alias.port != origin.port):
                    continue
            yield (not local, origin.scheme == 'http'), uri
        except (ValueError, TypeError):
            continue


class Link:
    def __init__(self, host, attempt):
        self.host, self.attempt, self.lock = host, attempt, Lock()
        self.expires = host.clock() + 240
        self.phase, self.revoked = 'start', False
        self.cloud = None
        self.users, self.servers = [], []

    def cancelled(self):
        if (self.host.closed or self.host.plex_link is not self or self.host.clock() >= self.expires
                or not self.host.servers.current()):
            self.revoked = True
        return self.revoked

    def _check(self):
        if self.cancelled():
            raise PanError('PAN_ATTEMPT_EXPIRED')
        with closing(self.host.servers._registry(timeout=.1)) as store:
            if (store.server_binding('plex')[1] != self.binding or self.previous[0] and
                    store.source_snapshot(self.source_id) != self.previous):
                raise PanError('PAN_ACCOUNT_CHANGED')

    def _session(self, origin, secret=None):
        session = Session('plex', origin, secret, device_id=self.source_id)
        session.cancelled = self.cancelled
        return session

    def start(self, source_id, generation, binding, address, discovered_id):
        with closing(self.host.servers._registry(timeout=.1)) as store:
            self.binding = store.server_binding('plex')[1]
            self.previous = store.source_snapshot(source_id) if source_id else (None, None)
            # Link an existing settings-based source in place only if the TV-code
            # user and the actual server both match that source's prior identity.
            self.legacy = [] if source_id else [
                store.source_snapshot(src.id) for src in store.sources(kind='media_server')
                if src.metadata.get('provider') == 'plex' and not src.password]
        old, rev = self.previous
        if (list(self.binding) != binding or rev != generation
                or old and (old.kind != 'media_server' or old.metadata.get('provider') != 'plex')):
            raise PanError('PAN_ACCOUNT_CHANGED')
        self.source_id = old.id if old else uuid4().hex
        self.requested = server_location(address) if address else ''
        self.required_server = ident(discovered_id) if discovered_id else ''
        self._check()
        self.cloud = self._session(PLEX_ACCOUNT)
        pin = self.cloud.request('/api/v2/pins', method='POST', success_statuses=(200, 201))
        if (type(pin) is not dict or not re.fullmatch('[a-zA-Z0-9]{4}', text(pin.get('code'), 4))
                or pin.get('clientIdentifier', self.source_id) != self.source_id):
            raise PanError('PAN_REPLY_INVALID')
        self.pin, self.code = number(pin.get('id'), 1), pin['code']
        lifetime = min(180, number(pin.get('expiresIn', 120), 1))
        self.pin_expires = self.host.clock() + lifetime
        self.poll_retries = 2
        self.phase = 'poll'
        return dict(code=self.code, expires=lifetime)

    def poll(self):
        if self.host.clock() >= self.pin_expires:
            raise PanError('PAN_QR_EXPIRED')
        try:
            value = self.cloud.request('/api/v2/pins/' + str(self.pin))
        except PanError as error:
            if str(error) == 'PAN_SERVER_NOT_FOUND':
                raise PanError('PAN_QR_EXPIRED') from None
            if str(error) != 'PAN_NETWORK_ERROR' or self.poll_retries == 0:
                raise
            # Retry only the next scheduled read. Never repeat a POST or
            # an uncertain save, and never extend the code's original TTL.
            self.poll_retries -= 1
            return dict(waiting=True)
        if (type(value) is not dict or value.get('id') != self.pin or value.get('code', self.code) != self.code
                or value.get('clientIdentifier', self.source_id) != self.source_id):
            raise PanError('PAN_REPLY_INVALID')
        if value.get('expiresIn') == 0 or self.host.clock() >= self.pin_expires:
            raise PanError('PAN_QR_EXPIRED')
        if not value.get('authToken'):
            return dict(waiting=True)
        secret = token(value['authToken'])
        account = self._session(PLEX_ACCOUNT, secret).request('/api/v2/user')
        if type(account) is not dict:
            raise PanError('PAN_REPLY_INVALID')
        owner = ident(account.get('id'))
        self.cloud = self._session(_CLIENTS, secret)
        self._check()
        home = self.cloud.request('/api/v2/home/users') if account.get('home') is True else [account]
        choices = rows(home, 'users', 32) if type(home) is dict else rows({'users': home}, 'users', 32)
        for user in choices:
            uid = ident(user.get('id'))
            label = _display(user.get('title') or user.get('username'), 'Plex · ' + uid)
            protected = user.get('protected', False)
            if type(protected) is not bool:
                raise PanError('PAN_REPLY_INVALID')
            switch = ident(user.get('uuid')) if uid != owner or protected else ''
            self.users.append((uid, label, switch, protected))
        if not self.users or len({r[0] for r in self.users}) != len(self.users):
            raise PanError('PAN_ACCOUNT_ID_INVALID')
        self.phase = 'user'
        return dict(users=[dict(name=name, protected=protected) for _, name, _, protected in self.users])

    def user(self, index, pin):
        uid, name, switch, protected = _choice(self.users, index)
        if type(pin) is not str or (not re.fullmatch('[0-9]{4}', pin) if protected else pin != ''):
            raise PanError('PAN_CREDENTIALS_INVALID')
        if switch:
            result = self.cloud.request('/api/v2/home/users/' + switch + '/switch',
                                        method='POST', data={'pin': pin} if pin else None)
            if type(result) is not dict or ident(result.get('id')) != uid:
                raise PanError('PAN_ACCOUNT_ID_INVALID')
            self.cloud = self._session(_CLIENTS, token(result.get('authToken')))
            self._check()
        self.uid = uid
        old = self.previous[0]
        if old and old.metadata['user_id'] != uid:
            raise PanError('PAN_ACCOUNT_ID_INVALID')
        resources = self.cloud.request('/api/v2/resources', query=dict(includeHttps=1, includeRelay=0, includeIPv6=1))
        self.cloud = None
        choices = {}
        for resource in rows({'resources': resources}, 'resources'):
            if 'server' not in str(resource.get('provides', '')).split(',') or not resource.get('accessToken'):
                continue
            sid = ident(resource.get('clientIdentifier'))
            if (self.required_server and sid != self.required_server) or old and sid != old.metadata['server_id']:
                continue
            title = _display(resource.get('name')) + ' · ' + name
            for order, uri in _connections(resource, self.requested):
                entry = (order, title[:80], sid, token(resource['accessToken']))
                if uri in choices and choices[uri] != entry:
                    raise PanError('PAN_ACCOUNT_ID_INVALID')
                if len(uri) > 180 or len(choices) >= 32:
                    raise PanError('PAN_REPLY_INVALID')
                choices[uri] = entry
        if not choices:
            raise PanError('PAN_SERVER_NOT_FOUND')
        self.servers = sorted(((uri, *row) for uri, row in choices.items()), key=lambda x: (x[1], x[2]))
        self.phase = 'probe'
        return dict(servers=[dict(name=title, address=uri, local=not order[0])
                             for uri, order, title, _, _ in self.servers])

    def probe(self, index, name):
        uri, _, title, sid, secret = _choice(self.servers, index)
        self.servers = []
        same = [(src, revision) for src, revision in self.legacy
                if src.metadata['server_id'] == sid and src.metadata['user_id'] == self.uid]
        if len(same) == 1:
            self.previous = same[0]
            self.source_id = self.previous[0].id
            name = self.previous[0].name
            self._check()
        session = self._session(uri, secret)
        with session.budget(10):
            try:
                checked = public_identity(uri, session.deadline, self.cancelled)
            except LibraryError:
                raise PanError('PAN_NETWORK_ERROR') from None
            if checked != sid:
                raise PanError('PAN_ACCOUNT_ID_INVALID')
            self._check()
            reply = session.request('/library/sections')
        if type(reply) is not dict or type(reply.get('MediaContainer')) is not dict:
            raise PanError('PAN_REPLY_INVALID')
        rows(reply['MediaContainer'], 'Directory')
        self.source = validate_source(Source(self.source_id, name or title, 'media_server', uri, password=secret,
            metadata=dict(schema=2, provider='plex', server_id=sid, user_id=self.uid)))
        self.phase = 'save'
        return dict(verified=True)

    def save(self):
        accounts = self.host.servers
        with closing(accounts._registry()) as store:
            accounts._publish_edit(self.host._server_publish, lambda: not self.cancelled(),
                lambda: store.save(self.source, expected_snapshot=self.previous, activate_server=self.binding))
        self.phase = 'saved'
        accounts.snapshot('plex')
        return dict(saved=True, source_id=self.source.id)


def dispatch(host, attempt, body):
    """One revocable attempt. No network I/O while holding the service lock."""
    step = body.get('step')
    with host.lock:
        host._prune()
        if step == 'cancel':
            if host.plex_link and host.plex_link.attempt == attempt:
                host.plex_link = None
            # A UI cancellation may arrive before its worker's first request.
            host.cancelled_attempts[('plex', attempt)] = (host.clock(), None)
            return {}
        if step == 'start':
            if ('plex', attempt) in host.cancelled_attempts:
                raise PanError('PAN_ATTEMPT_EXPIRED')
            host.plex_link = Link(host, attempt)
        flow = host.plex_link
        if flow is None or flow.attempt != attempt:
            raise PanError('PAN_ATTEMPT_EXPIRED')
        if flow.cancelled():
            host.plex_link = None
            raise PanError('PAN_ATTEMPT_EXPIRED')
        if not flow.lock.acquire(False):
            raise PanError('PAN_LOGIN_BUSY')
    try:
        params = {k: v for k, v in body.items() if k not in ('attempt', 'step')}
        fields = {'start': {'source_id', 'generation', 'binding', 'address', 'discovered_id'},
                  'poll': set(), 'user': {'index', 'pin'}, 'probe': {'index', 'name'}, 'save': set()}
        if step != flow.phase or fields.get(step) != set(params):
            raise PanError('PAN_ROUTE_REJECTED')
        if step != 'start':
            flow._check()
        result = getattr(flow, step)(**params)
        if step != 'save':
            flow._check()
        return result
    except Exception:
        with host.lock:
            if host.plex_link is flow:
                host.plex_link = None
        raise
    finally:
        with host.lock:
            if host.plex_link is flow and step == 'save':
                host.plex_link = None
        flow.lock.release()
