"""Real source-card renderer: provider updates retain native items and focus."""
from types import SimpleNamespace

import pytest
from lib.gui import source_select as ui
from lib.domain.torrent import TorrentStream


class Item:
    def __init__(self, label='', *, offscreen=False):
        self.offscreen = offscreen
        self.label, self.props, self.writes = label, {}, 0
        self.reads, self.batches = 0, []
    def getLabel(self): return self.label
    def setLabel(self, label): self.label = label; self.writes += 1
    def getProperty(self, key):
        self.reads += 1
        return self.props.get(key, '')
    def setProperty(self, key, value): self.props[key] = value; self.writes += 1
    def setProperties(self, values):
        self.batches.append(dict(values))
        for key, value in values.items(): self.setProperty(key, value)


class Control:
    def __init__(self):
        self.items, self.selected, self.resets, self.selects = [], 0, 0, 0
    def reset(self): self.items.clear(); self.resets += 1; self.selected = 0
    def addItems(self, items): self.items.extend(items)
    def addItem(self, item): self.items.append(item)
    def removeItem(self, position): self.items.pop(position)
    def getSelectedItem(self): return self.items[self.selected] if self.selected < len(self.items) else None
    def getSelectedPosition(self): return self.selected
    def selectItem(self, position): self.selected = position; self.selects += 1


def source(key, quality='1080p'):
    return TorrentStream(type='Torrent', guid=key, title='Example S01E01 '+quality+' x264',
                         size=1024, quality=quality, indexer='Nyaa')


@pytest.fixture
def window(monkeypatch):
    monkeypatch.setattr(ui.xbmcgui, 'ListItem', Item)
    monkeypatch.setattr(ui, 'get_random_color', lambda value, **kw: value)
    monkeypatch.setattr(ui.cache, 'get', lambda *a: {})
    window = ui.SourceSelect.__new__(ui.SourceSelect)
    window.display_list, window.quality = Control(), Control()
    window.source_session = SimpleNamespace(key=lambda source: source.guid, limit=100)
    window.filter_applied, window.filtered_sources = False, None
    window.item_information = {}
    window.setProperty = lambda *a: None
    window.getControl = lambda _: window.quality
    return window


def test_new_ranked_source_appends_without_reset_and_compensates_native_bind(window):
    a, b, c = [source(k) for k in 'abc']
    window.sources = [a, b]
    window.populate_sources_list()
    old = list(window.display_list.items)
    assert all(item.offscreen is False for item in old)
    window.display_list.selected = 1
    window.handle_action(4, 1000)
    writes = [item.writes for item in old]
    window.sources = [c, a, b]  # The provider ranks the new result first.
    window.populate_sources_list(incremental=True)
    assert window.display_list.resets == 1
    assert window.display_list.items[:2] == old
    assert [s.guid for s in window.list_sources] == ['a', 'b', 'c']
    assert window.display_list.getSelectedItem() is old[1]
    assert window.display_list.selects == 1
    assert [item.writes for item in old] == writes
    # Completion-only publication is a true no-op on native card fields.
    window.populate_sources_list(incremental=True)
    assert window.display_list.resets == 1 and window.display_list.selects == 1
    assert [item.writes for item in old] == writes


@pytest.mark.parametrize('case', [
    'idle', 'auto-fallback', 'auto-claimed', 'restore', 'position', 'saved-filter',
    'filter-click', 'direction', 'touch', 'pending-ok', 'moved', 'popup', 'blocked',
    'closed', 'superseded', 'revoked', 'confirmed', 'no-dialog', 'unavailable',
])
def test_first_async_batch_only_focuses_the_untouched_empty_picker(window, monkeypatch, case):
    from bobbi_core.source_list_session import SourceListSession
    from types import SimpleNamespace
    session = window.source_session = SourceListSession({}, list)
    session.publish(session.epoch, 'fixture', state='RUNNING')
    calls, selected = [], []
    state = SimpleNamespace(step=0, dialog=-1 if case == 'no-dialog' else 13001,
                            current=True, profile=True, focus=0)
    window.source_pump = SimpleNamespace(window_current=lambda: state.current,
                                         scope_current=lambda: state.profile)
    window._source_interacted = window._selection_locked = False
    window._auto_select_pending = case == 'auto-fallback'
    window.action_exitkeys_id = {10, 92}
    window.last_error = ''
    window._restore_key = 'previous' if case == 'restore' else None
    window._restore_position = 0 if case == 'position' else None
    window.filter_applied = case == 'saved-filter'
    window.sources = window.list_sources = []
    window.getControlList = lambda _: window.display_list
    window.getFocusId = lambda: state.focus
    window.setFocusId = lambda n: setattr(state, 'focus', n)
    window.setFocus = lambda ctl: calls.append((ctl, state.step)) or window.setFocusId(1000)
    window._resolve_item = lambda *a, **kw: selected.append(True)
    window._handle_filter_action = lambda: None
    window.show = window.onInit
    monkeypatch.setattr(ui.xbmcgui, 'getCurrentWindowDialogId', lambda: state.dialog)
    monkeypatch.setattr(ui, 'get_setting', lambda *a: '0')

    def refresh(**unused):
        if state.step == 0:
            return
        window.sources = window.list_sources = [source('first')]
        if case == 'unavailable':
            window.list_sources[0].shareFailure = 'share_revoked'
        if state.step == 2:
            session.publish(session.epoch, 'fixture', state='COMPLETE')
            state.dialog, state.profile = 13001, True
            return
        if case == 'direction':
            window.onAction(SimpleNamespace(getId=lambda: 1))
        elif case == 'touch':
            window.onAction(SimpleNamespace(getId=lambda: 100))
        elif case == 'pending-ok':
            window.onAction(SimpleNamespace(getId=lambda: 7))
        elif case == 'filter-click':
            window.onClick(1400)
        elif case == 'moved':
            state.focus = 1400
        elif case == 'popup':
            state.dialog = 10100
        elif case == 'blocked':
            window._source_modal = True
        elif case == 'closed':
            window.close()
        elif case == 'superseded':
            state.current = False
        elif case == 'revoked':
            state.profile = False
        elif case == 'confirmed':
            session.confirmed = 'chosen'
        elif case == 'auto-claimed':
            window._selection_locked = True

    def wait(seconds):
        state.step += 1
        if state.step == 2:
            window.setFocusId(1300)  # Later publication must not pull focus back.
        if state.step > 2:
            window.close()
        return False

    window._refresh_progressive_sources = refresh
    monkeypatch.setattr(ui.xbmc, 'Monitor', lambda: SimpleNamespace(
        abortRequested=lambda: False, waitForAbort=wait))
    window._run_progressive_window()
    expected = {'idle': 1, 'auto-fallback': 2}.get(case)
    assert calls == ([(window.display_list, expected)] if expected else [])
    assert not selected


def test_native_click_in_the_same_callback_batch_as_back_is_dropped(window):
    from threading import Event
    window.action_exitkeys_id, window.previous_window = {10, 92}, None
    window._source_closed = Event()
    clicked = []
    window._handle_source_action = lambda action, control: clicked.append((action, control))
    window.onClick(1400)
    window.onAction(SimpleNamespace(getId=lambda: 92))
    window.onClick(1000)
    assert clicked == [(7, 1400)]


@pytest.mark.parametrize('template', ['source_select.xml', 'source_select_direct.xml'])
def test_ordinary_rows_show_one_copy_of_each_fact_and_no_pending_badge(window, template):
    window._card_fields = ui._source_card_fields(template, 'skin.bobbi.cinema')
    window.item_information = {'mode': 'movies', 'title': '示例电影'}
    window.sources = [
        TorrentStream(guid='a', type='Torrent', title='Sample.1.1080i.mkv', indexer='Fixture', size=5*2**30),
        TorrentStream(guid='b', type='Direct', title='Sample.3.1080p.mkv', indexer='Fixture'),
        TorrentStream(guid='c', type='Torrent', indexer='Jackett',
                      title='Sample.4K.DV.HDR10.BluRay.REMUX.Atmos.REPACK.[简中外挂].mkv'),
    ]
    window._recommended_key = 'a'
    window.populate_sources_list()
    a, b, c = window.display_list.items
    for card in (a, b, c):
        assert not any(card.getProperty(k) for k in
                       ('recommendation_status', 'status_plain', 'recommendation_reason', 'version_hint'))
    assert [a.getProperty(k) for k in ('type_plain', 'source_site', 'quality_plain')] == ['BT种子', 'Fixture', '1080i']
    assert [b.getProperty(k) for k in ('type_plain', 'source_site')] == ['直连资源', 'Fixture']
    assert not c.getProperty('source_site') and c.getProperty('chinese_subtitles') == '外挂中文'
    facts = c.getProperty('badges_plain')
    for word in ('蓝光 REMUX', '文件名标注：杜比视界 + HDR10', 'Atmos', 'REPACK'):
        assert facts.count(word) == 1


@pytest.mark.parametrize('catalog', [False, True])
def test_chinese_subtitle_tags_filter_and_count_agree_on_size_and_language(window, catalog):
    from lib.clients.catalog_providers import provider_for
    from lib.clients.qqdocs_provider import SITE
    from lib.utils.general.cinema_source_rank import chinese_subtitle_preference

    cases = [('8 GB', ''), ('2.5 GB [CHT]', '繁中'), ('8GB', ''),
             ('简繁字幕', '简繁'), ('繁簡字幕', '简繁'), ('无简繁字幕', ''), ('双语字幕', '')]
    if not catalog:
        cases.extend([('[GB]', '简中'), ('[GBK]', '简中'), ('[GB_BIG5]', '简繁')])
    window.sources = [
        TorrentStream(guid=('qqdocs:' if catalog else 'direct:') + f'{i:064x}',
                      indexer=SITE if catalog else 'Fixture', type='Direct',
                      title=f'Film.1080p.{tag}.mkv')
        for i, (tag, _) in enumerate(cases)]
    assert bool(provider_for(window.sources[0])) == catalog
    props = {}
    window.setProperty = props.__setitem__
    window.populate_sources_list()
    assert [card.getProperty('chinese_subtitles') for card in window.display_list.items] == [
        label for _, label in cases]
    expected = [row for row, (_, label) in zip(window.sources, cases) if label]
    assert props['chinese_subtitle_count'] == str(len(expected))
    assert ui.source_facets.select(window.sources, 'chinese_subtitles', None, {}) == expected
    assert chinese_subtitle_preference(window.sources[3])[0] == 0


def test_same_native_card_clears_resolved_failures_and_distinguishes_service_receipts(window):
    row = TorrentStream(guid='a', type='Direct', indexer='Fixture', title='Film.2026.1080p.mkv')
    window.sources, window._recommended_key = [row], 'a'
    window.item_information = {'mode': 'movies', 'title': 'Film'}
    window.populate_sources_list()
    card, = window.display_list.items
    assert card.getProperty('recommendation_status') == '推荐'
    for failure, label in [('share_revoked', '分享已失效'), ('identity_changed', '文件已变化'), ('', '推荐')]:
        row.shareFailure = failure
        window.populate_sources_list(incremental=True)
        assert window.display_list.items == [card] and card.getProperty('recommendation_status') == label
        assert not card.getProperty('recommendation_reason')
    row.type, row.debridType, row.addedToDebrid = 'Debrid', 'RD', True
    for cached, label in [(False, '已提交'), (True, '已缓存')]:
        row.isCached = cached
        window.populate_sources_list(incremental=True)
        assert card.getProperty('recommendation_status') == card.getProperty('status_plain') == label


def test_cloud_replacement_preserves_the_focused_native_row_and_slot(window):
    bt, keep, cloud = [source(k) for k in ('bt', 'keep', 'cloud')]
    window.sources = [bt, keep]
    window.populate_sources_list()
    survivor = window.display_list.items[1]
    window.display_list.selected = 1
    window.handle_action(4, 1000)
    window.sources = [cloud, keep]
    window.populate_sources_list(incremental=True)
    # The control cannot insert at index 0. Bind once after formatting both cards.
    assert window.display_list.resets == 2
    assert window.display_list.items[1] is survivor
    assert window.display_list.getSelectedItem() is survivor
    assert [s.guid for s in window.list_sources] == ['cloud', 'keep']


def test_explicit_filter_can_rebuild_and_next_publication_is_incremental(window):
    window.sources = [source('a'), source('b', '2160p')]
    window.populate_sources_list()
    window.filter_applied, window.filtered_sources = True, window.sources[1:]
    window.populate_sources_list()
    item = window.display_list.items[0]
    window.populate_sources_list(incremental=True)
    assert window.display_list.resets == 2
    assert window.display_list.items == [item]
    assert [s.guid for s in window.list_sources] == ['b']


def test_filter_and_clear_preserve_target_and_refresh_recommendation(window):
    a, b, c = [source(k) for k in 'abc']
    for item in (a, b, c):
        item.size, item.seeders = 2**30, 5
    window.item_information = {'mode': 'movie'}
    window.sources = [a, b, c]
    window._recommended_key = 'a'
    window.populate_sources_list()
    retained, target = window.display_list.items[1:]
    initial_status = retained.getProperty('recommendation_status')
    window.display_list.selected = 2

    window.filter_applied, window.filtered_sources = True, [b, c]
    window.populate_sources_list(incremental=True, filter_change=True)
    assert window.display_list.items == [retained, target]
    assert window.display_list.getSelectedItem() is target
    assert window.display_list.getSelectedPosition() == 1
    assert initial_status == ''
    assert retained.getProperty('recommendation_status') == '推荐'
    assert not retained.getProperty('recommendation_reason')

    window.filter_applied, window.filtered_sources = False, None
    window.populate_sources_list(incremental=True, filter_change=True)
    assert window.display_list.items[1:] == [retained, target]
    assert window.display_list.getSelectedItem() is target
    assert window.display_list.getSelectedPosition() == 2
    assert retained.getProperty('recommendation_status') == initial_status
    assert retained.getProperty('recommendation_reason') == ''


def test_filter_refreshes_stremio_rows_after_alias_or_title_context_changes(window, monkeypatch):
    aliases = {'site': 'Old name'}
    monkeypatch.setattr(ui.cache, 'get', lambda *args: aliases)
    window.sources = [TorrentStream(type='Direct', guid=k, title='Example 4K.mkv',
        indexer='Stremio', addonKey='site') for k in 'abc']
    window.item_information = {'mode': 'movie', 'title': 'Example'}
    window.populate_sources_list()
    row = window.display_list.items[1]
    assert row.getProperty('source_site') == 'Old name'
    assert row.getProperty('quality_plain') == '4K'

    window.filter_applied, window.filtered_sources = True, window.sources[1:]
    aliases['site'] = 'New name'
    window.populate_sources_list(incremental=True, filter_change=True)
    assert window.display_list.items[0] is row
    assert row.getProperty('source_site') == 'New name'

    window.item_information['title'] = 'Example 4K'
    window.populate_sources_list(incremental=True, filter_change=True)
    assert row.getProperty('quality_plain') != '4K'


def test_rendered_animation_card_uses_same_filename_claim_as_the_filter(window):
    window.item_information = {'mode':'movies','title':'Big Buck Bunny','genre_ids':[16]}
    window.sources = [TorrentStream(guid='one', type='Torrent', title='BigBuckBunny4k60fps.mkv')]
    window.populate_sources_list()
    assert window.display_list.items[0].getProperty('quality_plain') == '4K'
    assert window._apply_source_filter('quality_tab','4k') == window.sources


def test_http_addon_omits_unknown_size_and_keeps_explicit_byte_count(window):
    from lib.api.stremio.addon_manager import Addon
    from lib.clients.stremio.addon_client import StremioAddonClient
    from bobbi_core.source_list_session import SourceListSession

    addon = Addon('https://fixture.invalid/manifest.json', 'stremio',
                  SimpleNamespace(name='Open Films', id='org.openfilms'))
    rows = StremioAddonClient(addon, cache_backend={}).parse_response({'streams': [
        dict(url='https://fixture.invalid/one.mp4', title='Example 1080p'),
        dict(url='https://fixture.invalid/two.mp4', title='Example 720p',
             behaviorHints={'videoSize': 1024}),
    ]})
    assert len(rows) == 2 and [row.size for row in rows] == [0, 1024]
    window.source_session = SourceListSession({'mode': 'movie'}, lambda entries: entries)
    window.sources = rows
    keys = [window.source_session.key(row) for row in rows]
    window.populate_sources_list()
    cards = window.display_list.items
    assert [card.getProperty('size') for card in cards] == ['', '1 KB']
    assert all('Open Films' in card.getProperty('source_site') for card in cards)
    assert [card.getProperty('source_key') for card in cards] == keys
    assert [row.type for row in rows] == ['Stremio', 'Stremio']


def test_generic_stremio_duplicate_uses_one_label_but_named_filter_survives(window, monkeypatch):
    aliases = {}
    monkeypatch.setattr(ui.cache, 'get', lambda *args: aliases)
    row = TorrentStream(type='Direct', indexer='Stremio', addonKey='embedded', guid='item',
                        title='Example 1080p', url='https://fixture.invalid/one.mp4')
    window.sources = [row]
    window.populate_sources_list()
    card = window.display_list.items[0]
    assert card.getProperty('type_plain') == 'Stremio'
    assert card.getProperty('source_site') == ''
    assert card.getProperty('source_key') == 'item'
    assert window._apply_source_filter('addon', ui._source_addon_key(row)) == [row]

    aliases['embedded'] = '我的公开电影'
    window.populate_sources_list(incremental=True, filter_change=True)
    assert window.display_list.items == [card]
    assert card.getProperty('source_site') == '我的公开电影'
    assert card.getProperty('type_plain') == 'Stremio'
    assert card.getProperty('source_key') == 'item'
    assert (row.type, row.indexer, row.addonKey) == ('Direct', 'Stremio', 'embedded')


@pytest.mark.parametrize('indexer,name,instance,alias,expected', [
    ('Stremio', 'Open Films', '', '', 'Open Films'),
    ('', 'Open Films', '', '', 'Open Films'),
    ('Stremio', 'https://secret.invalid/path', '', '', ''),
    ('Stremio', 'Open Films', 'Open Films (local, custom)', '', 'Open Films (local, custom)'),
    ('Stremio', 'Open Films', 'Open Films (local, custom)', '我的片库', '我的片库 (local, custom)'),
    ('Stremio', 'Open Films', '', 'Stremio', 'Stremio'),
    ('Specific', 'Open Films', '', '', 'Specific'),
])
def test_card_uses_safe_manifest_name_only_for_an_unnamed_generic_site(
        window, monkeypatch, indexer, name, instance, alias, expected):
    monkeypatch.setattr(ui.cache, 'get', lambda *args: {'key': alias})
    row = TorrentStream(type='Direct', indexer=indexer, addonKey='key', guid='stable',
                        addonName=name, addonInstanceLabel=instance, title='Example')
    window.sources = [row]
    window.populate_sources_list()
    card = window.display_list.items[0]
    assert card.getProperty('source_site') == expected
    assert card.getProperty('source_key') == 'stable'
    key = ui._source_addon_key(row)
    assert ui._addon_filter_options([row]) == [('addon', key, expected or indexer or '来源插件')]
    assert window._apply_source_filter('addon', key) == [row]


def test_quality_count_changes_in_place_without_resetting_tab_focus(window):
    window.sources = [source('a')]
    window.populate_qualities_header()
    old = list(window.quality.items)
    assert all(item.offscreen is False for item in old)
    window.quality.selected = 1
    window.sources.append(source('b', '2160p'))
    window.populate_qualities_header()
    assert window.quality.items[:2] == old
    assert old[0].getLabel() == '全部 (2)'
    assert window.quality.resets == 0 and window.quality.selects == 2
    assert window.quality.getSelectedItem() is old[1]


def test_card_properties_published_once_without_native_field_reads(window):
    window.sources = [source('a')]
    window.populate_sources_list()
    item = window.display_list.items[0]
    assert len(item.batches) == 1
    assert item.reads == 0
    assert item.props['source_key'] == 'a'
    assert item.props['quality_plain'] == '1080p'
    writes = item.writes
    window.populate_sources_list(incremental=True)
    assert len(item.batches) == 1 and item.writes == writes
    assert item.reads == 1  # The selected key, never every card field.
    previous = dict(item.props)
    window.sources[0].seeders = 7
    window.populate_sources_list(incremental=True)
    assert item.batches[-1]['seeders'] == '7'
    assert item.batches[-1] == {key: value for key, value in item.props.items()
                                if previous.get(key, '') != value}
    assert window.display_list.items[0] is item


def test_card_projection_only_commits_after_native_write_succeeds():
    class FailingItem(Item):
        def setProperties(self, values):
            super().setProperties(values)
            raise RuntimeError('native failure')
    prior = {'optional': 'old', 'status': 'old'}
    item = FailingItem()
    update = ui._CardUpdate(item, prior)
    update.setProperty('status', 'new')
    with pytest.raises(RuntimeError):
        update.flush()
    assert prior == {'optional': 'old', 'status': 'old'}
    item = Item()
    update = ui._CardUpdate(item, prior)
    update.setProperty('status', 'new')
    update.flush()
    assert item.batches == [{'optional': '', 'status': 'new'}]
    assert prior == {'status': 'new'}


def test_withdrawn_then_returning_card_gets_all_properties(window):
    a, b = source('a'), source('b')
    window.sources = [a, b]
    window.populate_sources_list()
    previous = window.display_list.items[1]
    window.sources = [a]
    window.populate_sources_list(incremental=True)
    window.sources = [a, b]
    window.populate_sources_list(incremental=True)
    returned = window.display_list.items[1]
    assert returned is not previous
    assert returned.props == previous.props and returned.props['source_key'] == 'b'


@pytest.mark.parametrize('repeat', [False, True])
def test_append_only_ranks_one_new_row_but_rechecks_changed_context_and_share(monkeypatch, repeat):
    from bobbi_core.source_list_session import SourceListSession
    from lib.utils.general import cinema_source_rank as rank
    context = dict(mode='movies', query='Example')
    scores, calls = {}, []
    original = rank.source_preference
    def preference(row, *args, **kwargs):
        calls.append(row.guid)
        return original(row, *args, **kwargs)
    monkeypatch.setattr(rank, 'source_preference', preference)
    session = SourceListSession(context,
        lambda rows: rank.rank_sources(rows, context, scores=scores), score_cache=scores)
    def direct(name):
        return TorrentStream(type='Direct', title='Example.2024.1080p.' + name, guid=name,
                             url='https://example.invalid/' + name, size=2**30)
    a, b = direct('A'), direct('B')
    session.publish(session.epoch, 'one', [a])
    first = dict(session.snapshot(full=True)['entries'])
    session.publish(session.epoch, 'two', [a, b] if repeat else [b])
    second = dict(session.snapshot(full=True, previous=first)['entries'])
    assert calls == ['A', 'B']
    key = session.key(a)
    assert second[key] is first[key]
    # Keep the UI isolated even when a caller edited a nested collection or
    # a field excluded from dataclass comparisons.
    second[key].streamSubtitles.append({'lang': 'zh'})
    second[session.key(b)].debridListState = 'pending'
    third = dict(session.snapshot(full=True, previous=second)['entries'])
    assert not third[key].streamSubtitles and not third[session.key(b)].debridListState
    assert third[key] is not session.entries[key]
    assert not session.inspect(session.epoch, key).streamSubtitles
    calls.clear()
    context['year'] = 2025
    session.set_metadata({'year': 2025})
    session.snapshot(full=True)
    assert calls == ['A', 'B']
    calls.clear()
    a.shareFailure = 'share_revoked'
    session.publish(session.epoch, 'three', [a])
    result = session.snapshot(full=True, previous=third)
    assert calls == ['A', 'B']
    assert result['recommended_key'] == session.key(b)
    assert dict(result['entries'])[key].shareFailure == 'share_revoked'
    assert not third[key].shareFailure


def test_jackett_unchanged_card_reuse_preserves_selection_and_refreshes_live_changes(window, monkeypatch):
    from bobbi_core.source_list_session import SourceListSession
    calls = []
    original = ui.source_presenter.format_source_card

    def render(row, **options):
        calls.append(row.guid)
        return original(row, **options)

    def release(i):
        return TorrentStream(type='Torrent', indexer='Jackett', guid=str(i), seeders=i, size=2**30,
            title='Example.2024.1080p.WEB-DL.mkv', infoHash=f'{i:040x}',
            sourceStations={'a': 'First'})

    monkeypatch.setattr(ui.source_presenter, 'format_source_card', render)
    context = dict(mode='movies', title='Example')
    window.item_information = context
    window._card_fields = ui._source_card_fields('source_select.xml', 'skin.bobbi.cinema')
    session = window.source_session = SourceListSession(context,
        lambda rows: sorted(rows, key=lambda row: -row.seeders))

    def update(rows):
        calls.clear()
        assert session.publish(session.epoch, 'live', rows, state='RUNNING')
        previous = getattr(window, '_display_rows', None)
        view = session.snapshot(full=True, pin_focus=False, previous=previous)
        window._display_rows = dict(view['entries'])
        window.sources = list(window._display_rows.values())
        window._recommended_key = view['recommended_key']
        window.populate_sources_list(incremental=bool(previous))

    a, b, c = map(release, (1, 2, 3))
    update([a, b])
    former, selected = window.display_list.items
    assert former.getProperty('recommendation_status') == '推荐'
    window.display_list.selected = 1
    update([b, c])
    assert calls == ['3', '2']
    assert window.display_list.getSelectedItem() is selected
    assert not former.getProperty('recommendation_status')
    assert window.display_list.items[0].getProperty('recommendation_status') == '推荐'
    # Same swarm and title, new station membership. Keep its native card and
    # selection, but replace the previously formatted site list.
    a.sourceStations = {'b': 'Second'}
    update([a])
    assert calls == ['3', '1']
    assert selected.getProperty('source_site') == 'First、Second'
    window.filter_applied, window.filtered_sources = True, [window.sources[-1]]
    window.populate_sources_list(incremental=True, filter_change=True)
    assert window.display_list.items == [selected]
    assert selected.getProperty('recommendation_status') == '推荐'
    window.filter_applied, window.filtered_sources = False, None
    window.populate_sources_list(incremental=True, filter_change=True)
    assert window.display_list.getSelectedItem() is selected
    assert not selected.getProperty('recommendation_status')
    a.shareFailure = 'identity_changed'
    update([a])
    assert selected.getProperty('status_plain') == '文件已变化'
    window.display_list.selectItem(1)
    key, position = window._source_cursor()
    assert position == 1 and session.capture(session.epoch, key).guid == '2'
    assert not session.publish(session.epoch, 'late', [release(4)])


def test_quality_counts_reuse_unbound_labels_only_until_title_context_changes(window, monkeypatch):
    calls = []
    original = ui.source_presenter.source_quality
    def measure(row, context):
        calls.append(row.guid)
        return original(row, context)
    monkeypatch.setattr(ui.source_presenter, 'source_quality', measure)
    window.item_information = dict(mode='movies', catalog_aliases=['Film'])
    a, b = source('a'), source('b', '2160p')
    b.preparedMediaProfile = {'untrusted': True}
    window.sources = [a, b]
    window.populate_qualities_header()
    assert calls == ['a', 'b']
    calls.clear()
    window.sources.append(source('c', '720p'))
    window.populate_qualities_header()
    assert calls == ['b', 'c']
    calls.clear()
    window.item_information['catalog_aliases'].append('Example')
    window.populate_qualities_header()
    assert calls == ['a', 'b', 'c']
