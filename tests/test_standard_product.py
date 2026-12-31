"""Real standard adapter -> ListItem -> callback -> exact continuation chain.

Kodi/player and provider IO are test doubles, not a second hardware certificate.
All player policy, request binding and handoff code are the product modules.
"""
from copy import deepcopy
import importlib.util
from pathlib import Path
import sys
from threading import Event
from types import SimpleNamespace

import pytest

from fake_kodi_host import FakeKodiHost

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def product(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'addons/plugin.video.bobbi'))
    monkeypatch.syspath_prepend(str(ROOT / 'addons/script.module.bobbi.core/lib'))
    state = FakeKodiHost(playing=False, paused=False, item=None, url='', position=0., total=100.,
                            opened=[], subtitles=[], props={}, saved=[], reports=[], switch_checks=[], playback_checks=[])
    class Player:
        def isPlaying(self): return state.playing
        def isPlayingVideo(self): return state.playing
        def getPlayingFile(self): return state.url
        def getPlayingItem(self): return state.item
        def getVideoInfoTag(self): return state.item.tag
        def getTime(self): return state.position
        def getTotalTime(self): return state.total
        def setSubtitles(self, value): state.subtitles.append(value)
        def play(self, url, item): state.opened.append((url, item))
    state.install(monkeypatch,
        kodi=dict(Player=Player, getCondVisibility=lambda name: name == 'Player.Paused' and state.paused),
        plugin=dict(setResolvedUrl=lambda handle, success, item: state.opened.append((item.path, item))))
    spec = importlib.util.spec_from_file_location('standard_product',
        ROOT / 'addons/plugin.video.bobbi/lib/services/standard_playback.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    def trim(eligible, *, playing=False):
        (state.playback_checks if playing else state.switch_checks).append(eligible)
    monkeypatch.setattr(module, 'HistoryWriter', lambda report, profile_root=None: SimpleNamespace(
        save=lambda data: state.saved.append(data), close=lambda: None, trim_when_idle=trim))
    account = {'account_id': '', 'authenticated': False, 'epoch': 0}
    def require(value, authenticated=False):
        if value != account: raise ValueError('STALE_ACCOUNT')
    host = SimpleNamespace(accounts=SimpleNamespace(require_current=require, is_current=lambda v: v == account),
        report=state.reports.append, bind_owner=lambda fn: None, sidecar_candidate=None, stopping=Event())
    host.check_profile = lambda: True
    actor = module.StandardPlayback(host)
    actor.session.next_policy = lambda prefetch: True  # This fixture exercises both opt-in paths.
    clock = [100.]
    actor.session.clock = lambda: clock[0]
    monkeypatch.setattr(module, 'discover', lambda *args: {'file': '/profile/Chinese.ass'})
    yield SimpleNamespace(state=state, actor=actor, module=module, account=account, clock=clock)
    actor.close()


@pytest.fixture
def track_table(product, monkeypatch):
    state = product.state
    from lib.services import startup_tracks
    monkeypatch.setattr(startup_tracks, '_audio', lambda: None)
    monkeypatch.setattr(startup_tracks, 'preferred_subtitle', lambda: 'zho')
    state.table = dict(rows=[dict(index=0,language='eng')], current=0, visible=True, player=1, proof='stable')
    monkeypatch.setattr(startup_tracks, 'snapshot', lambda *a, **kw: deepcopy(state.table))


def selected(product, letter='a'):
    data = dict(request_id=letter*32, _account=deepcopy(product.account), selection_policy='exact',
        url='https://media.example/'+letter+'.mkv', title='Series', tv_data={'season': 1, 'episode': 1},
        mode='tv', file_evidence='AUTO_VERIFIED_FILE')
    product.actor.dispatch(dict(operation='select', request_id=data['request_id'], account=data['_account']))
    return data


def handoff(product, data):
    from bobbi_platform.kodi import standard_handoff
    from bobbi_platform.playback import selected_identity
    result = product.actor.dispatch(dict(operation='register', request_id=data['request_id'], data=data))
    assert result['accepted']
    data['subtitles_path'] = result['subtitles_path']
    identity = selected_identity(data['url'])
    standard_handoff(identity, 12).submit(identity, data)
    url, item = product.state.opened[-1]
    product.state.url, product.state.item, product.state.playing = url, item, True
    product.actor.tick()
    return item


def test_picker_cannot_retire_a_newer_video_that_won_during_the_click(product):
    actor = product.actor
    actor.session.next_loader = None
    handoff(product, selected(product, 'c'))
    assert not actor.dispatch(dict(operation='select', request_id='b'*32,
                                   account=product.account, replace_request='a'*32))
    assert actor.session.current_request('c'*32)
    assert actor.session.current.state == 'playing'


@pytest.mark.parametrize('case', ['replace', 'background', 'changed_item', 'changed_path',
                                  'changed_profile', 'missing_tag', 'late_stop', 'lost_reply'])
def test_picker_stops_only_the_attached_video_once_before_resolving(product, monkeypatch, case):
    from bobbi_platform import kodi, runtime

    actor, state = product.actor, product.state
    actor.session.next_loader = None
    old = selected(product)
    item = handoff(product, old)
    commands = []
    original = actor.session.current
    stopped = []
    actor.seek_gates = [SimpleNamespace(row=original, stop=lambda: stopped.append('old')),
                        SimpleNamespace(row={}, stop=lambda: stopped.append('other'))]

    def send(method, params):
        assert stopped == ['old'] and original.cancel.is_set()
        commands.append((method, params))
        if case == 'lost_reply':
            raise RuntimeError('lost')
        return 'OK'

    monkeypatch.setattr(kodi, 'rpc', send)
    select = dict(operation='select', request_id='b' * 32, account=product.account)
    if case != 'background':
        select['replace_request'] = old['request_id']
    assert runtime._ownership_request('standard_playback', select)
    if case == 'changed_item':
        item.setProperty('bobbi.standard.request', 'd' * 32)
    if case == 'changed_path':
        state.url += '.replacement'
    if case == 'changed_profile':
        actor.host.check_profile = lambda: False
    if case == 'missing_tag':
        item.props.clear()
        item.ids.clear()
    if case == 'late_stop':
        state.playing = False
    assert actor.dispatch(select)['request_id'] == select['request_id']
    assert actor.session.current.state == 'selected'
    expected = [('Player.Stop', {'playerid': 1})] if case in ('replace', 'lost_reply') else []
    assert commands == expected
    assert stopped == ([] if case == 'background' else ['old'])
    actor.seek_gates = []
    assert state.saved[-1]['terminal_reason'] == 'SUPERSEDED'
    assert not state.saved[-1]['completed']
    actor.player.onPlayBackStopped()
    state.playing = False
    actor.tick()
    assert actor.session.current_request(select['request_id'])
    assert commands == expected
    assert len(state.switch_checks) == int(case == 'replace')


def test_actual_item_binds_subtitle_then_observed_eof_opens_exact_next(product, monkeypatch):
    data = selected(product)
    product.actor.dispatch(dict(operation='subtitle_start', request_id=data['request_id'], data=data))
    assert product.actor.subtitle_worker is None
    next_data = dict(data, request_id='b'*32, url='https://media.example/b.mkv', tv_data={'season': 1, 'episode': 2})
    monkeypatch.setattr(product.module, 'next_data', lambda current, cancelled, *, session, host: deepcopy(next_data))
    item = handoff(product, data)
    assert not item.subs
    assert product.state.saved[-1]['terminal_reason'] == 'STARTED'
    assert 'native_instance' not in product.state.saved[-1]
    product.actor.session.worker.join(1)
    product.state.position = 99
    product.actor.tick()
    product.state.playing = False
    product.actor.player.onPlayBackEnded()
    product.actor.tick()
    product.clock[0] += .3
    product.actor.tick()
    assert product.state.opened[-1][0] == next_data['url']
    assert not product.state.opened[-1][1].subs
    assert len(product.state.opened) == 2
    assert product.state.saved[-1]['completed']


@pytest.mark.parametrize('action', ['off', 'selection', 'account'])
def test_late_subtitle_never_auto_applies_over_user_intent(product, track_table, monkeypatch, action):
    event = Event()
    def slow(*args):
        event.wait(2)
        return {'file': '/profile/late.ass'}
    monkeypatch.setattr(product.module, 'discover', slow)
    product.actor.session.next_loader = None
    data = selected(product)
    product.actor.dispatch(dict(operation='subtitle_start', request_id=data['request_id'], data=data))
    item = handoff(product, data)
    assert item.subs == []
    product.clock[0] += 2
    product.actor.tick()
    if action == 'off':
        product.state.table['visible'] = False
    if action == 'selection': selected(product, 'b')
    if action == 'account': product.account['epoch'] += 1
    event.set()
    product.actor.subtitle_worker.join(1)
    product.actor.tick()
    assert product.state.subtitles == []
    reply = product.actor.dispatch(dict(operation='subtitle_candidate', request_id=data['request_id']))
    assert bool(reply) is (action == 'off')


@pytest.mark.parametrize('kind', ['onPlayBackStopped', 'onPlayBackError'])
def test_actual_callback_stop_or_error_does_not_continue(product, kind):
    product.actor.session.next_loader = None
    handoff(product, selected(product))
    product.state.position = 99
    product.actor.tick()
    product.state.playing = False
    getattr(product.actor.player, kind)()
    product.actor.tick()
    product.actor.player.onPlayBackEnded()
    product.clock[0] += 1
    product.actor.tick()
    assert len(product.state.opened) == 1
    assert not product.state.saved[-1]['completed']


def test_history_disk_failure_cannot_stop_observation(product):
    def failed(data): raise OSError('disk')
    product.actor.session.history = failed
    product.actor.session.next_loader = None
    handoff(product, selected(product))
    assert product.actor.session.current.state == 'playing'
    assert product.actor.session.current.history_error


@pytest.mark.parametrize('gap', ['seek', 'av_change', 'missing_token', 'clock', 'unknown_duration', 'pause'])
def test_recent_end_position_cannot_survive_an_unverified_transition(product, monkeypatch, gap):
    actor, state = product.actor, product.state
    actor.session.next_loader = None
    handoff(product, selected(product))
    state.position = 99
    actor.tick()
    if gap == 'seek':
        actor.player.onPlayBackSeek(2000, -97000)
    elif gap == 'av_change':
        actor.player.onAVStarted()
    else:
        if gap == 'missing_token':
            state.item.props.clear()
            state.item.tag.ids.clear()
            actor.player.onAVChange()
        elif gap == 'clock':
            def opening():
                raise RuntimeError('unavailable')
            monkeypatch.setattr(actor.player, 'getTime', opening)
        elif gap == 'unknown_duration':
            state.total = 0
        else:
            state.paused = True
        actor.tick()
    state.playing = False
    actor.player.onPlayBackEnded()
    actor.tick()
    assert [row['terminal_reason'] for row in state.saved] == ['STARTED', 'ERROR']
    assert not state.saved[-1]['completed'] and len(state.opened) == 1


@pytest.mark.parametrize('stop,reason', [('onPlayBackStopped', 'STOP'), ('onPlayBackError', 'ERROR')])
@pytest.mark.parametrize('order', ['before_idle', 'same_tick', 'after_ended'])
def test_end_callback_cannot_outrun_known_failure_or_stop(product, order, stop, reason):
    actor, state = product.actor, product.state
    actor.session.next_loader = None
    handoff(product, selected(product))
    state.position = 99
    actor.tick()
    if order == 'after_ended':
        actor.player.onPlayBackEnded()
    getattr(actor.player, stop)()
    if order == 'before_idle':
        actor.tick()
        product.clock[0] += .1
    state.playing = False
    actor.player.onPlayBackEnded()
    actor.tick()
    assert [row['terminal_reason'] for row in state.saved] == ['STARTED', reason]
    assert not any(row['completed'] for row in state.saved)


@pytest.mark.parametrize('advancing', [False, True])
def test_duplicate_end_after_seek_requires_motion_and_is_delivered_once(product, advancing):
    actor, state = product.actor, product.state
    actor.session.next_loader = None
    handoff(product, selected(product))
    actor.player.onPlayBackSeek(98000, 98000)
    for position in ([98, 98.5, 99] if advancing else [99, 99, 99]):
        product.clock[0] += .5
        state.position = position
        actor.tick()
    state.playing = False
    for _ in range(2):
        actor.player.onPlayBackEnded()
        actor.tick()
    assert [row['terminal_reason'] for row in state.saved] == ['STARTED', 'NATURAL_EOF' if advancing else 'ERROR']


def test_torrent_milestones_are_scoped_and_never_log_paths_or_clock_positions(product, monkeypatch):
    actor, state, messages = product.actor, product.state, []
    monkeypatch.setattr(sys.modules['xbmc'], 'log', lambda msg, level: messages.append((msg, level)), raising=False)
    monkeypatch.setattr(sys.modules['xbmc'], 'LOGDEBUG', 0, raising=False)
    actor.session.next_loader = None
    data = dict(selected(product), _torrent={'file': {'path': 'private.mkv'}})
    product.clock[0] += .2
    handoff(product, data)
    product.clock[0] += .1
    actor.player.onAVStarted()
    actor.tick()
    for _ in range(12):
        state.position += .25
        product.clock[0] += .25
        actor.tick()
    state.playing = False
    actor.player.onPlayBackEnded()
    actor.tick()
    assert [msg.split('event=')[1].split()[0] for msg, _ in messages] == [
        'REGISTERED', 'MATCHED_VIDEO', 'AV_STARTED', 'CLOCK_ADVANCING', 'EARLY_END']
    assert messages[0][0].endswith('elapsed_ms=200')
    assert all(data['request_id'] in msg and level == 0 for msg, level in messages)
    assert 'private' not in str(messages) and 'https' not in str(messages)
    assert not state.saved[-1]['completed']


@pytest.mark.parametrize('version,expected', [('1'*64, True), ('2'*64, False)])
def test_product_next_loader_uses_shared_exact_cloud_policy(product, monkeypatch, version, expected):
    # Only the storage/network boundary is a double. The resident loader uses
    # production next_cloud_data and cannot turn another release into next.
    data = selected(product)
    data.update(ids={'tmdb_id': 1087}, prepared_version_key='1'*64,
                prepared_source_info_hash='a'*40, prepared_resource_id='c'*64)
    row = dict(key='d'*64, season=1, episode=2, state='qualified', title='Release S01E02',
        path='/Series/E02.mkv', prepared_version_key=version, prepared_source_info_hash='a'*40)
    index = dict(mount_root='/media', titles=[dict(kind='tv', tmdb_id=1087, sources=[row])])
    monkeypatch.setitem(sys.modules, 'lib.clients.bobbi_library', SimpleNamespace(
        load_prepared_index=lambda *, session: index, local_path=lambda root, path: root+path))
    monkeypatch.setattr(product.module, 'resolve_selected', lambda data, cancelled, *, session, proof: data)
    result = product.module.next_data(data, lambda: False)
    assert bool(result) == expected
    if expected:
        assert result['tv_data'] == {'season': 1, 'episode': 2}
        assert result['prepared_resource_id'] == 'd'*64
        assert result['url'] == '/media/Series/E02.mkv'
        assert result['request_id'] != data['request_id']
        assert result['_account'] == data['_account']


def ended_with_next(product):
    from test_standard_session import preview
    product.actor.session.next_loader = None
    data = selected(product)
    handoff(product, data)
    product.state.position = 99
    product.actor.tick()
    successor = dict(data, request_id='b'*32, url='https://media.example/b.mkv')
    preview(product.actor.session, successor)
    product.state.playing = False
    product.actor.player.onPlayBackEnded()
    product.actor.tick()
    return data, successor


def test_foreign_video_then_stop_never_resurrects_old_episode(product):
    data, successor = ended_with_next(product)
    product.clock[0] += .1
    product.state.item.props.clear()
    product.state.item.tag.ids.clear()
    product.state.url = 'https://media.example/external.mkv'
    product.state.playing = True
    product.actor.tick()
    assert product.actor.session.current.state == 'retired'
    assert not product.actor.session.handoff_pending
    product.clock[0] += 60
    product.state.playing = False
    product.actor.player.onPlayBackStopped()
    product.actor.tick()
    assert len(product.state.opened) == 1


@pytest.mark.parametrize('gap', ['read_failure', 'empty_path', 'missing_request'])
def test_seek_observation_gap_is_not_foreign_takeover(product, monkeypatch, gap):
    product.actor.session.next_loader = None
    data = selected(product)
    handoff(product, data)
    if gap == 'read_failure':
        def failed(): raise RuntimeError('seek/open transient')
        monkeypatch.setattr(product.actor.player, 'getTime', failed)
    elif gap == 'empty_path': product.state.url = ''
    else:
        product.state.item.props.clear()
        product.state.item.tag.ids.clear()
    product.actor.tick()
    assert product.actor.session.current_request(data['request_id'])
    assert product.actor.session.current.state == 'playing'


@pytest.mark.parametrize('boundary,status', [('item', 'before_submission_failed'),
    ('play', 'submission_unknown')])
def test_successor_exception_stays_in_request_and_host_keeps_running(product, monkeypatch, tmp_path, boundary, status):
    import bobbi_platform.kodi as kodi
    from lib import portable_runtime
    data, successor = ended_with_next(product)
    product.clock[0] += .3
    if boundary == 'play':
        original = sys.modules['xbmc'].Player.play
        def fail(player, url, item):
            original(player, url, item)
            raise RuntimeError('API failed after command may have been sent')
        monkeypatch.setattr(sys.modules['xbmc'].Player, 'play', fail)
    else:
        def fail(*args, **kwargs): raise RuntimeError('ListItem failed before send')
        monkeypatch.setattr(sys.modules['xbmcgui'], 'ListItem', fail)
    # Run the actual resident main/finally; only host IO and monitor are fake.
    state = SimpleNamespace(ticks=0, closed=False, abort=False)
    host = product.actor.host
    host.start = lambda: None
    host.configure_preparation = lambda *a: None
    host.configure_catalog_refresh = lambda *a: None
    host.source_libraries = SimpleNamespace(observe_host=lambda captured: None)
    def tick(): state.ticks += 1
    def close(): state.closed = True
    host.tick, host.close = tick, close
    def wait(seconds):
        state.abort = state.ticks >= 4
        return state.abort
    monkeypatch.setitem(sys.modules, 'bobbi_platform.host', SimpleNamespace(Host=lambda *a, **kw: host))
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(
        translatePath=lambda value: str(tmp_path / value.rsplit('/', 1)[-1])))
    monkeypatch.setitem(sys.modules, 'bobbi_core.runtime_paths', SimpleNamespace(
        configure=lambda *a, **kw: None))
    monkeypatch.setattr(sys.modules['xbmc'], 'Monitor', lambda: SimpleNamespace(abortRequested=lambda: False, waitForAbort=wait), raising=False)
    monkeypatch.setattr(sys.modules['xbmc'], 'LOGINFO', 1, raising=False)
    monkeypatch.setattr(sys.modules['xbmc'], 'log', lambda *a: None, raising=False)
    monkeypatch.setitem(sys.modules, 'lib.services.standard_playback', SimpleNamespace(StandardPlayback=lambda h: product.actor))
    portable_runtime.main(sys.modules['xbmc'].Monitor())
    assert state.abort and state.ticks == 4 and state.closed
    assert product.actor.last_handoff == dict(request_id=successor['request_id'], status=status)
    assert len(product.state.opened) == (2 if boundary == 'play' else 1)
    assert product.state.reports[-1] == 'STANDARD_NEXT_' + status.upper()


@pytest.mark.parametrize('kind,reason', [('onPlayBackStopped', 'STOP'), ('onPlayBackError', 'ERROR')])
def test_callback_just_before_player_turns_idle_is_settled_once(product, kind, reason):
    actor = product.actor
    actor.session.next_loader = None
    handoff(product, selected(product))
    product.state.position = 98.
    actor.tick()
    getattr(actor.player, kind)()
    actor.tick()  # Kodi can deliver the callback before isPlaying changes.
    assert actor.session.current.state == 'playing'
    product.state.playing = False
    product.clock[0] += .1
    actor.tick()
    assert actor.session.current.state == 'retired'
    actor.tick()
    assert [r['terminal_reason'] for r in product.state.saved] == ['STARTED', reason]
    assert not product.state.saved[-1]['completed']


def test_late_stop_does_not_affect_successor_or_future_idle(product):
    actor = product.actor
    actor.session.next_loader = None
    handoff(product, selected(product))
    actor.player.onPlayBackStopped()
    actor.tick()
    handoff(product, selected(product, 'b'))
    product.state.playing = False
    actor.tick()
    assert actor.session.current.state == 'playing'
    assert actor.session.current.request_id == 'b' * 32
    assert all(v['terminal_reason'] != 'STOP' for v in product.state.saved)


def test_retired_session_no_longer_probes_the_account_on_idle_ticks(product):
    actor = product.actor
    actor.session.next_loader = None
    handoff(product, selected(product))
    product.state.playing = False
    actor.player.onPlayBackStopped()
    actor.tick()
    assert actor.session.current.state == 'retired'
    calls = []
    actor.session.accounts.is_current = lambda account: calls.append(account) or True
    for _ in range(10):
        actor.tick()
    assert calls == []


def test_next_item_profile_change_revokes_handoff_and_subtitle_work(product, monkeypatch, tmp_path):
    from bobbi_platform import kodi
    from bobbi_platform.paths import ProfileBinding

    active = [tmp_path / 'A']
    binding = ProfileBinding(lambda addon: active[0] / addon)
    actor = product.actor
    actor.host.check_profile = binding.is_current
    make_item = kodi.make_item

    def switching_item(url, data):
        item = make_item(url, data)
        active[0] = tmp_path / 'B'
        return item

    monkeypatch.setattr(kodi, 'make_item', switching_item)
    data = selected(product)
    actor.open_next(data)
    assert actor.last_handoff['status'] == 'cancelled'
    assert not product.state.opened
    assert actor.session.current.state == 'retired'
    assert actor.subtitle_worker is None

def test_stable_video_observation_never_polls_swig_item(product, monkeypatch):
    actor = product.actor
    actor.session.next_loader = None
    reads = []
    monkeypatch.setattr(actor.player, 'getPlayingItem', lambda: reads.append(True) or product.state.item)
    handoff(product, selected(product))
    for _ in range(600):
        actor.tick()
    assert len(reads) == 1
    actor.player.onAVChange()
    actor.tick()
    actor.tick()
    assert len(reads) == 2
    product.state.url += '.other'
    actor.tick()
    assert len(reads) == 3

@pytest.mark.parametrize('name', ['sc','tc','简日','繁日','中字','双语','雙語','gb','big5'])
def test_late_embedded_full_track_beats_external_and_respects_off(product, track_table, monkeypatch, name):
    from bobbi_platform import kodi
    commands = []
    monkeypatch.setattr(kodi, 'rpc', lambda *args: commands.append(args))
    product.actor.session.next_loader = None
    product.state.table.update(rows=[], visible=False, current=None)
    handoff(product, selected(product))
    product.actor.subtitle_worker.join(1)
    product.actor.player.onAVStarted()
    product.clock[0] += 1
    product.state.table.update(current=0, rows=[dict(index=0,language='eng',isdefault=False),
        dict(index=1,name='简体',isforced=True),dict(index=2,language='und',name=name)])
    product.actor.player.onAVChange()
    product.actor.tick()
    product.clock[0] += 2
    product.actor.tick()
    assert commands == [('Player.SetSubtitle',dict(playerid=1,subtitle=2,enable=True))]
    assert product.actor.subtitle_worker is None


def test_disabled_automation_never_starts_provider(product, track_table,monkeypatch):
    from lib.services import startup_tracks
    monkeypatch.setattr(startup_tracks,'preferred_subtitle',lambda: None)
    product.actor.session.next_loader = None
    handoff(product,selected(product))
    product.clock[0] += 3
    product.actor.tick()
    assert product.actor.subtitle_worker is None
