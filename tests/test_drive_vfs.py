"""Kodi and Host directory contracts with synthetic drive accounts and no provider traffic."""
from copy import deepcopy
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from threading import Event
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4
import sys
import time

import pytest

from fake_kodi_host import ListItem

from bobbi_platform import pan_directory_ui, pan_service, runtime
from bobbi_platform.account_manager import AccountManager
from bobbi_platform.host import Host
from bobbi_platform.pan_accounts import PanAccounts, PanError, PROVIDERS
from bobbi_core.file_ref import from_selected
from test_accounts import credential
from test_ce2096_pan_playback import entry
from test_library_plugin import plugin


def params(url):
    return dict(parse_qsl(urlsplit(url).query))


def file(number, name='Film.2160p.HEVC.DV.Atmos.mkv'):
    return dict(file_id=str(number), size=2048, directory=False, name=name)


@pytest.fixture
def drives(tmp_path, monkeypatch):
    legacy = AccountManager(tmp_path / 'fixture-115.json')
    legacy.install(credential(), legacy.snapshot())
    native = PanAccounts(tmp_path / 'fixture-drives.json',
                         {key: lambda value: ('fixture', value) for key, _ in PROVIDERS if key != '115'})
    client = SimpleNamespace(requests=[], change=None)
    for key, _ in PROVIDERS[1:]:
        native.install({'opaque': 'not-for-kodi'}, native.snapshot(key))

    def create(key, saved):
        def read(parent, page, size, **options):
            client.requests.append((key, parent, page, size, options))
            if client.change:
                return client.change(key, parent, page)
            if parent in ('0', '/'):
                return dict(items=[dict(file_id='drive:root' if key == 'aliyun' else '47',
                                        path='/private-child', name='Folder', directory=True, size=0)],
                            has_more=False)
            movie = file('drive:51' if key == 'aliyun' else '51')
            result = dict(items=[movie, file(52, 'ignore.py')], has_more=page == 1)
            if key in ('aliyun', '139', 'xunlei'):
                result['next_cursor'] = 'private-marker' if page == 1 else ''
            return result
        return SimpleNamespace(list_files=read)

    service = pan_service.PanService(tmp_path, legacy, accounts=native, client_factory=create)
    client.service, client.native = service, native
    client.rpc = lambda action, body, **kw: service.dispatch(action, body)
    monkeypatch.setattr(pan_directory_ui, 'bind_call', lambda _: client.rpc)
    yield client
    service.close()


def browse(plugin, route):
    plugin.rows.clear()
    plugin.ended.clear()
    plugin.module.execute(17, params(route) if isinstance(route, str) else route)
    assert len(plugin.ended) == 1 and plugin.ended[0][1]['cacheToDisc'] is False
    return list(plugin.rows)


def test_all_ten_drives_use_stock_folder_file_and_page_contracts(plugin, drives):
    root = browse(plugin, dict(action='native_files'))
    assert len(root) == 11 and not drives.requests
    assert all(row[2] for row in root[:-1]) and not root[-1][2]
    for (key, _), (target, _, _) in zip(PROVIDERS, root):
        (child, _, folder), = browse(plugin, target)
        assert folder and set(params(child)) == {'action', 'entry'}
        (movie, card, folder), (more, next_item, more_folder) = browse(plugin, child)
        assert not folder and card.properties['IsPlayable'] == 'true'
        assert card.info['size'] == 2048 and card.lookup is False
        assert card.label2 == '4K · HEVC · DV · Atmos · 2 KB'
        assert params(movie)['action'] == 'pan_vfs_play' and set(params(movie)) == {'action', 'entry'}
        assert more_folder and next_item.properties['Bobbi.NextPage'] == 'true'
        assert not any(value in movie + child + more + target for value in
                       ('private-child', 'private-marker', 'not-for-kodi', 'Film', 'drive:', 'account'))
        assert len(browse(plugin, more)) == 1
        recent = drives.requests[-1]
        assert recent[:4] == (key, '/private-child' if key == 'baidu' else
                              'drive:root' if key == 'aliyun' else '47', 2, 20)
        if key in ('aliyun', '139', 'xunlei'):
            assert recent[-1] == {'cursor': 'private-marker'}
        before = list(drives.requests)
        assert browse(plugin, child)[0][0] == movie
        assert drives.requests == before
    assert not plugin.calls and not plugin.resolved


def test_native_cloud_click_mints_fresh_one_use_ticket_and_rejects_old_epoch(plugin, drives):
    target = browse(plugin, dict(action='native_files'))[1][0]
    child = browse(plugin, target)[0][0]
    movie = params(browse(plugin, child)[0][0])['entry']
    issue = lambda: drives.rpc('pan_directory', dict(play=movie))
    first = issue()
    claimed = drives.rpc('pan_claim_play', first)
    assert claimed['file_ref']['parent'] == '47'
    assert claimed['selected']['file_id'] == '51'
    with pytest.raises(PanError, match='PLAY_EXPIRED'):
        drives.rpc('pan_claim_play', first)
    second = issue()
    assert first != second
    old = claimed['account']
    drives.native.install({'opaque': 'second'}, drives.native.logout(old))
    with pytest.raises(PanError, match='ACCOUNT_CHANGED'):
        issue()
    with pytest.raises(PanError, match='ACCOUNT_CHANGED'):
        drives.rpc('pan_claim_play', second)
    assert not browse(plugin, child) and not plugin.ended[0][1]['succeeded']
    assert len(drives.requests) == 2


def test_remote_replacement_at_same_path_does_not_retarget_existing_card(plugin, drives):
    target = browse(plugin, dict(action='native_files'))[1][0]
    child = browse(plugin, target)[0][0]
    selected = params(browse(plugin, child)[0][0])['entry']
    drives.change = lambda *args: dict(items=[file(51, 'Other.mkv')], has_more=False)
    now = drives.service.clock()
    drives.service.clock = lambda: now + 21
    assert params(browse(plugin, child)[0][0])['entry'] != selected
    with pytest.raises(PanError, match='FILE_CHANGED'):
        drives.rpc('pan_directory', dict(play=selected))


def test_refresh_is_confined_to_the_original_drive_and_folder(plugin, drives):
    drives.change = lambda *args: dict(items=[file(i, str(i) + '片' * 650 + '.mkv') for i in range(20)],
                                       has_more=True)
    root = browse(plugin, dict(action='native_files'))
    more = browse(plugin, root[1][0])[-1][0]
    assert list(params(more)) == ['action', 'entry']
    other = drives.native.snapshot('uc')
    scoped = drives.native.snapshot('quark')
    for expected, parent in [(other, '0'), (scoped, 'different')]:
        drives.rpc('pan_list_files', dict(expected=expected, parent=parent, page=1, refresh=True))
        assert browse(plugin, more)
    drives.rpc('pan_list_files', dict(expected=scoped, parent='0', page=1, refresh=True))
    assert not browse(plugin, more) and not plugin.ended[0][1]['succeeded']


def test_browse_cache_and_rate_limit_stay_scoped_to_the_provider(plugin, drives):
    from bobbi_platform.pan_request_policy import RateLimited
    root = browse(plugin, dict(action='native_files'))
    assert browse(plugin, root[1][0])
    def throttled(key, *_):
        if key == 'quark':
            raise RateLimited(60)
        return dict(items=[file(17)], has_more=False)
    drives.change = throttled
    child = browse(plugin, root[1][0])[0][0]
    assert not browse(plugin, child)
    assert not plugin.ended[0][1]['succeeded']
    assert browse(plugin, root[2][0])[0][1].label.endswith('.mkv')
    assert [row[0] for row in drives.requests] == ['quark', 'quark', 'uc']


def test_back_uses_host_cancellation_without_leaving_a_busy_kodi_worker(plugin, drives, monkeypatch, tmp_path):
    target = browse(plugin, dict(action='native_files'))[1][0]
    started, release, finished = Event(), Event(), Event()
    calls = []

    def slow(*args):
        started.set()
        release.wait(3)
        finished.set()
        return dict(items=[file(13)], has_more=False)

    def submit(handle, rows, count):
        assert not rows
        return not started.is_set()

    def call(action, body, **kw):
        calls.append(deepcopy(body))
        return drives.service.dispatch(action, body)

    server = runtime.Runtime(call, tmp_path / 'runtime.json')
    server.start()
    drives.change, drives.rpc = slow, runtime.bind_call(server.path)
    monkeypatch.setattr(plugin.module.xbmcplugin, 'addDirectoryItems', submit)
    before = time.monotonic()
    try:
        assert not browse(plugin, target)
        assert started.is_set() and not finished.is_set() and time.monotonic() - before < .6
        assert calls[-1] == dict(calls[0], cancel=True)
        assert not plugin.ended[0][1]['succeeded'] and not plugin.calls
    finally:
        release.set()
        assert finished.wait(1)
        server.close()


def test_account_switch_during_header_prevents_publication(plugin, drives, monkeypatch):
    target = browse(plugin, dict(action='native_files'))[1][0]
    monkeypatch.setattr(plugin.module.xbmcplugin, 'setContent',
                        lambda *_: drives.native.logout(drives.native.snapshot('quark')))
    assert not browse(plugin, target) and not plugin.ended[0][1]['succeeded']


def test_profile_change_during_cloud_page_rejects_old_listing_and_widget_is_offline(plugin, drives, monkeypatch):
    (target, card, folder), = browse(plugin, dict(action='home_drives'))
    assert folder and params(target) == {'action': 'native_files'} and not drives.requests
    target = browse(plugin, target)[1][0]
    monkeypatch.setattr(plugin.module.xbmcplugin, 'setContent', lambda *_: monkeypatch.setattr(
        plugin.module.xbmcvfs, 'translatePath', lambda path: str(plugin.path.parent / 'other')))
    assert not browse(plugin, target) and not plugin.ended[0][1]['succeeded']


def test_account_manager_enters_the_corresponding_vfs_folder_without_a_picker(plugin, drives, monkeypatch):
    from bobbi_platform import pan_ui
    monkeypatch.setattr(plugin.module.xbmc, 'getCondVisibility', lambda *_: True, raising=False)
    expected = drives.native.snapshot('quark')
    assert pan_ui.browse(dict(provider='quark', account=expected), plugin.module.xbmcgui.Dialog())
    [(command, target)] = plugin.calls
    assert command == 'builtin' and target.startswith('ActivateWindow(Videos,plugin://plugin.video.bobbi.library/')
    assert 'not-for-kodi' not in target and 'quark' not in target and 'action=pan_folder' in target
    assert not drives.requests


def test_only_verified_observation_receives_cached_poster(plugin, drives, tmp_path):
    (tmp_path / 'media-index.sqlite3').touch()
    pairs = {}
    def rpc(action, body, **kw):
        if action == 'catalog_describe':
            assert len(body['file_ids']) == 3 and set(body) == {'expected', 'file_ids'}
            return dict(items=[
                dict(entity_id=key, observation_key=pairs[key] if i != 1 else 'old',
                     review_state='auto_matched', poster_path='/poster.jpg' if i != 2 else 'https://bad.invalid/x.jpg')
                for i, key in enumerate(body['file_ids'])
            ])
        result = drives.service.dispatch(action, body)
        for row in result.get('items', []):
            if row.get('id'):
                pairs[row['id']] = row['observation']
        return result
    drives.rpc = rpc
    drives.change = lambda *_: dict(items=[file(i) for i in range(3)], has_more=False)
    target = browse(plugin, dict(action='native_files'))[1][0]
    rows = browse(plugin, target)
    assert rows[0][1].art['poster'] == 'https://image.tmdb.org/t/p/w342/poster.jpg'
    assert all('poster' not in card.art for _, card, _ in rows[1:])
    assert len(drives.requests) == 1


def test_host_projects_only_unfinished_matching_file_progress(plugin, drives, tmp_path, monkeypatch):
    expected = drives.native.snapshot('quark')
    seen = []
    def history_rows():
        seen.append('history')
        for index, reason in enumerate(('STOP', 'STOP', 'NATURAL_EOF')):
            selected = file(index, 'Different.mkv') if index == 1 else file(index)
            ref = from_selected(expected, selected, '0')
            yield dict(id=ref['id'], file_ref=ref, position=73, duration=718, completion_reason=reason)
    host = Host(tmp_path, file_history=SimpleNamespace(rows=history_rows))
    host.start()
    try:
        monkeypatch.setattr(host, '_pans', lambda: drives.service)
        drives.rpc = runtime.bind_call(host.runtime.path)
        drives.change = lambda *_: dict(items=[file(i) for i in range(3)], has_more=False)
        monkeypatch.setattr(plugin.module.xbmcgui.ListItem, 'addContextMenuItems',
                            lambda self, rows: setattr(self, 'context', rows), raising=False)
        target = browse(plugin, dict(action='native_files'))[1][0]
        rows = browse(plugin, target)
        url, card, _ = rows[0]
        assert card.properties['Bobbi.File.ResumeDetail'] == '看到 1:13'
        assert card.context == [('从 1:13 继续播放', 'PlayMedia(' + url + '&resume=true)')]
        assert all('Bobbi.File.ResumeDetail' not in card.properties for _, card, _ in rows[1:])
        assert seen == ['history']
    finally:
        host.close()


def test_page_split_preserves_long_unicode_rows_and_mobile_numbered_pages(plugin, drives):
    target = browse(plugin, dict(action='native_files'))[6][0]
    drives.change = lambda key, parent, page: dict(
        items=[file(i, f'{page}-{i}.' + '片' * 700 + '.mkv') for i in range(20)], has_more=page == 1)
    names = []
    for _ in range(20):
        rows = browse(plugin, target)
        names.extend(card.label for _, card, folder in rows if not folder)
        if not rows[-1][2]:
            break
        target = rows[-1][0]
    assert len(set(names)) == len(names) == 40
    assert len(drives.requests) == 2 and drives.requests[-1][:3] == ('139', '0', 2)


def test_real_loopback_messages_are_bounded_and_do_not_expose_provider_fields(drives, tmp_path):
    path = tmp_path / 'runtime.json'
    drives.change = lambda *_: dict(items=[file(i, '🎞' * 130 + '.mkv') for i in range(20)], has_more=False)
    server = runtime.Runtime(drives.service.dispatch, path)
    server.start()
    try:
        rpc = runtime.bind_call(path)
        target = rpc('pan_directory', {})['items'][1]['entry']
        request = dict(entry=target, operation_id=uuid4().hex)
        result = rpc('pan_directory', request)
        assert len(result['items']) == 20
        assert len(runtime.encode_message(dict(ok=True, result=result))) <= runtime.MAX_MESSAGE_BYTES
        assert 'not-for-kodi' not in str(result) and 'file_id' not in str(result)
    finally:
        server.close()


def test_playable_route_resolves_standard_handle_instead_of_starting_second_player(entry, monkeypatch):
    old = entry.module.call
    def rpc(action, body, **kwargs):
        if action == 'pan_directory':
            assert body == dict(play='e' * 32)
            return dict(ticket=entry.ticket)
        return old(action, body, **kwargs)
    monkeypatch.setattr(entry.module, 'call', rpc)
    monkeypatch.setattr(sys, 'argv', ['plugin://plugin.video.bobbi/', '19'])
    monkeypatch.setitem(sys.modules, 'xbmcplugin', SimpleNamespace())
    assert entry.module.play(dict(action='pan_vfs_play', entry='e' * 32))
    assert len(entry.played) == 1 and entry.played[0]['direct_playback_handoff'] is False


def test_forged_or_expired_playable_route_fails_one_resolver_without_blocking_dialog(entry, monkeypatch):
    rejected = []
    monkeypatch.setattr(sys, 'argv', ['plugin://plugin.video.bobbi/', '19'])
    monkeypatch.setattr(sys.modules['xbmcgui'], 'ListItem', ListItem, raising=False)
    monkeypatch.setitem(sys.modules, 'xbmcplugin', SimpleNamespace(
        setResolvedUrl=lambda handle, ok, item: rejected.append((handle, ok, item.offscreen))))
    entry.module.play(dict(action='pan_vfs_play', entry='e' * 32, ticket=entry.ticket))
    assert not entry.calls
    entry.module.play(dict(action='pan_vfs_play', entry='e' * 32))
    assert rejected == [(19, False, True)] * 2
    assert not entry.played and not entry.errors


@pytest.mark.parametrize('change', ['', 'file', 'generation', 'completed'])
def test_explicit_drive_resume_rechecks_the_claimed_writer_and_observation(entry, monkeypatch, change):
    original = entry.module.call
    ref = from_selected(entry.expected, entry.file, '0')
    history = dict(generation=1, session_id='b' * 32)
    saved = dict(history, sequence=0, file_ref=ref, position=124.25, duration=1600, completion_reason='STOP')
    if change == 'file':
        saved['file_ref'] = dict(ref, size=99)
    elif change == 'generation':
        saved['generation'] = 2
    elif change == 'completed':
        saved['completion_reason'] = 'NATURAL_EOF'
    entry.claim_extra = dict(file_ref=ref, history=history)
    def call(action, body, **kw):
        if action == 'pan_directory':
            return dict(ticket=entry.ticket)
        return original(action, body, **kw)
    monkeypatch.setattr(entry.module, 'call', call)
    monkeypatch.setattr(sys, 'argv', ['plugin://plugin.video.bobbi/', '19'])
    monkeypatch.setitem(sys.modules, 'lib.db.file_history', SimpleNamespace(
        FileHistory=lambda root: SimpleNamespace(get=lambda key: saved)))
    rejected = []
    monkeypatch.setattr(sys.modules['xbmcgui'], 'ListItem', ListItem, raising=False)
    monkeypatch.setitem(sys.modules, 'xbmcplugin', SimpleNamespace(
        setResolvedUrl=lambda handle, ok, item: rejected.append((handle, ok, item.offscreen))))
    entry.module.play(dict(action='pan_vfs_play', entry='e' * 32, resume='true'))
    if change:
        assert not entry.played and rejected == [(19, False, True)]
        assert 'pan_open_stream' not in [name for name, _ in entry.calls]
    else:
        assert entry.played[0]['_file_resume_position'] == 124.25 and not rejected


def claimed_115(entry, monkeypatch):
    from bobbi_platform.pan_stream import body
    entry.expected = dict(provider='115', account_id='115:' + 'f' * 64, epoch=1, authenticated=True)
    entry.file = dict(file(101, 'Movie.mkv'), parent='42', size=8, sha1='a' * 40)
    entry.body = body('115', entry.file, entry.ticket)
    ref = from_selected(entry.expected, entry.file, entry.file['parent'])
    writer = dict(generation=2, session_id='c' * 32)
    entry.claim_extra = dict(file_ref=ref, history=writer)
    saved = dict(writer, file_ref=ref, sequence=0, position=73.25, duration=600, completion_reason='STOP')
    monkeypatch.setattr(entry.module, '_history_record', lambda *_: saved)
    return saved


@pytest.mark.parametrize('case', ['continue', 'restart', 'cancel', 'takeover', 'account', 'profile',
                                  'writer', 'replacement', 'completed', 'no_history', 'first', 'unreadable', 'explicit'])
def test_115_file_confirm_resumes_only_the_observed_selection(entry, monkeypatch, case):
    from bobbi_platform.standard_session import StandardSession
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', SimpleNamespace(get_setting=lambda *a: True))
    saved = claimed_115(entry, monkeypatch)
    if case == 'replacement':
        saved['file_ref'] = from_selected(entry.expected, dict(entry.file, sha1='b' * 40), entry.file['parent'])
    elif case == 'completed':
        saved.update(completion_reason='NATURAL_EOF')
    elif case == 'no_history':
        entry.claim_extra['history'] = None
    elif case == 'first':
        entry.claim_extra['history']['generation'] = 1
        monkeypatch.setattr(entry.module, '_history_record', lambda *_: pytest.fail('First play reread history'))
    elif case == 'unreadable':
        def unavailable(*_):
            raise OSError('History unavailable')
        monkeypatch.setattr(entry.module, '_history_record', unavailable)
    owner = StandardSession(SimpleNamespace(require_current=lambda *a, **kw: None, is_current=lambda _: True))
    original, prompts, rejected = entry.module.call, [], []
    def rpc(action, fields, **kw):
        if action == 'pan_directory':
            return dict(ticket=entry.ticket)
        if action == 'standard_playback':
            return owner.dispatch(fields)
        return original(action, fields, **kw)
    def select(title, options):
        prompts.append(options)
        assert not any(name == 'pan_open_stream' for name, _ in entry.calls)
        if case == 'takeover':
            owner.select('d' * 32, entry.expected)
        elif case == 'account':
            owner.accounts.is_current = lambda _: False
        elif case == 'profile':
            def revoked():
                raise ValueError('PROFILE_CHANGED')
            entry.binding.require_current = revoked
        elif case == 'writer':
            saved.update(generation=3)
        return {'cancel': -1, 'restart': 1}.get(case, 0)
    monkeypatch.setattr(entry.module, 'call', rpc)
    monkeypatch.setattr(sys, 'argv', ['plugin://plugin.video.bobbi/', '19'])
    monkeypatch.setattr(sys.modules['xbmcgui'], 'Dialog', lambda: SimpleNamespace(select=select))
    monkeypatch.setattr(sys.modules['xbmcgui'], 'ListItem', ListItem, raising=False)
    monkeypatch.setitem(sys.modules, 'xbmcplugin', SimpleNamespace(
        setResolvedUrl=lambda handle, ok, item: rejected.append((handle, ok))))
    route = dict(action='pan_vfs_play', entry='e' * 32)
    if case == 'explicit':
        route.update(resume='true')
    try:
        entry.module.play(route)
        restart = case in ('replacement', 'completed', 'no_history', 'first', 'unreadable')
        assert prompts == ([] if restart or case == 'explicit' else [['从 1:13 继续播放', '从头播放']])
        started = restart or case in ('continue', 'restart', 'explicit')
        assert sum(name == 'pan_open_stream' for name, _ in entry.calls) == int(started)
        assert len(entry.played) == int(started)
        assert rejected == ([] if started else [(19, False)])
        if started:
            resume = case in ('continue', 'explicit')
            assert entry.played[0]['_file_resume_position'] == (73.25 if resume else 0)
            assert entry.played[0].get('_bobbi_start_over', False) is not resume
        if case == 'takeover':
            assert owner.current_request('d' * 32)
    finally:
        owner.close()


@pytest.mark.parametrize('choice,offset', [(None, None), (0, '73.25'), (1, '0')])
@pytest.mark.parametrize('lost_ack', [False, True])
def test_stock_resolver_hands_off_once_even_if_kodi_loses_ack(entry, monkeypatch, lost_ack, choice, offset):
    if choice is not None:
        claimed_115(entry, monkeypatch)
        monkeypatch.setattr(sys.modules['xbmcgui'], 'Dialog', lambda: SimpleNamespace(select=lambda *_: choice))
    path = Path(entry.module.__file__).with_name('stock_player.py')
    spec = importlib.util.spec_from_file_location('drive_stock_player', path)
    player = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(player)
    monkeypatch.setitem(sys.modules, 'lib.stock_player', player)
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', SimpleNamespace(get_addon_handle=lambda: 19, get_setting=lambda *a: True))
    monkeypatch.setitem(sys.modules, 'lib.services.standard_playback', SimpleNamespace(
        resolve_selected=lambda data, cancelled, session: data))
    original = entry.module.call
    def call(action, body, **kw):
        if action == 'pan_directory':
            return dict(ticket=entry.ticket)
        if action == 'standard_playback' and body['operation'] == 'subtitle_start':
            assert body['data']['_account']
            return dict(state='pending')
        if action == 'standard_playback' and body['operation'] in ('current', 'register'):
            return dict(current=True, accepted=True)
        return original(action, body, **kw)
    monkeypatch.setattr(entry.module, 'call', call)
    monkeypatch.setattr(sys, 'argv', ['plugin://plugin.video.bobbi/', '19'])
    results = []
    def resolve(handle, ok, item):
        results.append((handle, ok, item.path, item.properties.get('StartOffset')))
        if lost_ack:
            raise RuntimeError('lost')
    monkeypatch.setattr(sys.modules['xbmcgui'], 'ListItem', ListItem, raising=False)
    monkeypatch.setattr(sys.modules['xbmc'], 'Player', lambda: SimpleNamespace(
        play=lambda *_: pytest.fail('duplicate global play')), raising=False)
    monkeypatch.setitem(sys.modules, 'xbmcplugin', SimpleNamespace(setResolvedUrl=resolve))
    opened = entry.module.play(dict(action='pan_vfs_play', entry='e' * 32))
    assert results == [(19, True, 'http://127.0.0.1:12345/stream/' + 'b' * 32 + '/video.mkv', offset)]
    assert opened is not lost_ack
    assert not entry.errors and 'pan_close_stream' not in [kind for kind, _ in entry.calls]
