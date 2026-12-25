"""A slow compatibility alias must not lose whole batches of valid sources."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import ModuleType
import sys
import subprocess
from pathlib import Path

from lib.domain.torrent import TorrentStream
from lib.utils.general.cinema_source_rank import chinese_subtitle_preference, rank_sources
from lib.utils.parsers.title_parser import source_has_chinese_subtitles


def test_parallel_ranking_uses_canonical_subtitle_metadata(monkeypatch):
    # The observed ImportError names this alias, not the installed core module.
    # Model its unfinished namespace while real source transforms run in parallel.
    monkeypatch.setitem(sys.modules, 'lib.cinema.subtitle_projection',
                        ModuleType('lib.cinema.subtitle_projection'))
    barrier = Barrier(4)
    def rank(index):
        source = TorrentStream(title='[LoliHouse] Fixture - 01 [1080p][简繁外挂字幕]',
                               type='Torrent', infoHash=f'{index:040x}')
        barrier.wait(2)
        for _ in range(20):
            assert source_has_chinese_subtitles(source)
            assert chinese_subtitle_preference(source)[0] == 2
            assert rank_sources([source], {'mode': 'tv', 'genre_ids': [16]}) == [source]
        return source.infoHash
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert len(set(pool.map(rank, range(1, 5)))) == 4


def test_real_ranking_uses_canonical_module_without_removed_alias():
    script = r'''
import importlib, runpy, sys
fixture = runpy.run_path('tests/private_baseline/conftest.py')
from lib.domain.torrent import TorrentStream
from lib.utils.general.cinema_source_rank import rank_sources
from lib.utils.parsers.title_parser import source_has_chinese_subtitles
import bobbi_core.subtitle_projection as canonical
try:
    importlib.import_module('lib.cinema.subtitle_projection')
except ModuleNotFoundError:
    pass
else:
    raise AssertionError('Removed compatibility alias lib.cinema.subtitle_projection still exists')
source = TorrentStream(title='Fixture - 01 [1080p][CHS external subtitles]', type='Torrent')
assert source_has_chinese_subtitles(source)
assert rank_sources([source], {'mode': 'tv'}) == [source]
assert canonical.source_label is not None
fixture['pytest_sessionfinish'](None, 0)
'''
    result = subprocess.run([sys.executable, '-X', 'utf8', '-B', '-c', script],
                            cwd=Path(__file__).resolve().parents[2], capture_output=True,
                            text=True, encoding='utf-8', timeout=20)
    assert result.returncode == 0, result.stderr
