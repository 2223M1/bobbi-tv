"""Real stock player callbacks, bounded writer, scoped observations and disk reopen."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from bobbi_core.file_ref import from_selected, locator
from bobbi_platform import kodi
from bobbi_platform.paths import ProfileBinding
from test_standard_file_history_close import disk
from test_standard_product import product, selected
from test_playback_start_facts import properties


@pytest.fixture
def started(disk, monkeypatch):
    product, binding = disk.product, ProfileBinding()
    actor = product.actor
    actor.host.check_profile = binding.is_current
    subject = SimpleNamespace(actor=actor, state=product.state, calls=[], disk=disk, binding=binding,
                              before=lambda: None, properties=properties())
    subject.properties.update(currentvideostream=dict(index=0, codec='hevc', width=3840, height=2160))
    def rpc(method, params):
        subject.calls.append((method, params))
        if method == 'Player.GetActivePlayers':
            return [dict(type='video', playerid=1)]
        assert method == 'Player.GetProperties'
        subject.before()
        return deepcopy(subject.properties)
    monkeypatch.setattr(kodi, 'rpc', rpc)

    def files():
        return disk.files.FileHistory(disk.storage.PickleDatabase(profile_root=disk.root('A')))
    def register(letter='a', key='file-one'):
        data = selected(product, letter)
        ref = from_selected(product.account, dict(file_id=key, name='Original.mkv', size=100, directory=False), 'parent')
        data.update(_pan_file=True, _pan_locator=locator(ref), size=ref['size'], _file_history=files().begin(ref),
                    _file_start_observation={'secret': 'untrusted'}, _file_history_sequence=99,
                    url='http://127.0.0.1:14001/stream/' + letter * 32 + '/video.mkv')
        assert actor.dispatch(dict(operation='register', request_id=data['request_id'], data=data))['accepted']
        product.state.item, product.state.url = kodi.make_item(data['url'], data), data['url']
        product.state.playing, product.state.position = True, 10
        subject.ref, subject.data = ref, data
    subject.files, subject.register = files, register
    register()
    return subject


def test_pre_frame_and_unclocked_samples_do_not_query_tracks_or_import_input_facts(started):
    s = started
    s.actor.tick()
    assert not s.calls
    assert '_file_start_observation' not in s.actor.session.current['data']
    s.state.total = 0
    s.actor.player.onAVStarted()
    s.actor.tick()
    assert not s.calls
    s.state.total = 100
    for _ in range(4):
        s.actor.tick()
    s.actor.player.onAVChange()
    s.disk.observe(70)
    s.actor.close()
    assert [method for method, _ in s.calls] == ['Player.GetActivePlayers', 'Player.GetProperties']
    report = s.files().media_facts([s.ref])[s.ref['id']]
    assert report['playback_start']['facts']['video']['width'] == 3840
    assert b'untrusted' not in (s.disk.root('A') / 'database.pickle').read_bytes()


@pytest.mark.parametrize('mutation', ['stream', 'version', 'owner', 'path', 'request', 'profile', 'clock-timeout'])
def test_mid_read_changes_never_become_stored_file_metadata(started, mutation):
    s = started
    def change():
        if mutation == 'stream':
            s.actor.player.onAVChange()
        elif mutation == 'version':
            s.actor.player.onAVStarted()
        elif mutation == 'owner':
            s.actor.session.current['generation'] += 1
        elif mutation == 'path':
            s.state.url += '?replacement'
        elif mutation == 'request':
            s.state.item.setProperty('bobbi.standard.request', 'c' * 32)
        elif mutation == 'profile':
            s.disk.activate('B')
        else:
            raise TimeoutError()
    s.before = change
    s.actor.player.onAVStarted()
    s.actor.tick()
    s.before = lambda: None
    s.actor.tick()
    s.actor.close()
    assert len(s.calls) == 2
    assert 'playback_start' not in s.files().media_facts([s.ref]).get(s.ref['id'], {})
    assert not (s.disk.root('B') / 'database.pickle').exists()


@pytest.mark.parametrize('reason,position', [('STOP', 17), ('NATURAL_EOF', 99.9), ('ERROR', 35)])
def test_full_history_queue_keeps_original_start_and_latest_terminal_together(started, reason, position):
    s = started
    gate = s.disk.block()
    writer = s.actor.history
    try:
        s.actor.player.onAVStarted()
        s.actor.tick()
        assert gate.entered.wait(3)
        assert writer.accepted == 1
        for n in range(32):
            assert writer.save(dict(request_id=f'{n:032x}', title='Filler'))
        assert writer.queue.full()
        # An actual backward seek may be newer than a larger position.
        s.disk.product.clock[0] += 31
        s.disk.observe(80)
        s.properties['audiostreams'][0]['codec'] = 'later'
        s.disk.observe(position)
        s.state.playing = False
        {'STOP': s.actor.player.onPlayBackStopped, 'ERROR': s.actor.player.onPlayBackError,
         'NATURAL_EOF': s.actor.player.onPlayBackEnded}[reason]()
        s.actor.tick()
    finally:
        gate.release.set()
        s.actor.close()
    assert not writer.worker.is_alive() and writer.completed == writer.accepted and not writer.failed
    files = s.files()
    row = files.get(s.ref['id'])
    assert row['position'] == position and row['completion_reason'] == reason and row['sequence'] == 3
    observed = files.media_facts([s.ref])[s.ref['id']]['playback_start']
    assert observed['facts']['audio']['codec'] == 'aac'
    assert observed['facts']['subtitle']['language'] == 'zho'
    assert len(s.calls) == 2 and not s.disk.diagnostics
    assert not any(v in (s.disk.root('A') / 'database.pickle').read_bytes() for v in
                   (b'/stream/', b'127.0.0.1', b'file_identity', b'raw_properties', b'currentvideostream'))


def test_new_session_removes_stale_start_even_if_old_job_is_still_inflight(started):
    s = started
    gate = s.disk.block()
    try:
        s.actor.player.onAVStarted()
        s.actor.tick()
        assert gate.entered.wait(3)
        s.disk.observe(64)
        s.register('b')
        s.properties['audiostreams'][0]['codec'] = 'flac'
        s.properties['currentvideostream'] = None
        s.actor.player.onAVStarted()
        s.actor.tick()
        s.disk.observe(19)
    finally:
        gate.release.set()
        s.actor.close()
    files = s.files()
    row = files.get(s.ref['id'])
    assert row['generation'] == 2 and row['position'] == 19
    facts = files.media_facts([s.ref])[s.ref['id']]['playback_start']['facts']
    assert facts['audio']['codec'] == 'flac' and 'video' not in facts
    assert len(s.calls) == 4
