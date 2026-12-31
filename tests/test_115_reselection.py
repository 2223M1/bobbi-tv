"""One 115 file, real history queue and storage, controlled Kodi observations."""
from copy import deepcopy
import sys
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest

from bobbi_core.file_ref import from_selected, locator
from bobbi_platform.host import Host
from bobbi_platform.pan_accounts import PanError
from bobbi_platform.standard_session import StandardSession
from fake_kodi_host import ListItem
from test_file_history_results import adapter
from test_pan_115_personal import SELECTED, database, drive, entry, history, module, playback


@pytest.fixture
def room(tmp_path, drive, database, entry, monkeypatch, request):
    storage, _ = database
    ref = from_selected(drive.expected, SELECTED, '42')
    files = history.FileHistory(storage.PickleDatabase(profile_root=tmp_path))
    host = Host(tmp_path, plugin_root=tmp_path, file_history=files)
    host.accounts, host.pans = drive.legacy, drive.pans
    # The resolver runs through original-file verification, with no media listener.
    server = SimpleNamespace(server_port=12345, publish=lambda *_: None)
    drive.pans.gateway = SimpleNamespace(attach=lambda *_: server, detach=lambda *_: None)
    resident = module('resident', 'addons/plugin.video.bobbi/lib/services/standard_playback.py')
    writer = resident.HistoryWriter(entry.errors.append, profile_root=tmp_path)
    owner = StandardSession(drive.pans.accounts, history=writer.save)
    host.playback = SimpleNamespace(history=writer, close=writer.close)
    host.bind_owner(owner.dispatch)
    host._owner_request = owner.dispatch
    state = SimpleNamespace(host=host, writer=writer, owner=owner, files=files, ref=ref, entry=entry,
                            pending=Event(), release=Event(), choice=0, rejected=[], writes=[], prompts=[])
    persist = adapter(monkeypatch)

    def save(data, database):
        if data['terminal_reason'] != 'STARTED':
            state.pending.set()
            assert state.release.wait(5)
        return persist(data, database, result_sink=lambda result: state.writes.append(result['disposition']))

    def rpc(action, body, **kw):
        return owner.dispatch(body) if action == 'standard_playback' else host.dispatch(action, body)

    monkeypatch.setattr(entry.module, 'call', rpc)
    monkeypatch.setattr(sys, 'argv', ['plugin://plugin.video.bobbi/', '19'])
    monkeypatch.setitem(sys.modules, 'lib.db.pickle_db', storage)
    monkeypatch.setitem(sys.modules, 'lib.utils.general.utils', SimpleNamespace(set_watched_file=save))
    monkeypatch.setattr(sys.modules['xbmcgui'], 'ListItem', ListItem, raising=False)
    monkeypatch.setattr(sys.modules['xbmcgui'], 'Dialog', lambda: SimpleNamespace(
        select=lambda title, options: state.prompts.append(options) or state.choice))
    monkeypatch.setitem(sys.modules, 'xbmcplugin', SimpleNamespace(
        setResolvedUrl=lambda handle, ok, item: state.rejected.append((handle, ok))))
    prior = 'e' * 32
    owner.select(prior, drive.expected)
    state.data = dict(request_id=prior, _account=drive.expected, _pan_file=True, selection_policy='exact',
                      url='http://127.0.0.1:1234/stream/' + prior + '/video.mkv', _file_history=files.begin(ref),
                      _pan_locator=locator(ref), size=ref['size'])
    assert owner.register(prior, state.data)['accepted']
    initial = getattr(request, 'param', 73.25)
    assert owner.observe(prior, state.data['url'], initial, 100)
    writer.queue.join()
    card, = host.dispatch('pan_directory', {})['items']
    for _ in range(2):
        card, = host.dispatch('pan_directory', dict(entry=card['entry'], operation_id=uuid4().hex))['items']
    assert card.get('position', 0) == int(initial)
    state.route = dict(action='pan_vfs_play', entry=card['entry'])
    try:
        yield state
    finally:
        state.release.set()
        host.close()


@pytest.mark.parametrize('case', ['live', 'stop', 'error', 'eof', 'explicit_eof', 'restart', 'cancel', 'history'])
def test_same_file_inherits_last_report_without_waiting_for_its_commit(room, case, monkeypatch):
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', SimpleNamespace(
        get_setting=lambda *a: case in ('cancel', 'restart')))
    owner, data, entry = room.owner, room.data, room.entry
    choices = dict(epoch=data['_account']['epoch'], subtitle='off')
    owner.current.tracks.personal = choices
    eof = case.endswith('eof')
    assert owner.observe(data['request_id'], data['url'], 100 if eof else 11.75, 100)
    if case != 'live':
        owner.terminal(data['request_id'], 'ENDED' if eof else 'ERROR' if case == 'error' else 'STOPPED')
        assert room.pending.wait(2)
    room.choice = {'cancel': -1, 'restart': 1}.get(case, 0)
    if case == 'history':
        entry.module.resume(dict(history_id=room.ref['id']))
    else:
        if case == 'explicit_eof':
            room.route['resume'] = 'true'
        entry.module.play(room.route)
    assert room.pending.wait(2) and room.writer.completed == 1
    assert owner.generation == 2
    if case in ('cancel', 'explicit_eof'):
        assert not entry.played and room.rejected == [(19, False)]
        assert owner.current.state == 'retired'
    else:
        item, = entry.played
        assert item['_file_resume_position'] == (0 if eof or case == 'restart' else 11.75)
        assert item['_file_history']['generation'] == 2
        assert room.files.track_choices(item) == choices
    saved = room.files.get(room.ref['id'])
    reason = {'live': 'SUPERSEDED', 'error': 'ERROR'}.get(case, 'STOP')
    assert saved['completion_reason'] == ('NATURAL_EOF' if eof else reason)
    assert saved['position'] == (100 if eof else 11.75)
    room.release.set()
    room.writer.close()
    assert room.writes == ['applied', 'ignored_stale']
    assert room.files.get(room.ref['id']) == saved and not entry.errors


@pytest.mark.parametrize('room', [0], indirect=True)
@pytest.mark.parametrize('route', ['indexed', 'history', 'start_over'])
def test_zero_first_sample_is_not_an_explicit_restart(room, route, monkeypatch):
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', SimpleNamespace(get_setting=lambda *a: False))
    account = room.data['_account']
    if route == 'indexed':
        cards = module('cards', 'addons/plugin.video.bobbi/lib/utils/views/personal_catalog.py')
        monkeypatch.setitem(sys.modules, 'lib.utils.views.personal_catalog', cards)
        room.host.playing = False
        catalog = room.host._catalog()
        source = catalog.dispatch('catalog_add', dict(expected=account, parent='42', name='Films'))
        catalog.start_scan(account, source['source_id'])
        catalog.worker.join(3)
        assert catalog.index.trusted_file(account, room.ref['id']) == room.ref
    assert room.owner.observe(room.data['request_id'], room.data['url'], 11.75, 100)
    room.owner.terminal(room.data['request_id'], 'STOPPED')
    assert room.pending.wait(2)
    if route == 'indexed':
        room.entry.module.indexed(dict(object_id=room.ref['id'], **cards.scope_params(account)))
    else:
        room.entry.module.resume(dict(history_id=room.ref['id'], start_over=str(route == 'start_over').lower()))
    item, = room.entry.played
    assert item['_file_resume_position'] == (0 if route == 'start_over' else 11.75)
    assert not room.prompts
    assert room.files.get(room.ref['id'])['position'] == 11.75


def test_uncommitted_reservation_does_not_spend_the_queued_stop(room, database, monkeypatch):
    data = room.data
    assert room.owner.observe(data['request_id'], data['url'], 11.75, 100)
    room.owner.terminal(data['request_id'], 'STOPPED')
    assert room.pending.wait(2)
    with monkeypatch.context() as blocked:
        blocked.setattr(database[0], '_atomic_save', lambda *_: (_ for _ in ()).throw(OSError('disk')))
        room.entry.module.play(dict(room.route, resume='true'))
        assert not room.entry.played and room.files.get(room.ref['id'])['generation'] == 1
    room.release.set()
    room.writer.close()
    assert room.writes == ['applied', 'applied']
    assert room.files.get(room.ref['id'])['position'] == 11.75


@pytest.mark.parametrize('change', ['epoch', 'profile', 'replacement', 'writer', 'session', 'sequence', 'newer'])
def test_claim_preserves_existing_scope_and_report_order(room, change):
    data = deepcopy(room.data)
    report = dict(data, **playback(data['_file_history'], sequence=2, position=100, reason='NATURAL_EOF'))
    if change == 'epoch':
        report['_account']['epoch'] += 1
    elif change == 'profile':
        room.host.plugin_root /= 'different'
    elif change == 'replacement':
        report['_file_history']['file_ref']['fingerprint']['value'] = 'b' * 40
    elif change == 'writer':
        report['_file_history']['generation'] += 1
    elif change == 'session':
        report['_file_history']['session_id'] = 'a' * 32
    elif change == 'sequence':
        report['_file_history_sequence'] = 1
    assert room.writer.save(report) and room.pending.wait(2)
    if change == 'newer':
        assert room.writer.save(dict(report, _file_history_sequence=3, current_time=9.5, terminal_reason='STOP'))
    room.entry.module.resume(dict(history_id=room.ref['id']))
    item, = room.entry.played
    assert item['_file_resume_position'] == (9.5 if change == 'newer' else 73.25)
    assert room.files.get(room.ref['id'])['completion_reason'] != 'NATURAL_EOF'


@pytest.mark.parametrize('cancel', [False, True])
def test_wrong_or_cancelled_directory_ticket_does_not_retire_live_player(room, cancel):
    issue = room.host.dispatch('pan_directory', dict(play=room.route['entry']))
    if cancel:
        room.host.pans.close_stream(room.data['_account'], issue['ticket'])
    else:
        issue = dict(ticket='b' * 32)
    with pytest.raises(PanError, match='PAN_SELECTION_CANCELLED|PAN_PLAY_EXPIRED'):
        room.host.dispatch('pan_claim_play', issue)
    assert room.owner.current_request(room.data['request_id'])
    assert room.files.get(room.ref['id'])['generation'] == 1
    assert not room.pending.is_set()


@pytest.mark.parametrize('change', ['lost_ack', 'takeover', 'lost_after_takeover', 'profile', 'epoch'])
def test_directory_claim_never_selects_twice_or_cancels_a_successor(room, drive, monkeypatch, change):
    call = room.entry.module.call
    newer = 'd' * 32

    def select(body):
        answer = room.owner.dispatch(body)
        if change == 'profile':
            room.host.profile_current = lambda: False
        elif change == 'epoch':
            drive.legacy.logout(drive.legacy.snapshot())
        return answer

    def late(action, body, **kw):
        assert action != 'pan_open_stream'
        answer = call(action, body, **kw)
        if action == 'pan_claim_play':
            if change in ('takeover', 'lost_after_takeover'):
                room.owner.select(newer, drive.expected)
            if change.startswith('lost'):
                raise OSError('lost acknowledgement')
        return answer

    room.host._owner_request = select
    monkeypatch.setattr(room.entry.module, 'call', late)
    room.entry.module.play(dict(room.route, resume='true'))
    assert not room.entry.played and room.rejected == [(19, False)]
    if 'takeover' in change:
        assert room.owner.current_request(newer)
    elif change == 'lost_ack':
        assert room.owner.current.state == 'retired'
    else:
        assert room.files.get(room.ref['id'])['generation'] == 1
