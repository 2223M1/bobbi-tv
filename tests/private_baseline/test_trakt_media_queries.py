"""Trakt navigation, request and cache contracts without a user account."""
from types import SimpleNamespace

import pytest

from lib.api.trakt import trakt as api
from lib.clients.trakt import trakt as ui


@pytest.fixture
def visit(monkeypatch):
    events = []

    def load(action, key, params):
        assert action.__self__.__class__ in (api.TraktMovies, api.TraktTV)
        events.append((key, params))
        return 'cached'

    def direct(self, params):
        events.append((None, params))
        return 'direct'

    for module in (api, ui):
        monkeypatch.setattr(module, 'translation', lambda label: label)
        monkeypatch.setattr(module, 'set_pluging_category', events.append, raising=False)
    monkeypatch.setattr(ui, 'set_content_type', events.append)
    monkeypatch.setattr(api, 'lists_cache_object', load)
    monkeypatch.setattr(api.TraktBase, 'get_trakt', direct)
    monkeypatch.setattr(api, 'get_datetime', lambda: SimpleNamespace(year=2026))

    def query(mode, name, page=3):
        events.clear()
        result = ui.TraktClient.handle_trakt_query(name, None, mode, page, '', 'trakt')
        return result, list(events)
    return query


@pytest.mark.parametrize('mode,path', [('movies', 'movies'), ('tv', 'shows')])
@pytest.mark.parametrize('query,label,route,suffix', [
    (ui.Trakt.TRENDING, 90028, 'trending', 'trending_'),
    (ui.Trakt.WATCHED, 90029, 'watched/daily', 'most_watched_'),
    (ui.Trakt.FAVORITED, 90030, 'favorited/daily', 'most_favorited'),
])
def test_chart_keeps_existing_navigation_and_cache_keys(visit, mode, path, query, label, route, suffix):
    if mode == 'tv' and query == ui.Trakt.FAVORITED:
        suffix += '_'  # This published cache key differs between movies and TV.
    assert visit(mode, query) == ('cached', [mode, label, (
        f'trakt_{mode}_{suffix}3_pagination_v2',
        dict(path=f'{path}/{route}', params={'limit': 20}, page_no=3, return_pagination=True))])


@pytest.mark.parametrize('mode,path', [('movies', 'movies'), ('tv', 'shows')])
def test_collection_and_recommendations_retain_separate_auth_and_pagination(visit, mode, path):
    assert visit(mode, ui.Trakt.COLLECTION) == ('direct', [mode, 90294, (None,
        dict(path=f'sync/collection/{path}', params={'limit': 20, 'extended': 'full'},
             page_no=3, return_pagination=True, with_auth=True))])
    assert visit(mode, ui.Trakt.RECOMENDATIONS) == ('cached', [mode, 90033, (
        'trakt_recommendations_' + path, dict(path='/recommendations/%s', path_insert=path,
            with_auth=True, params={'limit': 50, 'ignore_collected': 'true', 'ignore_watchlisted': 'true'},
            pagination=False))])


def test_only_movies_have_boxoffice_and_unknown_routes_do_no_work(visit):
    assert visit('movies', ui.Trakt.TOP10) == ('cached', ['movies', 90036,
        ('trakt_movies_top10_boxoffice', dict(path='movies/boxoffice', pagination=False))])
    assert visit('tv', ui.Trakt.TOP10) == (None, ['tv'])
    assert visit('movies', ui.Trakt.UP_NEXT) == (None, ['movies'])
    assert visit('tv', 'unknown') == (None, ['tv'])


@pytest.mark.parametrize('service,mode,route', [(api.TraktMovies, 'movies', 'movies'),
                                          (api.TraktTV, 'tv', 'shows')])
def test_direct_chart_calls_do_not_mutate_kodi_titles(visit, monkeypatch, service, mode, route):
    monkeypatch.setattr(api, 'set_pluging_category', lambda *_: pytest.fail('unexpected UI mutation'))
    def cache(action, key, params):
        assert key == f'trakt_{mode}_trending_recent_2_pagination_v2'
        assert params == dict(path=route + '/trending', params=dict(years='2025-2026', limit=20),
                              page_no=2, return_pagination=True)
        return 'result'
    monkeypatch.setattr(api, 'lists_cache_object', cache)
    assert getattr(service(), f'trakt_{mode}_trending_recent')(2) == 'result'
