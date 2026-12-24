"""Dropping a cache owner closes its connection and revokes retained children."""
import gc
from datetime import timedelta
import sqlite3
import weakref

import pytest

from lib.db.cached import HybridCache


def test_unreferenced_owner_closes_the_sqlite_connection(tmp_path):
    owner = HybridCache(str(tmp_path/'cached.sqlite'))
    connection = owner.db._conn
    ref = weakref.ref(owner)
    del owner
    gc.collect()
    assert ref() is None
    with pytest.raises(sqlite3.ProgrammingError):
        connection.execute('SELECT 1')


def test_retained_children_cannot_extend_a_destroyed_owners_authority(tmp_path):
    owner = HybridCache(str(tmp_path/'cached.sqlite'))
    owner.set('fixture', 'value')
    memory, database = owner.memory, owner.db
    ref = weakref.ref(owner)
    del owner
    gc.collect()
    assert ref() is None
    assert memory.get('fixture') is None
    assert database.get('fixture') is None
    database.set('late', 'value', timedelta(seconds=1))


def test_explicit_close_is_idempotent_and_does_not_wait_for_collection(tmp_path):
    owner = HybridCache(str(tmp_path/'cached.sqlite'))
    connection = owner.db._conn
    owner.close()
    owner.close()
    assert owner.get('fixture') is None
    with pytest.raises(sqlite3.ProgrammingError):
        connection.execute('SELECT 1')

