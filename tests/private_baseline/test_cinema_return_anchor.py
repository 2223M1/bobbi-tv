"""The ordinary stock dialog keeps a source key, never a player or URL."""
from types import SimpleNamespace as NS

import pytest
import xbmc
import xbmcgui

from bobbi_core.source_list_session import SourceListSession
from bobbi_platform import prepared_sessions, source_libraries
from bobbi_platform.paths import ProfileBinding
from bobbi_platform.playback import Handoff
from bobbi_platform.standard_session import StandardSession
from lib import portable
from lib.domain.torrent import TorrentStream
from lib.gui import source_select as ui
from lib.gui.custom_dialogs import source_select
from test_source_incremental_ui import Item, Control


def source(letter):
    return TorrentStream(type='Direct', indexer='Fixture', title=f'Film {letter}.1080p.mkv',
                         guid=f'fixture:{letter}', url=f'https://example.invalid/{letter}?private=never-cache')


@pytest.fixture
def scene(monkeypatch, tmp_path):
    state = NS(profile='A', account=dict(account_id='', epoch=1, authenticated=False), active=None,
               opens=[], picks=[], retries=[], controls={}, home={}, properties={}, actions=[], notices=[],
               fail=None, on_failure=lambda: None, on_resolve=lambda: None, on_build=lambda: None,
               close_count=0, aborted=False)
    accounts = NS(is_current=lambda value: value == state.account, require_current=lambda *a, **k: None)
    owner = state.owner = StandardSession(accounts)
    def call(name, data, **kwargs):
        if name == 'account_status':
            return dict(state.account)
        assert name == 'standard_playback'
        if data['operation'] == 'subtitle_start':
            return {}
        return owner.dispatch(data)

    def handoff(identity, handle, ready):
        def build(url, data):
            state.on_build()
            return data['request_id']
        def play(url, request):
            state.opens.append((url, request))
            if state.fail == 'unknown':
                raise OSError('lost acknowledgement')
        return Handoff(identity, handle, None, play, build, ready)
    def resolve(win, row):
        state.picks.append(row.guid)
        state.on_resolve()
        if state.fail == row.guid:
            state.on_failure()  # Providers may finish while the failed card is still captured.
            raise OSError('provider secret')
        return dict(url=row.url, title=row.title)
    def show(win):
        state.active = win
        state.controls = {1000: Control(), 1300: Control()}
        win.onInit()
        state.retries.append((win.position, win.display_list.selected, [row.guid for row in win.list_sources]))
    def advance(seconds):
        assert state.actions, 'a closed dialog must not keep polling Kodi'
        state.actions.pop(0)(state.active)
        return False
    def dialog_error(*args):
        state.notices.append(args)
    def open_dialog(rows, actions):
        state.actions = list(actions)
        binding = ProfileBinding(lambda addon: tmp_path / state.profile / addon)
        media = dict(mode='movies', ids={'tmdb_id': 73}, query='Film', direct_playback_handoff=True)
        session = state.session = SourceListSession(media, lambda values: sorted(values, key=lambda row: row.guid))
        client = NS(binding=binding, host_call=call)
        session.indexed_transport = (binding, client, call)
        session.publish(session.epoch, 'original', rows)
        pump = NS(scope_current=binding.is_current, retry_candidates=lambda: (), cancel=lambda: None)
        return source_select(media, 'source_select.xml', rows, session, pump, playback_client=client)

    state.open = open_dialog
    monkeypatch.setattr(xbmc, 'getSkinDir', lambda: 'skin.bobbi.cinema')
    monkeypatch.setattr(xbmc, 'Monitor', lambda: NS(abortRequested=lambda: state.aborted, waitForAbort=advance))
    monkeypatch.setattr(xbmc, 'executebuiltin', lambda *a: pytest.fail('picker changed the underlying Kodi window'))
    monkeypatch.setattr(xbmcgui, 'ListItem', Item)
    monkeypatch.setattr(xbmcgui, 'Dialog', lambda: NS(ok=dialog_error,
                        notification=lambda *a, **kw: state.notices.append(a)))
    monkeypatch.setattr(xbmcgui, 'Window', lambda _id: NS(getProperty=lambda k: state.home.get(k, ''),
                                                         setProperty=state.home.__setitem__))
    monkeypatch.setattr(ui.BaseWindow, 'show', show)
    monkeypatch.setattr(ui.BaseWindow, 'close', lambda win: setattr(state, 'close_count', state.close_count + 1))
    monkeypatch.setattr(ui.BaseWindow, 'setProperty', lambda win, k, v: state.properties.__setitem__(k, v))
    monkeypatch.setattr(ui.BaseWindow, 'setFocus', lambda win, control: None)
    monkeypatch.setattr(ui.BaseWindow, 'setFocusId', lambda win, control: None)
    monkeypatch.setattr(ui.BaseWindow, 'getControlList', lambda win, key: state.controls[key])
    monkeypatch.setattr(ui.BaseWindow, 'getControl', lambda win, key: state.controls[key])
    monkeypatch.setattr(ui.BaseWindow, '_ensure_playback_info', resolve)
    monkeypatch.setattr(ui.SourceSelect, '_refresh_frontend_metadata', lambda *a, **kw: None)
    monkeypatch.setattr(source_libraries, 'capture_context', lambda: None)
    monkeypatch.setattr(prepared_sessions, 'capture', lambda *a, **kw: NS(account=dict(state.account)))
    monkeypatch.setattr(ui.source_filters.Preferences, 'capture', lambda *_: None)
    monkeypatch.setattr(ui, 'get_setting', lambda key, default='': default)
    monkeypatch.setattr(ui.cache, 'get', lambda *a, **k: {})
    monkeypatch.setattr(portable, 'standard_handoff', handoff)
    try:
        yield state
    finally:
        owner.close()


def choose(index):
    def click(win):
        win.handle_action(3, 1000)
        win.display_list.selected = index
        win.onClick(1000)
    return click


def back(win):
    win.onAction(NS(getId=lambda: 92))


def test_failure_rebinds_the_exact_card_and_allows_one_fresh_manual_choice(scene):
    a, b = source('a'), source('b')
    scene.fail = b.guid
    def publish():
        assert scene.session.confirmed == scene.session.key(b)
        assert scene.session.publish(scene.session.epoch, 'late', [source('0')])
    def retry(win):
        assert win.display_list.getSelectedItem().getProperty('source_key') == scene.session.key(b)
        message = scene.properties['playback_error']
        assert '解析失败' in message and '上下选择' in message and '确定播放' in message
        assert 'secret' not in message and 'private' not in message
        assert not scene.notices and not scene.opens and scene.picks == [b.guid]
        assert scene.session.confirmed is None and scene.owner.generation == 1
        assert not scene.owner.current_request(scene.home[portable.SELECTION])
        assert portable.PICKER_FOCUS not in scene.home
        choose(1)(win)
    scene.on_failure = publish
    assert scene.open([a, b], [choose(1), retry])
    assert scene.picks == [b.guid, a.guid]
    assert scene.retries[1][1:] == (2, ['fixture:0', a.guid, b.guid])
    assert scene.opens == [(a.url, scene.owner.current.request_id)]
    assert scene.owner.generation == 2 and not scene.notices
    assert scene.home[portable.PICKER_FOCUS].endswith('.' + scene.session.key(a))


@pytest.mark.parametrize('change', ['same', 'account', 'profile', 'removed'])
def test_return_to_work_recalls_only_a_current_candidate_in_its_own_profile(scene, change):
    a, b = source('a'), source('b')
    assert scene.open([a, b], [choose(1)])
    assert 'private' not in str(scene.home) and b.guid not in str(scene.home)
    if change == 'profile':
        scene.profile = 'B'
    elif change == 'account':
        scene.account['epoch'] += 1
    rows = [source('0'), a] + ([] if change == 'removed' else [b])
    assert not scene.open(rows, [back])
    assert scene.retries[-1][1] == (2 if change == 'same' else 0)
    assert len(scene.opens) == 1 and scene.session.cancelled


@pytest.mark.parametrize('interacted', [False, True])
def test_late_remembered_card_respects_a_remote_move(scene, interacted):
    a, b = source('a'), source('b')
    assert scene.open([a, b], [choose(1)])
    def publish(win):
        if interacted:
            win.handle_action(3, 1000)
        scene.session.publish(scene.session.epoch, 'late', [b])
    def inspect(win):
        assert win.display_list.selected == (0 if interacted else 1)
        back(win)
    assert not scene.open([a], [publish, inspect])
    assert len(scene.opens) == 1


def test_empty_picker_back_has_no_selection(scene):
    assert not scene.open([], [back])
    assert not scene.opens and scene.session.cancelled and not scene.picks


def test_nonexistent_context_menu_card_cannot_become_a_selection(scene):
    def stale(win):
        win._resolve_item(source('removed'), pack_select=True)
        assert scene.owner.current is None and not win._selection_locked
        assert scene.properties['playback_error']
        back(win)
    assert not scene.open([source('a')], [stale])
    assert not scene.opens


def test_missing_kodi_window_init_exits_without_a_second_dialog(scene, monkeypatch):
    clock = [0]
    notices = []
    monkeypatch.setattr(ui.BaseWindow, 'show', lambda win: setattr(scene, 'active', win))
    monkeypatch.setattr(ui, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(ui, 'notification', lambda *args, **kw: notices.append(args))
    assert not scene.open([source('a')], [lambda _: clock.__setitem__(0, 3), lambda _: clock.__setitem__(0, 11)])
    assert len(notices) == 1 and scene.close_count == 1 and scene.session.cancelled
    assert not scene.opens


def test_replacement_between_current_and_cancel_never_reopens_the_old_picker(scene, monkeypatch):
    original = portable._control
    def switch(win, action, body):
        if body.get('operation') == 'cancel':
            scene.owner.select('b' * 32, scene.account)
        return original(win, action, body)
    monkeypatch.setattr(portable, '_control', switch)
    scene.fail = 'fixture:a'
    assert not scene.open([source('a')], [choose(0)])
    assert scene.owner.current_request('b' * 32) and not scene.notices
    assert len(scene.retries) == 1 and not scene.opens


@pytest.mark.parametrize('moment', ['resolve', 'build', 'replacement', 'unknown'])
def test_late_submission_never_closes_a_replacement_or_replays_a_handle(scene, moment):
    if moment == 'unknown':
        scene.fail = 'unknown'
    elif moment == 'replacement':
        scene.on_build = lambda: scene.owner.select('f'*32, scene.account)
    else:
        setattr(scene, 'on_' + moment, lambda: setattr(scene, 'profile', 'B'))
    assert not scene.open([source('a')], [choose(0)])
    assert len(scene.opens) == int(moment == 'unknown')
    assert len(scene.retries) == 1 and len(scene.notices) == int(moment == 'unknown')
    if moment == 'replacement':
        assert scene.owner.current_request('f' * 32)
