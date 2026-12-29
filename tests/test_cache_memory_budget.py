"""SQLite cache memory is bounded for each Kodi interpreter connection."""
import ast
from pathlib import Path
import sqlite3


ROOT = Path(__file__).resolve().parents[1]


def settings():
    tree = ast.parse((ROOT/'addons/plugin.video.bobbi/lib/db/cached.py').read_text(encoding='utf-8'))
    assignment = next(node for node in tree.body if isinstance(node, ast.Assign)
                      and any(isinstance(target, ast.Name) and target.id == 'SQLITE_SETTINGS'
                              for target in node.targets))
    return ast.literal_eval(assignment.value)


def test_cache_is_two_mib_and_does_not_map_each_database(tmp_path):
    values = settings()
    assert values['cache_size'] == -2048
    assert values['mmap_size'] == 0
    connection = sqlite3.connect(tmp_path/'cache.db')
    try:
        for name in ('cache_size', 'mmap_size'):
            connection.execute(f'PRAGMA {name}={values[name]}')
        assert connection.execute('PRAGMA cache_size').fetchone()[0] == -2048
        assert connection.execute('PRAGMA mmap_size').fetchone()[0] == 0
    finally:
        connection.close()



def test_share_routes_opt_out_of_the_hosts_default_mapping(tmp_path, monkeypatch):
    from contextlib import closing
    monkeypatch.syspath_prepend(str(ROOT/'addons/script.module.bobbi.catalog/lib'))
    from bobbi_catalog import catalog

    path = tmp_path / 'catalog.sqlite3'
    connect = sqlite3.connect
    with closing(connect(path)) as db:
        db.execute('CREATE TABLE entries(id INTEGER PRIMARY KEY)')

    def mapped(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.execute('PRAGMA mmap_size=67108864')
        return conn

    monkeypatch.setattr(sqlite3, 'connect', mapped)
    with closing(catalog.readonly(path)) as db:
        assert db.execute('PRAGMA query_only').fetchone()[0] == 1
        assert db.execute('PRAGMA mmap_size').fetchone()[0] == 0
        assert db.execute('SELECT COUNT(*) FROM entries').fetchone()[0] == 0
