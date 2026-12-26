"""Real SQLite profile ownership, compatibility of saved links and scoped versions."""
from contextlib import closing
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest

from bobbi_core.catalog_query import opaque, work_id
from bobbi_core.media_library_index import MediaIndex
from bobbi_platform.host import Host
from test_catalog_file_projection_contract import describe
from test_catalog_supplements import apply, cmd, relation
from test_media_library_index import command, index, insert, ref, scope


def test_wal_reader_snapshot_does_not_delay_edits_or_change_the_next_owner(index):
    file = ref()
    insert(index, [file])
    with closing(sqlite3.connect(index.path.as_uri() + '?mode=ro', uri=True)) as reader:
        assert reader.execute('PRAGMA journal_mode').fetchone() == ('wal',)
        reader.execute('BEGIN')
        assert reader.execute('SELECT revision FROM reviews').fetchone() == (0,)
        assert index.apply(scope(), uuid4().hex, [command(file)])['items'][0]['status'] == 'applied'
        assert reader.execute('SELECT revision FROM reviews').fetchone() == (0,)
        reader.commit()
        assert reader.execute('SELECT revision FROM reviews').fetchone() == (1,)
    with closing(MediaIndex(index.path)) as next_owner:
        assert next_owner.db.total_changes == 0
        assert next_owner.item(scope(), file['id'])['revision'] == 1


def test_old_scoped_show_links_survive_rebuild_but_never_open_another_accounts_file(tmp_path):
    path = tmp_path / 'profile-a' / 'media-index.sqlite3'
    owners = (scope(), scope('b'), scope('c', provider='uc'))
    files = [ref(expected=owner) for owner in owners]
    old = opaque(owners[0]['provider'], owners[0]['account_id'], 'tv', 10)
    season, episode = opaque(old, 'season', 1), opaque(old, 'episode', 1, 2)
    with closing(MediaIndex(path)) as store:
        for owner, file, source in zip(owners, files, 'abc'):
            insert(store, [file], expected=owner, source=source * 32)
            describe(store, file, source, kind='tv', expected=owner)
        with store.transaction():
            store.db.execute("UPDATE catalog_meta SET schema=7")
            store.db.execute('DROP TABLE catalog_aliases')
            store.db.execute('UPDATE catalog_rows SET work_id=?,season_id=?,episode_id=? WHERE id=?',
                             (old, season, episode, files[0]['id']))
    with closing(MediaIndex(path)) as store:
        for owner, file in zip(owners, files):
            work, = store.query(owner)['items']
            assert work['entity_id'] == work_id('tmdb:tv:10')
            assert work['variant_count'] == 1
            card, = store.query(owner, query=dict(view='files', parent_entity_id=work['entity_id']))['items']
            assert card['entity_id'] == file['id']
        for view, parent in (('seasons', old), ('episodes', season), ('files', episode)):
            assert store.parent_descriptor(owners[0], parent)['entity_id'] == parent
            query = dict(view=view, parent_entity_id=parent)
            assert len(store.query(owners[0], query=query)['items']) == 1
            assert not store.query(owners[1], query=query)['items']
        with pytest.raises(ValueError, match='FILE_NOT_FOUND'):
            store.trusted_file(owners[0], files[1]['id'])
    with closing(MediaIndex(tmp_path / 'profile-b' / path.name)) as other:
        assert not other.query(owners[0])['items']


def test_upgrade_preserves_the_original_supplement_record_and_old_work_link(index):
    file, extra = ref(1), ref(2)
    insert(index, [file, extra])
    describe(index, file, None)
    apply(index, cmd(index, extra, relation()))
    old = opaque(scope()['provider'], scope()['account_id'], 'movie', 10)
    with index.transaction():
        record = json.loads(index.db.execute('SELECT detail FROM file_supplements').fetchone()[0])
        raw = json.dumps(dict(record, parent_work_id=old))
        index.db.execute('UPDATE file_supplements SET work_id=?,detail=?', (old, raw))
    index.rebuild_projection()
    for parent in (file['id'], old, work_id('tmdb:movie:10')):
        result, = index.query(scope(), query=dict(view='supplements', parent_entity_id=parent))['items']
        assert result['entity_id'] == extra['id']
        assert result['supplement']['state'] == 'confirmed'
    assert tuple(index.db.execute('SELECT work_id,detail FROM file_supplements').fetchone()) == (old, raw)


@pytest.mark.parametrize('revoke', [False, True])
def test_first_open_is_single_flight_and_never_holds_the_playback_lock(tmp_path, monkeypatch, revoke):
    from bobbi_platform import catalog_service
    entered, release, opens, current = Event(), Event(), [], [True]
    host = Host(tmp_path, profile_current=lambda: current[0])
    monkeypatch.setattr(host, '_pans', lambda: object())
    constructor = catalog_service.CatalogService
    def slow_open(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        opened = constructor(*args, **kwargs)
        opens.append(opened)
        return opened
    monkeypatch.setattr(catalog_service, 'CatalogService', slow_open)
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(host._catalog)
        try:
            assert entered.wait(2)
            second = pool.submit(host._catalog)
            assert host.lock.acquire(blocking=False)
            host.lock.release()
            if revoke:
                current[0] = False
        finally:
            release.set()
        if revoke:
            for pending in (first, second):
                with pytest.raises(ValueError, match='RUNTIME_NOT_READY'):
                    pending.result(timeout=3)
            assert host.catalog is None and len(opens) == 1
            with pytest.raises(sqlite3.ProgrammingError):
                opens[0].index.db.execute('SELECT 1')
        else:
            assert first.result(timeout=3) is second.result(timeout=3) is host.catalog
            assert len(opens) == 1
    host.close()
