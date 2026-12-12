"""Exercise the user-visible picker with real provider conversions and saved filters."""
from types import SimpleNamespace

import pytest

from bobbi_core.source_list_session import SourceListSession
from lib.api.stremio.addon_manager import Addon
from lib.clients.stremio.addon_client import StremioAddonClient
from lib.domain.torrent import TorrentStream
from lib.gui import custom_dialogs, source_select as ui
from test_source_incremental_ui import window, Control
from test_stremio_source_filters import ready


def streams():
    addon = Addon('https://fixture.invalid/manifest.json', 'stremio',
                  SimpleNamespace(name='Open Films', id='org.openfilms'))
    return StremioAddonClient(addon, cache_backend={}).parse_response({'streams': [
        dict(url='https://fixture.invalid/movie.mp4', title='Movie 1080p'),
        dict(url='magnet:?xt=urn:btih:'+'b'*40, title='Movie 720p'),
        dict(infoHash='c'*40, title='Movie 1080p'),
    ]})


def test_picker_follows_the_resolver_not_the_addon_or_raw_torrent_type(window, tmp_path):
    ready(window, tmp_path)
    http, magnet, cloud = streams()
    cloud.addedToDebrid, cloud.debridType = True, 'RealDebrid'
    window.source_session = session = SourceListSession({'mode':'movie'}, lambda rows: rows)
    window.sources = [http, magnet, cloud]
    expected = [session.key(row) for row in window.sources]
    total, counts = window._facet_counts('type')
    assert total == 3
    assert [counts['delivery', kind] for kind in ('direct','bt','debrid')] == [1,1,1]
    for kind, row in [('direct', http), ('bt', magnet), ('debrid', cloud)]:
        window._change_filter('delivery', kind)
        assert window.list_sources == [row]
        window._filters = window._preferences.read()
        assert window._filtered_rows(window.sources) == [row]
    assert window._apply_source_filter('only_torrents', None) == [magnet]
    assert window._apply_source_filter('only_debrid', None) == [cloud]
    assert [session.key(row) for row in window.sources] == expected


def test_plain_stream_url_is_not_a_service_cache_receipt(window):
    http, magnet, _ = streams()
    window.source_session = SourceListSession({'mode':'movie'}, lambda rows: rows)
    window.sources = [http, magnet]
    window.populate_sources_list()
    direct, bt = window.display_list.items
    assert direct.getProperty('type_plain') == '直连资源'
    assert 'Open Films' in direct.getProperty('source_site')
    assert bt.getProperty('type_plain') == 'BT种子'
    for card in (direct, bt):
        assert '缓存' not in card.getProperty('status_plain')
        assert '缓存' not in card.getProperty('recommendation_status')


def test_language_menu_and_cards_use_whole_labels_and_ignore_missing_values(window):
    english = TorrentStream(type='Direct', guid='1', title='Film', languages=['en'],
                            fullLanguages='English, Spanish')
    other = TorrentStream(type='Direct', guid='2', title='Film',
                          languages=None, fullLanguages=['French', 'English (US)', None])
    window.sources = [english, other]
    assert set(window._get_all_languages()) == {'English', 'Spanish', 'French', 'English (US)', 'en'}
    assert window._apply_source_filter('language', 'English') == [english]
    assert window._apply_source_filter('language', 'lish') == []
    assert window._apply_source_filter('language', 'english') == [english]
    window.populate_sources_list()
    assert window.display_list.items[0].getProperty('languages_plain') == 'English Spanish'


def test_filter_menu_has_one_group_and_one_route_action_and_returns_to_active_axis(window):
    from lib.gui.filter_type_window import FilterTypeWindow
    menu = FilterTypeWindow.__new__(FilterTypeWindow)
    control = Control()
    menu.getControl = lambda _:control
    menu.set_default_focus = lambda *a, **kw:None
    menu.setFocus = lambda *a:None
    menu.allow_release_groups = True
    menu.active_kinds = {'release_group', 'only_debrid'}
    menu.preferred_kind = 'delivery'
    menu.onInit()
    kinds = [row.getProperty('type') for row in control.items]
    assert len(set(kinds) & {'release_group','provider'}) == 1
    assert len(set(kinds) & {'only_torrents','only_debrid','delivery'}) == 1
    marked = [item.getProperty('type') for item in control.items if item.getProperty('filter_active')]
    assert 'delivery' in marked and len(marked) == 2
    assert control.getSelectedItem().getProperty('type') == 'delivery'


@pytest.mark.parametrize('kind,value,axis', [('release_group','LostGroup','provider'),
                                             ('only_debrid',None,'delivery')])
def test_back_and_clear_on_zero_hit_axis_leave_the_source_intact(window, tmp_path, monkeypatch,
                                                               kind, value, axis):
    ready(window, tmp_path)
    first = streams()[0]
    window.sources = [first]
    window._change_filter('addon', ui._source_addon_key(first), 'Open Films')
    window._change_filter(kind, value)
    before = window._preferences.read()
    assert not window.list_sources
    steps = iter((None, 0))
    def choose(menu):
        assert menu.preferred_kind == axis
        menu.selected_type = axis
    def pick(values):
        assert values.active_position > 0
        if value:
            assert values.filter[values.active_position] == value
        values.selected_position = next(steps)
    monkeypatch.setattr(ui.FilterTypeWindow, 'doModal', choose)
    monkeypatch.setattr(ui.FilterWindow, 'doModal', pick)
    window._handle_filter_action()
    assert window._preferences.read() == before
    window._handle_filter_action()
    assert window.list_sources == [first]
    assert window._preferences.read() == {'source': before['source']}


def test_back_reopens_category_then_selecting_exact_scan_narrows_a_broad_tab(window, tmp_path, monkeypatch):
    from test_source_incremental_ui import source
    ready(window, tmp_path)
    interlaced, progressive = source('A', '1080i'), source('B', '1080p')
    window.sources = [interlaced, progressive, source('C', '720p')]
    window._change_filter('quality_tab', '1080p')
    assert len(window.list_sources) == 2
    assert window._filter_summary == '清晰度：1080'
    window.quality.selectItem(window._quality_keys.index('720p'))
    window.populate_qualities_header()
    assert window.quality.getSelectedItem().getProperty('quality') == '720p'
    visits = []
    def choose(menu):
        visits.append(menu.preferred_kind)
        menu.selected_type = 'language' if len(visits) == 1 else 'quality'
    interlaced.fullLanguages = ['French']
    def pick(values):
        if len(visits) == 1:
            values.onAction(SimpleNamespace(getId=lambda:92))
            assert window._preferences.read()['quality'][0] == 'quality_tab'
        else:
            assert values.filter[values.active_position] not in ('1080i', '1080p')
            values.selected_position = values.filter.index('1080i')
    monkeypatch.setattr(ui.FilterTypeWindow, 'doModal', choose)
    monkeypatch.setattr(ui.FilterWindow, 'doModal', pick)
    window._handle_filter_action()
    assert visits == ['quality','language']
    assert window.list_sources == [interlaced]
    assert window._preferences.read()['quality'][:2] == ('quality','1080i')
    assert window._filter_summary == '清晰度：1080i'
    assert window.quality.getSelectedItem().getProperty('quality') == '1080p'
    window._change_filter('clear_axis', 'quality')
    assert window.quality.getSelectedItem().getProperty('quality') == '__all__'


def test_native_owner_disappears_during_open_falls_back_once_without_losing_results(monkeypatch):
    from lib import native_support, portable
    monkeypatch.setattr(native_support, 'return_anchor_available', lambda:True)
    monkeypatch.setattr(native_support, 'available', lambda:False)
    monkeypatch.setattr(custom_dialogs, '_clear_modal_dialogs_for_window', lambda:True)
    calls = []
    monkeypatch.setattr(ui.BaseWindow, 'doModal', lambda self: True)
    def manual(window, show):
        calls.append((type(window), window.source_session, window.source_pump))
        return show()
    monkeypatch.setattr(portable, 'manual_modal', manual)
    session, pump = object(), object()
    assert custom_dialogs.source_select({'title':'Film'}, 'source_select.xml', [], session, pump)
    assert calls == [(ui.SourceSelect, session, pump)]
