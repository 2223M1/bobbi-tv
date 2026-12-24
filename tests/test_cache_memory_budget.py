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

