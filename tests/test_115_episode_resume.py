"""Manual 115 episode changes through the standard writer and a fresh Kodi item."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from bobbi_core.prepared_index import MOUNT_ROOT
from bobbi_core.prepared_transport import project_verified
from bobbi_core.video_context import video_identity
from bobbi_platform.kodi import make_item
from bobbi_platform.standard_session import StandardSession
from fake_kodi_host import FakeKodiHost
from test_standard_history_profile import case
from test_standard_product import product


def episode(number=12, *, cut='b', season=1):
    digest, version = 'c' * 40, cut * 64
    video = video_identity(f'tmdb:tv:123:s{season}:e{number}', version, dict(
        source_info_hash=digest, torrent_file_id=number, torrent_path=f'Pack/{number}.mkv',
        torrent_file_bytes=999999))
    data = dict(request_id=f'{number:032x}', title='Series', mode='tv', ids={'tmdb_id': 123},
                tv_data=dict(season=season, episode=number), selection_policy='exact', type='Direct',
                _account=dict(account_id='115:' + 'a' * 64, authenticated=True, epoch=1),
                prepared_resource_id=f'{number:064x}', prepared_version_key=version,
                prepared_source_info_hash=digest, autoplay=True, playnext_context=True)
    project_verified(data, MOUNT_ROOT, dict(video_context=video, prepared_version_key=version,
        prepared_source_info_hash=digest, title=f'File {number}', bytes=999999,
        _playback_url=f'http://127.0.0.1:24001/play/{number}'))
    return data


def observed(position=600, **changes):
    row = dict(episode(), current_time=position, total_time=2400, progress=position / 24,
               completed=False, terminal_reason='SUPERSEDED', file_evidence='AUTO_VERIFIED_FILE',
               lifecycle_evidence='standard-kodi-observation')
    row.update(changes)
    return row


@pytest.mark.parametrize('selection,expected', [
    ('same', '600.5'), ('pending', '720'), ('complete', ''), ('no_receipt', ''),
    ('start_over', '0'), ('percent', ''), ('seconds', '41'), ('other_cut', ''), ('no_position', ''),
])
def test_episode_card_registration_returns_only_the_verified_files_position(product, case, selection, expected):
    from bobbi_platform.kodi import apply_registration
    from lib.cinema.episode_resume import bookmark

    old = case.writer()
    assert old.save(observed(600.5))
    old.close()
    actor = product.actor
    actor.history = case.writer()
    data = episode(cut='d' if selection == 'other_cut' else 'b')
    data.pop('playnext_context')
    data.pop('autoplay')
    if selection == 'start_over':
        data['_bobbi_start_over'] = True
    if selection == 'percent':
        data['_bobbi_resume_percent'] = 35
    if selection == 'seconds':
        data['_resume_offset_seconds'] = 41
    if selection != 'no_receipt':
        actor.host.preparation = SimpleNamespace(claim_video=lambda *_: ('a' * 64, 'c' * 32, ()))
    product.account.update(data['_account'])
    actor.session.select(data['request_id'], product.account)
    registration = deepcopy(data)
    if selection != 'no_position':
        registration['_episode_bookmark'] = bookmark(data, profile_root=actor.history.profile_root)
    if selection in ('pending', 'complete'):
        assert actor.history.save(observed(720, completed=selection == 'complete'))
    reply = actor.dispatch(dict(operation='register', request_id=data['request_id'], data=registration))
    assert reply['accepted']
    apply_registration(data, reply)
    item = make_item(data['url'], data)
    assert item.getProperty('StartOffset') == expected
    if selection == 'percent':
        assert float(item.getProperty('StartPercent')) == 35
    row = actor.session.current
    assert '_episode_bookmark' not in row.data
    assert row.data.get('_resume_offset_seconds') == data.get('_resume_offset_seconds')
    if selection not in ('no_receipt', 'no_position'):
        assert not actor.session.observe(row.request_id, data['url'], 0, 2400)
        assert not row.clock.has_progress
        row.recovery.picker = {'view': 'original'}
        product.clock[0] += 21
        actor.session.tick(playing=False)
        assert row.recovery.picker == {'view': 'original'} and not row.recovery.episode


@pytest.mark.parametrize('opening,expected', [
    ('zero', None), ('fraction', None), ('endpoint', None), ('keyframe', 610.5),
    ('settled', 612.84), ('ignored_offset', 1.25), ('rewind', 0), ('from_start', 0),
    ('already_watched', 0), ('fresh_eof', 2399.9),
])
def test_first_av_sample_must_not_erase_the_selected_files_bookmark(product, case, opening, expected):
    from lib.cinema.episode_resume import bookmark

    actor, events = product.actor, []
    actor.history = writer = case.writer()
    actor.session.history, actor.session.observer = writer.save, events.append
    actor.host.preparation = SimpleNamespace(claim_video=lambda *_: ('a' * 64, 'c' * 32, ()))
    if opening != 'fresh_eof':
        old = case.writer()
        finished = opening == 'already_watched'
        assert old.save(observed(2399.9 if finished else 612.75, completed=finished,
                                 terminal_reason='NATURAL_EOF' if finished else 'STOP'))
        old.close()
    data = dict(episode(), request_id='f' * 32, autoplay=False, playnext_context=False,
                _bobbi_start_over=opening == 'from_start')
    request = data['request_id']
    product.account.update(data['_account'])
    actor.session.select(request, product.account)
    data['_episode_bookmark'] = bookmark(data, profile_root=writer.profile_root)
    reply = actor.dispatch(dict(operation='register', request_id=request, data=data))
    assert reply['accepted'] and reply.get('resume_seconds') == data['_episode_bookmark']

    def sample(position, revision=(1, 0)):
        assert actor.session.observe(request, data['url'], position, 2400, av_started_at=100.,
                                     av_generation=1, revision=revision)

    sample({'keyframe': 610.5, 'fraction': .125, 'endpoint': 2400., 'fresh_eof': 2399.9}.get(opening, 0.))
    if opening in ('settled', 'ignored_offset', 'rewind'):
        assert not writer.accepted and events[-1]['observed_clock'] is False
        product.clock[0] += 1.25
        if opening == 'rewind':
            actor.session.current.clock.seek(product.clock[0], (1, 1), 0, -612750)
            sample(0., (1, 1))
        else:
            sample(expected)
    if opening == 'fraction':
        actor.session.retire()
    else:
        actor.session.terminal(request, 'ENDED' if opening in ('endpoint', 'fresh_eof') else 'STOPPED')
    writer.close()
    (saved,) = case.rows('A').values()
    assert saved['current_time'] == (612.75 if expected is None else expected)
    assert saved['completed'] is (opening == 'fresh_eof')
    if expected is None:
        assert not writer.accepted and all(not event['observed_clock'] for event in events)


@pytest.mark.parametrize('action,expected', [
    ('stop', 612.75), ('advance', 604.625), ('seek', 900.125), ('tail', 612.75),
])
def test_restoring_a_neighbour_needs_no_background_work_or_trace(product, case, monkeypatch, action, expected):
    old = case.writer()
    assert old.save(observed(612.75))
    old.close()
    actor, state = product.actor, product.state
    actor.history = writer = case.writer()
    actor.session.history, actor.session.next_loader = writer.save, None
    actor.session.next_policy = lambda _: False
    actor.host.preparation = SimpleNamespace(claim_video=lambda *_: ('a' * 64, 'c' * 32, ()))
    product.account.update(episode()['_account'])
    monkeypatch.setattr(product.module, 'next_data', lambda *a, **kw: episode())
    from bobbi_core.episode_handoff import EpisodeHandoff
    request = EpisodeHandoff.start(episode(13), direction=-1, final=True)
    data = actor.next_with_subtitle(request, lambda: False)
    assert actor.open_next(data, direction=-1, require_current=lambda: None) == 'submitted'
    state.url, state.item = state.opened[-1]
    assert state.item.getProperty('StartOffset') == '612.75'
    clock = actor.session.current.clock
    clock.rolling = clock.trace = False
    state.playing, state.position, state.total = True, 603.375, 2400.
    actor.player.onAVStarted()
    actor.tick()
    assert not writer.accepted
    if action == 'advance':
        product.clock[0] += 1.25
        state.position = expected
    if action in ('seek', 'tail'):
        target = 900000 if action == 'seek' else 2400000
        actor.player.onPlayBackSeek(target, target - 603375)
        state.position = expected if action == 'seek' else 2400.
    actor.tick()
    if action == 'tail':
        assert clock.skipped_tail(product.clock[0], actor.revision())
        actor.player.onPlayBackEnded()
    else:
        actor.player.onPlayBackStopped()
    state.playing = False
    actor.tick()
    writer.close()
    (saved,) = case.rows('A').values()
    assert saved['current_time'] == expected and not saved['completed']


@pytest.mark.parametrize('completed', [False, True])
def test_write_finishing_between_picker_snapshot_and_registration_wins(product, case, completed):
    from bobbi_platform.kodi import apply_registration
    from lib.cinema.episode_resume import bookmark

    actor, writer = product.actor, case.writer()
    actor.history = writer
    old = case.writer()
    assert old.save(observed(600.5))
    old.close()
    assert writer.save(observed(720, completed=completed))
    data = dict(episode(), autoplay=False, playnext_context=False)
    product.account.update(data['_account'])
    actor.host.preparation = SimpleNamespace(claim_video=lambda *_: ('a' * 64, 'c' * 32, ()))
    actor.dispatch(dict(operation='select', request_id=data['request_id'], account=product.account))
    row = actor.session.current
    disk = bookmark(data, profile_root=writer.profile_root)
    assert disk == 600.5 and len(row.preparation.pending_history) == 1
    writer.close()  # Flush the accepted report while the picker is returning.
    assert not writer.pending_episode(data)
    reply = actor.dispatch(dict(operation='register', request_id=data['request_id'],
                                data=dict(data, _episode_bookmark=disk)))
    apply_registration(data, reply)
    assert not row.preparation.pending_history and reply['accepted']
    assert data.get('_resume_offset_seconds') == (None if completed else 720)


@pytest.mark.parametrize('started', [False, True])
def test_previous_files_clock_cannot_replace_a_return_bookmark_before_av(case, started):
    from lib.cinema.episode_resume import restore_position

    writer = case.writer()
    assert writer.save(observed(32.726))
    facts = []
    session = StandardSession(SimpleNamespace(
        is_current=lambda _: True, require_current=lambda *a, **kw: None),
        history=writer.save, observer=facts.append, clock=lambda: 100.)
    data = dict(episode(), file_evidence='AUTO_VERIFIED_FILE', _resume_offset_seconds=32.726)
    child = session.stage_episode(data, expected_av=3, direction=-1)
    assert session.select_successor(child)
    for pos in (0, 5.906, 5.906):
        assert not session.observe(child.request_id, data['url'], pos, 60., av_generation=2, av_started_at=99.)
    assert child.state == 'submitted' and not child.clock.has_progress and not facts
    if started:
        assert session.observe(child.request_id, data['url'], 34.5, 60., av_generation=3, av_started_at=100.)
    session.terminal(child.request_id, 'STOPPED')
    writer.close()
    target = episode()
    restore_position(target, profile_root=writer.profile_root)
    assert target['_resume_offset_seconds'] == (34.5 if started else 32.726)


def test_same_title_115_switch_saves_both_episodes_and_resumes_only_the_target(case, monkeypatch):
    from lib.cinema.frontend_contract import history_owner_prefix, history_rows, parse_time

    writer = case.writer()
    session = StandardSession(SimpleNamespace(
        is_current=lambda account: True, require_current=lambda *a, **kw: None), history=writer.save)
    for number, pos in ((12, 600.5), (13, 0)):
        data = dict(episode(number), file_evidence='AUTO_VERIFIED_FILE',
                    _resume_offset_seconds=33, subtitles_path=['/old.ass'])
        request = data['request_id']
        session.select(request, data['_account'])
        assert session.register(request, data)['accepted']
        assert session.observe(request, data['url'], pos, 2400)
    writer.close()
    rows = case.rows('A')
    assert not writer.failed and len(rows) == 2
    assert all('url' not in row for row in rows.values())
    (visible,) = history_rows(rows.items(), parse_time)
    previous = visible[1]
    assert previous['tv_data']['episode'] == 12 and previous['current_time'] == 600.5
    assert previous['terminal_reason'] == 'SUPERSEDED' and previous['completed'] is False
    assert not {'_resume_offset_seconds', 'autoplay', 'playnext_context'} & previous.keys()
    assert all(key.removeprefix(history_owner_prefix(row)).startswith('[B]') for key, row in rows.items())

    from lib.cinema.episode_resume import restore_position
    target = dict(episode(), request_id='f' * 32, url='http://127.0.0.1:24002/new',
                  subtitles_path=['/new.ass'])
    original = deepcopy(target)
    restore_position(target, profile_root=writer.profile_root)
    assert target == dict(original, _resume_offset_seconds=600.5)
    FakeKodiHost().install(monkeypatch)
    item = make_item(target['url'], target)
    assert item.getProperty('StartOffset') == '600.5'
    assert item.subs == ['/new.ass'] and item.getProperty('bobbi.standard.request') == 'f' * 32
    assert not make_item(original['url'], original).getProperty('StartOffset')


@pytest.mark.parametrize('change', ['account', 'epoch', 'profile', 'episode', 'cut', 'resource',
                                    'metadata', 'file', 'source', 'guest', 'start_over', 'single', 'once'])
def test_other_file_or_selection_cannot_borrow_a_position(case, change):
    from lib.cinema.episode_resume import restore_position
    writer = case.writer()
    assert writer.save(observed())
    writer.close()
    data = episode()
    root = writer.profile_root
    if change == 'account':
        data['_account']['account_id'] = '115:' + 'd' * 64
    elif change == 'epoch':
        data['_account']['epoch'] += 1
    elif change == 'profile':
        root = case.root/'B'
    elif change == 'episode':
        data['tv_data']['episode'] = 13
    elif change == 'cut':
        data = episode(cut='d')
    elif change == 'resource':
        data['prepared_resource_id'] = 'f' * 64
    elif change == 'metadata':
        data['video_context']['selected']['torrent_file_bytes'] += 1
    elif change == 'file':
        data['_torrent']['file']['id'] += 1
    elif change == 'source':
        data['prepared_source_info_hash'] = 'f' * 40
    elif change == 'guest':
        data['_account'] = dict(account_id='', authenticated=False, epoch=1)
    elif change == 'start_over':
        data['_bobbi_start_over'] = True
    elif change == 'once':
        data['file_evidence'] = 'USER_CONFIRMED_FILE'
    else:
        data['_pan_file'] = True
    original = deepcopy(data)
    restore_position(data, profile_root=root)
    assert data == original


@pytest.mark.parametrize('latest,expected', [
    ({'current_time': 421.25}, 421.25),
    ({'completed': True, 'terminal_reason': 'NATURAL_EOF'}, None),
    ({'current_time': 0}, None), ({'current_time': 2400}, None), ({'current_time': True}, None),
    ({'current_time': float('nan')}, None), ({'total_time': float('inf')}, None),
    ({'file_evidence': 'UNVERIFIED'}, None), ({'lifecycle_evidence': 'unknown'}, None),
])
def test_latest_matching_pending_observation_beats_disk_even_when_no_longer_resumable(case, latest, expected):
    from lib.cinema.episode_resume import restore_position
    writer = case.writer()
    assert writer.save(observed())
    writer.close()
    pending = (observed(50), observed(**latest), dict(observed(70), **episode(13)))
    target = episode()
    restore_position(target, profile_root=writer.profile_root, pending=pending)
    assert target.get('_resume_offset_seconds') == expected


def test_last_exact_legacy_observation_survives_a_renamed_target_but_a_new_end_wins(case):
    from lib.cinema.episode_resume import restore_position
    from lib.cinema.frontend_contract import history_owner_prefix, history_rows, parse_time
    from lib.db.pickle_db import PickleDatabase

    root = case.root/'A'
    old = observed(420, timestamp='Mon, 01 Jan 2001 01:00 AM')
    assert PickleDatabase(root).set_item('jt:lfh', history_owner_prefix(old) + 'old label', old)
    target = dict(episode(), title='New label')
    restore_position(target, profile_root=root)
    assert target['_resume_offset_seconds'] == 420
    writer = case.writer()
    assert writer.save(observed(2399, title='New label', completed=True, terminal_reason='NATURAL_EOF'))
    writer.close()
    target = episode()
    restore_position(target, profile_root=root)
    assert '_resume_offset_seconds' not in target
    assert not history_rows(case.rows('A').items(), parse_time)


def test_corrupt_history_is_read_only_and_does_not_block_an_exact_choice(case):
    from lib.cinema.episode_resume import restore_position
    root = case.root/'A'
    path = root/'database.pickle'
    path.write_bytes(b'bad history')
    target = episode()
    restore_position(target, profile_root=root)
    assert target == episode() and path.read_bytes() == b'bad history'


def test_two_cuts_have_distinct_positions_even_when_the_card_is_shared(case):
    from lib.cinema.episode_resume import restore_position
    from lib.cinema.frontend_contract import history_rows, parse_time
    from lib.cinema.history_visibility import visible_history

    writer = case.writer()
    first, second = episode(), dict(episode(cut='d'), prepared_resource_id='d' * 64)
    assert writer.save(observed(45, **first, _episode_history_key='f' * 64))
    assert writer.save(observed(128, **second))
    writer.close()
    rows = case.rows('A')
    (card,) = history_rows(rows.items(), parse_time)
    assert card[1]['current_time'] == 128 and len(card[2]) == 2
    for data, seconds in ((first, 45), (second, 128)):
        restore_position(data, profile_root=writer.profile_root)
        assert data['_resume_offset_seconds'] == seconds
    for row in rows.values():
        del row['_account']
    assert not list(visible_history(rows.items()))
