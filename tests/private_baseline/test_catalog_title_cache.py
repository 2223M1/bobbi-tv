from contextlib import closing
from datetime import timedelta

import pytest


def test_public_title_snapshot_checks_identity_profile_and_never_exposes_private_cache_values(tmp_path):
    from lib.db.cached import SQLiteCache
    live = [True]
    with closing(SQLiteCache(str(tmp_path / 'cache.sqlite'), current=lambda: live[0])) as store:
        def save(key, **movie):
            store.set('bobbi_frontend_v1:' + key, dict(data=movie), timedelta(hours=1))
        save('movie:1', id=1, title='Film', original_title='影片', release_date='2021-01-02',
             poster_path='/poster_1.jpg', private='secret')
        save('movie:2', id=1, title='Wrong cached ID')
        save('tv:3', id=3, name='Show', first_air_date='2020-01-02',
             poster_path='https://private.invalid/poster.jpg')
        save('tv:3:season:1', id=3, name='Unrelated')
        initial = store._conn.total_changes
        snapshot = store.public_titles()
        assert set(snapshot) == {'tmdb:movie:1', 'tmdb:tv:3'}
        assert snapshot['tmdb:movie:1'] == dict(kind='movie', tmdb_id=1, aliases=('Film', '影片'),
                                               year=2021, poster_path='/poster_1.jpg')
        assert snapshot['tmdb:tv:3']['poster_path'] is None
        assert store.public_titles(['tmdb:movie:1']) == {'tmdb:movie:1': snapshot['tmdb:movie:1']}
        assert store._conn.total_changes == initial
        live[0] = False
        with pytest.raises(RuntimeError, match='CACHE_PROFILE_REVOKED'):
            store.public_titles()
