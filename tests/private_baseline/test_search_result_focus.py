"""Only a newly delivered foreground result can move focus past Kodi's parent."""
import sys
from types import SimpleNamespace

import pytest
from lib.utils.kodi.directory_focus import finish_results


@pytest.mark.parametrize('state', ['', 'online', 'empty', 'unindexed', 'error', 'unavailable'])
@pytest.mark.parametrize('skin', ['skin.bobbi.cinema', 'skin.estuary'])
def test_search_releases_its_directory_without_touching_the_window(monkeypatch, state, skin):
    delivered, ended = {}, []

    def blocked(*args, **kwargs):
        pytest.fail('Kodi can be waiting for the script to exit during Back')

    def publish(handle, name, value):
        assert handle == 17 and len(ended) < 2
        delivered[name] = value

    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        getSkinDir=lambda: skin, Monitor=blocked, executebuiltin=blocked,
        getInfoLabel=blocked, getCondVisibility=blocked))
    monkeypatch.setitem(sys.modules, 'xbmcplugin', SimpleNamespace(
        setProperty=publish, endOfDirectory=lambda h, **kw: ended.append((h, kw, delivered.copy()))))
    for _ in range(2):
        finish_results(17, empty_state=state)
    assert len(ended) == 2
    for handle, kwargs, data in ended:
        assert (handle, kwargs) == (17, {'cacheToDisc': False})
        assert data.get('Bobbi.Search.State', '') == state
        assert ('Bobbi.FirstCard' in data) == (skin == 'skin.bobbi.cinema')
    if skin == 'skin.bobbi.cinema':
        assert ended[0][2]['Bobbi.FirstCard'] != ended[1][2]['Bobbi.FirstCard']


@pytest.mark.parametrize('skin,prompted,inline', [
    ('skin.bobbi.cinema', False, True),
    ('skin.bobbi.cinema', True, False),
    ('skin.estuary', False, False),
])
def test_failed_search_retries_in_place_only_with_a_repeatable_query(monkeypatch, skin, prompted, inline):
    from unittest.mock import Mock
    from urllib.parse import parse_qs, urlsplit
    from lib.clients.tmdb import anime_fast_catalog as catalog
    listing = Mock()
    finish = Mock()
    monkeypatch.setattr(catalog, '_plugin_handle', lambda: 17)
    monkeypatch.setattr(catalog, 'xbmcplugin', listing)
    monkeypatch.setattr(catalog, 'xbmcgui', Mock())
    monkeypatch.setattr(catalog, 'kodilog', Mock())
    monkeypatch.setattr(catalog, 'xbmc', SimpleNamespace(getSkinDir=lambda: skin, LOGWARNING=2))
    monkeypatch.setattr('lib.utils.kodi.directory_focus.finish_results', finish)
    assert catalog._render_directory(None, None, 'Search', 'videos', next_action='am6b_streaming_search',
                                     page=3, next_params={'section':'multi', 'query':'Twin & Twin'},
                                     prompted=prompted)
    if inline:
        listing.addDirectoryItems.assert_not_called()
        finish.assert_called_once_with(17, empty_state='unavailable')
    else:
        finish.assert_called_once_with(17)
        url, _, folder = listing.addDirectoryItems.call_args.args[1][0]
        assert folder
        assert parse_qs(urlsplit(url).query) == dict(action=['am6b_streaming_search'], section=['multi'],
                                                    query=['Twin & Twin'], page=['3'])
