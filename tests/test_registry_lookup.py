"""Point lookups must validate the selected record in the caller's SQLite snapshot."""
from contextlib import closing
from dataclasses import asdict, replace
import json
import sqlite3

import pytest

from bobbi_platform.libraries import LibraryError, Registry, RegistryBusy, Source, vfs_source


NAS = vfs_source('Movies', 'smb://nas.example/Movies/', source_id='1' * 32)
EMBY = Source('a' * 32, 'Account A', 'media_server', 'https://emby.example',
              password='test-a', metadata=dict(schema=1, provider='emby', server_id='demo', user_id='a'))


def test_get_decodes_only_the_selected_source(tmp_path, monkeypatch):
    with closing(Registry(tmp_path / 'library.db')) as store:
        store.save(NAS)
        store.save(EMBY)
        decoded = []
        read = store._read

        def track(raw):
            source = read(raw)
            decoded.append(source.id)
            return source

        monkeypatch.setattr(store, '_read', track)
        assert store.get(EMBY.id) == EMBY
        for key in ('b' * 32, 'A' * 32, '', None):
            with pytest.raises(LibraryError, match='SOURCE_NOT_FOUND'):
                store.get(key)
        assert decoded == [EMBY.id]
        assert store.sources() == (NAS, EMBY)


@pytest.mark.parametrize('record,code', [
    ('{', 'INVALID_DOCUMENT'),
    ('{"id":"a","id":"b"}', 'INVALID_DOCUMENT'),
    ('{}', 'INVALID_SOURCE'),
    (json.dumps(asdict(NAS)), 'INVALID_SOURCE'),
    (json.dumps(dict(asdict(EMBY), unexpected=True)), 'INVALID_SOURCE'),
    (json.dumps(dict(asdict(EMBY), metadata={})), 'INVALID_SOURCE'),
])
def test_get_rejects_damaged_or_swapped_records(tmp_path, record, code):
    with closing(Registry(tmp_path / 'library.db')) as store:
        store.save(EMBY)
        with store.db:
            store.db.execute('UPDATE sources SET record=? WHERE id=?', (record, EMBY.id))
        with pytest.raises(LibraryError, match=code):
            store.get(EMBY.id)


def test_get_distinguishes_lock_contention_from_unavailable_storage(tmp_path):
    path = tmp_path / 'library.db'
    with closing(Registry(path, timeout=0)) as store:
        store.save(NAS)
        assert store.db.execute('PRAGMA journal_mode=DELETE').fetchone() == ('delete',)
    with closing(Registry(path, timeout=0)) as store, closing(sqlite3.connect(path)) as writer:
        writer.execute('BEGIN EXCLUSIVE')
        with pytest.raises(RegistryBusy, match='STORAGE_UNAVAILABLE'):
            store.get(NAS.id)
        writer.rollback()
        assert store.get(NAS.id) == NAS
        writer.execute('DROP TABLE sources')
        with pytest.raises(LibraryError, match='STORAGE_UNAVAILABLE') as failure:
            store.get(NAS.id)
        assert not isinstance(failure.value, RegistryBusy)


def test_get_does_not_commit_or_roll_back_the_callers_edit(tmp_path):
    with closing(Registry(tmp_path / 'library.db')) as store:
        store.save(NAS)
        edited = replace(NAS, name='Draft')
        store.db.execute('BEGIN IMMEDIATE')
        store.db.execute('UPDATE sources SET record=? WHERE id=?', (json.dumps(asdict(edited)), NAS.id))
        assert store.get(NAS.id) == edited
        with pytest.raises(LibraryError, match='SOURCE_NOT_FOUND'):
            store.get(EMBY.id)
        assert store.db.in_transaction
        store.db.rollback()
        assert store.get(NAS.id) == NAS


def test_credential_rotation_cannot_mix_snapshot_or_authorize_another_account(tmp_path, monkeypatch):
    path = tmp_path / 'library.db'
    other = replace(EMBY, id='b' * 32, name='Account B', password='test-b',
                    metadata=dict(EMBY.metadata, user_id='b'))
    rotated = replace(EMBY, password='test-rotated')
    with closing(Registry(path)) as writer:
        assert writer.db.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
        writer.save(EMBY, activate_emby=writer.emby_binding()[1])
        original = writer.source_snapshot(EMBY.id)
        writer.save(other, activate_emby=writer.emby_binding()[1])
        before = writer.source_snapshot(EMBY.id)
        with closing(Registry(path, read_only=True)) as reader:
            assert reader.source_session_snapshot(EMBY.id, original[1]) == (EMBY, True)
            assert reader.source_session_snapshot(other.id, original[1]) == (other, False)
            read = reader._read

            rotations = []
            def rotate_during_read(raw):
                source = read(raw)
                if not rotations and source == EMBY:
                    # Rotate while decoding the record. A single SELECT has
                    # already captured its revision, even in autocommit mode.
                    writer.save(rotated)
                    rotations.append(writer.source_snapshot(EMBY.id))
                return source

            monkeypatch.setattr(reader, '_read', rotate_during_read)
            assert reader.source_snapshot(EMBY.id) == before
            assert len(rotations) == 1 and rotations[0][0] == rotated
            assert rotations[0][1] != before[1]
            assert reader.source_session_snapshot(EMBY.id, before[1]) == (rotated, False)
            assert reader.source_session_snapshot(EMBY.id, original[1]) == (rotated, False)
