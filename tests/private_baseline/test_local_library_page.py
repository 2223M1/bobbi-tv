"""Offline library and confirmation races on private Kodi profiles."""
from types import SimpleNamespace

import pytest
import xbmc
import xbmcgui
import xbmcplugin
import xbmcvfs

from lib.clients.tmdb import frontend_metadata
from lib.db.pickle_db import PickleDatabase
from lib.utils import simkl_indicators
from lib.utils.general import history_helpers
from lib.utils.views import library


@pytest.fixture
def page(tmp_path, monkeypatch):
    state = SimpleNamespace(active='A', items=[], endings=[], actions=[], rendered=[])
    monkeypatch.setattr(xbmcvfs, 'translatePath', lambda _: str(tmp_path / state.active))
    state.a, state.b = (PickleDatabase(tmp_path / profile) for profile in ('A', 'B'))
    monkeypatch.setattr(xbmc, 'Monitor', lambda: SimpleNamespace(abortRequested=lambda: False))
    monkeypatch.setattr(xbmcplugin, 'addDirectoryItems', lambda handle, rows: state.items.extend(rows))
    monkeypatch.setattr(xbmcplugin, 'endOfDirectory',
                        lambda handle, succeeded, **kw: state.endings.append(succeeded))
    monkeypatch.setattr(library, 'get_addon_handle', lambda: 17)
    monkeypatch.setattr(library, 'translation', str)
    monkeypatch.setattr(library, 'notification', lambda *a: state.actions.append('notice'))
    monkeypatch.setattr(library, 'apply_section_view', lambda *a, **kw: state.actions.append('view'))
    monkeypatch.setattr(library, 'set_media_infoTag', lambda item, data, mode: state.rendered.append(data['id']))
    monkeypatch.setattr(library, 'build_url', lambda action, **kwargs: (action, kwargs))
    monkeypatch.setattr(simkl_indicators, 'apply_simkl_indicators', lambda rows: None)
    monkeypatch.setattr(frontend_metadata, 'flush', lambda: state.actions.append('flush'))
    from lib.clients.tmdb.utils import utils
    monkeypatch.setattr(utils, 'tmdb_get', lambda *a, **kw: pytest.fail('foreground title lookup'))
    monkeypatch.setattr(history_helpers, 'container_refresh', lambda: state.actions.append('refresh'))
    return state


def test_library_has_bounded_local_pages_and_keeps_unavailable_films(page):
    records = {str(i): dict(ids={'tmdb_id': i}, mode='movies') for i in range(1, 104)}
    records['TV'] = dict(ids={'tmdb_id': 201}, mode='tv')
    assert page.a.set_key('jt:lib', records)
    library.show_library_items('movies', {})
    assert page.rendered == list(range(103, 3, -1))
    assert page.items[0][0] == ('search', dict(query='103', mode='movies', ids={'tmdb_id': 103}))
    assert page.items[-1][0] == ('library_movies', dict(page=2))
    assert page.items[-1][1].getLabel() == '90515'
    library.show_library_items('movies', {'page': '2'})
    assert page.rendered == list(range(103, 0, -1))
    assert page.endings == [True, True] and page.actions == ['view', 'flush'] * 2


@pytest.mark.parametrize('event', ['switch', 'new', 'cancel'])
@pytest.mark.parametrize('key', ['jt:lib', 'jt:lth'])
def test_confirmation_preserves_replacements_and_other_profiles(page, monkeypatch, event, key):
    first = {'one': dict(ids={'tmdb_id': 1}, mode='movies'), 'two': dict(ids={'tmdb_id': 2}, mode='movies')}
    replacement = dict(ids={'tmdb_id': 3}, mode='movies')
    for db in (page.a, page.b):
        assert db.set_key(key, first)

    def approve(*args):
        if event == 'switch':
            page.active = 'B'
        if event == 'new':
            page.a.set_item(key, 'one', replacement)
        return event != 'cancel'

    monkeypatch.setattr(xbmcgui, 'Dialog', lambda: SimpleNamespace(yesno=approve))
    if key == 'jt:lib':
        library.show_library_items('movies', {'clear': True})
        assert page.endings == [event != 'switch']
    else:
        assert history_helpers.clear_history_by_type('lth') == (event == 'new')
    assert page.b.get_key(key) == first
    assert page.a.get_key(key) == ({'one': replacement} if event == 'new' else first)
    if event == 'switch':
        assert not page.actions and not page.items
