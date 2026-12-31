"""Manual entry handoff to existing owners; fake Kodi, no playback claims."""
from copy import deepcopy
import ast
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'addons/script.module.bobbi.core/lib'))
from bobbi_platform import pan_stream
from bobbi_platform.pan_accounts import PanError


@pytest.fixture
def entry(monkeypatch, tmp_path):
    state = SimpleNamespace(calls=[], played=[], notices=[], errors=[], cancel=False, fail=None)
    state.expected = dict(provider='quark', account_id='quark:'+'f'*64, epoch=1, authenticated=True)
    state.file = dict(file_id='f1', name='movie.mkv', size=8, directory=False)
    state.ticket = 'a'*32
    state.body = pan_stream.body('quark', state.file, state.ticket)
    progress = SimpleNamespace(create=lambda *a: None, close=lambda: None, iscanceled=lambda: state.cancel)
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(Monitor=lambda: SimpleNamespace(
        abortRequested=lambda: False, waitForAbort=lambda seconds: False)))
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(DialogProgress=lambda: progress,
        Dialog=lambda: SimpleNamespace(ok=lambda *a: state.errors.append(a), notification=lambda *a: state.notices.append(a))))
    class Player:
        def __init__(self, *, cancel_event, prepared_session, host_call):
            assert prepared_session is None
            assert callable(host_call)
            state.player_host = host_call
            self._resolution_answered = False

        def run(self, data):
            state.played.append(deepcopy(data))
            self._resolution_answered = True

    monkeypatch.setitem(sys.modules, 'lib.stock_player', SimpleNamespace(JacktookPLayer=Player))
    from bobbi_platform import playback_client
    spec = importlib.util.spec_from_file_location('pan_play_entry', ROOT/'addons/plugin.video.bobbi/lib/pan_playback.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    def call(action, body, **kw):
        state.calls.append((action, deepcopy(body)))
        if action == 'standard_playback':
            assert body['operation'] in ('select', 'cancel')
            return dict(request_id=body['request_id'])
        if action == 'pan_claim_play':
            return dict(request_id=state.ticket, account=state.expected, selected=state.file,
                        **getattr(state, 'claim_extra', {}))
        if action == 'pan_open_stream':
            if state.fail: raise state.fail
            return dict(state='ready', request_id=state.ticket, account=state.expected, bytes=8,
                guid=state.body['guid'], media=state.body['media'],
                url='http://127.0.0.1:12345/stream/'+'b'*32+'/video.mkv')
        return {}
    # This test seam is the captured Host callback, not a production global.
    monkeypatch.setattr(module, 'call', call, raising=False)
    state.binding = SimpleNamespace(require_current=lambda: None, is_current=lambda: True, root=lambda *args: tmp_path)
    monkeypatch.setattr(playback_client, 'capture_transport', lambda: (
        state.binding, None, lambda *args, **kw: module.call(*args, **kw)))
    monkeypatch.setitem(sys.modules, 'lib.db.pickle_db', SimpleNamespace(PickleDatabase=lambda root: root))
    state.module = module
    return state


def test_manual_file_keeps_owner_reservation_and_never_invents_tmdb(entry):
    entry.module.play({'ticket': entry.ticket})
    assert len(entry.played) == 1 and not entry.errors
    data = entry.played[0]
    assert data['file_evidence'] == 'USER_CONFIRMED_FILE' and data['ids'] == {} and data['mode'] == 'file'
    assert data['_account'] == entry.expected and data['_ui_reserved_request'] == entry.ticket
    assert data['url'].startswith('http://127.0.0.1:') and 'selected' not in data
    assert data['_pan_locator'] == entry.body['locator'] and data['selection_policy'] == 'exact'
    actions = [a for a, b in entry.calls]
    assert actions.index('standard_playback') < actions.index('pan_open_stream')
    assert 'pan_close_stream' not in actions


def test_back_after_resolution_wins_before_any_player_submission(entry, monkeypatch):
    original = entry.module.call
    def reverse(action, body, **kwargs):
        result = original(action, body, **kwargs)
        if action == 'pan_open_stream':
            entry.cancel = True
        return result
    monkeypatch.setattr(entry.module, 'call', reverse)
    entry.module.play({'ticket': entry.ticket})
    assert not entry.played and not entry.errors
    assert [a for a, b in entry.calls][-2:] == ['pan_close_stream', 'standard_playback']
    assert entry.calls[-1][1]['operation'] == 'cancel'


def test_resolution_failure_never_reselects_or_replays_entry(entry):
    entry.fail = PanError('PAN_ACCOUNT_CHANGED')
    entry.module.play({'ticket': entry.ticket})
    assert not entry.played and len(entry.errors) == 1
    assert [b['operation'] for a, b in entry.calls if a == 'standard_playback'] == ['select', 'cancel']
    assert sum(a == 'pan_open_stream' for a, b in entry.calls) == 1
    assert '账号已切换' in entry.errors[0][1]


def test_failed_selection_is_retired_before_blocking_error_dialog(entry, monkeypatch):
    entry.fail = PanError('PAN_NETWORK_ERROR')
    def show_error(*args):
        # Dialog.ok is modal on Kodi. The original selection and stream must
        # already be retired even if nobody ever acknowledges this message.
        actions = [action for action, _ in entry.calls]
        assert actions.count('pan_close_stream') == 1
        close = next(body for action, body in entry.calls if action == 'pan_close_stream')
        assert close == dict(expected=entry.expected, request_id=entry.ticket)
        action, body = entry.calls[-1]
        assert action == 'standard_playback'
        assert body['operation'] == 'cancel' and body['request_id'] == entry.ticket
        assert len([a for a in actions if a == 'pan_open_stream']) == 1
        entry.errors.append(args)
    monkeypatch.setattr(sys.modules['xbmcgui'], 'Dialog', lambda: SimpleNamespace(ok=show_error))
    entry.module.play({'ticket': entry.ticket})
    assert len(entry.errors) == 1 and not entry.played


@pytest.mark.parametrize('replaced', [False, True])
def test_lost_selection_cancels_the_attempted_request_without_touching_a_newer_intent(entry, monkeypatch, replaced):
    from bobbi_platform.standard_session import StandardSession
    owner = StandardSession(SimpleNamespace(require_current=lambda *a, **kw: None, is_current=lambda _: True))
    original = entry.module.call
    actions, other = [], 'c' * 32
    def dispatch(action, body, **kw):
        if action != 'standard_playback':
            return original(action, body, **kw)
        actions.append((body['operation'], body['request_id']))
        result = owner.dispatch(body)
        if body['operation'] == 'select':
            if replaced:
                owner.select(other, entry.expected)
            raise OSError('selection acknowledgement lost')
        return result
    monkeypatch.setattr(entry.module, 'call', dispatch)
    try:
        assert not entry.module.play(dict(ticket=entry.ticket))
        assert actions == [('select', entry.ticket), ('cancel', entry.ticket)]
        assert owner.current_request(other) is replaced
        assert not owner.current_request(entry.ticket)
        assert not entry.played and 'pan_open_stream' not in [name for name, _ in entry.calls]
    finally:
        owner.close()


def test_lost_player_acknowledgement_is_neither_replayed_nor_revoked(entry, monkeypatch):
    calls = []
    class Player:
        def __init__(self, **kwargs):
            self._resolution_answered = False

        def run(self, data):
            calls.append(data['request_id'])
            self._startup_failure_category = 'submission_unknown'
            raise RuntimeError('player acknowledgement lost')
    monkeypatch.setitem(sys.modules, 'lib.stock_player', SimpleNamespace(JacktookPLayer=Player))
    assert entry.module.play(dict(ticket=entry.ticket)) is False
    assert calls == [entry.ticket] and not entry.errors
    assert [name for name, _ in entry.calls] == ['pan_claim_play', 'standard_playback', 'pan_open_stream']


def test_ticket_for_a_different_account_never_redirects_the_original_reservation(entry):
    original = dict(entry.expected, epoch=entry.expected['epoch'] + 1)
    assert not entry.module.play(dict(ticket=entry.ticket), reservation=dict(account=original, position=0))
    assert not entry.played and 'pan_open_stream' not in [name for name, _ in entry.calls]
    close, = [body for name, body in entry.calls if name == 'pan_close_stream']
    assert close == dict(expected=original, request_id=entry.ticket)


def test_claimed_file_must_describe_the_actual_selection_before_open(entry):
    from bobbi_core.file_ref import from_selected
    entry.claim_extra = dict(file_ref=from_selected(entry.expected, dict(entry.file, file_id='other'), '0'))
    assert not entry.module.play(dict(ticket=entry.ticket))
    assert not entry.played
    assert not any(name == 'pan_open_stream' or body.get('operation') == 'select' for name, body in entry.calls)


def test_route_accepts_only_an_opaque_ticket(entry):
    entry.module.play({'ticket': 'https://evil.test/'})
    assert not entry.calls and not entry.played


def test_history_reuses_pre_reserved_owner_and_real_position_without_reselection(entry):
    from bobbi_core.file_ref import from_selected, locator
    ref = from_selected(entry.expected, entry.file, '0')
    history = dict(file_ref=ref, generation=2, session_id='c' * 32)
    entry.claim_extra = dict(file_ref=ref, history={k: history[k] for k in ('generation', 'session_id')})
    reservation = dict(account=entry.expected,
                       file_ref=ref, position=42)
    entry.module.play({'ticket': entry.ticket}, reservation=reservation)
    assert len(entry.played) == 1 and not entry.errors
    assert not [a for a, b in entry.calls if a == 'standard_playback']
    data = entry.played[0]
    assert data['_file_history'] == history and data['_file_resume_position'] == 42
    assert data['_pan_locator'] == locator(ref)
    assert 'selected' not in data and 'file_ref' not in data


@pytest.mark.parametrize('reason,start_over,expected', [
    ('NATURAL_EOF', False, 0), ('STOP', False, 42), ('STOP', True, 0)])
def test_saved_history_link_uses_current_completion_and_one_explicit_start_position(
        entry, reason, start_over, expected, monkeypatch):
    from bobbi_core.file_ref import from_selected
    ref = from_selected(entry.expected, entry.file, '0')
    entry.claim_extra = {'file_ref': ref}
    monkeypatch.setattr(entry.module, '_history_record', lambda *_:
        dict(file_ref=ref, position=42, completion_reason=reason))
    original = entry.module.call
    def call(action, body, **kwargs):
        if action == 'pan_status':
            return {'providers': [dict(provider='quark', account=entry.expected)]}
        if action == 'pan_prepare_history_play':
            entry.ticket = body['request_id']
            return dict(ticket=entry.ticket)
        return original(action, body, **kwargs)
    monkeypatch.setattr(entry.module, 'call', call)
    entry.module.resume(dict(history_id=ref['id'], start_over='true' if start_over else 'false'))
    assert not entry.errors and len(entry.played) == 1
    data = entry.played[0]
    assert data['_file_resume_position'] == expected
    assert data.get('_bobbi_start_over', False) is (expected == 0)


def test_resume_reserves_before_host_verification_and_cancel_retires_only_that_request(entry, monkeypatch):
    from bobbi_core.file_ref import from_selected
    ref = from_selected(entry.expected, entry.file, '0')
    row = dict(file_ref=ref, position=42)
    monkeypatch.setitem(sys.modules, 'lib.db.file_history', SimpleNamespace(
        FileHistory=lambda *args: SimpleNamespace(get=lambda identifier: row)))
    original = entry.module.call
    def call(action, body, **kwargs):
        if action == 'pan_status':
            entry.calls.append((action, body))
            return {'providers': [dict(provider='quark', account=entry.expected)]}
        if action == 'pan_prepare_history_play':
            entry.calls.append((action, body))
            entry.cancel = True  # Back wins while remote metadata is finishing.
            return dict(ticket=body['request_id'])
        return original(action, body, **kwargs)
    monkeypatch.setattr(entry.module, 'call', call)
    entry.module.resume({'history_id': ref['id']})
    assert not entry.played and not entry.errors
    actions = [a for a, b in entry.calls]
    assert actions.index('standard_playback') < actions.index('pan_prepare_history_play')
    assert 'pan_cancel_operation' in actions and 'pan_close_stream' in actions
    assert 'pan_claim_play' not in actions and actions.count('standard_playback') == 2
    assert entry.calls[-1][1]['operation'] == 'cancel'


def test_personal_listitem_does_not_invent_movie_metadata():
    path = ROOT/'addons/plugin.video.bobbi/lib/utils/general/utils.py'
    node = next(n for n in ast.parse(path.read_text(encoding='utf-8')).body
                if isinstance(n, ast.FunctionDef) and n.name == 'make_listing')
    calls = []
    tag = SimpleNamespace(setTitle=lambda value: calls.append(('title', value)),
                          setMediaType=lambda value: calls.append(('type', value)))
    item = SimpleNamespace(setContentLookup=lambda value: calls.append(('lookup', value)),
        setProperty=lambda *a: calls.append(a), getVideoInfoTag=lambda: tag)
    env = dict(make_list_item=lambda **kw: item,
               set_media_infoTag=lambda *a, **kw: pytest.fail('No movie identity/metadata path'))
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), 'exec'), env)
    data = dict(_pan_file=True, title='My personal video.mkv', mode='file', ids={})
    before = deepcopy(data)
    assert env['make_listing'](data) is item
    assert ('type', 'video') in calls and ('lookup', False) in calls and data == before
