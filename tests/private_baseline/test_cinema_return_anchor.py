"""Cinema return-anchor contracts: capability probe, authority, and WindowXML picker.

Covers Scenarios A (Stop returns to exact selected row & filter, allows re-pick
and Back exit), B1/B2 (takeover / leaving window / superseded anchor never calls
hidden WindowXML.close()), C1/C2 (NATURAL_EOF / instance change / continuation
never resurrects picker), OwnedFile (Emby/Jellyfin) forwarding, and stock Kodi /
legacy Native Host downgrade to WindowXMLDialog.
"""
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4
import sys

import pytest

from bobbi_core.playback_authority import PlaybackAuthority
from bobbi_core.playback_request import Client
from bobbi_platform.capabilities import NATIVE_METHODS, STANDARD_METHODS, probe
from lib.clients.owned_sources import OwnedFile
from lib.domain.torrent import TorrentStream
from lib.gui import custom_dialogs, source_select as ui
from lib import native_support


def _receipt(request='', identity='', phase='AV_STARTED', **fields):
    row = dict(
        protocol=1,
        native_instance=str(uuid4()),
        request_id=request,
        file_identity=identity,
        url_sha256='a' * 64,
        phase=phase,
        sequence=1,
        user_intent=0,
        paused=False,
        subtitle_intent=0,
        subtitle_auto_intent=0,
    )
    row.update(fields)
    return row


class _FakeNative:
    def __init__(self, *, return_anchor_protocol=1):
        self.current = None
        self.epoch = 0
        self.gui = dict(gui_generation=0, gui_user_intent=0, fullscreen_instance='')
        self.return_anchor_protocol = return_anchor_protocol
        self.return_anchor = dict(
            active=False,
            valid=False,
            window_id=0,
            request_id='',
            native_instance='',
            selection_epoch=0,
            invalid_reason='',
        )
        self.fullscreen_commands = []
        self.control_commands = []
        self.windows = []
        self.loading_state = dict(visible=True, matching=True, modal=True, active_window=13000)

    def state(self):
        payload = dict(
            protocol=1,
            selection_epoch=self.epoch,
            playback=deepcopy(self.current),
            windows=deepcopy(self.windows),
            **self.gui,
        )
        if self.return_anchor_protocol:
            payload['return_anchor_protocol'] = self.return_anchor_protocol
            payload['return_anchor'] = deepcopy(self.return_anchor)
        return payload

    def intent(self, command):
        if command['expected_epoch'] != self.epoch:
            return {'reserved': False, 'selection_epoch': self.epoch}
        self.epoch += 1
        return {'reserved': True, 'selection_epoch': self.epoch}

    def fullscreen(self, command):
        self.fullscreen_commands.append(deepcopy(command))
        return {'queued': True}

    def control(self, command):
        self.control_commands.append(deepcopy(command))
        return {'queued': True, 'command_id': command['command_id']}

    def loading_window(self, dialog_id, token):
        return deepcopy(self.loading_state)


def _rpc_for(methods, state=None):
    def rpc(method, params=None):
        if method == 'Application.GetProperties':
            return {'version': {'major': 21}}
        if method == 'JSONRPC.Introspect':
            return {'methods': {name: {} for name in methods}}
        if method == 'Player.BobiState':
            return state
        raise AssertionError(f'unexpected rpc {method}')
    return rpc


def test_capabilities_probe_return_anchor_protocol():
    stock = probe(_rpc_for(STANDARD_METHODS), 'linux')
    assert stock['native_contract_available'] is False
    assert stock['native_return_anchor_available'] is False

    legacy_state = {'protocol': 1, 'selection_epoch': 0, 'playback': None}
    legacy = probe(_rpc_for(STANDARD_METHODS | NATIVE_METHODS, legacy_state), 'coreelec')
    assert legacy['native_contract_available'] is True
    assert legacy['native_return_anchor_available'] is False

    anchored_state = {
        'protocol': 1,
        'selection_epoch': 0,
        'playback': None,
        'return_anchor_protocol': 1,
        'return_anchor': {'active': False, 'valid': False, 'window_id': 0},
    }
    anchored = probe(_rpc_for(STANDARD_METHODS | NATIVE_METHODS, anchored_state), 'coreelec')
    assert anchored['native_contract_available'] is True
    assert anchored['native_return_anchor_available'] is True

    for bad_proto, bad_anchor in [(True, {}), (2, {}), (1, None), ('1', {})]:
        bad = probe(
            _rpc_for(
                STANDARD_METHODS | NATIVE_METHODS,
                {
                    'protocol': 1,
                    'selection_epoch': 0,
                    'playback': None,
                    'return_anchor_protocol': bad_proto,
                    'return_anchor': bad_anchor,
                },
            ),
            'coreelec',
        )
        assert bad['native_contract_available'] is True
        assert bad['native_return_anchor_available'] is False


def test_native_support_return_anchor_available_agrees_with_resident(monkeypatch):
    monkeypatch.setattr(native_support, '_fallback', None)

    monkeypatch.setattr('bobbi_platform.runtime.call', lambda action, body, timeout=0.25: {
        'playback_adapter': 'standard',
        'return_anchor_protocol': 1,
    })
    assert native_support.return_anchor_available() is False

    monkeypatch.setattr('bobbi_platform.runtime.call', lambda action, body, timeout=0.25: {
        'playback_adapter': 'native',
        'return_anchor_protocol': 0,
    })
    assert native_support.return_anchor_available() is False

    monkeypatch.setattr('bobbi_platform.runtime.call', lambda action, body, timeout=0.25: {
        'playback_adapter': 'native',
        'return_anchor_protocol': 1,
    })
    assert native_support.return_anchor_available() is True


def test_authority_request_fullscreen_forwards_and_retries_return_window_id():
    # Legacy host must never receive unknown return_window_id parameter.
    legacy_native = _FakeNative(return_anchor_protocol=0)
    legacy_auth = PlaybackAuthority(legacy_native)
    snap = legacy_auth.dispatch({'operation': 'snapshot'})
    req = uuid4().hex
    sel = legacy_auth.dispatch(dict(
        operation='select', boot_id=snap['boot_id'], epoch=snap['epoch'],
        request_id=req, selection_identity='release-legacy',
    ))
    args = dict(boot_id=sel['boot_id'], epoch=sel['epoch'], request_id=req)
    assert legacy_auth.dispatch(dict(args, operation='bind_file', selection_identity='release-legacy',
                                     file_identity='file-legacy', url_sha256='a' * 64)) == {'bound': True}
    assert legacy_auth.dispatch(dict(args, operation='claim_start', route='resolved_url'))['status'] == 'CLAIMED'
    legacy_native.current = _receipt(req, 'file-legacy')
    assert legacy_auth.dispatch(dict(args, operation='request_fullscreen',
                                     native_instance=legacy_native.current['native_instance'],
                                     return_window_id=13000)) == {'queued': True}
    assert 'return_window_id' not in legacy_native.fullscreen_commands[-1]

    # Anchor-capable host forwards return_window_id on both initial request and retry.
    native = _FakeNative(return_anchor_protocol=1)
    auth = PlaybackAuthority(native)
    snap = auth.dispatch({'operation': 'snapshot'})
    req = uuid4().hex
    sel = auth.dispatch(dict(
        operation='select', boot_id=snap['boot_id'], epoch=snap['epoch'],
        request_id=req, selection_identity='release-a',
    ))
    args = dict(boot_id=sel['boot_id'], epoch=sel['epoch'], request_id=req)
    assert auth.dispatch(dict(args, operation='bind_file', selection_identity='release-a',
                              file_identity='file-a', url_sha256='a' * 64)) == {'bound': True}
    assert auth.dispatch(dict(args, operation='claim_start', route='resolved_url'))['status'] == 'CLAIMED'
    token = uuid4().hex
    assert auth.dispatch(dict(args, operation='register_window', token=token, role='loading')) == {'registered': True}
    native.current = _receipt(req, 'file-a')
    assert auth.dispatch(dict(args, operation='begin_window_close', token=token, dialog_id=13001)) == {'tracked': True}
    native.loading_state = dict(visible=False, matching=False, modal=False, active_window=13000)
    assert auth.dispatch(dict(args, operation='close_window', token=token)) == {'closed': True}

    inst = native.current['native_instance']
    for bad in (10025, 12999, 13100, True, '13000'):
        with pytest.raises(ValueError, match='Bounded Python window id'):
            auth.dispatch(dict(args, operation='request_fullscreen', native_instance=inst, return_window_id=bad))

    assert auth.dispatch(dict(args, operation='request_fullscreen',
                              native_instance=inst, return_window_id=13000)) == {'queued': True}
    assert native.fullscreen_commands[-1]['return_window_id'] == 13000

    # Simulate loading dialog retirement incrementing gui_generation by 1 -> retry preserves return_window_id.
    native.gui['gui_generation'] = 1
    assert auth.dispatch(dict(args, operation='confirm_fullscreen', native_instance=inst)) == {'confirmed': False}
    assert len(native.fullscreen_commands) == 2
    assert native.fullscreen_commands[-1]['return_window_id'] == 13000


def test_authority_return_anchor_state_is_pure_readonly():
    native = _FakeNative(return_anchor_protocol=1)
    auth = PlaybackAuthority(native)
    snap = auth.dispatch({'operation': 'snapshot'})
    req = uuid4().hex
    sel = auth.dispatch(dict(
        operation='select', boot_id=snap['boot_id'], epoch=snap['epoch'],
        request_id=req, selection_identity='release-a',
    ))
    args = dict(boot_id=sel['boot_id'], epoch=sel['epoch'], request_id=req)
    auth.dispatch(dict(args, operation='bind_file', selection_identity='release-a',
                       file_identity='file-a', url_sha256='a' * 64))
    auth.dispatch(dict(args, operation='claim_start', route='resolved_url'))
    native.current = _receipt(req, 'file-a')
    auth.refresh()
    # Add a native subtitle dialog that refresh() would reconcile and pause.
    native.windows = [dict(token=uuid4().hex, role='subtitles', request_id=req,
                           native_instance=native.current['native_instance'])]
    native.return_anchor = dict(
        active=True, valid=True, window_id=13000, request_id=req,
        native_instance=native.current['native_instance'], selection_epoch=native.epoch,
        invalid_reason='',
    )
    res = auth.dispatch({'operation': 'return_anchor_state'})
    assert res == {'protocol': 1, 'anchor': native.return_anchor}
    assert native.control_commands == []  # Read-only never pauses/reconciles windows.
    with pytest.raises(ValueError, match='no arguments'):
        auth.dispatch({'operation': 'return_anchor_state', 'extra': 1})


def test_custom_dialogs_source_select_chooses_window_class_by_capability(monkeypatch):
    created = []

    class FakeDialog:
        def __init__(self, *args, **kwargs):
            created.append(('dialog', args, kwargs))
        def doModal(self):
            return True

    class FakeWindow:
        def __init__(self, *args, **kwargs):
            created.append(('window', args, kwargs))
        def doModal(self):
            return True

    monkeypatch.setattr(custom_dialogs, 'SourceSelect', FakeDialog)
    monkeypatch.setattr(custom_dialogs, 'SourceSelectWindow', FakeWindow)

    monkeypatch.setattr(native_support, 'return_anchor_available', lambda: False)
    assert custom_dialogs.source_select({'title': 'Movie'}, 'source_select.xml', []) is True
    assert created[-1][0] == 'dialog'

    monkeypatch.setattr(native_support, 'return_anchor_available', lambda: True)
    assert custom_dialogs.source_select({'title': 'Movie'}, 'source_select.xml', []) is True
    assert created[-1][0] == 'window'

    # Guarded EOF next-episode picker stays on SourceSelect modal dialog.
    monkeypatch.setattr('lib.utils.player.next_source_picker.picker_note', lambda *a: None)
    assert custom_dialogs.source_select({'_next_picker_context': {'x': 1}}, 'source_select.xml', []) is True
    assert created[-1][0] == 'dialog'


def test_custom_dialogs_source_select_handles_active_modal_dialogs_and_refused_activation(monkeypatch):
    import sys
    created = []
    builtins = []
    modal_state = {'active': True, 'busy': True}

    def fake_cond(expr):
        if expr == 'System.HasActiveModalDialog':
            return modal_state['active']
        if 'busydialog' in expr:
            return modal_state['busy']
        return False

    def fake_exec(cmd, block=False):
        builtins.append(cmd)
        if 'busydialog' in cmd and modal_state.get('clear_on_close', True):
            modal_state['busy'] = False
            modal_state['active'] = False

    class FakeDialog:
        def __init__(self, *args, **kwargs):
            created.append(('dialog', args, kwargs))
            self.source_session = None
            self.source_pump = None
        def doModal(self):
            created[-1] = ('dialog_modal', self.source_session, self.source_pump)
            return True

    class FakeWindow:
        refuse = False
        def __init__(self, *args, **kwargs):
            created.append(('window', args, kwargs))
            self._activation_refused = False
            self.source_session = None
            self.source_pump = None
        def doModal(self):
            if self.refuse:
                self._activation_refused = True
                return False
            return True

    monkeypatch.setattr(custom_dialogs, 'SourceSelect', FakeDialog)
    monkeypatch.setattr(custom_dialogs, 'SourceSelectWindow', FakeWindow)
    monkeypatch.setattr(custom_dialogs, 'sleep', lambda ms: None)
    monkeypatch.setattr(native_support, 'return_anchor_available', lambda: True)
    monkeypatch.setattr(sys.modules['xbmc'], 'getCondVisibility', fake_cond, raising=False)
    monkeypatch.setattr(sys.modules['xbmc'], 'executebuiltin', fake_exec, raising=False)

    # 1. Transient DialogBusy gets force-closed, allowing WindowXML (13001) to open.
    modal_state.update(active=True, busy=True, clear_on_close=True)
    assert custom_dialogs.source_select({'title': 'Movie'}, 'source_select.xml', []) is True
    assert created[-1][0] == 'window'
    assert 'Dialog.Close(busydialog,true)' in builtins

    # 2. Persistent modal dialog falls back to WindowXMLDialog instead of refusing 13001.
    modal_state.update(active=True, busy=False, clear_on_close=False)
    sess, pump = object(), object()
    assert custom_dialogs.source_select({'title': 'Movie'}, 'source_select.xml', [], source_session=sess, source_pump=pump) is True
    assert created[-1] == ('dialog_modal', sess, pump)

    # 3. Late activation refusal in SourceSelectWindow falls back to WindowXMLDialog with live session/pump.
    modal_state.update(active=False, busy=False)
    FakeWindow.refuse = True
    assert custom_dialogs.source_select({'title': 'Movie'}, 'source_select.xml', [], source_session=sess, source_pump=pump) is True
    assert created[-2][0] == 'window'
    assert created[-1] == ('dialog_modal', sess, pump)


def test_source_select_window_exits_on_refused_activation_without_cancelling_session(monkeypatch):
    import sys

    now = [100.0]
    class FakeMonitor:
        def abortRequested(self):
            return False
        def waitForAbort(self, delay):
            now[0] += max(delay, 0.5)
            return False

    class FakePump:
        cancelled = 0
        def cancel(self):
            self.cancelled += 1

    class FakePlaybackClient:
        def read_snapshot(self):
            return {'generation': 1, 'state': 'idle'}

    monkeypatch.setattr(ui, 'monotonic', lambda: now[0])
    monkeypatch.setattr(sys.modules['xbmc'], 'Monitor', FakeMonitor, raising=False)
    monkeypatch.setattr('lib.native_support.available', lambda: True)

    session = _FakeSession([])
    pump = FakePump()
    win = ui.SourceSelectWindow(
        'source_select.xml',
        '/tmp',
        item_information={'title': 'Movie'},
        sources=[],
        uncached=[],
        playback_client=FakePlaybackClient(),
    )
    win.source_session = session
    win.source_pump = pump
    # Simulate Kodi refusing ActivateWindow(13001): show() returns without firing onInit().
    win.show = lambda: None

    assert win.doModal() is False
    assert win._activation_refused is True
    assert session.cancelled == 0
    assert pump.cancelled == 0


def test_source_select_window_back_during_background_playback_leaves_13001_to_caller(monkeypatch):
    import sys

    builtins = []
    monkeypatch.setattr(sys.modules['xbmc'], 'executebuiltin', lambda cmd, *a: builtins.append(cmd), raising=False)
    monkeypatch.setattr(ui.xbmcgui, 'getCurrentWindowId', lambda: 13001, raising=False)

    win = ui.SourceSelectWindow(
        'source_select.xml',
        '/tmp',
        item_information={'title': 'Movie'},
        sources=[],
        uncached=[],
    )
    win._anchor_shown = True
    win._anchor_window_id = 13001
    win._caller_window_id = 10025
    win._selection_locked = True
    action = SimpleNamespace(getId=lambda: ui.ACTION_NAV_BACK)
    win.onAction(action)
    assert win._anchor_user_closed is True
    assert builtins == ['ActivateWindow(10025)']


def test_player_monitor_tick_pumps_kodi_callbacks_while_waiting(monkeypatch):
    import importlib.util
    from pathlib import Path
    import sys
    from threading import Event

    monkeypatch.setattr(sys.modules['xbmc'], 'Player', type('Player', (), {}))
    path = Path(__file__).resolve().parents[2] / 'addons/plugin.video.bobbi/lib/native_player.py'
    spec = importlib.util.spec_from_file_location('return_anchor_native_player', path)
    native_player = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(native_player)

    sleeps = []
    now = [100.0]
    wake = Event()

    def fake_sleep(ms):
        sleeps.append(ms)
        now[0] += 0.25

    monkeypatch.setattr(native_player, 'sleep', fake_sleep)
    monkeypatch.setattr(native_player, 'monotonic', lambda: now[0])

    player = native_player.JacktookPLayer.__new__(native_player.JacktookPLayer)
    player._monitor_wake = wake
    wake.wait = lambda timeout=None: False
    player._wait_monitor_tick()
    assert len(sleeps) >= 4 and all(ms == 1 for ms in sleeps)


class _FakeListItem:
    def __init__(self, label='', **kw):
        self.label = label
        self.props = {}
    def getLabel(self): return self.label
    def setLabel(self, label): self.label = label
    def getProperty(self, key): return self.props.get(key, '')
    def setProperty(self, key, value): self.props[key] = value
    def setProperties(self, values): self.props.update(values)


class _FakeControlList(ui.xbmcgui.ControlList if hasattr(ui.xbmcgui, 'ControlList') else object):
    def __init__(self):
        self.items = []
        self.selected = 0
        self.reset_calls = 0
    def reset(self): self.reset_calls += 1; self.items.clear(); self.selected = 0
    def addItems(self, items): self.items.extend(items)
    def addItem(self, item): self.items.append(item)
    def removeItem(self, pos): self.items.pop(pos)
    def getSelectedItem(self): return self.items[self.selected] if 0 <= self.selected < len(self.items) else None
    def getSelectedPosition(self): return self.selected
    def selectItem(self, pos): self.selected = pos
    def size(self): return len(self.items)


class _FakeSession:
    TERMINAL = {'done'}
    def __init__(self, rows):
        self.rows = list(rows)
        self.epoch = 1
        self.limit = 100
        self.focus_key = None
        self.focus_position = 0
        self.reopened = 0
        self.cancelled = 0
        self.share_reader = None
        self.indexed_transport = None
    def key(self, src): return src.guid
    def status(self): return {'revision': 1, 'cancelled': False, 'confirmed': False, 'providers': {}}
    def focus(self, key, pos): self.focus_key, self.focus_position = key, pos
    def capture(self, epoch, key, collect_siblings=False):
        return next((r for r in self.rows if r.guid == key), None)
    def snapshot(self, full=True, pin_focus=False, after_content_revision=None, previous=None):
        return dict(
            revision=1, content_revision=1, recommended_key=self.rows[0].guid if self.rows else None,
            superseded_count=0, metadata={}, entries=[(r.guid, r) for r in self.rows],
            providers={'mock': {'state': 'done'}},
        )
    def reopen(self): self.reopened += 1
    def cancel(self): self.cancelled += 1


def _make_anchored_harness(monkeypatch, *, sources, scenario_steps):
    """Build a deterministic WindowXML + Kodi GUI harness driving SourceSelectWindow."""
    home_props = {}
    win_props = {}
    gui_state = {
        'current_window': 10025,
        'visible': {},
        'show_calls': 0,
        'super_close_calls': 0,
        'resolver_calls': [],
        'owned_calls': [],
        'anchor': dict(active=False, valid=False, window_id=0, request_id='', invalid_reason=''),
        'anchor_protocol': 1,
        'tick_index': 0,
        'abort': False,
    }

    class FakeHomeWindow:
        def __init__(self, wid=10000): self.wid = wid
        def getProperty(self, k): return home_props.get(k, '')
        def setProperty(self, k, v): home_props[k] = v
        def clearProperty(self, k): home_props.pop(k, None)

    class FakeMonitor:
        def abortRequested(self): return gui_state['abort']
        def waitForAbort(self, timeout=0.0):
            idx = gui_state['tick_index']
            gui_state['tick_index'] += 1
            if idx < len(scenario_steps):
                scenario_steps[idx](gui_state, harness['window'])
            elif idx > len(scenario_steps) + 5:
                gui_state['abort'] = True
            return gui_state['abort']

    monkeypatch.setattr(native_support, 'available', lambda: True)
    monkeypatch.setattr(native_support, 'return_anchor_available', lambda: True)
    monkeypatch.setattr(ui.xbmcgui, 'Window', FakeHomeWindow)
    monkeypatch.setattr(ui.xbmcgui, 'ListItem', _FakeListItem)
    monkeypatch.setattr(ui.xbmcgui, 'ControlList', _FakeControlList)
    monkeypatch.setattr(ui.xbmcgui, 'getCurrentWindowId', lambda: gui_state['current_window'], raising=False)
    monkeypatch.setattr(ui.xbmc, 'Monitor', FakeMonitor)
    monkeypatch.setattr(ui.xbmc, 'getSkinDir', lambda: 'skin.bobbi.cinema')
    monkeypatch.setattr(ui.xbmc, 'getCondVisibility',
                        lambda cond: gui_state['visible'].get(cond, False))
    monkeypatch.setattr(ui.xbmc, 'getInfoLabel',
                        lambda expr: win_props.get(expr, ''))
    monkeypatch.setattr(ui, 'get_random_color', lambda v, **kw: v)
    monkeypatch.setattr(ui, 'get_property', lambda k: home_props.get(k, ''))
    monkeypatch.setattr(ui, 'set_property', lambda k, v: home_props.__setitem__(k, v))
    monkeypatch.setattr(ui, 'notification', lambda *a, **kw: None)
    monkeypatch.setattr(ui.cache, 'get', lambda *a: {})
    monkeypatch.setattr('bobbi_platform.source_libraries.capture_context', lambda: None)
    monkeypatch.setattr('bobbi_platform.prepared_sessions.capture', lambda info: None)
    monkeypatch.setattr('lib.clients.tmdb.frontend_metadata.source_window', lambda info: {})
    monkeypatch.setattr('lib.clients.tmdb.frontend_metadata.flush', lambda: None)

    # Track BaseRegularWindow.show() and close() calls strictly.
    def fake_show(self):
        gui_state['show_calls'] += 1
        gui_state['current_window'] = 13000
        gui_state['visible']['Window.IsVisible(13000)'] = True
        win_props['Window(13000).Property(AM6B.SourceAnchorToken)'] = self._anchor_token
        self.onInit()

    def fake_super_close(self):
        gui_state['super_close_calls'] += 1
        gui_state['current_window'] = 10025
        gui_state['visible']['Window.IsVisible(13000)'] = False
        gui_state['anchor']['active'] = False
        gui_state['anchor']['valid'] = False
        gui_state['anchor']['invalid_reason'] = 'WINDOW_LEFT'

    monkeypatch.setattr(ui.BaseRegularWindow, 'show', fake_show)
    monkeypatch.setattr(ui.BaseRegularWindow, 'close', fake_super_close)
    monkeypatch.setattr(ui.BaseRegularWindow, 'setProperty', lambda self, k, v: win_props.__setitem__(f'self.{k}', v))
    monkeypatch.setattr(ui.BaseRegularWindow, 'getProperty', lambda self, k: win_props.get(f'self.{k}', ''))
    monkeypatch.setattr(ui.BaseRegularWindow, 'setFocus', lambda self, ctrl: None)
    monkeypatch.setattr(ui.BaseRegularWindow, 'setFocusId', lambda self, cid: None)

    list_ctrl = _FakeControlList()
    qual_ctrl = _FakeControlList()
    monkeypatch.setattr(ui.BaseRegularWindow, 'getControl',
                        lambda self, cid: list_ctrl if cid == 1000 else qual_ctrl)

    epoch = [0]
    boot_id = uuid4().hex

    def playback_call(message, timeout=0.3):
        op = message['operation']
        if op == 'snapshot':
            return dict(boot_id=boot_id, epoch=epoch[0], desired=None, observed=None, terminal=None)
        if op == 'select':
            epoch[0] += 1
            return dict(boot_id=boot_id, epoch=epoch[0],
                        desired=dict(request_id=message['request_id'], cancelled=False))
        if op == 'return_anchor_state':
            return dict(protocol=gui_state['anchor_protocol'], anchor=deepcopy(gui_state['anchor']))
        raise AssertionError(f'unexpected playback op {op}')

    win = ui.SourceSelectWindow(
        'source_select.xml',
        '/addon',
        item_information={'title': 'Sintel', 'mode': 'movies', 'ids': {'tmdb_id': '45745'}},
        sources=sources,
        playback_client=Client(playback_call),
    )
    win.source_session = _FakeSession(sources)
    win.source_pump = SimpleNamespace(retry_candidates=lambda: [], cancel=lambda: None)
    harness = dict(window=win, state=gui_state, list_ctrl=list_ctrl, qual_ctrl=qual_ctrl,
                   home_props=home_props, win_props=win_props)
    return harness


def _src(guid, title, quality='1080p'):
    return TorrentStream(type='Torrent', guid=guid, title=title, size=1024, quality=quality, indexer='Nyaa')


def test_source_select_window_scenario_a_stop_returns_to_second_row_preserves_filter_and_allows_repick(monkeypatch):
    rows = [
        _src('k1', 'Sintel.2010.2160p.mkv', '2160p'),
        _src('k2', 'Sintel.2010.1080p.First.mkv', '1080p'),
        _src('k3', 'Sintel.2010.1080p.Second.mkv', '1080p'),
    ]
    picked_events = []
    resets_before_stop = {}

    def step_pick_second(state, win):
        # Apply quality filter '1080p' -> rows ['k2', 'k3'], select 2nd filtered row ('k3' at pos 1).
        win._change_filter('quality_tab', '1080p')
        assert [s.guid for s in win.list_sources] == ['k2', 'k3']
        win.display_list.selectItem(1)
        resets_before_stop['list'] = h['list_ctrl'].reset_calls
        resets_before_stop['qual'] = h['qual_ctrl'].reset_calls
        win._handle_select_action(1000)

    def step_settle_after_stop(state, win):
        # Simulate Kodi GUI thread transitioning 12005 -> 13000 during the settle tick.
        assert state['current_window'] == 12005
        state['current_window'] = 13000
        win.onInit()

    def step_verify_returned_and_repick(state, win):
        # Must still be filtered to 1080p and focused on 'k3' (index 1).
        assert win.filter_applied is True
        assert [s.guid for s in win.list_sources] == ['k2', 'k3']
        assert win.display_list.getSelectedPosition() == 1
        assert win.display_list.getSelectedItem().getProperty('source_key') == 'k3'
        assert win._resolution_answered is True
        # Now pick first 1080p row ('k2' at pos 0).
        win.display_list.selectItem(0)
        win._handle_select_action(1000)

    def step_verify_second_return_and_back(state, win):
        assert win.display_list.getSelectedPosition() == 0
        assert win.display_list.getSelectedItem().getProperty('source_key') == 'k2'
        # Press Back while 13000 is foreground -> closes cleanly.
        win.onAction(SimpleNamespace(getId=lambda: 92))

    h = _make_anchored_harness(
        monkeypatch,
        sources=rows,
        scenario_steps=[
            step_pick_second,
            step_settle_after_stop,
            step_verify_returned_and_repick,
            step_verify_second_return_and_back,
        ],
    )

    class FakeResolver:
        def __init__(self, xml, loc, *, source, playback_client, item_information, **kw):
            self.source = source
            self.item_information = item_information
            self.error_message = ''
            self.share_failure = None
            self.resolution_answered = True
            self.user_cancelled = False
            self.startup_failure_category = None
            self.playback_info = None
            self.preparation_intent = None
            self.natural_continuation = False
        def doModal(self, force_pack=False):
            picked_events.append((
                self.source.guid,
                self.item_information.get('_return_window_id'),
                self.item_information.get('direct_playback_handoff', False),
            ))
            # Native C++ armed return anchor when switching 13000 -> 12005.
            h['state']['anchor'] = dict(
                active=True, valid=True, window_id=13000,
                request_id=self.item_information['request_id'], invalid_reason='',
            )
            if len(picked_events) == 1:
                # Simulate slight thread jitter: still on 12005 when monitor exits; next tick lands on 13000.
                h['state']['current_window'] = 12005
            else:
                # Immediate GUI transition on Stop.
                h['state']['current_window'] = 13000
                h['window'].onInit()
            return True

    monkeypatch.setattr(ui, 'ResolverWindow', FakeResolver)
    result = h['window'].doModal()
    assert result is False  # Exited via user Back after returning to picker.
    assert picked_events == [('k3', 13000, False), ('k2', 13000, True)]
    assert h['state']['show_calls'] == 1  # Never re-showed WindowXML.
    assert h['state']['super_close_calls'] == 1  # Closed once on foreground Back.
    assert h['home_props'].get('bobbi.source_anchor.active') == ''
    # Zero reset() flicker on ControlList 1000 or 1300 across both Stop re-entries!
    assert h['list_ctrl'].reset_calls == resets_before_stop['list']
    assert h['qual_ctrl'].reset_calls == resets_before_stop['qual']


def test_source_select_window_repopulates_if_kodi_unloaded_controls_on_reentry(monkeypatch):
    rows = [_src('k1', 'A.1080p.mkv'), _src('k2', 'B.1080p.mkv')]

    def step_pick(state, win):
        win.display_list.selectItem(1)
        win._handle_select_action(1000)

    def step_verify_repopulated_and_back(state, win):
        assert win.display_list.size() == 2
        assert win.display_list.getSelectedPosition() == 1
        assert win.display_list.getSelectedItem().getProperty('source_key') == 'k2'
        win.onAction(SimpleNamespace(getId=lambda: 92))

    h = _make_anchored_harness(monkeypatch, sources=rows, scenario_steps=[step_pick, step_verify_repopulated_and_back])

    class UnloadResolver:
        def __init__(self, xml, loc, *, source, playback_client, item_information, **kw):
            self.item_information = item_information
            self.error_message = ''
            self.share_failure = None
            self.resolution_answered = True
            self.user_cancelled = False
            self.startup_failure_category = None
            self.playback_info = None
            self.preparation_intent = None
            self.natural_continuation = False
        def doModal(self, force_pack=False):
            h['state']['anchor'] = dict(active=True, valid=True, window_id=13000,
                                        request_id=self.item_information['request_id'], invalid_reason='')
            # Simulate a platform where Kodi cleared ControlList items while hidden.
            h['list_ctrl'].items.clear()
            h['qual_ctrl'].items.clear()
            h['state']['current_window'] = 13000
            h['window'].onInit()
            return True

    monkeypatch.setattr(ui, 'ResolverWindow', UnloadResolver)
    assert h['window'].doModal() is False
    assert h['state']['super_close_calls'] == 1


def test_source_select_window_scenario_b1_takeover_exits_silently_without_close(monkeypatch):
    rows = [_src('k1', 'A.1080p.mkv'), _src('k2', 'B.1080p.mkv')]

    def step_pick(state, win):
        win.display_list.selectItem(1)
        win._handle_select_action(1000)

    h = _make_anchored_harness(monkeypatch, sources=rows, scenario_steps=[step_pick])

    class TakeoverResolver:
        def __init__(self, xml, loc, *, source, playback_client, item_information, **kw):
            self.item_information = item_information
            self.error_message = ''
            self.share_failure = None
            self.resolution_answered = True
            self.user_cancelled = False
            self.startup_failure_category = None
            self.playback_info = None
            self.preparation_intent = None
            self.natural_continuation = False
        def doModal(self, force_pack=False):
            # Independent player B took over and stopped: C++ invalidated anchor & skipped 13000 to 10025.
            h['state']['anchor'] = dict(
                active=False, valid=False, window_id=13000,
                request_id=self.item_information['request_id'],
                invalid_reason='OPEN_SUPERSEDED',
            )
            h['state']['current_window'] = 10025
            return True

    monkeypatch.setattr(ui, 'ResolverWindow', TakeoverResolver)
    assert h['window'].doModal() is True
    assert h['state']['super_close_calls'] == 0  # NEVER calls hidden WindowXML.close()!
    assert h['home_props'].get('bobbi.source_anchor.active') == ''


def test_source_select_window_scenario_b2_hidden_back_and_superseded_token_never_close(monkeypatch):
    rows = [_src('k1', 'A.1080p.mkv')]

    def step_pick(state, win):
        win.display_list.selectItem(0)
        win._handle_select_action(1000)

    h = _make_anchored_harness(monkeypatch, sources=rows, scenario_steps=[step_pick])

    class SupersededResolver:
        def __init__(self, xml, loc, *, source, playback_client, item_information, **kw):
            self.item_information = item_information
            self.error_message = ''
            self.share_failure = None
            self.resolution_answered = True
            self.user_cancelled = False
            self.startup_failure_category = None
            self.playback_info = None
            self.preparation_intent = None
            self.natural_continuation = False
        def doModal(self, force_pack=False):
            # Hidden Back while fullscreen 12005 is active must NOT call super().close().
            h['state']['current_window'] = 12005
            h['window'].onAction(SimpleNamespace(getId=lambda: 92))
            assert h['state']['super_close_calls'] == 0
            # Newer SourceSelectWindow replaced the active anchor token.
            h['home_props']['bobbi.source_anchor.active'] = 'newer-window-token'
            h['state']['anchor'] = dict(
                active=True, valid=True, window_id=13000,
                request_id=self.item_information['request_id'], invalid_reason='',
            )
            h['state']['current_window'] = 13000
            return True

    monkeypatch.setattr(ui, 'ResolverWindow', SupersededResolver)
    assert h['window'].doModal() is True
    assert h['state']['super_close_calls'] == 0
    # Must NOT clobber the newer window's token!
    assert h['home_props']['bobbi.source_anchor.active'] == 'newer-window-token'


@pytest.mark.parametrize('reason,natural_cont', [
    ('TERMINAL_NATURAL_EOF', False),
    ('INSTANCE_CHANGED', False),
    ('', True),
])
def test_source_select_window_scenario_c_natural_eof_and_continuation_never_resume(monkeypatch, reason, natural_cont):
    rows = [_src('k1', 'Ep1.1080p.mkv')]

    def step_pick(state, win):
        win.display_list.selectItem(0)
        win._handle_select_action(1000)

    h = _make_anchored_harness(monkeypatch, sources=rows, scenario_steps=[step_pick])

    class ContinuationResolver:
        def __init__(self, xml, loc, *, source, playback_client, item_information, **kw):
            self.item_information = item_information
            self.error_message = ''
            self.share_failure = None
            self.resolution_answered = True
            self.user_cancelled = False
            self.startup_failure_category = None
            self.playback_info = None
            self.preparation_intent = None
            self.natural_continuation = natural_cont
        def doModal(self, force_pack=False):
            h['state']['anchor'] = dict(
                active=not bool(reason),
                valid=not bool(reason),
                window_id=13000,
                request_id=self.item_information['request_id'],
                invalid_reason=reason,
            )
            h['state']['current_window'] = 10025 if reason else 13000
            return True

    monkeypatch.setattr(ui, 'ResolverWindow', ContinuationResolver)
    assert h['window'].doModal() is True
    assert h['state']['super_close_calls'] == 0


def test_source_select_window_owned_file_scenario_a_and_b(monkeypatch):
    owned_a = OwnedFile(type='Direct', indexer='Jellyfin', provider='Jellyfin',
                        guid='owned:jellyfin:s:1', title='Film.1080p.mkv', size=2048,
                        indexed_params={'provider': 'jellyfin', 'object_id': '1' * 64}, match={'stamp': '1'})
    owned_b = OwnedFile(type='Direct', indexer='Jellyfin', provider='Jellyfin',
                        guid='owned:jellyfin:s:2', title='Film.720p.mkv', size=1024,
                        indexed_params={'provider': 'jellyfin', 'object_id': '2' * 64}, match={'stamp': '2'})
    calls = []

    def step_pick_second_owned(state, win):
        win.display_list.selectItem(1)
        win._handle_select_action(1000)

    def step_verify_owned_return_and_repick(state, win):
        assert win.display_list.getSelectedPosition() == 1
        assert win.display_list.getSelectedItem().getProperty('source_key') == 'owned:jellyfin:s:2'
        win.display_list.selectItem(0)
        win._handle_select_action(1000)

    h = _make_anchored_harness(
        monkeypatch,
        sources=[owned_a, owned_b],
        scenario_steps=[step_pick_second_owned, step_verify_owned_return_and_repick],
    )

    def fake_play_selected(win, source, *, return_window_id=None, request_sink=None):
        req = uuid4().hex
        if isinstance(request_sink, dict):
            request_sink['request_id'] = req
        calls.append((source.guid, return_window_id))
        if len(calls) == 1:
            # Scenario A: Stop returns to 13000.
            h['state']['anchor'] = dict(active=True, valid=True, window_id=13000, request_id=req, invalid_reason='')
            h['state']['current_window'] = 13000
            win.onInit()
        else:
            # Scenario B1: Takeover invalidates anchor and skips 13000.
            h['state']['anchor'] = dict(active=False, valid=False, window_id=13000, request_id=req,
                                        invalid_reason='OPEN_SUPERSEDED')
            h['state']['current_window'] = 10025
        return True

    monkeypatch.setattr('lib.clients.owned_sources.play_selected', fake_play_selected)
    assert h['window'].doModal() is True
    assert calls == [('owned:jellyfin:s:2', 13000), ('owned:jellyfin:s:1', 13000)]
    assert h['state']['show_calls'] == 1
    assert h['state']['super_close_calls'] == 0


def test_source_select_window_leaving_to_home_exits_silently_without_close(monkeypatch):
    rows = [_src('k1', 'A.1080p.mkv')]

    def step_leave_to_home(state, win):
        # User pressed Home key while picker was idle -> active window becomes 10000.
        state['current_window'] = 10000

    h = _make_anchored_harness(monkeypatch, sources=rows, scenario_steps=[step_leave_to_home])
    assert h['window'].doModal() is False
    assert h['state']['show_calls'] == 1
    assert h['state']['super_close_calls'] == 0
    assert h['home_props'].get('bobbi.source_anchor.active') == ''


def test_native_player_forwards_only_bounded_return_window_id(monkeypatch):
    import ast
    from pathlib import Path
    from threading import Event
    from time import monotonic

    player_path = Path(__file__).resolve().parents[2] / 'addons/plugin.video.bobbi/lib/native_player.py'
    tree = ast.parse(player_path.read_text(encoding='utf-8'))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'JacktookPLayer')
    method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == 'handle_playback_start')
    mod = ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[]))
    ns = dict(
        monotonic=monotonic,
        kodilog=lambda *a, **kw: None,
        set_property=lambda *a, **kw: None,
        xbmc=SimpleNamespace(LOGINFO=1),
    )
    exec(compile(mod, str(player_path), 'exec'), ns)
    handle_playback_start = ns['handle_playback_start']

    for raw_rwid, expected_key in [(13000, 13000), (13099, 13099), (10025, None), (None, None), ('13000', None)]:
        sent = []
        req = uuid4().hex
        inst = str(uuid4())
        boot_id = uuid4().hex

        def fake_call(msg, timeout=0.3):
            sent.append(deepcopy(msg))
            op = msg['operation']
            if op == 'snapshot':
                return dict(
                    boot_id=boot_id, epoch=1,
                    desired=dict(request_id=req, cancelled=False, fullscreen_requested=False),
                    observed=dict(request_id=req, native_instance=inst, av_started=True),
                )
            if op == 'request_fullscreen':
                return {'queued': True}
            if op == 'confirm_fullscreen':
                return {'confirmed': True}
            raise AssertionError(f'unexpected op {op}')

        p = SimpleNamespace(
            playback_session_id=req,
            _cinema_cancel=Event(),
            _owner_context=dict(boot_id=boot_id, epoch=1, request_id=req),
            playback_client=Client(fake_call),
            data=dict(selection_policy='exact', ids={}, tv_data={}),
            _media_started=True,
            _start_notified=True,
            _presentation_loading_retired=True,
            _presentation_deadline=monotonic() + 3.0,
            _presentation_attempts=0,
            _presentation_next_at=0.0,
            on_started=None,
            on_handoff=None,
            on_presentation_deferred=None,
            isPlayingVideo=lambda: True,
        )
        p._record_cinema_handoff = lambda phase: None
        p._confirm_cinema_fullscreen = lambda s, c: True
        if raw_rwid is not None:
            p.data['_return_window_id'] = raw_rwid

        assert handle_playback_start(p) is True
        fs_msgs = [m for m in sent if m['operation'] == 'request_fullscreen']
        assert len(fs_msgs) == 1
        if expected_key is None:
            assert 'return_window_id' not in fs_msgs[0]
        else:
            assert fs_msgs[0]['return_window_id'] == expected_key


def test_owned_sources_and_pan_playback_forward_return_window_id_and_request_sink(monkeypatch):
    from lib import pan_playback
    from lib.clients import owned_sources

    captured_play = {}

    def fake_play(params, reservation=None, **kw):
        captured_play['ticket'] = params['ticket']
        captured_play['reservation'] = deepcopy(reservation)
        return True

    expected = dict(provider='jellyfin', account_id='jellyfin:' + 'a' * 64,
                    authenticated=True, epoch=0, source_id='1' * 32, generation='2' * 64)
    binding = SimpleNamespace(is_current=lambda: True, require_current=lambda: None, root=lambda *a: None)
    boot_id = str(uuid4())

    def rpc_call(action, body, timeout=3):
        if action == 'pan_status':
            return {'providers': [{'provider': 'jellyfin', 'account': expected}]}
        if action == 'catalog_prepare_play':
            return {'ticket': body['request_id']}
        raise AssertionError(f'unexpected rpc {action}')

    def pb_call(msg, timeout=0.3):
        if msg['operation'] == 'select':
            return dict(boot_id=boot_id, epoch=2, desired=dict(request_id=msg['request_id'], cancelled=False))
        return dict(boot_id=boot_id, epoch=1, desired=None)

    monkeypatch.setattr(pan_playback, 'play', fake_play)
    monkeypatch.setattr(pan_playback, '_history_record', lambda *a: None)
    monkeypatch.setattr(pan_playback, '_prepare_ticket', lambda *a: True)
    monkeypatch.setattr('lib.utils.views.personal_catalog.account_for', lambda params, accounts: expected)
    monkeypatch.setattr('bobbi_core.server_ref.resumable', lambda acc: False)

    win = SimpleNamespace(
        _native_owner=True,
        _control_snapshot=dict(boot_id=boot_id, epoch=1, desired=None, observed=None),
        source_session=SimpleNamespace(indexed_transport=(binding, Client(pb_call), rpc_call)),
    )
    src = OwnedFile(
        type='Direct', indexer='Jellyfin', provider='Jellyfin',
        guid='owned:jellyfin:s:1', title='Film.mkv', size=100,
        indexed_params={'provider': 'jellyfin', 'object_id': 'a' * 64}, match={'stamp': '1'},
    )
    sink = {}
    assert owned_sources.play_selected(win, src, return_window_id=13000, request_sink=sink) is True
    assert len(sink['request_id']) == 32
    assert captured_play['ticket'] == sink['request_id']
    assert captured_play['reservation']['return_window_id'] == 13000


@pytest.mark.parametrize('bad', [True, 1.0, '1', 0, None])
def test_resident_anchor_protocol_requires_integer_one(monkeypatch, bad):
    monkeypatch.setattr('bobbi_platform.runtime.call', lambda *a, **kw:
                        {'playback_adapter': 'native', 'return_anchor_protocol': bad})
    monkeypatch.setattr('bobbi_platform.kodi.rpc', lambda *a: pytest.fail('explicit resident status'))
    assert native_support.available() is True
    assert native_support.return_anchor_available() is False


@pytest.mark.parametrize('anchor,expiry', [(1, 30), (0, 2)])
def test_startup_fallback_shares_one_probe_but_rechecks_resident(monkeypatch, anchor, expiry):
    tick, calls, statuses = [100.0], [], []
    state = {'playback_adapter': 'starting'}
    kodi = _rpc_for(STANDARD_METHODS | NATIVE_METHODS, _FakeNative(return_anchor_protocol=anchor).state())

    def status(action, body, timeout):
        statuses.append((action, timeout))
        return state

    def rpc(method, params):
        calls.append(method)
        return kodi(method, params)

    monkeypatch.setattr('bobbi_platform.runtime.call', status)
    monkeypatch.setattr('bobbi_platform.kodi.rpc', rpc)
    monkeypatch.setattr(native_support, 'time', SimpleNamespace(monotonic=lambda: tick[0]))
    monkeypatch.setattr(native_support, '_fallback', None)
    assert native_support.return_anchor_available() is bool(anchor)
    assert native_support.available()
    assert calls == ['Application.GetProperties', 'JSONRPC.Introspect', 'Player.BobiState']
    state.update(playback_adapter='standard')
    assert not native_support.available() and not native_support.return_anchor_available()
    state.update(playback_adapter='starting')
    tick[0] += expiry - .01
    assert native_support.return_anchor_available() is bool(anchor)
    assert len(calls) == 3
    tick[0] += .02
    assert native_support.return_anchor_available() is bool(anchor)
    assert len(calls) == 6
    assert statuses == [('status', .25)] * 6
