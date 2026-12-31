"""Real ASSRT traversal, integrated public source and stock playback publication, offline."""
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from bobbi_core import project_metadata, subtitle_candidates as subs, subtitle_io, subtitle_io_worker as worker
from bobbi_platform.online_subtitles import find_chinese

ROOT = Path(__file__).resolve().parents[1]
FILE = 'https://subs5.strem.io/en/download/subencoding-stremio-utf8/src-api/file/'
INDEX = 'https://opensubtitles-v3.strem.io/subtitles/'
TMDB = 'https://api.themoviedb.org/3/'
PROJECT = 'a' * 32
TSDB = 'https://api.thesubtitledb.org/'
TSDB_FILE = TSDB + 'get/' + 'A' * 22
TSDB_BODY = 'https://files.thesubtitledb.org/get/' + 'B' * 26
RAW = '1\n00:00:01,000 --> 00:00:03,000\n中文对白\nEnglish dialogue\n'.encode()
CONTEXT = dict(mode='movie', title='Series', year=2024, imdb='tt1234567', duration=None, release='Series.2024')
ROW = dict(id='345678', lang='zho', season=0, episode=0, url=FILE + '10',
           movieReleaseName='Series.2024.BluRay', subtitleFileName='Series.2024.BluRay.zh.srt')


@pytest.fixture
def online(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location('online_fallback',
        ROOT / 'addons/plugin.video.bobbi/lib/services/subtitle_fallback.py')
    fallback = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fallback)
    state = SimpleNamespace(requests=[], logs=[], rows=[ROW], active=True, now=10, bodies={}, end=15,
        external=dict(id=42, imdb_id='tt1234567'), failures={},
        after=lambda mode: None, error='ASSRT_HTTP_509', data=CONTEXT.copy(), root=tmp_path / 'browser',
        settings={'subtitle_automation': True, 'stremio_opensubtitles_enabled': True, 'subtitledb_enabled': False})
    def addon(name):
        assert name == 'plugin.video.bobbi'  # No personal provider/key in the startup worker.
        return SimpleNamespace(getSettingBool=lambda key: state.settings[key])
    monkeypatch.setitem(sys.modules, 'xbmcaddon', SimpleNamespace(Addon=addon))
    monkeypatch.setattr(project_metadata, 'tmdb_key', lambda: PROJECT)
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(log=lambda text, _level: state.logs.append(text), LOGINFO=1))
    monkeypatch.setitem(sys.modules, 'lib.clients.tmdb.movie_years', SimpleNamespace(cached_movie_identity=lambda _: None))
    monkeypatch.setitem(sys.modules, 'lib.clients.tmdb.subtitle_scope', SimpleNamespace(cached_identity=lambda _: None))

    def read(url, deadline, cancelled, limit, *, mode, **opts):
        assert state.now < deadline <= state.end and not cancelled()
        assert limit <= 2 * 1024 * 1024
        state.requests.append(url)
        state.after(mode)
        if mode in state.failures:
            raise subtitle_io.SubtitleIOStopped(state.failures[mode])
        if mode == 'assrt':
            assert opts['headers'] == {'Authorization': 'Bearer ' + 'A' * 32}
            if state.error:
                raise subtitle_io.SubtitleIOStopped(state.error)
            return json.dumps({'status': 0, 'sub': {'subs': {}}}).encode()
        assert not opts.get('headers') and not opts.get('auth') and not opts.get('trusted_proxy')
        if mode == 'tmdb_external_ids':
            assert worker.opensubtitles_url(url, mode).hostname == 'api.themoviedb.org'
            assert limit == 65536
            return json.dumps(state.external).encode()
        if mode == 'opensubtitles_index':
            return json.dumps({'subtitles': state.rows}).encode()
        if mode == 'subtitledb_index':
            assert worker.opensubtitles_url(url, mode).hostname == 'api.thesubtitledb.org'
            return json.dumps(state.tsdb).encode()
        if mode == 'subtitledb_file':
            assert worker.opensubtitles_url(url, mode).hostname == 'api.thesubtitledb.org'
            return state.bodies.get(url, RAW)
        assert mode == 'opensubtitles_file'
        return state.bodies.get(url, RAW)

    monkeypatch.setattr(subtitle_io, 'read_http', read)
    token = tmp_path / 'assrt-token'
    token.write_text('A' * 32)
    state.clock = lambda: state.now
    state.provider = subs.AssrtCandidates(None, tmp_path / 'cache', token_file=token, clock=state.clock)
    state.cancelled = lambda: not state.active
    state.run = lambda: fallback.discover_candidate(state.data, state.end, state.cancelled,
        state.provider, clock=state.clock, root=state.root)
    state.kodi = lambda record: fallback.kodi_candidate(record, state.provider, state.root, state.cancelled)
    return state


@pytest.fixture
def third(online):
    p = online
    p.settings['subtitledb_enabled'] = True
    p.data.update(imdb=None, tmdb=42, release='Series.2024/private-filename.mkv', _share={'cookie': 'private-cookie'})
    p.external['imdb_id'] = None
    p.third_row = dict(language='zh', format='srt', bytes=len(RAW), ai_transcribed=False, ai=None,
                       release_name='Series.2024.BluRay', download_url=TSDB_FILE)
    p.tsdb = dict(title=dict(tmdb_id=42, media_type='movie', year=2024), subtitles=dict(items=[p.third_row]))
    return p


@pytest.mark.parametrize('series', [False, True])
@pytest.mark.parametrize('missing', ['external', 'project_key', 'quota', 'outage'])
def test_tmdb_only_fallback_needs_neither_imdb_nor_personal_credentials(third, monkeypatch, series, missing):
    p = third
    p.provider.token_file.unlink()
    path = 'movie/42'
    if series:
        p.data.update(mode='series', season=2, episode=3)
        p.tsdb['title']['media_type'] = 'tv'
        p.third_row['release_name'] = 'Series.S02E03.WEB'
        path = 'tv/42/season/2/episode/3'
    if missing == 'project_key':
        monkeypatch.setattr(project_metadata, 'tmdb_key', lambda: '')
    if missing == 'quota':
        p.provider.retry_limits('opensubtitles', 100)
    if missing == 'outage':
        p.failures['tmdb_external_ids'] = 'OPENSUBTITLES_HTTP_503'
    p.bodies[TSDB_FILE] = RAW.decode().encode('utf-16')
    item = p.run()
    assert item['origin'] == 'subtitledb' and item['bilingual']
    path_on_disk = Path(p.kodi(item)['file'])
    assert path_on_disk.name.endswith('.zh.srt') and path_on_disk.read_bytes() == RAW
    assert p.requests[-2:] == [TSDB + 'v1/by-tmdb/' + path + '?lang=zh,ze,zt', TSDB_FILE]
    assert len(p.requests) == 2  # Do not spend the manual search budget converting IDs first.
    assert all(value not in json.dumps([item, p.logs, p.requests[-2:]])
               for value in (PROJECT, 'private-filename', 'private-cookie', 'A' * 32))
    assert TSDB not in json.dumps([item, p.logs])


@pytest.mark.parametrize('known', ['supplied', 'cached', 'bridge'])
def test_known_imdb_id_prefers_opensubtitles_and_unknown_id_keeps_the_bridge_as_backup(third, known):
    p = third
    p.provider.token_file.unlink()
    hint = None
    if known == 'supplied':
        p.data['imdb'] = 'tt1234567'
    elif known == 'cached':
        hint = 'tt1234567'
    else:
        p.external['imdb_id'] = 'tt1234567'
        p.tsdb['subtitles']['items'] = []
    result = find_chinese(p.provider, p.data, p.end, p.cancelled, root=p.root, clock=p.clock, imdb_hint=hint)
    assert result['origin'] == 'opensubtitles'
    assert p.requests[-2:] == [INDEX + 'movie/tt1234567.json', FILE + '10']
    if known == 'bridge':
        assert p.requests[0].startswith(TSDB) and p.requests[1].startswith(TMDB)
    else:
        assert len(p.requests) == 2


@pytest.mark.parametrize('stage', ['subtitledb_index', 'subtitledb_file'])
def test_manual_cancellation_stops_the_whole_chain(third, stage):
    p = third
    p.settings['subtitle_automation'] = False
    p.after = lambda mode: setattr(p, 'active', mode != stage)
    with pytest.raises(subs.LookupStopped, match='CANCELLED_OR_DEADLINE'):
        find_chinese(p.provider, p.data, p.end, p.cancelled, root=p.root, clock=p.clock)
    assert not p.root.exists() and not any(url.startswith((TMDB, INDEX)) for url in p.requests)


@pytest.mark.parametrize('fault', ['tmdb', 'imdb', 'year', 'kind', 'edition', 'forced', 'language', 'episode',
                                   'episode_missing', 'ai', 'transcript', 'huge', 'format', 'url', 'body'])
def test_third_service_requires_exact_identity_and_inspected_chinese_text(third, fault):
    p = third
    title = p.tsdb['title']
    if fault == 'tmdb':
        title['tmdb_id'] = 99
    if fault == 'imdb':
        p.data.update(imdb='tt1234567')
        p.rows = []
        title['imdb'] = 'tt7654321'
    if fault == 'year':
        title['year'] = 2021
    if fault == 'kind':
        title['media_type'] = 'tv'
    if fault in ('episode', 'episode_missing'):
        p.data.update(mode='series', season=2, episode=3)
        title['media_type'] = 'tv'
        p.third_row['release_name'] = 'Series.S02E04' if fault == 'episode' else 'Series.S02'
    if fault == 'body':
        p.bodies[TSDB_FILE] = RAW.replace('中文对白'.encode(), b'English')
    p.third_row.update({
        'edition': dict(release_name='Series.2024.IMAX'), 'forced': dict(forced=True),
        'language': dict(language='en'), 'ai': dict(ai={'translated': True}), 'transcript': dict(ai_transcribed=True),
        'huge': dict(bytes=2**21 + 1), 'format': dict(format='zip'), 'url': dict(download_url=TSDB_FILE + '?token=x')
    }.get(fault, {}))
    with pytest.raises(subs.LookupStopped):
        p.run()
    assert not p.root.exists() and (TSDB_FILE in p.requests) == (fault == 'body')


@pytest.mark.parametrize('switch', ['subtitle_automation', 'stremio_opensubtitles_enabled', 'subtitledb_enabled'])
@pytest.mark.parametrize('after', ['before', 'subtitledb_index', 'subtitledb_file'])
def test_each_switch_stops_the_third_service_before_publication(third, switch, after):
    p = third
    def stop(mode):
        if after == mode:
            p.settings[switch] = False
    stop('before')
    p.after = stop
    with pytest.raises(subs.LookupStopped):
        p.run()
    assert not p.root.exists()
    assert len([url for url in p.requests if url.startswith(TSDB)]) == (
        'before', 'subtitledb_index', 'subtitledb_file').index(after)


def test_third_service_manual_only_and_independent_cooldown(third):
    p = third
    p.settings['subtitle_automation'] = False
    p.failures['subtitledb_file'] = 'OPENSUBTITLES_RATE_LIMIT_RETRY_100'
    def manual():
        return find_chinese(p.provider, p.data, p.end, p.cancelled, root=p.root, clock=p.clock)
    with pytest.raises(subs.LookupStopped, match='SUBTITLEDB_RATE_LIMIT'):
        manual()
    assert p.provider.retry_limits('subtitledb') and not p.provider.retry_limits('opensubtitles')
    p.requests.clear()
    p.failures.clear()
    with pytest.raises(subs.LookupStopped, match='SUBTITLEDB_RATE_LIMIT'):
        manual()
    assert not any(url.startswith(TSDB) for url in p.requests)
    p.external['imdb_id'] = 'tt1234567'
    assert manual()['origin'] == 'opensubtitles'


def test_equal_releases_prefer_small_downloads_but_explicit_release_still_wins(third):
    p = third
    small = TSDB + 'get/' + 'B' * 22
    exact = TSDB + 'get/' + 'C' * 22
    p.data['release'] = 'Series.2024.WEB'
    p.tsdb['subtitles']['items'] = [dict(p.third_row, bytes=9000),
        dict(p.third_row, bytes=1000, download_url=small),
        dict(p.third_row, bytes=12000, release_name=p.data['release'], download_url=exact)]
    p.bodies[exact] = b'invalid'
    assert p.run()['origin'] == 'subtitledb'
    assert p.requests[-2:] == [exact, small]


@pytest.mark.parametrize('fault', ['ok', 'extra', 'truncated', 'oversize', 'plain', 'open'])
def test_public_gzip_has_both_wire_and_decoded_limits_and_only_on_subtitledb(monkeypatch, fault):
    import gzip
    raw = gzip.compress(RAW if fault != 'oversize' else RAW * 32)
    raw = {'extra': raw + raw, 'truncated': raw[:-1], 'plain': RAW}.get(fault, raw)
    monkeypatch.setattr(worker.socket, 'getaddrinfo', lambda *a, **kw: [(2, 1, 6, '', ('1.1.1.1', 443))])
    response = SimpleNamespace(status=200, read=lambda limit: raw,
        getheader=lambda name: {'Content-Encoding': 'gzip', 'Content-Length': str(len(raw))}.get(name))
    monkeypatch.setattr(worker, 'opensubtitles_connect', lambda *a: SimpleNamespace(
        request=lambda *a, **kw: None, close=lambda: None, getresponse=lambda: response))
    command = dict(mode='subtitledb_file', url=TSDB_FILE, limit=512)
    if fault == 'open':
        command.update(mode='opensubtitles_file', url=FILE + '10')
    if fault == 'ok':
        assert worker.fetch(command) == RAW
    else:
        with pytest.raises(ValueError, match='SUBTITLE_IO_ENCODING|SUBTITLE_IO_SIZE'):
            worker.fetch(command)


@pytest.mark.parametrize('fault', ['ok', 'redirect_again', 'private_dns', 'wrong_host', 'query',
                                   'relative', 'header', 'body_direct', 'url', 'credentials'])
def test_third_service_allows_one_pinned_public_file_redirect_only(monkeypatch, fault):
    calls = []
    def resolve(host, port, **kwargs):
        ip = '1.1.1.1'
        if fault == 'private_dns' and host == 'files.thesubtitledb.org':
            ip = '127.0.0.1'
        return [(2, 1, 6, '', (ip, port))]
    def connect(parts, addresses):
        def request(method, path, headers, body):
            assert method == 'GET' and body is None
            assert headers == {'Accept-Encoding': 'gzip', 'User-Agent': 'Bobbi/1.0'}
            calls.append(parts.hostname)
        def response():
            target = {'wrong_host': TSDB_BODY.replace('.org/', '.org.invalid/'),
                      'query': TSDB_BODY + '?token=x', 'relative': '/private'}.get(fault, TSDB_BODY)
            status = 302 if len(calls) == 1 or fault == 'redirect_again' else 200
            return SimpleNamespace(status=status, getheader=lambda key: target if key == 'Location' else None,
                                   read=lambda limit: RAW)
        return SimpleNamespace(request=request, close=lambda: None, getresponse=response)
    monkeypatch.setattr(worker.socket, 'getaddrinfo', resolve)
    monkeypatch.setattr(worker, 'opensubtitles_connect', connect)
    command = dict(mode='subtitledb_file', url=TSDB_FILE, limit=512)
    if fault == 'body_direct':
        command.update(mode='subtitledb_body', url=TSDB_BODY)
    if fault == 'url':
        command['url'] = TSDB_FILE + '#fragment'
    if fault == 'header':
        command['headers'] = {'User-Agent': 'private'}
    if fault == 'credentials':
        command['auth'] = ['a', 'b']
    if fault == 'ok':
        assert worker.fetch(command) == RAW
        assert calls == ['api.thesubtitledb.org', 'files.thesubtitledb.org']
    else:
        with pytest.raises(ValueError, match='SUBTITLE_IO_ORIGIN'):
            worker.fetch(command)
        assert len(calls) == (2 if fault == 'redirect_again' else int(
            fault not in ('header', 'body_direct', 'url', 'credentials')))


@pytest.mark.parametrize('cause', ['outage', 'empty', 'missing_token', 'empty_adapter'])
def test_assrt_falls_back_to_inspected_text_with_no_personal_credentials(online, cause):
    state = online
    if cause == 'empty':
        state.error = None
    if cause == 'missing_token':
        state.provider.token_file.unlink()
    if cause == 'empty_adapter':
        state.provider.candidates = lambda *args, **options: None
    state.data.update(release='Series.2024/private-filename.mkv', _share={'cookie': 'do-not-expose'})
    record = state.run()
    assert record['bilingual'] and record['origin'] == 'opensubtitles'
    assert state.requests[-2:] == [INDEX + 'movie/tt1234567.json', FILE + '10']
    assert len(state.requests) == (3 if cause in ('empty', 'outage') else 2)
    path = Path(state.kodi(record)['file'])
    assert path.read_bytes() == RAW and path.parent == state.root
    assert path.name.endswith('.zh.srt')
    exposed = json.dumps([record, state.requests, state.logs])
    assert all(value not in exposed for value in ('A' * 32, 'do-not-expose', 'private-filename'))
    assert 'strem.io' not in json.dumps(record) and 'Series' not in json.dumps(state.logs)
    assert state.provider.traversal['opensubtitles_result'] == 'candidate'
    if cause == 'outage':
        assert state.provider.traversal['opensubtitles_after'] == 'ASSRT_HTTP_509'


@pytest.mark.parametrize('switch', ['subtitle_automation', 'stremio_opensubtitles_enabled'])
def test_disabled_automatic_source_stops_before_contacting_public_service(online, switch):
    online.settings[switch] = False
    with pytest.raises(subs.LookupStopped, match='ASSRT_HTTP_509'):
        online.run()
    assert len(online.requests) == 1 and not online.root.exists()


def test_manual_search_can_run_with_automation_disabled_and_still_respects_provider_opt_out(online):
    online.settings['subtitle_automation'] = False
    def manual():
        return find_chinese(online.provider, online.data, online.end, online.cancelled,
                            root=online.root, clock=online.clock)
    assert manual()['origin'] == 'opensubtitles'
    online.settings['stremio_opensubtitles_enabled'] = False
    online.requests.clear()
    with pytest.raises(subs.LookupStopped, match='ASSRT_HTTP_509'):
        manual()
    assert len(online.requests) == 1


@pytest.mark.parametrize('mode', ['assrt', 'opensubtitles_index', 'opensubtitles_file'])
@pytest.mark.parametrize('change', ['cancel', 'deadline', 'disabled'])
def test_one_deadline_and_current_permission_cover_both_providers(online, mode, change):
    def after(at):
        if at != mode:
            return
        if change == 'cancel':
            online.active = False
        elif change == 'deadline':
            online.now = online.end
        else:
            online.settings['stremio_opensubtitles_enabled'] = False
    online.after = after
    with pytest.raises(subs.LookupStopped, match='CANCELLED_OR_DEADLINE|ASSRT_HTTP_509'):
        online.run()
    assert len(online.requests) == ['assrt', 'opensubtitles_index', 'opensubtitles_file'].index(mode) + 1
    assert not online.root.exists()


@pytest.mark.parametrize('error', ['ASSRT_HTTP_401', 'SUBTITLE_IO_DEADLINE', 'SUBTITLE_IO_REAP_FAILED'])
def test_no_new_request_on_auth_or_supervisor_failure(online, error):
    online.error = error
    with pytest.raises(subs.LookupStopped, match=error):
        online.run()
    assert len(online.requests) == 1


@pytest.mark.parametrize('reason', ['ASSRT_RATE_LIMIT', 'ASSRT_HTTP_403', 'ASSRT_HTTP_429'])
def test_public_lookup_never_retries_assrt_or_uses_its_credentials(online, reason):
    if reason == 'ASSRT_RATE_LIMIT':
        online.provider.save('quota.json', [online.provider.wall()] * 20)
    else:
        online.error = reason
    assert online.run()['origin'] == 'opensubtitles'
    assert online.provider.traversal['opensubtitles_after'] == reason
    assert online.requests[-2:] == [INDEX + 'movie/tt1234567.json', FILE + '10']
    assert len(online.requests) == 2 + (reason != 'ASSRT_RATE_LIMIT')


@pytest.mark.parametrize('source', ['assrt', 'opensubtitles_index', 'tmdb_external_ids'])
def test_server_retry_after_survives_a_new_job_and_does_not_borrow_another_quota(online, source):
    online.data.update(imdb=None, tmdb=42)
    old = online.provider
    old.wall = lambda: 1000
    if source != 'assrt':
        old.token_file.unlink()
    if source == 'assrt':
        online.error = 'ASSRT_HTTP_429_RETRY_100'
        assert online.run()['origin'] == 'opensubtitles'
    else:
        online.failures[source] = 'OPENSUBTITLES_RATE_LIMIT_RETRY_100'
        with pytest.raises(subs.LookupStopped, match='RATE_LIMIT'):
            online.run()
    online.provider = subs.AssrtCandidates(None, old.directory, token_file=old.token_file,
                                          clock=online.clock, wall=lambda: 1099)
    online.requests.clear()
    online.failures.clear()
    if source == 'assrt':
        assert online.run()['origin'] == 'opensubtitles'
        assert len(online.requests) == 3 and online.requests[0].startswith(TMDB)
    else:
        with pytest.raises(subs.LookupStopped, match='RATE_LIMIT'):
            online.run()
        assert not online.requests
    online.requests.clear()
    online.provider.wall = lambda: 1100
    assert online.run()['origin'] == 'opensubtitles'
    assert len(online.requests) == 3 + (source == 'assrt')


@pytest.mark.parametrize('kind', ['movie', 'tv'])
def test_no_imdb_resolves_only_public_tmdb_movie_or_show_id(online, kind):
    online.data.update(tmdb=42, imdb=None, release='Series.2024/private-filename.mkv')
    path = 'movie/tt1234567'
    if kind == 'tv':
        online.data.update(mode='series', season=1, episode=2)
        path = 'series/tt1234567:1:2'
        online.rows = [dict(ROW, season=1, episode=2, movieReleaseName='Series.S01E02',
                            subtitleFileName='Series.S01E02.zh.srt')]
    record = online.run()
    assert Path(online.kodi(record)['file']).read_bytes() == RAW
    assert online.requests[1:] == [TMDB + kind + '/42/external_ids?api_key=' + PROJECT,
                                   INDEX + path + '.json', FILE + '10']
    assert all(value not in json.dumps([record, online.logs]) for value in (PROJECT, 'private-filename'))


@pytest.mark.parametrize('bad', ['key', 'mismatch', 'query', 'cancel', 'profile', 'disabled', 'deadline'])
def test_no_imdb_stops_before_index_if_external_identity_unconfirmed_or_visit_ends(online, bad, monkeypatch):
    online.data.update(tmdb=42, imdb=None)
    if bad == 'key':
        monkeypatch.setattr(project_metadata, 'tmdb_key', lambda: '')
    if bad == 'mismatch':
        online.external['id'] = 41
    if bad == 'query':
        online.external['imdb_id'] += '?query=private'
    def interrupt(mode):
        if mode != 'tmdb_external_ids':
            return
        if bad == 'cancel':
            online.active = False
        elif bad == 'disabled':
            online.settings['stremio_opensubtitles_enabled'] = False
        elif bad == 'profile':
            online.active = False
        elif bad == 'deadline':
            online.now = online.end
    if bad == 'profile':
        online.cancelled = lambda: False
        online.provider.current = lambda: online.active
    online.after = interrupt
    with pytest.raises(subs.LookupStopped, match='ASSRT_HTTP_509|CANCELLED_OR_DEADLINE'):
        online.run()
    assert len(online.requests) == 1 + (bad != 'key') and not online.root.exists()


@pytest.mark.parametrize('imdb', [None, 'tt1234567?key=secret', '1234567', True, 'tt1'])
def test_invalid_imdb_is_never_replaced_with_a_title_or_a_path(online, imdb):
    online.data['imdb'] = imdb
    with pytest.raises(subs.LookupStopped, match='ASSRT_HTTP_509'):
        online.run()
    assert len(online.requests) == 1


def test_cache_bound_movie_id_never_overrides_conflicting_id(online, monkeypatch):
    from bobbi_core.movie_years import MovieYears
    online.data.update(tmdb=42, imdb=None)
    hint = dict(tmdb_id=42, imdb_id='tt1234567', aliases=['Series'], evidence=MovieYears(42, 2024, (2024,)))
    monkeypatch.setitem(sys.modules, 'lib.clients.tmdb.movie_years',
                        SimpleNamespace(cached_movie_identity=lambda _: hint))
    assert online.run()['origin'] == 'opensubtitles'
    online.data['imdb'] = 'tt7777777'
    online.requests.clear()
    with pytest.raises(subs.LookupStopped, match='ASSRT_HTTP_509'):
        online.run()
    assert len(online.requests) == 1


def test_series_requires_exact_file_and_parent_id(online):
    online.data.update(mode='series', season=1, episode=2)
    row = dict(ROW, season=1, episode=2, movieReleaseName='Series.S01E02', subtitleFileName='Series.S01E02.zh.srt')
    online.rows = [dict(row, url=FILE + '1', episode=4),
                   dict(row, url=FILE + '2', subtitleFileName='Series.S01E03.srt'), row]
    assert online.run()['bilingual'] is True
    assert online.requests[1:] == [INDEX + 'series/tt1234567:1:2.json', FILE + '10']


def test_skip_bad_metadata_and_rotate_at_most_three_unique_chinese_texts(online):
    online.rows = [
        dict(ROW, url=FILE + '1', lang='eng'),
        dict(ROW, url=FILE + '2', subtitleFileName='Series.2021.srt'),
        dict(ROW, url=FILE + '3', subtitleFileName='Series.2024.Forced.srt'),
        dict(ROW, url=FILE + '4', movieReleaseName='Series.2024.IMAX'),
        dict(ROW, url=FILE + '5', subtitleFileName='Series.2024.sup'),
        dict(ROW, url=FILE + '6', subtitleFileName='https://a.invalid/?secret=token.srt'),
        dict(ROW, url=FILE + '7', ai_translated=True),
        dict(ROW, url='http://localhost/secret'), dict(ROW, url=FILE + '7?key=secret'),
        *[dict(ROW, url=FILE + str(number)) for number in (8, 8, 9, 10, 11)],
    ]
    online.bodies = {FILE + '8': b'<html>', FILE + '9': RAW.replace('中文对白'.encode(), b'No Chinese')}
    assert online.run()['bilingual']
    assert online.requests[2:] == [FILE + str(number) for number in (8, 9, 10)]


@pytest.mark.parametrize('mode,url', [
    ('tmdb_external_ids', TMDB + 'tv/42/external_ids?api_key=' + PROJECT + '&movie=private'),
    ('tmdb_external_ids', TMDB + 'tv/42/season/1/episode/2/external_ids?api_key=' + PROJECT),
    ('tmdb_external_ids', TMDB + 'search/multi?query=private'),
    ('opensubtitles_index', INDEX + 'movie/tt1234567.json?token=secret'),
    ('opensubtitles_index', INDEX.replace('https:', 'http:') + 'movie/tt1234567.json'),
    ('opensubtitles_file', FILE.replace('subs5.strem.io', 'subs5.strem.io.invalid') + '12'),
    ('opensubtitles_file', FILE + '12#part'), ('opensubtitles_file', FILE + '../12'),
    ('opensubtitles_download', FILE + '12'), ('opensubtitles_file', INDEX + 'movie/tt1234567.json'),
])
def test_public_hosts_are_never_interchangeable_with_credentialed_endpoints(mode, url):
    with pytest.raises(ValueError, match='SUBTITLE_IO_ORIGIN'):
        worker.opensubtitles_url(url, mode)


@pytest.mark.parametrize('mode', ['opensubtitles_file', 'tmdb_external_ids'])
@pytest.mark.parametrize('fault', ['credential', 'authorization', 'post', 'tunnel', 'dns', 'redirect', 'ok'])
def test_public_transport_uses_only_pinned_https_and_no_extra_credentials(monkeypatch, fault, mode):
    url = FILE + '10' if mode == 'opensubtitles_file' else TMDB + 'tv/42/external_ids?api_key=' + PROJECT
    calls = []
    def resolve(host, port, **kwargs):
        assert host == ('subs5.strem.io' if mode == 'opensubtitles_file' else 'api.themoviedb.org') and port == 443
        return [(2, 1, 6, '', ('127.0.0.1' if fault == 'dns' else '1.1.1.1', 443))]
    def connect(parts, addresses):
        assert addresses[0][-1] == ('1.1.1.1', 443)
        def request(method, path, headers, body):
            assert method == 'GET' and body is None and headers == {'Accept-Encoding': 'identity'}
            calls.append(path)
        return SimpleNamespace(request=request, close=lambda: None, getresponse=lambda: SimpleNamespace(
            status=302 if fault == 'redirect' else 200, getheader=lambda name: FILE + '13' if name == 'Location' else None,
            read=lambda maximum: RAW))
    monkeypatch.setattr(worker.socket, 'getaddrinfo', resolve)
    monkeypatch.setattr(worker, 'opensubtitles_connect', connect)
    command = dict(mode=mode, url=url, limit=512)
    if fault == 'credential':
        command['headers'] = {'Api-Key': 'NeverSendThis'}
    if fault == 'authorization':
        command['headers'] = {'Authorization': 'NeverSendThis'}
    if fault == 'post':
        command['method'] = 'POST'
    if fault == 'tunnel':
        command['trusted_proxy'] = 'am6b-tmdb-fallback-v1'
    if fault == 'ok':
        assert worker.fetch(command) == RAW
    else:
        with pytest.raises(ValueError, match='SUBTITLE_IO_ORIGIN'):
            worker.fetch(command)
    assert len(calls) == int(fault in ('ok', 'redirect'))


@pytest.mark.parametrize('retry,seconds', [('120', 120), ('invalid', 60), ('999999', 86400)])
def test_assrt_http_error_transfers_only_the_bounded_cooldown(monkeypatch, retry, seconds):
    from contextlib import nullcontext
    monkeypatch.setattr(worker.socket, 'getaddrinfo', lambda *args: [(2, 1, 6, '', ('1.1.1.1', 443))])
    response = nullcontext()
    response.code, response.headers = 429, {'Retry-After': retry}
    monkeypatch.setattr(worker, 'build_opener', lambda *args: SimpleNamespace(
        open=lambda *args, **kwargs: response))
    with pytest.raises(ValueError, match=f'^ASSRT_HTTP_429_RETRY_{seconds}$'):
        worker.fetch(dict(mode='assrt', url='https://api.assrt.net/v1/sub/search',
                          method='GET', headers={}, limit=512))


@pytest.mark.parametrize('scenario', ['title', 'ambiguous', 'revoked', 'automatic'])
def test_bare_title_fallback_only_for_manual_search(online, monkeypatch, scenario):
    from bobbi_platform import catalog_keywords
    p = online
    p.provider.token_file.unlink()
    p.data.update(year=None, tmdb=None, imdb=None, _manual_search=True, release='Series.IMAX.mkv')
    calls = []
    def lookup(title, attempt):
        calls.append(title)
        rows = [dict(media_type='movie', id=42, original_title='Series', release_date='2024-04-03')]
        if scenario == 'ambiguous':
            rows.append(dict(media_type='movie', id=45, title='Series', release_date='1997-03-01'))
        if scenario == 'revoked':
            p.active = False
        return dict(results=rows, page=1, total_pages=1, total_results=len(rows))
    monkeypatch.setattr(catalog_keywords, '_lookup', lookup)
    def run():
        return find_chinese(p.provider, p.data, p.end, p.cancelled, root=p.root, clock=p.clock,
                            automatic=scenario == 'automatic')
    if scenario == 'title':
        result = run()
        assert result['origin'] == 'opensubtitles'
        assert Path(result['file']['path']).read_bytes() == RAW
        assert p.requests[-2:] == [INDEX + 'movie/tt1234567.json', FILE + '10']
    else:
        with pytest.raises(subs.LookupStopped):
            run()
        assert not p.requests and not p.root.exists()
    assert calls == ([] if scenario == 'automatic' else ['series'])


def test_manual_assrt_search_without_year_keeps_title_and_language_checks(online):
    p = online
    p.data.update(year=None, tmdb=None, imdb=None, _manual_search=True, release='Series.IMAX.mkv')
    assert subs.query_plan(p.data) == (('Series', 0, True),)
    row = dict(videoname='Series.2024.Extended', filename='Series.2024.chs.srt', lang={'desc':'中文'})
    other = dict(row, videoname='Another Film', filename='Different.2024.chs.srt')
    assert subs.rank(row, p.data) < subs.rank(dict(row, videoname='Series.2024.IMAX'), p.data)
    assert subs.rank(other, p.data) is None
    assert subs.rank(dict(row, filename='Series.forced.srt'), p.data) is None
    assert subs.rank(row, dict(p.data, year=2025)) is None
    with pytest.raises(ValueError, match='Movie year required'):
        subs.identity(dict(p.data, _manual_search=False))
