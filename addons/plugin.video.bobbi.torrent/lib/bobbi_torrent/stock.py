"""Bind a controlled BT request to the existing stock Kodi playback selection."""
from dataclasses import dataclass
from time import monotonic, sleep
from urllib.parse import urlsplit
from weakref import WeakMethod
import re

from bobbi_core.playback_request import digest, torrent_file_identity
from bobbi_core.prepared_retry import transient_read_failure
from .backend import BackendError
from .torrent_identity import magnet_hash


@dataclass(frozen=True)
class OfflineChoice:
    """Private to the picker invocation. No raw URL or tracker in the reservation."""
    selection_identity: str
    info_hash: str
    origin: str
    download_identity: str
    release_bytes: int = 0
    file_index: int | None = None


def selected_source(locator, expected_hash=''):
    """Use the verified magnet hash or the exact selected HTTP torrent URL."""
    if not isinstance(locator, str) or not 0 < len(locator) <= 16384:
        raise ValueError('TORRENT_SOURCE_INVALID')
    if locator.startswith('magnet:?'):
        info_hash = magnet_hash(locator)
        if expected_hash:
            comparison = magnet_hash('magnet:?xt=urn:btih:' + expected_hash)
            if info_hash != comparison:
                raise ValueError('TORRENT_SOURCE_CHANGED')
        return 'bt:' + info_hash
    parsed = urlsplit(locator)
    if parsed.scheme not in ('https', 'http') or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('TORRENT_SOURCE_INVALID')
    return 'transport:' + digest(locator)


def media(result):
    """Only the final resolved file goes to Kodi, never the magnet or plugin URL."""
    chosen = {key: result['file'][key] for key in ('id', 'path', 'length')}
    info_hash = result['info_hash']
    torrent_file_identity(info_hash, chosen['id'], chosen['path'], chosen['length'])
    return dict(url=result['url'], info_hash=info_hash, file_id=chosen['id'], torrent_path=chosen['path'],
                _torrent=dict(info_hash=info_hash, file=chosen), resolved_backend='local_torrserver',
                file_evidence=result.get('file_evidence', 'AUTO_VERIFIED_FILE'))


class Selection:
    """A reader of a previously authorised request. A plugin URL alone grants no playback."""

    def __init__(self, request, call, *, prepare=False, expected_hash=''):
        self.request = request
        self.request_id = request['request_id']
        self.call = call
        self._cancel_check = None
        try:
            self.expected_hash = (magnet_hash('magnet:?xt=urn:btih:' + expected_hash) if expected_hash else None)
            self.locator = request['magnet'] if request['action'] == 'play_magnet' else request['url']
            self.source = selected_source(self.locator, expected_hash)
        except (KeyError, TypeError, ValueError):
            raise BackendError('TORRENT_SOURCE_INVALID', 'invalid_request', dict(stage='binding')) from None
        operation = 'torrent_reserve' if prepare else 'torrent_current'
        reserved = self._call(operation, selection_identity=self.source)
        if (not isinstance(reserved, dict) or reserved.get('state') != 'selected'
                or reserved.get('request_id') != self.request_id or reserved.get('selection_identity') != self.source
                or type(reserved.get('generation')) is not int or reserved['generation'] < 1
                or not isinstance(reserved.get('account'), dict)):
            raise BackendError('TORRENT_NOT_SELECTED', 'superseded', dict(stage='binding'))
        self.reserved = reserved

    def bind_cancel_check(self, check):
        self._cancel_check = WeakMethod(check)

    def _call(self, operation, **params):
        try:
            body = dict(operation=operation, request_id=self.request_id, **params)
            if operation == 'torrent_current' and self._cancel_check is not None:
                return self._read_current(body)
            return self.call('standard_playback', body)
        except BackendError:
            raise
        except (OSError, RuntimeError, ValueError):
            raise BackendError('TORRENT_OWNERSHIP_UNAVAILABLE', diagnostic=dict(stage='binding')) from None

    def _read_current(self, body):
        # Each observer rechecks only its own read on the original binding.
        # Neither the watchdog nor a later check can spend another's budget.
        deadline = monotonic() + 3  # Existing playback client timeout.
        try:
            state = self.call('standard_playback', dict(body))
        except OSError as error:
            check = self._cancel_check()
            if check is None or not transient_read_failure(error):
                raise
            check()
            for pause in (.05, .1):
                if deadline - monotonic() <= pause:
                    raise
                sleep(pause)
                check()
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise
                try:
                    state = self.call('standard_playback', dict(body), timeout=remaining)
                except OSError as retry:
                    if not transient_read_failure(retry):
                        raise
                else:
                    break
                finally:
                    check()
            else:
                raise
        if monotonic() >= deadline:
            raise TimeoutError()
        return state

    def owned_state(self, request_id):
        if request_id != self.request_id or self._call('torrent_current', selection_identity=self.source) != self.reserved:
            raise BackendError('TORRENT_SELECTION_CHANGED', 'superseded', dict(stage='binding'))
        return self.reserved

    def resolve_torrent(self, request_id, locator, info_hash, verified):
        if (locator != self.locator or not isinstance(info_hash, str) or not re.fullmatch('[a-f0-9]{40}', info_hash)
                or info_hash != verified or self.expected_hash and self.expected_hash != info_hash
                or self.source.startswith('bt:') and self.source != 'bt:' + info_hash):
            raise BackendError('TORRENT_SOURCE_CHANGED', 'source_identity_mismatch', dict(stage='binding'))
        self.owned_state(request_id)
        return dict(generation=self.reserved['generation'], request_id=self.request_id,
                    selection_identity=self.source, info_hash=info_hash)

    def validate_torrent_resolution(self, request_id, resolution, info_hash):
        if resolution != self.resolve_torrent(request_id, self.locator, info_hash, info_hash):
            raise BackendError('TORRENT_SELECTION_CHANGED', 'superseded', dict(stage='binding'))
        return self.source

    def bind_offline_hash(self, info_hash, release_bytes):
        """Keep the original transport identity for episode, movie and final checks."""
        ticket = self._call('torrent_bind', selection_identity=self.source,
                            generation=self.reserved['generation'], info_hash=info_hash,
                            release_bytes=release_bytes)
        if ticket != dict(self.reserved, source_info_hash=info_hash):
            raise BackendError('TORRENT_SELECTION_CHANGED', 'superseded', dict(stage='binding'))
        self.reserved, self.expected_hash = ticket, info_hash

    def register(self, result):
        self.validate_torrent_resolution(self.request_id, result['resolution'], result['info_hash'])
        data = media(result)
        data.update(request_id=self.request_id, _account=self.reserved['account'], selection_policy='exact',
                    title=self.request.get('title') or data['torrent_path'],
                    source_title=self.request.get('release_title') or data['torrent_path'],
                    mode=self.request.get('category', 'movie'))
        if self.request.get('season', '').isdecimal() and self.request.get('episode', '').isdecimal():
            data['tv_data'] = dict(season=int(self.request['season']), episode=int(self.request['episode']))
        response = self._call('register', data=data)
        if not isinstance(response, dict) or response.get('accepted') is not True:
            raise BackendError('TORRENT_REGISTRATION_REJECTED', 'invalid_request', dict(stage='binding'))
        self.reserved = dict(self.reserved, state='submitted')
        self.owned_state(self.request_id)
        from bobbi_platform.kodi import apply_registration
        apply_registration(data, response)
        return data

    def cancel(self):
        if self.reserved['state'] != 'selected':
            return False
        self.owned_state(self.request_id)
        return self._call('cancel').get('cancelled') is True


class ConfiguredMagnet:
    """Use an installed backend for pasted magnets and a previously proved next file."""

    def __init__(self, binding, config):
        self.binding, self.config = binding, config

    def select_source(self, expected_hash, magnet, choose_file, cancelled, budget, recheck_files=None):
        from contextlib import closing
        from time import monotonic, sleep
        from bobbi_platform.torrserver import (Cancelled, MetadataTimeout, TorrServerError,
            checked_files, choose_video, selected_magnet)
        from .backend import Backend, BackendError

        def check():
            if cancelled() or not self.binding.is_current():
                raise Cancelled('SELECTION_CHANGED')

        info_hash, link = selected_magnet(expected_hash, magnet)
        deadline = monotonic() + min(budget, self.config['metadata_seconds'])
        check()
        try:
            with closing(Backend(self.config)) as backend:
                backend.ready(check)
                backend.add(info_hash, link, None, deadline, check)
                while True:
                    check()
                    if monotonic() >= deadline:
                        raise MetadataTimeout('METADATA_DEADLINE')
                    files = checked_files(backend.status(info_hash, deadline, check), info_hash)
                    if files:
                        break
                    sleep(min(.25, max(0, deadline - monotonic())))
                selected = choose_video(files, choose_file, check)
                if recheck_files is not None:
                    latest = checked_files(backend.status(info_hash, monotonic()+2, check), info_hash)
                    if selected not in latest or (recheck_files() and set(latest) != set(files)):
                        raise TorrServerError('SELECTED_FILE_CHANGED')
                check()
                url = backend.stream_url(info_hash, {'id': selected.id, 'path': selected.path})
                return dict(url=url, info_hash=info_hash, file_id=selected.id,
                            file_path=selected.path, size=selected.size)
        except BackendError as error:
            check()
            raise TorrServerError(error.code) from None
