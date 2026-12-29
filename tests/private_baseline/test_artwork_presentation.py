"""Actual catalogue projections share only their short-lived artwork endpoint."""
from copy import deepcopy
import json
from unittest.mock import MagicMock

import pytest


class Item:
    def __init__(self, label='', offscreen=False):
        self.label, self.art, self.properties = label, {}, {}
        self.tag = MagicMock()

    def getVideoInfoTag(self): return self.tag
    def setArt(self, art): self.art.update(art)
    def setProperty(self, key, value): self.properties[key] = value
    def getProperty(self, key): return self.properties.get(key, '')
    def setLabel(self, label): self.label = label
    def setLabel2(self, label): self.label2 = label
    def setContentLookup(self, value): pass


@pytest.fixture
def endpoint(tmp_path, monkeypatch):
    import xbmcvfs
    from bobbi_core import artwork as images
    calls = []
    real = images._configuration
    monkeypatch.setattr(xbmcvfs, 'translatePath', lambda _: str(tmp_path))
    monkeypatch.setattr(images, '_configuration', lambda path: (calls.append(path), real(path))[1])
    monkeypatch.setattr('socket.socket.connect', lambda *a, **kw: pytest.fail('No presentation HTTP'))
    def publish(port=12345):
        (tmp_path / 'image-runtime.json').write_text(json.dumps(dict(port=port, token='a' * 64)))
    publish()
    return calls, publish


@pytest.mark.parametrize('mode', ['tv', 'movies'])
def test_catalogue_page_reuses_endpoint_and_next_page_reloads(endpoint, monkeypatch, mode):
    from lib.clients.tmdb import anime_fast_catalog as catalog, frontend_metadata as front, season_cards
    from lib.db.cached import cache
    calls, publish = endpoint
    monkeypatch.setattr(catalog.xbmcgui, 'ListItem', Item)
    monkeypatch.setattr(front, '_record', lambda key: dict(refresh_after=1e20, data=dict(
        poster_path='/detail.jpg', backdrop_path='/detail-bg.jpg')))
    monkeypatch.setattr(cache, 'get', lambda key: None)
    monkeypatch.setattr(front, 'flush', lambda: None)
    monkeypatch.setattr(season_cards, 'enqueue_directory', lambda rows: None)
    monkeypatch.setattr(season_cards, 'cached_view', lambda identifier: dict(
        season=2, poster_path='/season.jpg', air_date='2025-01-01'))
    pages = []
    monkeypatch.setattr(catalog.xbmcplugin, 'addDirectoryItems', lambda handle, rows: pages.append(rows))
    data = dict(total_pages=3, results=[dict(id=n + 1, name='动画', title='电影',
        original_name='Example', original_title='Example', poster_path='/series.jpg',
        backdrop_path='/background.jpg') for n in range(20)])
    original = deepcopy(data)
    def render():
        catalog._render_directory(data, lambda row: catalog._catalog_item(row, mode, {}),
                                  '作品', 'tvshows' if mode == 'tv' else 'movies',
                                  next_action='am6b_streaming_catalog')
    render()
    assert len(calls) == 1, 'configuration reads for 20 cards: {}'.format(len(calls))
    publish(23456)
    render()
    assert len(calls) == 2
    assert data == original
    for index, port in enumerate((12345, 23456)):
        rows = pages[index]
        assert len(rows) == 21
        assert rows[-1][1].properties['Bobbi.NextPage'] == 'true'
        for url, item, folder in rows[:-1]:
            assert folder == (mode == 'tv')
            assert 'am6b_open_streaming_item' in url
            assert item.art['poster'].endswith('/w342/' + ('season.jpg' if mode == 'tv' else 'detail.jpg'))
            assert item.art['fanart'].endswith('/w1280/detail-bg.jpg')
            assert all(value.startswith('http://127.0.0.1:{}/'.format(port)) for value in item.art.values())


def test_public_home_before_image_registration_uses_only_exact_cached_files(tmp_path, endpoint, monkeypatch):
    import base64
    from hashlib import sha256
    from lib.clients.tmdb import anime_fast_catalog as catalog, frontend_metadata as front, season_cards
    from lib.db.cached import cache
    calls, publish = endpoint
    (tmp_path/'image-runtime.json').replace(tmp_path/'image-endpoint.json')
    folder = tmp_path/'images'
    folder.mkdir()
    raw = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aT1cAAAAASUVORK5CYII=')
    targets = {}
    for field, size, name in (('poster', 'w342', 'poster'), ('thumb', 'w185', 'poster'), ('fanart', 'w1280', 'backdrop')):
        path = f'/t/p/{size}/{name}.png'
        targets[field] = folder/(sha256(path.encode()).hexdigest() + '.png')
        targets[field].write_bytes(raw)
    stamps = [p.stat().st_mtime_ns for p in targets.values()]
    monkeypatch.setattr(catalog.xbmcgui, 'ListItem', Item)
    monkeypatch.setattr(front, '_record', lambda _: dict(refresh_after=1e20, data={}))
    monkeypatch.setattr(cache, 'get', lambda key: None)
    monkeypatch.setattr(front, 'flush', lambda: None)
    monkeypatch.setattr(season_cards, 'enqueue_directory', lambda rows: None)
    monkeypatch.setattr(season_cards, 'cached_view', lambda *_: None)
    pages = []
    monkeypatch.setattr(catalog.xbmcplugin, 'addDirectoryItems', lambda handle, rows: pages.append(rows))
    data = dict(results=[dict(id=42, name='Sample', genre_ids=[18], poster_path='/poster.png',
                             backdrop_path='/backdrop.png')], total_pages=1)
    def render(rail):
        catalog._render_directory(data, lambda row: catalog._generic_item(row, 'tv'), 'TV', 'tvshows',
                                  next_action='am6b_streaming_catalog', rail=rail)
        return pages[-1][0][1].art
    early = render('popular_tv')
    assert all(early[key] == str(path) for key, path in targets.items())
    assert early['icon'] == early['thumb']
    assert all(value.startswith('https://image.tmdb.org/') for value in render('').values())
    publish(23456)
    assert all(value.startswith('http://127.0.0.1:23456/') for value in render('popular_tv').values())
    assert [p.stat().st_mtime_ns for p in targets.values()] == stamps and len(calls) == 3


def test_generic_card_reuses_endpoint_without_changing_art_fields(endpoint, monkeypatch):
    from lib.utils.general import utils
    calls, publish = endpoint
    monkeypatch.setattr(utils, 'get_setting_fresh', lambda *a: '2')
    data = dict(poster_path='/poster.jpg', backdrop_path='/bg.jpg', images=dict(logos=[dict(file_path='/logo.png')]))
    item = Item()
    utils.set_listitem_artwork(item, data, {})
    assert len(calls) == 1, 'configuration reads for one generic card: {}'.format(len(calls))
    assert len(item.art) == 11
    assert item.art['poster'] == item.art['icon']
    assert item.art['fanart'] == item.art['tvshow.landscape']
    assert item.art['clearlogo'].endswith('/original/logo.png')
    before = dict(item.art)
    publish(23456)
    utils.set_listitem_artwork(item, data, {})
    assert len(calls) == 2
    assert item.art == {key: value.replace(':12345/', ':23456/') for key, value in before.items()}


@pytest.mark.parametrize('anime', [False, True])
def test_one_wall_card_projects_the_original_date_known_id_and_art_once(endpoint, monkeypatch, anime):
    from lib.clients.tmdb import anime_fast_catalog as catalog, frontend_metadata as front
    from lib.db.cached import cache

    monkeypatch.setattr(catalog.xbmcgui, 'ListItem', Item)
    monkeypatch.setattr(front, '_record', lambda _: dict(refresh_after=1e20, data={}))
    monkeypatch.setattr(cache, 'get', lambda key: None)
    row = dict(id=42, title='样本', original_title='Sample', release_date='2024-08-04',
               overview='Short', poster_path='/original.jpg', backdrop_path='/backdrop.jpg',
               vote_average=7.4, vote_count=23)
    before = deepcopy(row)
    if anime:
        _, card, folder = catalog._catalog_item(row, 'movies', {42: dict(zh='样本', en='Sample')})
    else:
        _, card, folder = catalog._generic_item(row, 'movie')
    assert row == before and not folder and card.properties['IsPlayable'] == 'false'
    card.tag.setUniqueIDs.assert_called_once_with({'tmdb': '42'}, 'tmdb')
    card.tag.setPremiered.assert_called_once_with('2024-08-04')
    card.tag.setYear.assert_called_once_with(2024)
    card.tag.setPlot.assert_called_once_with('Short')
    card.tag.setRating.assert_called_once_with(7.4, votes=23)
    card.tag.setMediaType.assert_called_once_with('movie')
    assert card.art['thumb'] == card.art['icon'] and card.art['thumb'].endswith('/w185/original.jpg')
    assert card.art['poster'].endswith('/w342/original.jpg')
    assert card.art['fanart'].endswith('/w1280/backdrop.jpg')
