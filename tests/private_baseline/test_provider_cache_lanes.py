"""Committed provider snapshots retain the profile, revision and collision rules."""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from bobbi_core.provider_cache import ProviderResultCache
from bobbi_platform.paths import ProfileBinding
from lib.db import cached


@pytest.fixture
def store(tmp_path, monkeypatch):
    props, profile = {}, ['A']
    window = SimpleNamespace(getProperty=lambda k: props.get(k, ''), setProperty=props.__setitem__,
                             clearProperty=lambda k: props.pop(k, None))
    monkeypatch.setattr(cached.xbmcgui, 'Window', lambda _: window)
    binding = ProfileBinding(lambda addon: tmp_path / profile[0] / addon)
    path = tmp_path / 'A' / 'snapshots.sqlite'
    path.parent.mkdir()
    backend = cached.HybridCache(str(path), current=binding.is_current, strict_reads=True)
    cache = ProviderResultCache(backend, 'fixture', hours=.5)
    cache.SLOTS = 1  # Exercise all four collision positions deterministically.
    try:
        yield SimpleNamespace(path=path, backend=backend, db=backend.db, cache=cache,
                              profile=profile, binding=binding, key=cache._identity('site', 'one')[0])
    finally:
        backend.close()


def test_missing_queries_read_both_buckets_without_writes_or_per_slot_lookups(store):
    statements = []
    store.db._conn.set_trace_callback(statements.append)
    assert store.cache.get('site', 'one') is None
    assert len(statements) == 2 and all(sql.startswith('SELECT') for sql in statements)
    assert not store.db._conn.in_transaction


def test_matching_entry_does_not_decode_a_corrupt_later_collision(store):
    for label in ('one', 'two', 'three', 'four'):
        store.cache.put('site', label, [label])
    assert all(store.cache.get('site', key) == [key] for key in ('one', 'two', 'three', 'four'))
    store.db._conn.execute("UPDATE cached SET data=x'00' WHERE key=?", (store.key + ':lane:1',))
    assert store.cache.get('site', 'one') == ['one']
    assert store.cache.get('site', 'two') is None
    # An unreadable slot cannot be treated as a free slot for another scope.
    store.cache.put('site', 'five', ['five'])
    assert store.db._conn.execute('SELECT data FROM cached WHERE key=?', (store.key + ':lane:1',)).fetchone()[0] == b'\0'


def test_large_collision_uses_regular_read_only_when_needed(store, monkeypatch):
    large = 'x' * (256 * 1024)
    store.cache.put('site', 'one', ['first'])
    store.cache.put('site', 'two', [large])
    calls, original = [], store.backend.get

    def read(key):
        calls.append(key)
        return original(key)

    monkeypatch.setattr(store.backend, 'get', read)
    assert store.cache.get('site', 'one') == ['first'] and not calls
    assert store.cache.get('site', 'two') == [large]
    assert calls == [store.key + ':lane:1']


@pytest.mark.parametrize('fault', ['expiry', 'tombstone', 'revision', 'table'])
def test_no_fallback_to_an_old_value_or_stale_window_after_loss_of_authority(store, fault):
    store.cache.put('site', 'one', ['first'])
    assert store.cache.get('site', 'one') == ['first']
    if fault == 'expiry':
        store.db._conn.execute("UPDATE cached SET expires='2000-01-01 00:00:00'")
    elif fault == 'tombstone':
        store.db._object_store[store.key] = (None, cached.utc_now() - timedelta(seconds=1))
    elif fault == 'revision':
        store.db._conn.execute('DELETE FROM cache_revision WHERE singleton=1')
    else:
        store.db._conn.execute('DROP TABLE cached')
    assert store.cache.get('site', 'one') is None
    if fault in ('tombstone', 'revision'):
        store.cache.put('site', 'one', ['second'])
        disk = store.db._conn.execute('SELECT data FROM cached WHERE key=?', (store.key,)).fetchone()
        assert cached.pickle.loads(disk[0])['rows'] == ['first']


def test_committed_snapshot_while_another_connection_writes_and_after_commit(store):
    store.cache.put('site', 'one', ['first'])
    writer = cached.SQLiteCache(database=str(store.path))
    try:
        store.db._conn.execute('PRAGMA busy_timeout=1')
        writer._conn.execute('BEGIN IMMEDIATE')
        writer._conn.execute('DELETE FROM cached WHERE key=?', (store.key,))
        assert store.cache.get('site', 'one') == ['first']
        assert not store.db._conn.in_transaction
        writer._conn.commit()
        assert store.cache.get('site', 'one') is None
    finally:
        writer._conn.rollback()
        writer.close()


def test_paused_reader_releases_lock_and_rechecks_profile_before_the_next_decode(store):
    store.cache.put('site', 'one', ['first'])
    store.cache.put('site', 'two', ['second'])
    entries = store.cache._lanes(store.key)
    assert next(entries)[1]['rows'] == ['first']
    assert not store.db._conn.in_transaction
    assert store.db._lock.acquire(blocking=False)
    store.db._lock.release()
    store.profile[0] = 'B'
    with pytest.raises(RuntimeError, match='PROFILE'):
        next(entries)
    store.profile[0] = 'A'
    assert not store.binding.is_current()


def test_profile_revoked_during_decode_cannot_return_or_write_after_switch_back(store, monkeypatch):
    store.cache.put('site', 'one', ['first'])
    store.backend.memory.delete(store.key)
    original = store.db._process

    def revoke(raw):
        value = original(raw)
        store.profile[0] = 'B'
        store.binding.is_current()
        store.profile[0] = 'A'
        return value

    monkeypatch.setattr(store.db, '_process', revoke)
    assert store.cache.get('site', 'one') is None
    assert not store.binding.is_current()
    store.cache.put('site', 'one', ['second'])
    disk = store.db._conn.execute('SELECT data FROM cached WHERE key=?', (store.key,)).fetchone()
    assert cached.pickle.loads(disk[0])['rows'] == ['first']
    assert not (store.path.parent.parent / 'B').exists()
