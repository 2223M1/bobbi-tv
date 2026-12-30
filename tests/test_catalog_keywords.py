"""Use real SQLite and an injected TMDB reply. No network calls or real filenames."""
from contextlib import closing
import json
from threading import Event
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

from bobbi_core import bounded_http, project_metadata
from bobbi_core.catalog_match import exact_result, search_key
from bobbi_platform import catalog_ui
from bobbi_platform.catalog_keywords import IdleTitles, _lookup
from bobbi_platform.catalog_service import CatalogService
from bobbi_platform.libraries import Registry
from test_local_catalog_source import files, local, scan
from test_media_library_index import command, insert, ref
from test_accounts import credential
from test_pan_115_personal import drive


def response(*rows):
    return dict(page=1, total_pages=1, total_results=len(rows), results=list(rows))


MOVIE = dict(id=11, media_type='movie', original_title='Sample Film', title='片名',
             release_date='2024-04-10')
TV = dict(id=22, media_type='tv', name='示例剧', first_air_date='2023-01-01')


def enable(owner, lookup):
    owner.keywords.path.write_text('{"tmdb":"title-only"}', encoding='utf8')
    owner.keywords = IdleTitles(owner, lookup)
    return owner.keywords


@pytest.fixture
def folders(tmp_path, drive):
    """Two independent native 115 folders, no backend or network."""
    with closing(CatalogService(tmp_path, drive.pans)) as owner:
        for parent, title in [('41', 'Sample.Film'), ('42', 'Other.Film')]:
            sid = owner.dispatch('catalog_add', dict(expected=drive.expected, name=title, parent=parent))['source_id']
            item = ref(int(parent), drive.expected, title + '.2024.mkv', parent)
            insert(owner.index, [item], sid, drive.expected)
        yield owner, drive
        assert not drive.wire.calls


def sources(owner, expected):
    return {row['name']: row for row in owner.dispatch('catalog_sources', dict(expected=expected))['items']}


def choose(owner, expected, enabled, row=None):
    row = row or sources(owner, expected)['Sample.Film']
    return owner.dispatch('catalog_title_match', dict(expected=expected, source_id=row['id'],
        revision=row['title_revision'], enabled=enabled))


def run_idle(owner):
    owner.keywords.tick(True)
    owner.keywords.worker.join(3)
    assert not owner.keywords.worker.is_alive()


def test_remote_choice_applies_to_one_folder_only_and_survives_restart(folders):
    owner, drive = folders
    expected = drive.expected
    owner.keywords.tick(True)
    assert not owner.keywords.worker and not any(r['title_match'] for r in sources(owner, expected).values())
    menus, messages, answers = [], [], iter([False, True])
    def select(title, rows):
        menus.append(rows)
        return next(i for i, label in enumerate(rows) if label.startswith(('Sample.Film', '联网匹配片名')))
    def confirm(title, message, **kwargs):
        assert title == 'Sample.Film' and 'TMDb' in message and '115 云任务' in message
        return next(answers)
    dialog = SimpleNamespace(select=select, yesno=confirm, notification=lambda *args: messages.append(args))
    context = (SimpleNamespace(require_current=lambda: None),
               lambda action, **body: owner.dispatch(action, dict(expected=expected, **body)))
    catalog_ui.manage_sources(expected, dialog, context)
    assert not messages and not sources(owner, expected)['Sample.Film']['title_match']
    catalog_ui.manage_sources(expected, dialog, context)
    assert len(messages) == 1 and not owner.keywords.path.exists()
    assert '已关闭' in menus[-1][-1]
    owner.close()
    with closing(CatalogService(owner.root, drive.pans)) as reopened:
        assert {k: v['title_match'] for k, v in sources(reopened, expected).items()} == {
            'Sample.Film': True, 'Other.Film': False}
        calls = []
        reopened.keywords.lookup = lambda title, attempt: calls.append(title) or response(MOVIE)
        run_idle(reopened)
        assert calls == ['sample film']
        assert reopened.index.db.execute("SELECT count(*) FROM catalog_rows WHERE review_state='auto_matched'").fetchone()[0] == 1
        choose(reopened, expected, False)
        assert not sources(reopened, expected)['Sample.Film']['title_match']


@pytest.mark.parametrize('change', ['off', 'off_on', 'remove_readd', 'account', 'same_account', 'profile'])
def test_115_late_reply_cannot_survive_a_changed_choice_or_owner(folders, change):
    owner, drive = folders
    expected = drive.expected
    choose(owner, expected, True)
    stale = sources(owner, expected)['Sample.Film']
    ready, release = Event(), Event()
    def delayed(title, attempt):
        ready.set()
        assert release.wait(3)
        return response(MOVIE)
    owner.keywords.lookup = delayed
    owner.keywords.tick(True)
    try:
        assert ready.wait(3)
        if change in ('off', 'off_on'):
            choose(owner, expected, False)
            if change == 'off_on':
                choose(owner, expected, True)
        elif change == 'remove_readd':
            owner.dispatch('catalog_remove', dict(expected=expected, source_id=stale['id']))
            owner.dispatch('catalog_add', dict(expected=expected, name=stale['name'], parent='41'))
            new = sources(owner, expected)[stale['name']]
            assert new['id'] == stale['id'] and not new['title_match']
        elif change == 'profile':
            owner.profile_current = lambda: False
        else:
            if change == 'same_account':
                drive.legacy.logout(drive.legacy.snapshot())
            drive.legacy.install(credential('456' if change == 'account' else '123'), drive.legacy.snapshot())
        with pytest.raises(ValueError):
            choose(owner, expected, True, stale)
    finally:
        release.set()
        owner.keywords.worker.join(3)
    assert not owner.keywords.worker.is_alive()
    assert not owner.index.db.execute("SELECT 1 FROM catalog_rows WHERE review_state='auto_matched'").fetchone()


def test_legacy_permission_stays_global_unless_folder_opted_out(folders):
    owner, drive = folders
    expected = drive.expected
    calls = []
    enable(owner, lambda title, attempt: calls.append(title) or response())
    assert all(row['title_match'] for row in sources(owner, expected).values())
    choose(owner, expected, False)
    run_idle(owner)
    assert calls == ['other film']
    assert owner.keywords.path.read_text() == '{"tmdb":"title-only"}'
    owner.keywords.path.unlink()
    owner.keywords.due = 0
    run_idle(owner)
    assert not any(row['title_match'] for row in sources(owner, expected).values())
    assert calls == ['other film']


def test_115_title_choice_rejects_other_folder_and_invalid_boolean(folders):
    owner, drive = folders
    expected = drive.expected
    row = sources(owner, expected)['Sample.Film']
    with pytest.raises(ValueError):
        choose(owner, expected, 1, row)
    drive.legacy.install(credential('456'), drive.legacy.snapshot())
    other = drive.pans.accounts.snapshot('115')
    with pytest.raises(ValueError):
        choose(owner, other, True, row)
    assert not owner.keywords.any_enabled


def test_matching_uses_permitted_membership_even_when_another_folder_sorts_first(folders):
    owner, drive = folders
    low, high = sorted(sources(owner, drive.expected).values(), key=lambda item: item['id'])
    item = ref(99, drive.expected, 'Shared.Movie.2024.mkv', '43')
    for row in (low, high):
        insert(owner.index, [item], row['id'], drive.expected)
    choose(owner, drive.expected, True, high)
    assert set(owner.visible_sources().owners) == {low['id'], high['id']}
    visible = owner.visible_sources(for_titles=True)
    assert set(visible.owners) == {high['id']}
    page, _ = owner.index.keyword_batch(visible, '')
    assert [(file, source) for file, source, _ in page] == [(item['id'], high['id'])]


def test_older_release_removal_during_rollback_does_not_regrant_on_readd(folders):
    owner, drive = folders
    choose(owner, drive.expected, True)
    sid = sources(owner, drive.expected)['Sample.Film']['id']
    with closing(Registry(owner.root / 'libraries.sqlite3')) as store:
        with store.db:
            store.db.execute('DELETE FROM pan_directories WHERE id=?', (sid,))
        assert store.save_directory('Same folder', drive.expected, '41')['id'] == sid
    assert not owner.visible_sources(for_titles=True).owners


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
