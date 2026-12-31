"""Exercise both stock subtitle directory jobs against the actual playback owner."""
import importlib.util
from datetime import timedelta
import json
from pathlib import Path
import re
import sqlite3
import sys
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
import xml.etree.ElementTree as ET

import pytest

from bobbi_core import project_metadata, subtitle_io
from bobbi_core.movie_years import MovieYears
from bobbi_core.subtitle_candidates import AssrtCandidates, publish
from bobbi_platform import kodi, paths, runtime
from test_manual_subtitle_provider import row as personal_row
from test_online_subtitles import FILE, INDEX, ROW, RAW
from test_standard_subtitle_search import pad, product, visit

ADDON = 'script.bobbi.opensubtitles'
ROOT = Path(__file__).resolve().parents[1] / 'addons' / ADDON
BASE = 'plugin://' + ADDON + '/'
KEY = 'FixtureKeyNeverAnActualCredential'
SEARCH = '?action=search&languages=Chinese%2CEnglish&preferredlanguage=Chinese'


@pytest.fixture
def native(monkeypatch, visit, tmp_path):
    state = SimpleNamespace(profile=tmp_path, requests=[], ended=[], results=[], claims=[], key='',
                            window=True, downloadfirst=False, empty=False, failure='', after=lambda _: None)
    state.db = tmp_path / ADDON / 'provider.sqlite3'
    state.root = tmp_path / 'plugin.video.bobbi' / 'subtitle-browser'
    state.root.mkdir(parents=True)
    (state.root.parent / 'assrt-token').write_text('A' * 32)
    monkeypatch.setattr(paths, '_translated_profile_root', lambda name: state.profile / name)
    def call(action, body, **options):
        if body['operation'] == 'subtitle_manual':
            state.claims.append(body)
        return visit.call(action, body, **options)
    monkeypatch.setattr(runtime, 'bind_call', lambda path: call)
    old_rpc = kodi.rpc
    def rpc(method, params):
        if method == 'Settings.GetSettingValue':
            assert params == {'setting': 'subtitles.downloadfirst'}
            return {'value': state.downloadfirst}
        result = old_rpc(method, params)
        if method == 'Player.GetItem':
            result['item']['uniqueid'] = {'imdb': 'tt1234567', 'tmdb': '1234'}
        return result
    monkeypatch.setattr(kodi, 'rpc', rpc)
    def addon(name=None):
        if name and name != ADDON:
            assert name == 'plugin.video.bobbi'
            return SimpleNamespace(getSettingBool=lambda key: key == 'stremio_opensubtitles_enabled')
        return SimpleNamespace(getSetting=lambda key: state.key, getLocalizedString=lambda _: '')

    def add(handle, path, item, folder):
        assert handle == 19 and folder is False
        state.results.append((path, item))
        if state.failure == 'lost':
            raise RuntimeError('uncertain response')
        return state.failure != 'rejected'
    def batch(handle, items, total):
        assert len(items) == total
        return all(add(handle, path, item, folder) for path, item, folder in items)
    def end(handle, succeeded, cacheToDisc):
        assert handle == 19 and cacheToDisc is False
        state.ended.append(succeeded)
    monkeypatch.setitem(sys.modules, 'xbmcplugin', SimpleNamespace(addDirectoryItem=add,
                        addDirectoryItems=batch, endOfDirectory=end))
    monkeypatch.setitem(sys.modules, 'xbmcaddon', SimpleNamespace(Addon=addon))
    monkeypatch.setattr(sys.modules['xbmc'], 'Monitor', lambda: visit.monitor)
    monkeypatch.setattr(sys.modules['xbmc'], 'getCondVisibility',
                        lambda name: name == 'Window.IsActive(subtitlesearch)' and state.window)
    monkeypatch.setattr(sys.modules['xbmcgui'], 'Dialog', lambda: visit.dialogs)
    monkeypatch.setattr(sys.modules['xbmcgui'], 'ListItem', lambda **options: SimpleNamespace(**options))

    def request(url, deadline, cancelled, limit, *, mode, **options):
        assert not cancelled()
        state.requests.append((mode, url))
        state.after(mode)
        if mode == 'assrt':
            if state.empty:
                return b'{"status":0,"sub":{"subs":{}}}'
            raise subtitle_io.SubtitleIOStopped('ASSRT_HTTP_509')
        if mode == 'opensubtitles_index':
            assert url == INDEX + 'movie/tt1234567.json'
            return json.dumps({'subtitles': [] if state.empty else [ROW]}).encode()
        if mode == 'opensubtitles_file':
            assert url == FILE + '10'
            return RAW
        if mode == 'opensubtitles_download':
            assert 'Api-Key' not in options['headers']
            return RAW
        assert mode == 'opensubtitles_api' and options['headers']['Api-Key'] == KEY
        if options['method'] == 'POST':
            assert options['json_body'] == {'file_id': 7, 'sub_format': 'srt'}
            return json.dumps(dict(link='https://dl.opensubtitles.com/example?signature=NotStored', remaining=3)).encode()
        candidate = personal_row()
        attrs = candidate['attributes']
        attrs['release'] = 'Series.2024.BluRay'
        attrs['files'][0]['file_name'] = 'Series.2024.srt'
        attrs['feature_details'].update(title='Series', year=2024)
        return json.dumps({'data': [candidate]}).encode()
    monkeypatch.setattr(subtitle_io, 'read_http', request)

    def load(name, path):
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
        return module

    def invoke(options=SEARCH, *, handle='19'):
        # Kodi does not promise interpreter reuse. Nothing in a module global
        # or an object returned from the search is available on download.
        for name in ('context', 'provider', 'ui', 'shared_search', 'native'):
            load('resources.lib.' + name, ROOT / 'resources' / 'lib' / (name + '.py'))
        entry = load('native_script', ROOT / 'script.py')
        state.results = []
        before = len(state.ended)
        monkeypatch.setattr(sys, 'argv', [BASE, handle, options, 'resume:false'])
        entry.main()
        if handle != '19':
            assert len(state.ended) == before
            return
        assert len(state.ended) == before + 1
        assert not visit.state.subtitles and not visit.actions
        return state.ended[-1]
    state.invoke = invoke
    def search(query=SEARCH):
        assert invoke(query)
        assert not state.claims
        [(url, item)] = state.results
        assert item.label == 'Chinese' and item.label2 and item.offscreen
        assert re.fullmatch(re.escape(BASE) + r'\?action=download&choice=[a-f0-9]{32}', url)
        return '?' + urlsplit(url).query
    state.search = search
    return state


@pytest.mark.parametrize('key', ['', KEY])
def test_native_two_jobs_issue_opaque_choice_and_hand_kodi_one_real_file(native, visit, key):
    meta = ET.parse(ROOT / 'addon.xml').getroot()
    assert [extension.get('point') for extension in meta if extension.get('library') == 'script.py'] == [
        'xbmc.python.script', 'xbmc.subtitle.module']
    native.key = key
    options = native.search()
    if key:
        assert [mode for mode, _ in native.requests] == ['opensubtitles_api']
    else:
        assert [mode for mode, _ in native.requests] == ['assrt', 'opensubtitles_index', 'opensubtitles_file']
    assert native.invoke(options)
    [(path, item)] = native.results
    assert Path(path).parent == native.root and Path(path).read_bytes() == RAW
    assert len(native.claims) == 1 and visit.actor.session.current.tracks.manual_subtitle
    assert native.db.is_file()
    contents = native.db.read_bytes()
    for private in (KEY, 'A' * 32, 'NotStored', visit.state.url, visit.visit.key, options.split('choice=')[1]):
        assert private.encode() not in contents and private not in path
    before = native.requests[:]
    assert not native.invoke(options) and not native.results
    assert len(native.claims) == 1 and native.requests == before


def test_manually_entered_title_is_bounded_and_search_preserves_the_year(native):
    native.search('?action=manualsearch&searchstring=Series%202024&languages=Chinese')
    assert parse_qs(urlsplit(native.requests[0][1]).query)['q'] == ['Series 2024']


def test_stock_english_default_does_not_relabel_chinese_or_hide_the_specialized_service(native):
    native.search('?action=search&languages=English&preferredlanguage=English')


@pytest.mark.parametrize('source', ['player', 'catalog', 'tmdb'])
def test_localized_title_reuses_verified_alias_and_resolves_missing_id_once(native, monkeypatch, source):
    from lib.services import subtitle_fallback

    rpc = kodi.rpc
    def localized(method, params):
        result = rpc(method, params)
        if method == 'Player.GetItem':
            result['item']['title'] = '测试影片'
            if source != 'player':
                result['item']['uniqueid'].pop('imdb')
        return result
    monkeypatch.setattr(kodi, 'rpc', localized)
    hint = dict(tmdb_id=1234, imdb_id='tt1234567', aliases=['测试影片', 'Series'],
                evidence=MovieYears(1234, 2024, (2024,)))
    expected = ['assrt', 'opensubtitles_index', 'opensubtitles_file']
    if source == 'tmdb':
        hint['imdb_id'] = None
        expected[1:1] = ['subtitledb_index', 'tmdb_external_ids']
        request = subtitle_io.read_http
        def lookup(url, deadline, cancelled, limit, *, mode, **options):
            if mode == 'subtitledb_index':
                assert not cancelled()
                assert url == 'https://api.thesubtitledb.org/v1/by-tmdb/movie/1234?lang=zh,ze,zt'
                native.requests.append((mode, url))
                return json.dumps(dict(title=dict(tmdb_id=1234, media_type='movie', year=2024),
                                       subtitles=dict(items=[]))).encode()
            if mode == 'tmdb_external_ids':
                assert not cancelled()
                assert url == 'https://api.themoviedb.org/3/movie/1234/external_ids?api_key=' + 'a' * 32
                native.requests.append((mode, url))
                return json.dumps(dict(id=1234, imdb_id='tt1234567')).encode()
            if mode == 'assrt':
                native.requests.append((mode, url))
                raise subtitle_io.SubtitleIOStopped('ASSRT_HTTP_403')
            return request(url, deadline, cancelled, limit, mode=mode, **options)
        monkeypatch.setattr(project_metadata, 'tmdb_key', lambda: 'a' * 32)
        monkeypatch.setattr(subtitle_io, 'read_http', lookup)
    reads = []
    monkeypatch.setitem(sys.modules, 'lib.clients.tmdb.movie_years',
                        SimpleNamespace(cached_movie_identity=lambda tmdb: reads.append(tmdb) or hint))
    addon = sys.modules['xbmcaddon'].Addon
    monkeypatch.setattr(sys.modules['xbmcaddon'], 'Addon', lambda name=None:
                        SimpleNamespace(getSettingBool=lambda key: True) if name else addon())
    profile = native.root.parent
    provider = AssrtCandidates(None, profile / 'subtitle-cache283', token_file=profile / 'assrt-token')
    context = dict(title='测试影片', mode='movie', year=2024, tmdb=1234,
                   imdb='tt1234567' if source == 'player' else None, release='Series.2024', duration=600)
    result = subtitle_fallback.discover_candidate(context, time.monotonic()+15, lambda: False, provider, root=native.root)
    assert result['origin'] == 'opensubtitles'
    auto = native.requests[:]
    native.requests.clear()
    query = native.search()
    assert reads == [1234, 1234] and native.requests == auto
    assert [kind for kind, _ in auto] == expected
    assert 'Series' not in auto[0][1]
    assert native.invoke(query) and len(native.claims) == 1 and native.requests == auto
    downloaded = Path(native.results[0][0])
    assert downloaded == Path(result['file']['path']) and downloaded.read_bytes() == RAW
    assert downloaded.name.endswith('.zh.srt') and list(native.root.glob('*.srt')) == [downloaded]


@pytest.mark.parametrize('fault', ['missing', 'tmdb_mismatch', 'imdb_mismatch', 'invalid_title'])
def test_no_release_title_or_unverified_alias_can_stand_in_for_a_catalog_match(native, monkeypatch, fault):
    rpc = kodi.rpc
    def localized(method, params):
        result = rpc(method, params)
        if method == 'Player.GetItem':
            result['item']['title'] = '测试影片'
        return result
    monkeypatch.setattr(kodi, 'rpc', localized)
    hint = dict(tmdb_id=5678 if fault == 'tmdb_mismatch' else 1234,
                imdb_id='tt7654321' if fault == 'imdb_mismatch' else 'tt1234567',
                aliases=['测试影片', 'Series' if fault != 'invalid_title' else 'Series?token=private'],
                evidence=MovieYears(1234, 2024, (2024,)))
    monkeypatch.setitem(sys.modules, 'lib.clients.tmdb.movie_years',
                        SimpleNamespace(cached_movie_identity=lambda _: None if fault == 'missing' else hint))
    assert not native.invoke() and not native.results and not native.claims
    assert all(kind != 'opensubtitles_file' for kind, _ in native.requests)
    assert 'private' not in str(native.requests)


@pytest.mark.parametrize('state', ['fresh', 'expired', 'oversized'])
def test_owner_reads_only_a_small_fresh_catalog_entry_without_cleanup_or_writer_wait(native, visit, monkeypatch, state):
    from lib.api.tmdbv3api.tmdb import TMDb
    monkeypatch.setattr(sys.modules['xbmc'], 'LOGDEBUG', 0, raising=False)
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(translatePath=lambda value: value))
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.logging', SimpleNamespace(kodilog=lambda *a, **k: None))
    spec = importlib.util.spec_from_file_location('lib.db.cached', ROOT.parent / 'plugin.video.bobbi/lib/db/cached.py')
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, 'lib.db.cached', module)
    spec.loader.exec_module(module)
    profile = visit.actor.host.plugin_root = native.root.parent
    path = profile / 'plugin.video.bobbi.cached.sqlite'
    db = module.cache = module.SQLiteCache(database=path)
    writer = sqlite3.connect(path)
    try:
        key = 'movie-years303|movie_details|1234|' + TMDb().language
        data = dict(id=1234, title='测试影片', original_title='Series', imdb_id='tt1234567', release_date='2024-01-01')
        if state == 'oversized':
            data['overview'] = 'X' * 524288
        db.set(key, data, timedelta(hours=-1 if state == 'expired' else 1))
        db._last_cleanup -= timedelta(minutes=16)
        monkeypatch.setattr(db, 'check_clean_up', lambda: pytest.fail('owner scheduled cache maintenance'))
        writer.execute('BEGIN IMMEDIATE')
        started = time.monotonic()
        result = visit.actor.dispatch(dict(operation='subtitle_context', metadata=True))
        assert result['proof'] and time.monotonic() - started < .25
        if state == 'fresh':
            assert result['subtitle_catalog'] == dict(mode='movie', tmdb=1234, imdb='tt1234567',
                                                      aliases=['测试影片', 'Series'])
        else:
            assert 'subtitle_catalog' not in result
    finally:
        writer.close()
        db.close()


def test_valid_empty_directory_ends_once_without_a_download_action(native):
    native.empty = True
    assert native.invoke() and native.ended == [True] and not native.results and not native.claims


@pytest.mark.parametrize('handle', ['-1', 'garbage', '2147483648', ''])
def test_wrong_handle_cannot_open_an_interactive_script_or_directory(native, handle):
    native.invoke(handle=handle)
    assert not native.requests and not native.ended


@pytest.mark.parametrize('query', [
    '?action=search&action=download', '?action=download&file=untrusted.srt',
    '?action=download&choice=1234', '?action=other', '?action=search&stack=1',
    '?action=manualsearch&searchstring=https%3A%2F%2Fprivate.invalid%2F%3Ftoken%3Dredact',
    '?action=manualsearch&searchstring=one%0Atwo', '?action=manualsearch&searchstring=' + 'a' * 129,
])
def test_untrusted_requests_do_not_touch_network_or_player(native, query):
    assert not native.invoke(query) and not native.results and not native.requests and not native.claims


@pytest.mark.parametrize('change', ['profile', 'track', 'reopened', 'account', 'key', 'window',
                                    'shutdown', 'expired', 'other_search', 'tamper', 'forged'])
def test_old_native_result_cannot_reach_another_playback(native, visit, change):
    query = native.search()
    if change == 'profile':
        native.profile = native.profile / 'next'
    elif change == 'track':
        visit.visible = False
    elif change == 'reopened':
        visit.actor.player.onAVStarted()
    elif change == 'account':
        visit.actor.session.accounts.is_current = lambda _: False
    elif change == 'key':
        native.key = KEY
    elif change == 'window':
        native.window = False
    elif change == 'shutdown':
        visit.monitor.abortRequested = lambda: True
    elif change == 'expired':
        db = sqlite3.connect(native.db)
        with db:
            db.execute("UPDATE records SET updated=updated-601 WHERE kind='selection'")
        db.close()
    elif change == 'other_search':
        assert native.search() != query
    elif change == 'tamper':
        path = next(native.root.glob('*.srt'))
        path.chmod(0o600)
        path.write_bytes(b'X' * len(RAW))
    elif change == 'forged':
        query = query[:-1] + ('0' if query[-1] != '0' else '1')
    before = native.requests[:]
    assert not native.invoke(query) and not native.results
    assert native.requests == before and not native.claims
    assert not visit.actor.session.current.tracks.manual_subtitle


@pytest.mark.parametrize('cause', ['rejected', 'lost'])
def test_no_second_submission_after_rejection_or_uncertain_reply(native, cause):
    query = native.search()
    native.failure = cause
    assert not native.invoke(query)
    assert len(native.results) == len(native.claims) == 1
    assert not native.invoke(query) and not native.results
    assert len(native.claims) == 1


def test_kodi_auto_first_cannot_silently_spend_a_personal_quota(native, visit):
    native.key, native.downloadfirst = KEY, True
    query = native.search()
    assert native.invoke(query) and len(native.claims) == 1
    assert all(mode not in ('opensubtitles_api', 'opensubtitles_download') for mode, _ in native.requests)
    assert not visit.dialogs.messages


@pytest.mark.parametrize('change', ['track', 'downloadfirst'])
def test_change_before_personal_download_cancels_the_post(native, visit, change):
    native.key = KEY
    query = native.search()
    if change == 'track':
        visit.sub = 3
    else:
        native.downloadfirst = True
    assert not native.invoke(query)
    assert len(native.requests) == 1 and not native.claims and not native.results


def test_recheck_immutable_bytes_after_kodi_constructs_the_download_item(native, monkeypatch):
    query = native.search()
    path = next(native.root.glob('*.srt'))
    def item(**values):
        path.chmod(0o600)
        path.write_bytes(b'X' * len(RAW))
        path.chmod(0o444)
        return SimpleNamespace(**values)
    monkeypatch.setattr(sys.modules['xbmcgui'], 'ListItem', item)
    assert not native.invoke(query) and not native.claims and not native.results


@pytest.mark.parametrize('state', ['ok', 'revoked', 'deleted'])
def test_prepared_sibling_is_rechecked_with_the_playback_owner(native, visit, state):
    descriptor = publish(RAW, '.srt', native.root)
    path = Path(descriptor['path'])
    path = path.rename(path.with_suffix('.zh.srt'))
    visit.actor.session.current.tracks.candidate = dict(file=str(path), bytes=len(RAW), sha256=descriptor['sha256'])
    query = native.search()
    if state == 'revoked':
        visit.actor.session.current.tracks.candidate = None
    if state == 'deleted':
        path.chmod(0o600)
        path.unlink()
    assert native.invoke(query) == (state == 'ok')
    assert not native.requests
    assert [row[0] for row in native.results] == ([str(path)] if state == 'ok' else [])


def test_missing_prepared_copy_falls_through_to_online_search_for_current_visit(native, visit):
    path = native.root / ('4' * 32 + '.zh.ass')
    visit.actor.session.current.tracks.candidate = dict(file=str(path), bytes=200, sha256='4' * 64)
    query = native.search()
    assert [mode for mode, _ in native.requests] == ['assrt', 'opensubtitles_index', 'opensubtitles_file']
    assert native.invoke(query) and native.results[0][0] != str(path)


@pytest.mark.parametrize('stage', ['opensubtitles_index', 'opensubtitles_file', 'opensubtitles_download'])
def test_closing_the_native_window_during_io_never_attaches_a_file(native, stage):
    def close(mode):
        if mode == stage:
            native.window = False
    native.after = close
    if stage == 'opensubtitles_download':
        native.key = KEY
        assert not native.invoke(native.search())
    else:
        assert not native.invoke()
    assert not native.results and not native.claims
