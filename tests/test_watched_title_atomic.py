"""One search event updates both history indexes with one durable replacement."""
import ast
import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('watched_title_database',
    ROOT/'addons/plugin.video.bobbi/lib/db/pickle_db.py')
pickle_db = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pickle_db)


class FixedClock:
    @classmethod
    def now(cls):
        return datetime(2026, 12, 24, 9, 0, tzinfo=timezone.utc)


class InvalidatedViews:
    def __init__(self):
        self.keys = []

    def delete(self, key):
        self.keys.append(key)


def watched_title(database, cache, monkeypatch):
    source = Path(__file__).resolve().parents[1]/'addons/plugin.video.bobbi/lib/utils/general/utils.py'
    tree = ast.parse(source.read_text(encoding='utf-8'))
    node = next(item for item in tree.body
                if isinstance(item, ast.FunctionDef) and item.name == 'set_watched_title')
    monkeypatch.setitem(sys.modules, 'lib.db.pickle_db', SimpleNamespace(pickle_db=database))
    namespace = {'datetime': FixedClock, 'cache': cache}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(source), 'exec'), namespace)
    return namespace[node.name]


def count_saves(monkeypatch):
    original = pickle_db._atomic_save
    calls = []

    def save(path, value):
        calls.append(path)
        return original(path, value)

    monkeypatch.setattr(pickle_db, '_atomic_save', save)
    return calls


def test_search_title_and_library_update_match_two_commits_with_one_save(tmp_path, monkeypatch):
    database = pickle_db.PickleDatabase(profile_root=tmp_path)
    cache = InvalidatedViews()
    calls = count_saves(monkeypatch)
    watched_title(database, cache, monkeypatch)(
        'Example Series', {'tmdb_id': 12345}, 'multi', tg_data='Season 2',
        media_type='tv', library_data={'year': 2026, 'server': 'fixture'})

    assert len(calls) == 1
    assert cache.keys == []  # No second copy of library membership in SQLite.
    result = pickle_db.PickleDatabase(profile_root=tmp_path).database
    timestamp = 'Thu, 24 Dec 2026 09:00 AM'
    assert result['jt:lth']['Example Series'] == {
        'timestamp': timestamp, 'ids': {'tmdb_id': 12345}, 'mode': 'tv',
        'tg_data': 'Season 2', 'year': 2026, 'server': 'fixture'}
    assert result['jt:lib']['Example Series'] == {
        'title': 'Example Series', 'ids': {'tmdb_id': 12345}, 'mode': 'tv',
        'tg_data': 'Season 2', 'timestamp': timestamp, 'year': 2026, 'server': 'fixture'}


def test_failed_combined_save_keeps_both_staged_updates_retryable(tmp_path, monkeypatch):
    database = pickle_db.PickleDatabase(profile_root=tmp_path)
    cache = InvalidatedViews()
    original = pickle_db._atomic_save
    failures = []

    def fail_once(path, value):
        failures.append(True)
        if len(failures) == 1:
            raise OSError('fixture')
        return original(path, value)

    monkeypatch.setattr(pickle_db, '_atomic_save', fail_once)
    action = watched_title(database, cache, monkeypatch)
    action('Example Film', {'tmdb_id': 54321}, 'movies')
    # The original file has not been replaced. The existing operation journal
    # retains both staged namespaces, then succeeds together on the next commit.
    assert pickle_db.PickleDatabase(profile_root=tmp_path).database['jt:lth'] == {}
    assert database.has_pending()
    assert database.commit() is True
    result = pickle_db.PickleDatabase(profile_root=tmp_path).database
    assert result['jt:lth']['Example Film']['ids'] == {'tmdb_id': 54321}
    assert result['jt:lib']['Example Film']['ids'] == {'tmdb_id': 54321}


def test_switch_between_title_and_library_stages_cannot_split_one_search(tmp_path, monkeypatch):
    profile = [tmp_path / 'A']
    database = pickle_db.LazyPickleDatabase()
    monkeypatch.setattr(database, '_root', lambda: str(profile[0]))
    stage = pickle_db.PickleDatabase._stage

    def switch_after_title(self, operation):
        result = stage(self, operation)
        if operation[1] == 'jt:lth':
            profile[0] = tmp_path / 'B'
        return result

    monkeypatch.setattr(pickle_db.PickleDatabase, '_stage', switch_after_title)
    watched_title(database, InvalidatedViews(), monkeypatch)('Fixture', {'tmdb_id': 42}, 'tv')
    saved = pickle_db.PickleDatabase(tmp_path / 'A').database
    for key in ('jt:lth', 'jt:lib'):
        assert saved[key]['Fixture']['ids'] == {'tmdb_id': 42}
        assert database.get_key(key) == {}
