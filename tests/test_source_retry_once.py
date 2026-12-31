"""Stock selection lifecycle and cancellable one-shot fallback, without network IO."""
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from bobbi_core import share_failure
from bobbi_core.source_list_session import SourceListSession
from bobbi_platform.runtime import _ownership_request
from test_portable_picker import picker
from test_selected_115_preparation import scene


ROOT = Path(__file__).resolve().parents[1]
GUEST = dict(account_id='', authenticated=False, epoch=0)
ACCOUNT = dict(account_id='115:' + 'b' * 64, authenticated=True, epoch=8)
MEDIA = dict(mode='tv', ids=dict(tmdb_id='42'), season=1, episode=2)


@pytest.fixture
def retry(picker, monkeypatch):
    for path in ('script.module.bobbi.catalog/lib', 'plugin.video.bobbi.torrent/lib'):
        monkeypatch.syspath_prepend(str(ROOT / 'addons' / path))
    from bobbi_platform import i18n
    from bobbi_torrent import entry
    from bobbi_torrent.backend import BackendError
    from lib.domain.torrent import TorrentStream
    state = SimpleNamespace(account=dict(GUEST), ticks=[], selected=[], attempts=[], enabled=True,
                            category='metadata_timeout', diagnostic={}, on_tick=lambda: None)
    rows = [TorrentStream(type='Torrent', guid=name, title='Series.S01E02.1080p.WEB-DL.x264-GROUP' + name.upper(),
                          infoHash=name * 40, seeders=5, size=2**30) for name in 'abc']
    state.rows = rows
    session = state.session = SourceListSession(MEDIA, list)
    session.retry_enabled = lambda: state.enabled
    window = state.window = picker.window([])
    window.source_session = session
    window._source_interacted = True
    window.position = 0
    window.item_information = dict(mode='tv', ids=dict(tmdb_id='42'), title='Series',
                                   tv_data=dict(season=1, episode=2))
    picker.actor.accounts.is_current = lambda value: value == state.account
    picker.module.xbmc.log = lambda *args: None
    picker.module.xbmc.LOGINFO, picker.module.xbmc.LOGWARNING = 1, 2
    monkeypatch.setattr(i18n, 'tr', lambda code, zh, en, **kw: zh)
    def wait(n):
        state.on_tick()
        return picker.aborted
    picker.module.xbmc.Monitor = lambda: SimpleNamespace(
        waitForAbort=wait, abortRequested=lambda: picker.aborted)
    picker.module.xbmcgui.DialogProgress = lambda: SimpleNamespace(
        create=lambda *a: state.ticks.append(0), update=lambda pct, text: state.ticks.append(pct),
        iscanceled=lambda: picker.progress_cancelled, close=lambda: state.ticks.append('closed'))

    def control(action, body):
        if action == 'account_status':
            return dict(state.account)
        assert action == 'standard_playback'
        assert body['operation'] in ('select', 'current', 'register', 'cancel', 'subtitle_start')
        if body['operation'] == 'select':
            assert _ownership_request(action, body)
            state.selected.append(body)
        if body['operation'] == 'subtitle_start':
            return {}
        return picker.actor.dispatch(body)
    picker.module.call = control

    def ensure(row, **options):
        state.attempts.append(row.guid)
        assert options == {'local_bt': True}
        return dict(window.item_information, url='plugin://plugin.video.bobbi.torrent/play_magnet',
                    is_torrent=True, info_hash=row.infoHash)
    window._ensure_playback_info = ensure
    state.file = 'Series.S01E02.1080p.WEB-DL.x264-GROUPB.mkv'

    def resolve(data, call, cancelled, prepared_session, **options):
        assert prepared_session is None and not options.get('offline_115') and not options.get('choose_file')
        if len(state.attempts) == 1 and hasattr(state, 'status'):
            from bobbi_torrent.torrent_identity import resolve_http
            from requests import Response
            reply = Response()
            reply.status_code = state.status
            reply._content_consumed = True
            try:
                resolve_http('https://test.invalid/a.torrent', lambda *a, **kw: reply,
                             lambda: None, lambda: 0, 1)
            except BackendError:
                raise
            except Exception:
                raise BackendError('TORRENT_DOWNLOAD_FAILED', 'torrent_download_failed') from None
        if len(state.attempts) == 1 or state.category == 'buffer_timeout':
            raise BackendError('TORRENT_FAILED', state.category, state.diagnostic)
        assert data.pop('_auto_local_fallback') is True
        return dict(resolved_backend='local_torrserver', file_evidence='AUTO_VERIFIED_FILE',
                    _torrent=dict(info_hash=data['info_hash'], file=dict(path=state.file, id=1, length=2**30)),
                    torrent_path=state.file, url='http://127.0.0.1:8090/stream/checked.mkv')
    monkeypatch.setattr(entry, 'resolve_for_stock', resolve)

    def open_picker():
        if state.selected:
            return
        window._picker_account = dict(state.account)
        session.publish(session.epoch, 'initial', state.rows)
        window.list_sources = state.rows[:getattr(state, 'cap', 3)]
        window._rendered_keys = [session.key(s) for s in window.list_sources]
        window._restore_key = window._rendered_keys[window.position]
        row = session.capture(session.epoch, window._restore_key, collect_siblings=True)
        picker.module.queue_selected(window, row, local_bt=row.type == 'Torrent')
    window._run_progressive_window = open_picker
    state.run = lambda: picker.module.manual_modal(window, None)
    return state


def test_local_timeout_reserves_exactly_one_fresh_local_request(retry, picker):
    assert retry.run()
    assert retry.attempts == ['a', 'b'] and len(picker.opened) == 1
    first, second = retry.selected
    assert first['request_id'] == second['retry_of'] != second['request_id']
    assert not retry.ticks
    registered = picker.actor.current
    assert registered.state == 'submitted' and registered.source.mode == 'local_bt'
    assert registered.preparation.state == 'closed' and registered.source.retry_of == first['request_id']
    assert registered.data['info_hash'] == 'b' * 40
    assert not picker.dialogs


@pytest.mark.parametrize('status', [404, 410, 401, 403, 500])
def test_only_missing_and_gone_torrent_urls_allow_switching(retry, picker, status):
    retry.status = status
    retry.rows[0].url = 'https://test.invalid/a.torrent'
    retry.rows[0].infoHash = ''
    assert retry.run() == (status in (404, 410))
    assert len(picker.opened) == int(status in (404, 410))


@pytest.mark.parametrize('case', ['valid', 'remake', 'no_year', 'wrong_file', 'missing_year_proof'])
def test_movie_identity_must_match_the_catalogue_year_and_resolved_file(retry, picker, case):
    import json
    from bobbi_core.movie_years import from_details
    retry.window.item_information = dict(mode='movies', ids=dict(tmdb_id=42), title='Film')
    retry.session.media = json.dumps(retry.window.item_information)
    if case != 'missing_year_proof':
        retry.session.movie_years = from_details(dict(id=42, release_date='2019-01-01'), 42)
    retry.cap = 2
    for row in retry.rows:
        row.title = row.title.replace('Series.S01E02', 'Film.2019')
    if case == 'remake':
        retry.rows[1].title = retry.rows[1].title.replace('2019', '2005')
    if case == 'no_year':
        retry.rows[1].title = retry.rows[1].title.replace('2019.', '')
    retry.file = ('Film.2020' if case == 'wrong_file' else 'Film.2019') + '.1080p.WEB-DL.x264-GROUPB.mkv'
    assert retry.run() == (case == 'valid')
    assert len(picker.opened) == int(case == 'valid')


@pytest.mark.parametrize('case', ['off', 'cancelled', 'unknown', 'identity', 'picker', 'back', 'cap',
                                  'during', 'disabled', 'account', 'replacement', 'profile', 'aborted',
                                  'work', 'episode', 'pack', 'same_hash', 'wrong_file', 'second_timeout'])
def test_no_authority_from_cancellation_or_uncertain_identity(retry, picker, case):
    if case == 'off':
        del retry.session.retry_enabled
    if case == 'cap':
        retry.cap = 1
    if case in ('cancelled', 'unknown', 'identity'):
        retry.category = {'identity': 'target_unresolved', 'cancelled': 'cancelled', 'unknown': 'startup_timeout'}[case]
    if case in ('picker', 'back', 'second_timeout'):
        retry.category = 'buffer_timeout'
        retry.diagnostic = {'picker': dict(file_choice_ms=0), 'back': dict(wait_choice='sources')}.get(case, {})
    if case in ('work', 'episode', 'pack', 'same_hash'):
        retry.cap = 2
        row = retry.rows[1]
        if case == 'work':
            row.title = row.title.replace('Series', 'Sequel')
        if case == 'episode':
            row.title = row.title.replace('E02', 'E03')
        if case == 'pack':
            row.isPack = True
        if case == 'same_hash':
            row.infoHash = retry.rows[0].infoHash
    if case == 'wrong_file':
        retry.file = retry.file.replace('E02', 'E03')
    def interrupt():
        if case == 'during':
            retry.session.cancel()
        if case == 'disabled':
            retry.enabled = False
        if case == 'account':
            retry.account['epoch'] += 1
        if case == 'replacement':
            picker.actor.select('d' * 32, retry.account)
        if case == 'profile':
            retry.session.cancel()
        if case == 'aborted':
            picker.aborted = True
    retry.on_tick = interrupt
    assert not retry.run()
    assert retry.attempts == (['a', 'b', 'c'] if case == 'second_timeout' else ['a', 'b'] if case == 'wrong_file' else ['a'])
    assert not picker.opened and not picker.dialogs
    if case == 'replacement':
        assert picker.actor.current_request('d' * 32)


@pytest.mark.parametrize('case', ['verified', 'known', 'uncertain', 'wrong_account', 'wrong_size', 'wrong_episode',
                                  'identity_changed', 'no_receipt'])
def test_revoked_share_retries_only_a_verified_same_file(retry, picker, monkeypatch, case):
    from bobbi_catalog.api import ShareError
    from bobbi_core.sharelib_catalog import fields, verified
    from lib.clients import catalog_providers
    from lib.domain.torrent import TorrentStream, catalog_identity
    monkeypatch.setattr(catalog_providers, 'providers', lambda: ('sharelib',))
    retry.account = dict(ACCOUNT)
    def row(key):
        entry = dict(name='Series.S01E02.1080p.mkv', key=key * 64, size=2**30, _verified=case != 'uncertain')
        card = TorrentStream(**fields(entry), catalogIdentity=catalog_identity('42', 'tv', 1, 2))
        card.verifiedShareFile = verified(entry)
        identity = share_failure.card_tuple(vars(card), 'tv:42:1:2')
        account = dict(ACCOUNT, epoch=7) if case == 'wrong_account' and key == 'b' else ACCOUNT
        card.shareState = dict(share_failure.resolution_state(identity, account, 'share_revoked', 1), code='')
        return card
    first, second = retry.rows = [row('a'), row('b')]
    if case == 'known':
        first.verifiedShareFile = False
        first.shareFailure = first.shareState['code'] = 'share_revoked'
        retry.rows.reverse()
        retry.window.position = 1
    if case == 'wrong_size':
        second.size += 1
    if case == 'wrong_episode':
        second.catalogIdentity['episode'] += 1
    def ensure(source):
        retry.attempts.append(source.guid)
        if source.guid == first.guid:
            error = ShareError('identity_changed' if case == 'identity_changed' else 'share_revoked')
            if case != 'no_receipt':
                error.share_state = dict(first.shareState, observed=2, code=error.code)
            raise error
        return dict(url='http://127.0.0.1:8090/stream/share.mkv')
    retry.window._ensure_playback_info = ensure
    ok = case in ('verified', 'known')
    assert retry.run() == ok
    expected = [] if case == 'known' else [first.guid]
    assert retry.attempts == (expected + [second.guid] if ok else expected)
    assert len(picker.opened) == int(ok) and not picker.dialogs


@pytest.mark.parametrize('case', ['cancel', 'superseded', 'submitted', 'account', 'offline', 'replay', 'cloud'])
def test_resident_refuses_late_or_expanded_retry_even_after_a_successful_current_read(picker, case):
    actor = picker.actor
    parent, child = 'a' * 32, 'b' * 32
    actor.select(parent, GUEST)
    retry = dict(operation='select', retry_of=parent, request_id=child, account=GUEST)
    if case == 'cancel':
        actor.retire('CANCELLED')
    if case == 'superseded':
        actor.select('c' * 32, GUEST)
    if case == 'submitted':
        actor.current.state = 'submitted'
    if case == 'account':
        retry['account'] = ACCOUNT
    if case == 'offline':
        actor.current.source.mode = 'offline_115'
    if case == 'replay':
        for index in 'bcd':
            assert actor.dispatch(retry)['request_id'] == index * 32
            assert actor.dispatch(retry) == {}
            retry.update(retry_of=index * 32, request_id=chr(ord(index)+1) * 32)
    if case == 'cloud':
        retry['offline_115'] = True
        assert not _ownership_request('standard_playback', retry)
    original = actor.current
    assert actor.dispatch(retry) == {} and actor.current is original


@pytest.mark.parametrize('state', ['idle', 'playing', 'replaced', 'cancelled', 'offline'])
def test_service_preserves_newer_playback_and_preparation_state(scene, state):
    service = scene.player
    parent = 'a' * 32
    scene.select(consent=True if state == 'offline' else None, request=parent)
    service.player = SimpleNamespace(isPlaying=lambda: state == 'playing')
    if state == 'replaced':
        scene.select(consent=None, request='c' * 32)
    if state == 'cancelled':
        service.session.retire('CANCELLED')
    old_preparation, old_selection = service.prepared_session, service.session.current
    cleared = []
    service.clear_subtitle_state = lambda: cleared.append(True)
    body = dict(operation='select', retry_of=parent, request_id='b' * 32, account=scene.scope)
    reply = service.dispatch(body)
    if state != 'idle':
        assert reply == {} and not cleared
        assert service.prepared_session is old_preparation and service.session.current is old_selection
        return
    assert reply['request_id'] == body['request_id'] and cleared == [True]
    selection = service.session.current
    assert selection.preparation.state == 'closed' and selection.source.mode == 'local_bt'
    assert selection.source.retry_of == parent and old_selection.cancel.is_set()
    assert not service.session.dispatch(dict(operation='preparation_current', method='prepare',
        request_id=reply['request_id'], account=scene.scope, intent=scene.intent))


@pytest.mark.parametrize('step', ['account', 'select'])
def test_back_during_foreground_admission_never_enters_resolver(picker, step):
    from threading import Event
    from test_portable_picker import source
    window = picker.window([source()], progressive=True)
    window._source_closed = Event()
    invoke = picker.module.call
    def interrupt(action, body):
        if (step == 'account' and action == 'account_status') or body.get('operation') == step:
            window._source_closed.set()
        return invoke(action, body)
    picker.module.call = interrupt
    assert not picker.module.manual_modal(window, None)
    assert not picker.sources and not picker.opened and not picker.dialogs
    assert picker.actor.current is None or picker.actor.current.state == 'retired'
