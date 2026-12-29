"""Real ASSRT traversal, integrated public source and stock playback publication, offline."""
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from bobbi_core import subtitle_candidates as subs, subtitle_io, subtitle_io_worker as worker
from bobbi_platform.online_subtitles import find_chinese

ROOT = Path(__file__).resolve().parents[1]
FILE = 'https://subs5.strem.io/en/download/subencoding-stremio-utf8/src-api/file/'
INDEX = 'https://opensubtitles-v3.strem.io/subtitles/'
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
        after=lambda mode: None, error='ASSRT_HTTP_509', data=CONTEXT.copy(), root=tmp_path / 'browser',
        settings={'subtitle_automation': True, 'stremio_opensubtitles_enabled': True})
    def addon(name):
        assert name == 'plugin.video.bobbi'  # No personal provider/key in the startup worker.
        return SimpleNamespace(getSettingBool=lambda key: state.settings[key])
    monkeypatch.setitem(sys.modules, 'xbmcaddon', SimpleNamespace(Addon=addon))
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(log=lambda text, _level: state.logs.append(text), LOGINFO=1))
    monkeypatch.setitem(sys.modules, 'lib.clients.tmdb.movie_years', SimpleNamespace(cached_movie_identity=lambda _: None))
    monkeypatch.setitem(sys.modules, 'lib.clients.tmdb.subtitle_scope', SimpleNamespace(cached_identity=lambda _: None))

    def read(url, deadline, cancelled, limit, *, mode, **opts):
        assert state.now < deadline <= state.end and not cancelled()
        assert limit <= 2 * 1024 * 1024
        state.requests.append(url)
        state.after(mode)
        if mode == 'assrt':
            assert opts['headers'] == {'Authorization': 'Bearer ' + 'A' * 32}
            if state.error:
                raise subtitle_io.SubtitleIOStopped(state.error)
            return json.dumps({'status': 0, 'sub': {'subs': {}}}).encode()
        assert not opts.get('headers') and not opts.get('auth') and not opts.get('trusted_proxy')
        if mode == 'opensubtitles_index':
            return json.dumps({'subtitles': state.rows}).encode()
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


@pytest.mark.parametrize('error', ['ASSRT_HTTP_401', 'ASSRT_HTTP_403', 'ASSRT_HTTP_429',
                                   'SUBTITLE_IO_DEADLINE', 'SUBTITLE_IO_REAP_FAILED'])
def test_no_new_request_on_auth_quota_or_supervisor_failure(online, error):
    online.error = error
    with pytest.raises(subs.LookupStopped, match=error):
        online.run()
    assert len(online.requests) == 1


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
    ('opensubtitles_index', INDEX + 'movie/tt1234567.json?token=secret'),
    ('opensubtitles_index', INDEX.replace('https:', 'http:') + 'movie/tt1234567.json'),
    ('opensubtitles_file', FILE.replace('subs5.strem.io', 'subs5.strem.io.invalid') + '12'),
    ('opensubtitles_file', FILE + '12#part'), ('opensubtitles_file', FILE + '../12'),
    ('opensubtitles_download', FILE + '12'), ('opensubtitles_file', INDEX + 'movie/tt1234567.json'),
])
def test_public_hosts_are_never_interchangeable_with_credentialed_endpoints(mode, url):
    with pytest.raises(ValueError, match='SUBTITLE_IO_ORIGIN'):
        worker.opensubtitles_url(url, mode)


@pytest.mark.parametrize('fault', ['credential', 'authorization', 'post', 'tunnel', 'dns', 'redirect', 'ok'])
def test_public_transport_uses_only_anonymous_pinned_https(monkeypatch, fault):
    calls = []
    def resolve(host, port, **kwargs):
        assert host == 'subs5.strem.io' and port == 443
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
    command = dict(mode='opensubtitles_file', url=FILE + '10', limit=512)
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
