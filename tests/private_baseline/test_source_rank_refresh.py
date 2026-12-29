"""Rank the live pool and drive Kodi's queued native list with the real picker."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from bobbi_core.source_list_session import SourceListSession
from lib.domain.torrent import TorrentStream
from lib.gui import source_select as ui
from lib.utils.general.cinema_source_rank import rank_sources, source_preference
from test_ce2015_list_binding import QueuedControl
from test_source_incremental_ui import window


ANIME = dict(mode='tv', genre_ids=[16], tv_data=dict(season=1, episode=2))
OK = SimpleNamespace(getId=lambda: 7)


def release(name, seeds=5, tags='S01E02.1080p.WEB-DL.x264', **extra):
    return TorrentStream(type='Torrent', guid=name, title='Example.' + tags,
                         seeders=seeds, size=2**30, **extra)


@pytest.mark.parametrize('count', [0, None, -8, True, 'unknown', float('inf')])
def test_unreported_seed_count_remains_a_choice_without_a_live_claim(count):
    unreported = release('unknown', count, 'S01E02.2160p.BluRay.[VCB-Studio]')
    live = release('live', 1)
    assert rank_sources([unreported, live], ANIME) == [live, unreported]
    assert source_preference(unreported, ANIME)['caution']


def test_active_swarm_beats_small_encode_differences_but_preserves_preferences():
    scarce = release('a', 2, 'S01E02.1080p.BluRay.HEVC.Main10')
    regular = release('b', 3)
    active = release('c', 10, 'S01E02.1080p.WEBRip')
    quality = release('d', 4, 'S01E02.2160p.WEB-DL')
    translated = release('e', 4, 'S01E02.1080p.[简中外挂]')
    preferred = release('f', 5, 'S01E02.1080p.[VCB-Studio]')
    rows = [scarce, regular, active, translated, quality, preferred]
    assert rank_sources(rows, ANIME) == rows[::-1]
    # Within one activity tier, a difference of one peer cannot buy priority.
    assert rank_sources([replace(regular, seeders=4), replace(scarce, seeders=3)], ANIME)[0].guid == 'a'


@pytest.mark.parametrize('context', [dict(mode='movies'), dict(mode='tv'), ANIME])
@pytest.mark.parametrize('spec', ['2160p.BluRay.REMUX.DV', '1080p.BluRay.REMUX.HDR10'])
def test_three_seed_boundary_precedes_resolution_and_origin_with_manual_filter_intact(context, spec):
    from lib.sources.source_presenter import filter_sources
    scarce = release('scarce', 2, spec + '.[简中外挂].[VCB-Studio]')
    viable = release('viable', 3, '1080p.WEBRip')
    ranked = rank_sources([scarce, viable], context)
    assert ranked == [viable, scarce]
    assert rank_sources([viable, replace(scarce, seeders=3)], context)[0].guid == 'scarce'
    if spec.startswith('2160p'):
        filtered, _ = filter_sources(ranked, {'quality': ('quality_tab', '4k', '4K')}, context)
        assert filtered == [scarce]


def test_seed_count_never_overrides_work_identity_or_decode_safety():
    context = dict(mode='movies', title='Example')
    scarce = release('scarce', 1, '2020.720p.WEBRip')
    wrong = release('wrong', 80, '2.2020.2160p.BluRay')
    risky = release('risky', 80, '2020.2160p.AV1')
    assert rank_sources([wrong, risky, scarce], context)[0] is scarce


@pytest.mark.parametrize('tags', [
    'S01E02-E12.1080p', 'S01-S04.1080p', 'S01.Complete.1080p', '[01～12].1080p',
    '全24集.1080p', 'Batch.1080p', '合集.1080p', 'Season.1.1080p',
])
def test_single_episode_breaks_collection_ties_without_using_total_size(tags):
    single = release('single', 5, 'S01E02.1080p', requiresCatalogEpisodeProof=True)
    single.size = 60 * 2**30
    pack = release('pack', 100, tags)
    assert rank_sources([pack, single], ANIME) == [single, pack]
    flagged = replace(single, guid='pack', isPack=True, seeders=100)
    assert rank_sources([flagged, single], dict(mode='tv')) == [single, flagged]
    assert rank_sources([flagged, single], dict(mode='movies')) == [flagged, single]


@pytest.mark.parametrize('tags,codec', [
    ('AV01', ''), ('HEVC', 'AV1'), ('VVC', ''), ('Hi10P', ''), ('x264.10bit', ''),
])
def test_decode_caution_beats_high_activity_and_release_group(tags, codec):
    risky = release('risk', 100, 'S01E02.2160p.[VCB-Studio].' + tags, codec=codec)
    safe = release('safe', 3)
    assert source_preference(risky, ANIME)['caution']
    assert rank_sources([risky, safe], ANIME) == [safe, risky]


@pytest.mark.parametrize('attrs', [
    dict(type='Direct'), dict(type='Debrid'), dict(type='Stremio', url='https://test.invalid/movie'),
    dict(isCached=True), dict(addedToDebrid=True), dict(debridType='RD'), dict(preparedResourceId='file'),
])
def test_non_bt_candidates_ignore_tracker_counts_and_collection_penalty(attrs):
    row = replace(release('first', 0), **attrs)
    other = replace(row, guid='second', seeders=1000, isPack=True)
    assert source_preference(row, ANIME)['key'] == source_preference(other, ANIME)['key']
    assert not source_preference(row, ANIME)['caution']
    swarm = replace(release('bt', 0), type='Stremio', infoHash='a' * 40)
    assert source_preference(swarm, ANIME)['caution']


@pytest.fixture
def picker(window, monkeypatch):
    monkeypatch.setattr(ui, 'kodilog', lambda *a, **kw: None)
    window.display_list = QueuedControl()
    window._refresh_frontend_metadata = lambda **kw: None
    window._source_revision, window.last_error = -1, ''
    window._source_interacted = window._selection_locked = window._auto_select_pending = False
    window._filters, window.list_sources, window.picks = {}, [], []
    window._resolve_item = lambda source, **kw: window.picks.append(source.guid)
    window.item_information = ANIME
    scores = {}
    window.source_session = SourceListSession(ANIME, lambda rows: rank_sources(rows, ANIME, scores=scores),
                                              limit=2, score_cache=scores)
    return window


def publish(window, *rows):
    session = window.source_session
    assert session.publish(session.epoch, 'fixture', rows, state='RUNNING')
    window._refresh_progressive_sources()
    window.display_list.dispatch()
    return [row.guid for row in window.list_sources]


@pytest.mark.parametrize('filtered', [False, True])
def test_late_animation_wins_idle_first_row_then_remote_navigation_holds_key(picker, filtered):
    session, control = picker.source_session, picker.display_list
    if filtered:
        picker.filter_applied = True
        picker._filters = {'quality': ('quality_tab', '1080p', '1080')}
    first, second, better, best = (release(str(i), i) for i in (1, 3, 10, 30))
    assert publish(picker, first) == ['1']
    assert publish(picker, second) == ['3', '1']
    assert publish(picker, better) == ['10', '3']
    assert session.focus_key is None and control.position == 0
    assert control.getSelectedItem().getProperty('recommendation_status') == '推荐'
    control.selectItem(1)
    control.dispatch()
    selected = control.getSelectedItem()
    picker.handle_action(4, 1000)
    picker.onAction(OK)
    assert publish(picker, best) == ['30', '3']
    assert session.focus_key == session.key(second)
    assert control.getSelectedItem() is selected and control.position == 1 and not picker.picks
    picker.onClick(1000)
    assert picker.picks == ['3']


def test_same_swarm_late_count_updates_score_and_card_without_replacing_locator(picker):
    unknown = release('first', 0, infoHash='a' * 40, url='https://first.invalid/old')
    other = release('other', 4)
    assert publish(picker, unknown, other) == ['other', 'first']
    card = picker.display_list.gui_items[1]
    later = replace(unknown, seeders=12, url='https://second.invalid/new')
    assert publish(picker, later) == ['first', 'other']
    assert publish(picker, unknown) == ['first', 'other']
    assert picker.display_list.gui_items[0] is card and card.getProperty('seeders') == '12'
    assert picker.list_sources[0].url == unknown.url and unknown.seeders == 0


def test_confirmation_never_substitutes_the_successor_of_a_superseded_key(picker):
    early = release('old', 0, infoHash='a' * 40)
    better = replace(early, guid='new', title='Example.S01E02.1080p.[简中外挂]', seeders=12)
    assert publish(picker, early) == ['old']
    picker.onAction(OK)
    assert publish(picker, better) == ['new']
    picker.onClick(1000)
    assert not picker.picks and not picker.source_session.confirmed and picker.last_error
    picker.onAction(OK)
    picker.onClick(1000)
    assert picker.picks == ['new']


@pytest.mark.parametrize('press', [False, True])
def test_confirm_during_queued_reorder_rejects_native_and_python_disagreement(picker, monkeypatch, press):
    control, session = picker.display_list, picker.source_session
    publish(picker, release('old', 1))
    session.publish(session.epoch, 'later', [release('new', 20)])
    picker._refresh_progressive_sources()
    visible = lambda _: control.gui_items[control.position].getProperty('source_key')
    monkeypatch.setattr(ui.xbmc, 'getInfoLabel', visible)
    assert visible(None) != control.getSelectedItem().getProperty('source_key')
    if press:
        picker.onAction(OK)
        control.dispatch()
    picker.onClick(1000)
    assert not picker.picks and not session.confirmed
    control.dispatch()
    picker.onAction(OK)
    picker.onClick(1000)
    assert picker.picks == ['new']


def test_reopened_picker_reserves_a_slot_even_if_target_dropped_below_display_limit(picker):
    session = picker.source_session
    chosen = release('chosen', 2)
    publish(picker, chosen)
    picker._restore_key = session.key(chosen)
    session.focus(picker._restore_key, 10)
    session.publish(session.epoch, 'later', [release('top', 10), release('next', 9)])
    assert [row.guid for _, row in session.snapshot()['entries']] == ['top', 'chosen']
    picker._refresh_progressive_sources(capture_focus=False, force=True)
    picker.display_list.dispatch()
    assert [row.guid for row in picker.list_sources] == ['top', 'chosen']
    assert picker.display_list.getSelectedItem().getProperty('source_key') == session.key(chosen)
