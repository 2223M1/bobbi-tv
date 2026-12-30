"""Real resident/OSD/history, two synthetic stock Kodi opens of one 115 file."""
from pathlib import Path

import pytest

from bobbi_core.file_ref import from_selected, locator
from bobbi_platform import kodi
from test_ce2097_file_history import database, history
from test_pan_115_personal import SELECTED
from test_standard_osd import pad, product
from test_standard_product import handoff, selected

ACCOUNT = dict(account_id='115:' + 'c' * 64, provider='115', epoch=1, authenticated=True)
FILE = from_selected(ACCOUNT, SELECTED, '42')


@pytest.fixture
def drive(database, pad, product, monkeypatch):
    from lib.services import startup_tracks
    monkeypatch.setattr(startup_tracks, '_audio', lambda: None)
    monkeypatch.setattr(startup_tracks, 'preferred_subtitle', lambda: None)
    storage, root = database
    actor, state = product.actor, product.state
    actor.session.next_loader = None

    def stop():
        state.playing = False
        actor.player.onPlayBackStopped()
        actor.tick()
        assert not actor.session.current.history_error

    stop()
    product.account.clear()
    product.account.update(ACCOUNT)
    pad.audio_rows = [dict(index=i, language='eng', name=n, codec='aac', channels=2, isdefault=not i)
                      for i, n in enumerate(('Main', 'Commentary', 'Alternate'))]
    pad.sub_rows = [dict(index=i, language='chi', name=n, isdefault=not i, isforced=False, isimpaired=False)
                    for i, n in enumerate(('Simplified', 'Traditional', 'Bilingual'))]
    send = kodi.rpc
    pad.sent, pad.lost, pad.before_read = [], False, lambda: None

    def rpc(method, params):
        if method == 'Player.GetProperties':
            pad.before_read()
        if method == 'Player.SetAudioStream':
            pad.audio = params['stream']
        elif method == 'Player.SetSubtitle':
            if params['subtitle'] in ('off', 'on'):
                pad.visible = params['subtitle'] == 'on'
            else:
                pad.sub, pad.visible = params['subtitle'], True
        else:
            return send(method, params)
        pad.sent.append((method, dict(params)))
        if pad.lost:
            raise OSError('lost reply after setter')
        return 'OK'

    monkeypatch.setattr(kodi, 'rpc', rpc)
    pad.osd.rpc = rpc

    def files(profile='A'):
        return history.FileHistory(storage.PickleDatabase(profile_root=root / profile))

    def tick(delta=.1):
        product.clock[0] += delta
        state.position += delta
        actor.tick()

    def play(token='b', ref=FILE, profile='A', before_av=lambda: None, **extra):
        actor.host.file_history = bound = files(profile)
        actor.session.history = bound.save
        data = selected(product, token)
        data.pop('tv_data')
        data.update(_pan_file=True, _pan_locator=locator(ref), size=ref['size'], mode='file',
                    file_evidence='USER_CONFIRMED_FILE', _file_history=bound.begin(ref),
                    url='http://127.0.0.1:13000/stream/' + token * 32 + '/video.mkv', **extra)
        pad.sent.clear()
        pad.audio, pad.sub, pad.visible = 0, 0, True
        state.position, state.total = 72., 600.
        handoff(product, data)
        before_av()
        actor.player.onAVStarted()
        tick()

    def choose(kind, action='1'):
        pad.panel(kind)
        pad.pick(action)
        actor.player.onAVChange()
        tick()

    def finish():
        tick(1.1)
        tick(1.1)
        stop()

    pad.play, pad.tick, pad.stop = play, tick, stop
    pad.choose, pad.finish, pad.files = choose, finish, files
    return pad


def test_confirmed_picks_follow_tracks_not_positions_across_resume_and_restart(drive):
    p = drive
    p.play()
    p.choose('audio')
    p.choose('subtitle')
    p.finish()
    assert (p.audio, p.sub) == (1, 1)
    files = p.files()
    raw = Path(files.database._database_path).read_bytes()
    assert b'Commentary' not in raw and b'Traditional' not in raw and b'/stream/' not in raw
    assert set(files.get(FILE['id'])) == history.FIELDS
    start = files.media_facts([FILE])[FILE['id']]['playback_start']
    assert start['facts']['subtitle']['name'] == 'Simplified'
    assert files.begin(FILE)  # cancelled before a first sample
    for rows in (p.audio_rows, p.sub_rows):
        rows[1], rows[2] = dict(rows[2], index=1), dict(rows[1], index=2)
    for token, position in (('c', 74), ('d', 0)):
        p.play(token, _file_resume_position=position)
        assert (p.audio, p.sub) == (2, 2) and len(p.sent) == 2
        p.stop()


@pytest.mark.parametrize('case', ['lost_ok', 'ack_only', 'no_ack', 'later_change', 'early_stop', 'profile', 'new_av'])
def test_independent_post_cache_reads_and_bounded_work(drive, case):
    p = drive
    p.play()
    p.lost = case in ('lost_ok', 'no_ack')
    p.choose('audio')
    assert len(p.sent) == 1 and p.audio == 1
    p.lost = False
    p.reads.clear()
    for _ in range(9):
        p.tick()
    assert not p.reads
    if case in ('ack_only', 'no_ack'):
        p.audio = 0  # CApplicationPlayer's one-second optimistic index expired
    if case == 'profile':
        p.profile = False
    if case == 'new_av':
        p.actor.player.onAVStarted()
    p.tick(.2)
    if case == 'later_change':
        p.audio = 0
    if case != 'early_stop':
        p.tick(1.1)
    p.profile = True
    assert p.reads.count('Player.GetProperties') <= 2
    assert len(p.sent) == 1
    p.stop()
    p.play('c')
    assert p.audio == len(p.sent) == int(case == 'lost_ok')


@pytest.mark.parametrize('change', ['same', 'account', 'hash', 'profile', 'no_hash', 'later_writer',
                                    'manual', 'clear', 'changed_during_read', 'legacy', 'epoch', 'phone'])
def test_subtitle_off_is_explicit_and_scoped(drive, product, change):
    p = drive
    p.play(_file_track_choices={'subtitle': 'off'})
    assert p.visible and not p.sent
    p.choose('subtitle', 'toggle')
    p.finish()
    assert not p.visible
    files = p.files()
    ref = FILE
    if change == 'hash':
        ref = from_selected(ACCOUNT, dict(SELECTED, sha1='b' * 40), '42')
    if change == 'no_hash':
        ref = dict(FILE, fingerprint=None)
    if change == 'account':
        product.account['account_id'] = '115:' + 'd' * 64
        ref = from_selected(product.account, SELECTED, '42')
    if change == 'epoch':
        product.account['epoch'] += 1
    if change == 'clear':
        assert history.FileHistory.clear(files.database)
    if change == 'legacy':
        previous = files.get(FILE['id'])
        files.database.set_item(history.KEY, FILE['id'], dict(previous, sequence=99))

    def before_av():
        if change == 'phone':
            p.sub = 2
        if change == 'later_writer':
            assert files.begin(FILE)
        if change == 'manual':
            p.choose('subtitle', '2')
        if change == 'changed_during_read':
            def switch():
                p.before_read = lambda: setattr(p, 'sub', 2)
            p.before_read = switch

    p.play('c', ref, profile='B' if change == 'profile' else 'A', before_av=before_av)
    assert p.visible == (change != 'same')
    assert len(p.sent) == int(change in ('same', 'manual'))
    if change == 'manual':
        assert p.sub == 2


@pytest.mark.parametrize('case', ['external', 'ambiguous', 'late', 'sidecar', 'replay_duplicate'])
def test_unverified_or_non_unique_subtitles_never_auto_switch(drive, case):
    p = drive
    if case == 'external':
        p.sub_rows[1]['name'] = 'Traditional (External)'
    if case == 'ambiguous':
        p.sub_rows[2] = dict(p.sub_rows[1], index=2)
    p.play(subtitles_path=['user.srt'] if case == 'sidecar' else [])
    if case == 'late':
        p.sub_rows[1]['name'] = 'added after initial playback'
    p.choose('subtitle')
    p.finish()
    if case == 'replay_duplicate':
        p.sub_rows[2] = dict(p.sub_rows[1], index=2)
    p.play('c')
    assert p.sub == 0 and p.visible and not p.sent


@pytest.mark.parametrize('case', ['second_pick', 'lost_restore', 'contradiction'])
def test_pending_pick_cannot_replace_a_previous_confirmation(drive, monkeypatch, case):
    p = drive
    p.play()
    p.choose('audio')
    p.tick(1.1)
    p.tick(1.1)
    p.choose('audio', '2')
    if case == 'second_pick':
        p.tick(1.1)
        p.choose('audio', '0')
        p.tick(1.1)
    if case == 'contradiction':
        read = kodi.rpc
        def conflict(method, params):
            result = read(method, params)
            if method == 'Player.GetProperties':
                result['currentaudiostream'] = dict(p.audio_rows[2], name='changed')
            return result
        monkeypatch.setattr(kodi, 'rpc', conflict)
        p.tick(1.1)
        p.tick(1.1)
        monkeypatch.setattr(kodi, 'rpc', read)
    p.stop()
    p.lost = case == 'lost_restore'
    p.play('d')
    for _ in range(10):
        p.tick()
    assert p.audio == 1 and len(p.sent) == 1
