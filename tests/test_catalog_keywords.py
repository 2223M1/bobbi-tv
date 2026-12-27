"""Use real SQLite and an injected TMDB reply. No network calls or real filenames."""
from contextlib import closing
import json
from threading import Event
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

from bobbi_core import bounded_http, project_metadata
from bobbi_core.catalog_match import exact_result, search_key
from bobbi_platform.catalog_keywords import IdleTitles, _lookup
from bobbi_platform.libraries import Registry
from test_local_catalog_source import files, local, scan
from test_media_library_index import command


def response(*rows):
    return dict(page=1, total_pages=1, total_results=len(rows), results=list(rows))


MOVIE = dict(id=11, media_type='movie', original_title='Sample Film', title='片名',
             release_date='2024-04-10')
TV = dict(id=22, media_type='tv', name='示例剧', first_air_date='2023-01-01')


def enable(owner, lookup):
    owner.keywords.path.write_text('{"tmdb":"title-only"}', encoding='utf8')
    owner.keywords = IdleTitles(owner, lookup)
    return owner.keywords


@pytest.mark.parametrize('name', [
    'https://private/Film.2024.mkv', 'name@example.org.2023.mkv', 'secret-value.2024.mp4',
    'share.123456789012.2024.mp4', 'Film.2024.Afterword.mkv', 'Film.1080p.mkv',
    'Show.S01E02.mkv', 'Show.2023.S01E02.S01E03.mkv', 'Show.2023.S01E02/token.mkv',
    'Film.2024{tmdb-45}.mp4', 'Movie.%2F.2024.mkv', 'Password.2012.mkv', 'abc\0.2025.mkv'])
def test_suspicious_or_incomplete_release_names_never_become_queries(name):
    assert search_key(name) is None


@pytest.mark.parametrize('reply', [
    response(MOVIE, dict(MOVIE, id=12)), response(dict(MOVIE, id=True)),
    response(dict(MOVIE, media_type='tv')), response(dict(MOVIE, release_date='2000-01-01')),
    response(dict(MOVIE, original_title='Sample Film II')), response(MOVIE, dict(MOVIE, release_date=None)),
    dict(response(MOVIE), total_pages=2), dict(response(MOVIE), total_results=12), [], None])
def test_ambiguous_mismatch_and_incomplete_responses_cannot_match(reply):
    assert exact_result(('movie', 'sample film', 2024), reply) is None


def test_request_sends_only_a_keyword_to_the_fixed_direct_endpoint(monkeypatch):
    calls = []
    class Reply:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, limit):
            assert limit == 262145
            return json.dumps(response(TV)).encode()

    class Wire:
        def request(self, method, target, headers):
            assert method == 'GET' and target == '/only' and 'Cookie' not in headers
        def getresponse(self): return Reply()
        def close(self): pass

    def connect(url, attempt):
        calls.append(urlsplit(url))
        return Wire(), '/only'

    monkeypatch.setattr(bounded_http, 'open_connection', connect)
    monkeypatch.setattr(project_metadata, 'tmdb_key', lambda: 'fixture')
    key = search_key('示例剧.2023.S00E05.2160p.mkv')
    with bounded_http.AttemptHandle() as attempt:
        assert exact_result(key, _lookup(key[1], attempt))['tmdb_id'] == 22
    url, = calls
    assert (url.scheme, url.netloc, url.path) == ('https', 'api.themoviedb.org', '/3/search/multi')
    assert parse_qs(url.query) == dict(query=['示例剧'], page=['1'], language=['zh-CN'], api_key=['fixture'])


def test_only_after_consent_and_idle_group_repeated_titles_and_never_edit_manually(local):
    owner, source, media, _ = local
    for name in ('示例剧.2023.S00E05.mkv', '示例剧.2023.S00E06.mkv', 'Sample.Film.2024.2160p.mkv'):
        (media / name).write_bytes(b'test')
    assert scan(local)['state'] == 'completed'
    owner.keywords.tick(True)
    assert owner.keywords.worker is None
    calls = []
    def lookup(keyword, attempt):
        calls.append(keyword)
        return response(TV, MOVIE)
    matcher = enable(owner, lookup)
    owner.playing = lambda: True
    matcher.tick(True)
    owner.playing = lambda: False
    matcher.tick(False)
    assert matcher.worker is None and not calls
    for _ in range(2):
        matcher.due = 0
        matcher.tick(True)
        matcher.worker.join(3)
        assert not matcher.worker.is_alive()
    assert sorted(calls) == ['sample film', '示例剧']
    found = [item for item in files(local) if item['review_state'] == 'auto_matched']
    assert len(found) == 3
    for item in found:
        saved = owner.dispatch('catalog_local_item', dict(source_id=source.id, file_id=item['entity_id']))
        assert saved['reason'] == 'public_cache'
        assert saved['mapping'] is None and saved['revision'] == 0
    assert not owner.mounted.tickets and not owner.pans.calls
    assert not owner.index.db.execute('SELECT 1 FROM review_changes').fetchone()


@pytest.mark.parametrize('change', ['manual', 'playing', 'withdrawn', 'profile', 'directory', 'stopped'])
def test_no_late_publication_after_a_change(local, change):
    owner, source, media, _ = local
    (media / 'Sample.Film.2024.2160p.mkv').write_bytes(b'fixture')
    assert scan(local)['state'] == 'completed'
    file = next(row['entity_id'] for row in files(local) if 'Sample' in row['display_title'])
    ready, release = Event(), Event()
    def lookup(title, attempt):
        ready.set()
        assert release.wait(3)
        return response(MOVIE)
    matcher = enable(owner, lookup)
    matcher.tick(True)
    try:
        assert ready.wait(3)
        if change == 'manual':
            owner.dispatch('catalog_local_apply', dict(source_id=source.id, request_id=uuid4().hex,
                commands=[command(dict(id=file), title='My edit')]))
        elif change == 'playing':
            owner.playing = lambda: True
        elif change == 'stopped':
            matcher.tick(False)
        elif change == 'withdrawn':
            matcher.path.unlink()
        elif change == 'directory':
            with closing(Registry(owner.root / 'libraries.sqlite3')) as store:
                store.remove(source.id)
        else:
            owner.profile_current = lambda: False
    finally:
        release.set()
        matcher.worker.join(3)
    assert not matcher.worker.is_alive()
    assert not owner.index.db.execute("SELECT 1 FROM catalog_rows WHERE review_state='auto_matched'").fetchone()
    if change == 'manual':
        assert owner.index.db.execute("SELECT title FROM catalog_rows WHERE id=?", (file,)).fetchone()[0] == 'My edit'
