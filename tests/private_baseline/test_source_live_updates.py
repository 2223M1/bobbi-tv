"""Drive the live dialog loop against the queued stock ControlList model."""
from types import SimpleNamespace

import pytest

from bobbi_core import sharelib_catalog
from bobbi_core.source_list_session import SourceListSession
from lib.domain.torrent import TorrentStream
from lib.gui import source_select as ui
from lib.utils.general.cinema_source_rank import rank_sources
from test_source_incremental_ui import window
from test_source_rank_refresh import OK, picker, publish, release


def run_picker(picker, monkeypatch, step):
    control, session = picker.display_list, picker.source_session
    clock = SimpleNamespace(now=0., focus=0)
    picker._restore_position, picker.action_exitkeys_id = None, {92}
    picker.source_pump = None
    picker.getControlList = lambda _: control
    picker.getFocusId = lambda: clock.focus
    picker.setFocusId = lambda focus: setattr(clock, 'focus', focus)
    picker.setFocus = lambda _: picker.setFocusId(1000)
    picker.show = picker.onInit
    monkeypatch.setattr(ui, 'monotonic', lambda: clock.now)
    monkeypatch.setattr(ui, 'get_setting', lambda *args: '0')
    monkeypatch.setattr(ui.xbmcgui, 'getCurrentWindowDialogId', lambda: 13001)
    monkeypatch.setattr(ui.xbmc, 'getInfoLabel', lambda _: (
        control.gui_items[control.position].getProperty('source_key') if control.gui_items else ''))
    session.publish(session.epoch, 'fixture', state='RUNNING')

    def wait(interval):
        clock.now += interval
        assert clock.now < 3
        control.dispatch()
        step(clock)
        return False

    monkeypatch.setattr(ui.xbmc, 'Monitor', lambda: SimpleNamespace(
        waitForAbort=wait, abortRequested=lambda: False))
    picker._run_progressive_window()


def test_first_and_terminal_batches_are_immediate_but_running_bursts_coalesce(picker, monkeypatch):
    session, control = picker.source_session, picker.display_list
    seen = []

    def step(clock):
        seen.append([row.guid for row in picker.list_sources])
        number = len(seen)
        if number == 1:
            assert clock.now <= .04
        elif number == 2:
            assert clock.focus == 1000 and seen[-1] == ['1']
        elif number == 6:
            return picker.close()
        session.publish(session.epoch, 'fixture', [release(str(number), number * 10)],
                        state='COMPLETE' if number == 5 else 'RUNNING')

    run_picker(picker, monkeypatch, step)
    assert seen[-1] == ['1', '5']  # The first batch received actual list focus.
    assert any(len(row) == 2 and row[1] in ('2', '3', '4') for row in seen)
    assert control.resets <= 3  # Opening plus at most two ranked replacements.
    assert not picker.picks


def test_first_matching_batch_is_prompt_without_stealing_the_saved_filter_focus(picker, monkeypatch):
    session = picker.source_session
    picker.filter_applied = True
    picker._filters = {'quality': ('quality_tab', '4k', '4K')}
    session.publish(session.epoch, 'initial', [release('hidden')])

    def step(clock):
        assert clock.focus == 1400
        if picker.list_sources:
            assert [row.guid for row in picker.list_sources] == ['shown']
            return picker.close()
        assert clock.now <= .04
        session.publish(session.epoch, 'fixture', [release('shown', tags='S01E02.2160p')], state='RUNNING')

    run_picker(picker, monkeypatch, step)


def test_navigation_does_not_delay_revocation_of_this_picker(picker, monkeypatch):
    picker.source_session.publish(picker.source_session.epoch, 'initial', [release('a')])

    def step(clock):
        assert clock.now < .2
        picker.onAction(SimpleNamespace(getId=lambda: 4))
        picker.source_pump = SimpleNamespace(scope_current=lambda: False)

    run_picker(picker, monkeypatch, step)
    assert picker._source_closed.is_set() and not picker.picks


def test_native_arrows_keep_the_last_card_without_polling_focus(picker, monkeypatch):
    session, control = picker.source_session, picker.display_list
    session.limit = 65
    session.publish(session.epoch, 'initial', [release(str(i), 66 - i) for i in range(65)])
    reads = []

    def step(clock):
        assert len(control.gui_items) == 65 and clock.focus == 1000
        picker.getFocusId = lambda: reads.append(clock.focus) or clock.focus
        for key in [4] * 64 + [3] * 20:
            control.position += 1 if key == 4 else -1
            picker.onAction(SimpleNamespace(getId=lambda: key))
        assert control.position == 44 and picker._source_interacted
        picker.onAction(OK)
        picker.onClick(1000)
        picker.close()

    run_picker(picker, monkeypatch, step)
    assert picker.picks == [picker.list_sources[44].guid]
    assert len(reads) == 0


@pytest.mark.parametrize('key,start,expected', [(3, 1, 'a'), (4, 0, 'b')])
def test_arrow_between_ok_and_click_never_transfers_the_old_press(picker, monkeypatch, key, start, expected):
    control = picker.display_list
    picker.source_session.publish(picker.source_session.epoch, 'initial', [release('a', 20), release('b')])

    def step(clock):
        if not picker.last_error:
            control.position = start
            picker.onAction(OK)
            control.position = 1 - start
            picker.onAction(SimpleNamespace(getId=lambda: key))
            picker.onClick(1000)
            assert picker.last_error and not picker.picks
            return
        picker.onAction(OK)
        picker.onClick(1000)
        picker.close()

    run_picker(picker, monkeypatch, step)
    assert picker.picks == [expected]


def test_remote_repeats_do_not_rebind_until_quiet_then_keep_the_last_native_card(picker, monkeypatch):
    session, control = picker.source_session, picker.display_list
    session.limit = 10
    session.publish(session.epoch, 'initial', [release(str(i), i * 10) for i in (3, 2, 1)])
    down = SimpleNamespace(getId=lambda: 4)
    marks = []

    def step(clock):
        if len(marks) < 2:
            control.position = len(marks) + 1
            marks.append((clock.now, control.getSelectedItem(), control.binds))
            picker.onAction(down)
            session.publish(session.epoch, 'fixture', [release('new' + str(len(marks)), 80)],
                            state='COMPLETE' if len(marks) == 2 else 'RUNNING')
        elif clock.now - marks[-1][0] >= .4:
            assert control.getSelectedItem() is marks[-1][1]
            assert len(control.gui_items) == 5 and control.position == 2
            picker.onAction(OK)
            picker.onClick(1000)
            picker.close()

    run_picker(picker, monkeypatch, step)
    # A single append keeps the already visible rows and cursor intact.
    assert marks[0][2] == marks[-1][2] and control.binds == marks[0][2] + 1
    assert [row.guid for row in picker.list_sources] == ['3', '2', '1', 'new1', 'new2']
    assert picker.picks == ['1']


def test_terminal_update_waits_for_a_pressed_native_click(picker, monkeypatch):
    session, control = picker.source_session, picker.display_list
    session.publish(session.epoch, 'initial', [release('chosen', 10)])
    binds = []

    def step(clock):
        if not binds:
            binds.append(control.binds)
            picker.onAction(OK)
            session.publish(session.epoch, 'fixture', [release('new', 20)])
        else:
            assert control.binds == binds[0]
            picker.onClick(1000)
            picker.close()

    run_picker(picker, monkeypatch, step)
    assert picker.picks == ['chosen']


@pytest.mark.parametrize('click_first', [True, False])
def test_visible_kamigami_stays_first_as_dbd_moves_ahead_of_other_cards(picker, monkeypatch, click_first):
    session, control = picker.source_session, picker.display_list
    session.limit = 3
    early = release('Kamigami', 1, infoHash='a' * 40)
    session.publish(session.epoch, 'initial', [early])
    first = []

    def step(clock):
        if not first:
            assert clock.focus == 1000
            first.append(control.getSelectedItem())
            session.publish(session.epoch, 'fixture', [release('other', 3), release('DBD', 40)])
            return
        assert [row.guid for row in picker.list_sources] == ['Kamigami', 'DBD', 'other']
        assert control.getSelectedItem() is first[0] and control.position == 0
        assert control.gui_items[1].getProperty('recommendation_status') == '推荐'
        if not click_first:
            picker.onAction(OK)
        picker.onClick(1000)
        if click_first:
            picker.onAction(OK)
        picker.onClick(1000)
        picker.close()

    run_picker(picker, monkeypatch, step)
    assert picker.picks == ['Kamigami']


def test_late_prepared_copy_and_saved_cursor_do_not_take_the_visible_115_card(picker, monkeypatch):
    session, control = picker.source_session, picker.display_list
    def cloud(name):
        return TorrentStream(type='Direct', guid='bobi:' + name, indexer='115 · CD2',
                             preparedResourceId=name, title='[' + name + '] Baccano S01E02 1080p.mkv')
    early, saved = cloud('Kamigami'), cloud('DBD-Raws')
    session.rank = lambda rows: list(reversed(rows))
    session.publish(session.epoch, 'initial', [early])
    picker._restore_key = session.key(saved)
    first = []

    def step(clock):
        if not first:
            assert clock.focus == 1000
            first.append(control.getSelectedItem())
            session.publish(session.epoch, 'fixture', [saved])
            return
        assert control.getSelectedItem() is first[0] and control.position == 0
        assert [card.preparedResourceId for card in picker.list_sources] == ['Kamigami', 'DBD-Raws']
        picker.onClick(1000)
        picker.close()

    run_picker(picker, monkeypatch, step)
    assert picker.picks == [early.guid]


def test_superseded_visible_card_requires_a_fresh_click_even_if_click_is_dispatched_first(picker, monkeypatch):
    session = picker.source_session
    session.publish(session.epoch, 'initial', [release('old', 1, infoHash='a' * 40)])
    seen = []

    def step(clock):
        seen.append(picker.list_sources[0].guid)
        if len(seen) == 1:
            session.publish(session.epoch, 'fixture', [
                release('new', 30, 'S01E02.1080p.[简中外挂]', infoHash='a' * 40)])
        elif len(seen) == 2:
            picker.onClick(1000)
            picker.onAction(OK)
            picker.onClick(1000)
            assert not picker.picks and picker.last_error and not session.confirmed
        else:
            picker.onClick(1000)
            picker.onAction(OK)
            picker.close()

    run_picker(picker, monkeypatch, step)
    assert seen == ['old', 'new', 'new'] and picker.picks == ['new']


@pytest.mark.parametrize('seeds', [1, 40])
def test_move_in_front_of_queued_bind_tracks_the_card_on_screen(picker, monkeypatch, seeds):
    session, control = picker.source_session, picker.display_list
    session.limit = 3
    publish(picker, release('a', 20), release('b', 10))
    monkeypatch.setattr(ui.xbmc, 'getInfoLabel',
                        lambda _: control.gui_items[control.position].getProperty('source_key'))
    session.publish(session.epoch, 'later', [release('new', seeds)])
    picker._refresh_progressive_sources()
    control.position = 1  # Kodi moved to b before applying the pending bind.
    target = control.gui_items[1]
    picker.action_exitkeys_id = {92}
    picker.getFocusId = lambda: 1300
    queued = control.queue[:]
    picker.onAction(SimpleNamespace(getId=lambda: 3))
    assert control.queue == queued  # A header move must not queue a source selection.
    picker.getFocusId = lambda: 1000
    picker.onAction(SimpleNamespace(getId=lambda: 4))
    control.dispatch()
    assert control.getSelectedItem() is target
    picker.onAction(OK)
    picker.onClick(1000)
    assert picker.picks == ['b']


def test_repeated_moves_before_one_append_bind_keep_the_last_key(picker, monkeypatch):
    session, control = picker.source_session, picker.display_list
    session.limit = 4
    publish(picker, release('a', 30), release('b', 20), release('c', 10))
    monkeypatch.setattr(ui.xbmc, 'getInfoLabel',
                        lambda _: control.gui_items[control.position].getProperty('source_key'))
    session.publish(session.epoch, 'later', [release('tail', 1)])
    picker._refresh_progressive_sources()
    for position in (0, 1, 2):  # One repeat at the boundary before moving down.
        control.position = position
        picker.handle_action(4, 1000)
    control.dispatch()
    assert control.position == 2
    picker.onAction(OK)
    picker.onClick(1000)
    assert picker.picks == ['c']


def test_native_click_before_action_does_not_carry_a_quality_press_into_the_list(picker, monkeypatch):
    session, control = picker.source_session, picker.display_list
    session.publish(session.epoch, 'initial', [release('a', 20), release('b', 10)])
    picker._handle_quality_select_action = lambda: picker.setFocusId(1000)
    step_number = 0

    def step(clock):
        nonlocal step_number
        step_number += 1
        if step_number == 1:
            picker.setFocusId(1300)
            picker.onClick(1300)
            picker.onAction(OK)
        else:
            control.position = 1
            picker.onAction(SimpleNamespace(getId=lambda: 4))
            picker.onClick(1000)
            picker.close()

    run_picker(picker, monkeypatch, step)
    assert picker.picks == ['b']


def test_uncertain_native_key_rejects_the_click_then_clears_feedback_on_reselection(picker, monkeypatch):
    publish(picker, release('a'))
    monkeypatch.setattr(ui.xbmc, 'getInfoLabel', lambda _: '')
    picker.onAction(OK)
    picker.onClick(1000)
    assert not picker.picks and picker.last_error
    monkeypatch.setattr(ui.xbmc, 'getInfoLabel', lambda _: picker._rendered_keys[0])
    picker.onAction(OK)
    picker.onClick(1000)
    assert picker.picks == ['a'] and not picker.last_error


def test_capped_replacement_keeps_survivors_in_their_existing_slots(picker):
    session, control = picker.source_session, picker.display_list
    session.limit = 3
    publish(picker, release('a', 30), release('b', 20), release('c', 10))
    control.position = 1
    picker.handle_action(4, 1000)
    first, second = control.gui_items[:2]
    # Promote c so that a is now the row that would fall below the cutoff.
    session.rank = lambda rows: sorted(rows, key=lambda row: 'dcba'.index(row.guid))
    assert publish(picker, release('d', 40)) == ['d', 'b', 'c']
    assert control.getSelectedItem() is second and first not in control.gui_items
    assert control.position == 1


def test_navigation_does_not_clear_a_real_playback_error(picker):
    publish(picker, release('a'), release('b'))
    picker.last_error = '片源解析失败，请重试或选择其他片源。'
    picker.handle_action(4, 1000)
    assert picker.last_error == '片源解析失败，请重试或选择其他片源。'


@pytest.mark.parametrize('case', ['last', 'first', 'late', 'filtered', 'capped', 'revoked'])
def test_failure_guidance_follows_the_visible_list_and_never_selects_a_card(picker, case, monkeypatch):
    session, control = picker.source_session, picker.display_list
    props = {}
    picker.setProperty = props.__setitem__
    failed = release('failed', 5, tags='S01E02.1080p')
    other = release('other', 1 if case == 'first' else 20, tags='S01E02.2160p')
    if case == 'filtered':
        picker.filter_applied = True
        picker._filters = {'quality': ('quality_tab', '1080p', '1080p')}
    if case == 'capped':
        session.limit = 1
    if case == 'revoked':
        other.shareFailure = 'share_revoked'
    session.publish(session.epoch, 'initial', [failed] if case == 'late' else [failed, other])
    picker.last_error = '所选文件缓冲超时'
    picker._source_interacted = True
    picker._restore_key = session.key(failed)
    picker._failed_source = picker._restore_key, picker.last_error
    picker._refresh_progressive_sources(capture_focus=False, force=True)
    control.dispatch()
    assert control.getSelectedItem().getProperty('source_key') == session.key(failed)
    assert not picker.picks and not session.confirmed and not picker._auto_select_pending
    if case in ('capped', 'revoked', 'late'):
        assert props['playback_error'] == picker.last_error
        if case != 'late':
            return
        publish(picker, other)
    if case == 'filtered':
        assert '重置' in props['playback_error'] and '上下键' not in props['playback_error']
        picker._change_filter('reset')
        control.dispatch()
    assert '上下选择' in props['playback_error'] and '按确定播放' in props['playback_error']
    assert picker.last_error in props['playback_error']
    assert control.getSelectedItem().getProperty('source_key') == session.key(failed)
    assert not picker.picks and not session.confirmed and not picker._auto_select_pending
    monkeypatch.setattr(ui.xbmc, 'getInfoLabel', lambda _: control.gui_items[control.position].getProperty('source_key'))
    control.position = 1 - control.position
    picker.handle_action(4 if control.position else 3, 1000)
    assert not picker.picks
    picker.onAction(OK)
    picker.onClick(1000)
    assert picker.picks == ['other']


def test_failed_card_replaced_during_resolution_still_requires_manual_confirmation(picker):
    props = {}
    picker.setProperty = props.__setitem__
    session = picker.source_session
    failed = release('failed')
    picker.last_error = '未能确认对应的文件'
    picker._restore_key = session.key(failed)
    picker._failed_source = picker._restore_key, picker.last_error
    session.publish(session.epoch, 'after', [release('other')])
    picker._refresh_progressive_sources(capture_focus=False, force=True)
    picker.display_list.dispatch()
    assert '按确定试播' in props['playback_error'] and '上下选择' not in props['playback_error']
    assert not picker.picks and not session.confirmed
    picker.onAction(OK)
    picker.onClick(1000)
    assert picker.picks == ['other']


def test_same_cap_and_new_scoring_evidence_reprojects_the_changed_card(picker):
    picker._card_fields = ui._source_card_fields('source_select.xml', 'skin.bobbi.cinema')
    high, low = release('a', 20), release('b', 10, infoHash='b' * 40)
    publish(picker, high, low)
    card = picker.display_list.gui_items[1]
    low.seeders = 12
    publish(picker, low)
    assert picker.display_list.gui_items[1] is card and card.getProperty('seeders') == '12'


def test_subtitle_count_only_rechecks_new_or_changed_display_copies(picker, monkeypatch):
    checked, props = [], {}
    picker.source_session.limit = 3
    picker.setProperty = props.__setitem__
    original = ui.source_presenter.has_chinese_candidate

    def classify(row):
        checked.append(row.guid)
        return original(row)

    monkeypatch.setattr(ui.source_presenter, 'has_chinese_candidate', classify)
    tagged = release('tagged', 10, 'S01E02.1080p.[简中外挂]')
    publish(picker, release('a', 30), tagged)
    assert props['chinese_subtitle_count'] == '1'
    checked.clear()
    publish(picker, release('b', 20))
    assert checked == ['b'] and props['chinese_subtitle_count'] == '1'
    checked.clear()
    # Replace the tagged row and keep the other two candidates.
    picker.source_session.rank = lambda rows: sorted(rows, key=lambda row: -row.seeders)
    publish(picker, release('c', 40))
    assert checked == ['c'] and props['chinese_subtitle_count'] == ''


def test_status_receipts_and_rows_below_the_cap_do_not_redraw_unchanged_cards(picker, monkeypatch):
    props, projected = [], []
    picker.setProperty = lambda name, value: props.append((name, value))
    picker._card_fields = ui._source_card_fields('source_select.xml', 'skin.bobbi.cinema')
    publish(picker, release('a', 20), release('b', 10))
    control = picker.display_list
    binds, selects = control.binds, control.selects
    props.clear()
    publish(picker)
    assert not props
    render = ui.source_presenter.format_source_card
    monkeypatch.setattr(ui.source_presenter, 'format_source_card',
                        lambda row, **kw: projected.append(row.guid) or render(row, **kw))
    publish(picker, release('tail', 1))
    assert not projected and not props
    assert control.binds == binds and control.selects == selects
    assert picker.quality.items[0].getLabel() == '全部 (3)'


@pytest.mark.parametrize('filtered', [False, True])
@pytest.mark.parametrize('count', [1, 12])
def test_late_verified_115_copy_never_inherits_a_bt_press_or_bypasses_a_filter(picker, filtered, count):
    context = picker.item_information = dict(mode='movies', title='Film', ids=dict(tmdb_id='1'))
    picker.source_session = SourceListSession(context, lambda rows: rank_sources(rows, context))
    name = 'Film.2022.1080p.WEB-DL.x264.mkv'
    cloud = TorrentStream(**sharelib_catalog.fields(dict(key='a' * 64, name=name, size=2**30)))
    cloud.catalogIdentity, cloud.verifiedShareFile = dict(mode='movies', tmdb_id='1'), True
    bt = [TorrentStream(type='Torrent', guid=f'bt{i}', title=name, size=cloud.size, seeders=7, infoHash=f'{i:040x}')
          for i in range(1, count + 1)]
    if filtered:
        picker._filters = {'type': ('delivery', 'bt', 'BT 播放')}
        picker.filter_applied = True
    assert publish(picker, *bt) == [row.guid for row in bt]
    binds = picker.display_list.binds
    picker.onAction(OK)
    assert publish(picker, cloud) == ([] if filtered else [cloud.guid])
    assert picker.display_list.binds - binds <= 2
    picker.onClick(1000)
    assert not picker.picks and not picker.source_session.confirmed
    assert picker.filter_applied is filtered and picker.last_error
    if not filtered:
        picker.handle_action(4, 1000)
        assert not picker.last_error
        picker.onAction(OK)
        picker.onClick(1000)
        assert picker.picks == [cloud.guid]
