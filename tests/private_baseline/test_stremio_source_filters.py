"""Configured plugin filters use full names and stable instance identity."""
import json

import pytest

from test_ce2015_list_binding import QueuedControl
from bobbi_core.source_list_session import SourceListSession

from bobbi_platform.paths import ProfileBinding
from lib.cinema.source_filters import Preferences, choice
from lib.domain.torrent import TorrentStream
from lib.gui.source_select import _addon_filter_options, _source_addon_key
from lib.utils.general.source_platform import source_libraries
from test_source_incremental_ui import window


def stream(key, name, quality, title='First Movie'):
    return TorrentStream(type='Direct', indexer='Birch', addonKey=key,
        addonName=name, addonInstanceLabel=name + ' (example.invalid, custom)',
        guid=title + name + quality, title=title + '.2026.' + quality + '.WEB-DL.x264.mkv',
        quality=quality, size=1234, url='https://example.invalid/' + quality)


def ready(window, tmp_path):
    window._filters = {}
    window._preferences = Preferences(ProfileBinding(lambda addon:tmp_path/addon), lambda:())
    window.setFocusId = lambda *a:None
    window.set_default_focus = lambda *a, **k:None


def test_same_first_word_plugins_have_full_separate_choices_without_claimed_libraries(window, tmp_path):
    ready(window, tmp_path)
    private = stream('org.birch.private|endpoint-one', 'Birch Private Collection', '1080p')
    public = stream('org.birch.public|endpoint-two', 'Birch Public Collection', '720p')
    ordinary = TorrentStream(type='Torrent', indexer='Birch', guid='ordinary', title='BT', size=1)
    window.sources = [private, public, ordinary]
    options = window._library_options()
    assert ('addon', _source_addon_key(private), private.addonInstanceLabel) in options
    assert ('addon', _source_addon_key(public), public.addonInstanceLabel) in options
    assert _source_addon_key(private) != _source_addon_key(public)
    assert ('indexer', 'Birch', 'Birch') in options  # Existing generic site semantics.
    assert window._apply_source_filter('indexer', 'Birch') == window.sources
    assert window._facet_counts('source')[1]['indexer', 'Birch'] == 3
    assert not any(kind == 'library' for kind, _, _ in options)
    assert all(not source_libraries(row) for row in window.sources)
    window._change_filter('addon', _source_addon_key(private), private.addonInstanceLabel)
    assert window.list_sources == [private]
    assert window._facet_counts('source')[1]['addon', _source_addon_key(public)] == 1


def test_plugin_filter_survives_other_titles_and_keeps_quality_independent_and_order(window, tmp_path):
    ready(window, tmp_path)
    key, other = 'org.birch.private|endpoint-one', 'org.birch.public|endpoint-two'
    a1080 = stream(key, 'Birch Private Collection', '1080p')
    b1080 = stream(other, 'Birch Public Collection', '1080p')
    a720 = stream(key, 'Birch Private Collection', '720p')
    window.sources = [b1080, a1080, a720]
    stable = _source_addon_key(a1080)
    window._change_filter('addon', stable, a1080.addonInstanceLabel)
    assert window.list_sources == [a1080, a720]
    window._change_filter('quality_tab', '1080p', '1080p')
    assert window.list_sources == [a1080]
    saved = json.loads(window._preferences.path.read_text())
    assert saved['rules'][0] == ['addon', stable, a1080.addonInstanceLabel]
    assert key not in window._preferences.path.read_text()
    window._filters = window._preferences.read()
    next720 = stream(key, 'Birch Renamed Collection', '720p', 'Second Movie')
    next1080 = stream(key, 'Birch Renamed Collection', '1080p', 'Second Movie')
    outside = stream(other, 'Birch Public Collection', '1080p', 'Second Movie')
    window.sources = [outside, next1080, next720]
    assert window._filtered_rows(window.sources) == [next1080]
    assert window._filters['source'] == ('addon', stable, next1080.addonInstanceLabel)
    window._change_filter('quality_tab', '__all__')
    assert window.list_sources == [next1080, next720]
    assert 'quality' not in window._filters
    window._change_filter('clear_source')
    assert window.list_sources == window.sources


def test_identical_plugin_labels_are_disambiguated_without_changing_keys():
    first = stream('org.birch.one|one', 'Birch Collection', '1080p')
    second = stream('org.birch.two|two', 'Birch Collection', '720p')
    options = _addon_filter_options([first, second])
    assert len({label for _, _, label in options}) == 2
    assert all(label.startswith(first.addonInstanceLabel + ' · ') for _, _, label in options)
    assert options == _addon_filter_options([second, first])
    assert choice('addon', _source_addon_key(first), options[0][2])
    assert choice('addon', first.addonKey, first.addonName) is None


def test_aliases_change_only_the_full_display_name(monkeypatch):
    from lib.gui import source_select as ui
    first = stream('org.birch.private|one', 'Birch Private Collection', '1080p')
    stable = _source_addon_key(first)
    monkeypatch.setattr(ui.cache, 'get', lambda *a:{first.addonKey:'我的 Birch 私有来源'})
    assert _addon_filter_options([first]) == [('addon', stable, '我的 Birch 私有来源 (example.invalid, custom)')]
    assert first.indexer == 'Birch' and first.addonName == 'Birch Private Collection'
    # Disambiguation still produces a valid persisted rule for long valid names.
    name = 'Birch ' + 'Word ' * 22
    left, right = stream('one', name, '1080p'), stream('two', name, '720p')
    assert all(choice(*option) for option in _addon_filter_options([left, right]))


@pytest.mark.parametrize('kind,value', [('language','fr'), ('provider','LostGroup'),
    ('release_group','LostGroup'), ('quality','1080p'), ('chinese_subtitles',None),
    ('only_torrents',None), ('only_debrid',None)])
def test_release_one_saved_filter_from_empty_title_keeps_library(window, tmp_path, monkeypatch, kind, value):
    from types import SimpleNamespace
    from lib.gui import source_select as ui
    ready(window, tmp_path)
    sample = stream('org.licensed|one','Collection A','720p')
    window.sources = [sample]
    window.item_information = {'mode':'movies','title':'First Movie'}
    window._change_filter('addon', _source_addon_key(sample), sample.addonInstanceLabel)
    window._change_filter(kind, value)
    assert window.list_sources == []
    saved = window._preferences.read()
    type_menu = SimpleNamespace(selected_type=kind, doModal=lambda:None)
    monkeypatch.setattr(ui, 'FilterTypeWindow', lambda *a:type_menu)
    menus = []
    class Values:
        def __init__(self, *args, filter):
            menus.append(list(filter))
        def doModal(self):
            self.selected_position = None if cancel[0] else 0
            self.selected_filter = None if cancel[0] else menus[-1][0]
    monkeypatch.setattr(ui, 'FilterWindow', Values)
    cancel = [True]
    if kind in ('quality','language','provider','release_group'):
        window._handle_filter_action()
        assert window._preferences.read() == saved  # Back didn't remove anything.
        assert menus and menus[0][0] and menus[0][0] != value
        assert value in menus[0]  # Current value remains identifiable at zero hits.
        if 'group' in saved:
            assert type_menu.allow_release_groups or kind in type_menu.active_kinds
    cancel[0] = False
    window._handle_filter_action()
    assert window.list_sources == [sample]
    assert window._filters == window._preferences.read() == {'source':saved['source']}


@pytest.mark.parametrize('eager', [False, True])
@pytest.mark.parametrize('movie', [False, True])
def test_clear_source_restores_same_file_at_its_original_rank(window, tmp_path, eager, movie):
    ready(window, tmp_path)
    window.item_information = {'mode':'movies','title':'Sintel'} if movie else {}
    session = window.source_session = SourceListSession(window.item_information, lambda rows: rows)
    control = window.display_list = QueuedControl(eager)
    source_a = [stream('org.alpha|one','Collection A', q) for q in ('1080p','720p')]
    source_b = [stream('org.beta|two','Collection B', q) for q in ('4k','1080p')]
    # These are distinct releases. Two providers returning the identical
    # direct URL may deliberately share an identity in SourceListSession.
    for i, row in enumerate(source_a + source_b):
        row.url = f'https://example.invalid/release-{i}.mkv'
    window.sources = [source_b[0], source_a[0], source_b[1], source_a[1]]
    window.populate_sources_list()
    control.dispatch()
    assert len(control.gui_items) == 4
    control.selectItem(3)
    control.dispatch()
    key = session.key(source_a[1])
    window._change_filter('addon', _source_addon_key(source_a[0]), source_a[0].addonInstanceLabel)
    control.dispatch()
    assert window._source_cursor() == (key, 1)
    window._change_filter('clear_source')
    control.dispatch()
    assert window.list_sources == window.sources
    assert window._source_cursor() == (key, 3)
    window._change_filter('addon', _source_addon_key(source_b[0]), source_b[0].addonInstanceLabel)
    control.dispatch()
    assert window._source_cursor() == (session.key(source_b[0]), 0)
