"""A cloud-list hit keeps the same selection behaviour, but isn't always a cache hit."""
import sys
from threading import Lock
from types import SimpleNamespace

import pytest

from test_u06_u11_sources_http_phone_contracts import _setup_plugin_test_env


@pytest.fixture(scope='session', autouse=True)
def _close_test_cache():
    # Windows can't remove the stub profile while its SQLite file is open.
    existing = sys.modules.get('lib.db.cached')
    yield
    if existing is None and 'lib.db.cached' in sys.modules:
        sys.modules['lib.db.cached'].cache.close()


@pytest.mark.parametrize('service, receipt, expected', [
    ('RealDebrid', {'status': 'queued'}, '排队中'),
    ('RealDebrid', {'status': 'downloading'}, '下载中'),
    ('RealDebrid', {'status': 'magnet_conversion'}, '已添加'),
    ('RealDebrid', {'status': 'dead'}, '任务失败'),
    ('RealDebrid', {'status': 'downloaded'}, '已缓存'),
    ('AllDebrid', {'status': 'Downloading'}, '已添加'),
    ('AllDebrid', {'status': 'Ready'}, '已缓存'),
    ('AllDebrid', {'status': 'Ready', 'ready': False}, '已添加'),
    ('AllDebrid', {'ready': True}, '已缓存'),
    ('AllDebrid', {}, '已添加'),
])
def test_cloud_list_receipt_does_not_change_selection(monkeypatch, service, receipt, expected):
    _setup_plugin_test_env(monkeypatch)
    from lib.cinema.source_presentation import source_status
    from lib.clients.debrid import alldebrid, realdebrid
    from lib.domain.torrent import TorrentStream

    row = TorrentStream(infoHash='a' * 40)
    inherited = TorrentStream(infoHash='b' * 40, isCached=True)
    absent = TorrentStream(infoHash='c' * 40)
    response = [dict(receipt, hash=row.infoHash)]
    if expected == '已缓存':
        # A duplicate unfinished job must not erase a completed one.
        response.append(dict(hash=row.infoHash, status='queued'))
    if service == 'RealDebrid':
        module, cls = realdebrid, realdebrid.RealDebridHelper
    else:
        module, cls = alldebrid, alldebrid.AllDebridHelper
        response = {'data': {'magnets': response}}
    monkeypatch.setattr(module, 'debrid_dialog_update', lambda *args: None)
    monkeypatch.setattr(module, 'get_setting', lambda *args: False)
    helper = cls.__new__(cls)
    helper.client = SimpleNamespace(get_user_torrent_list=lambda: response)
    cached, uncached = [], []
    helper.check_cached([row, inherited, absent], cached, uncached, 3, None, Lock())

    assert [s.infoHash for s in cached] == [row.infoHash, inherited.infoHash]
    assert [s.infoHash for s in uncached] == [absent.infoHash]
    assert [s.isCached for s in cached + uncached] == [True, True, False]
    assert [source_status(s) for s in cached + uncached] == [expected, '', '']
    assert source_status(TorrentStream(type='Debrid', debridType='Torbox', isCached=True)) == '已缓存'
