"""One in-process player read. Timeouts and stale answers are not retried."""
from copy import copy, deepcopy

import pytest

from test_ce2097_file_history import database, submission
from test_playback_start_facts import scene, capture


def change(scene, what):
    if what == 'history_generation':
        scene.data['_file_history']['generation'] += 1
    elif what == 'typed_generation':
        scene.data['_file_history']['generation'] = True
    elif what == 'typed_reference':
        scene.data['_file_history']['file_ref']['version'] = True
    elif what == 'history_session':
        scene.data['_file_history']['session_id'] = 'f' * 32
    elif what == 'file_metadata':
        scene.data['_file_history']['file_ref']['name'] = 'Replacement.mkv'
    elif what == 'account':
        scene.data['_account']['epoch'] += 1
    elif what == 'request':
        scene.data['request_id'] = 'f' * 32
    elif what == 'actual_request':
        scene.active_request = 'e' * 32
    elif what == 'player_path':
        scene.path = scene.path.replace('/video.', '/replacement.')
    elif what == 'url':
        scene.data['url'] += '?changed=1'
    elif what == 'selection_policy':
        scene.data['selection_policy'] = 'unknown'
    elif what == 'personal_file':
        scene.data['_pan_file'] = False
    elif what == 'locator':
        scene.data['_pan_locator'] = 'different'
    elif what == 'source':
        scene.live = False
    elif what == 'generation':
        scene.row.generation += 1
    elif what == 'new_session':
        scene.owner.session.current = copy(scene.row)
    elif what == 'stream':
        scene.owner.stream_revision += 1
    elif what == 'av_start':
        scene.owner.av_generation += 1
    elif what == 'stop':
        scene.playing = False
    elif what == 'closing':
        scene.owner.host.stopping.set()
    elif what == 'profile':
        scene.current[0] = 'B'
    else:
        raise AssertionError(what)


@pytest.mark.parametrize('what', ['history_generation', 'typed_generation', 'typed_reference',
    'history_session', 'file_metadata', 'account',
    'request', 'actual_request', 'player_path', 'url', 'selection_policy', 'personal_file', 'locator',
    'source', 'generation', 'new_session', 'stream', 'av_start', 'stop', 'closing', 'profile'])
@pytest.mark.parametrize('during', ['Player.GetActivePlayers', 'Player.GetProperties'])
def test_read_cannot_refresh_its_identity_or_publish_after_a_change(scene, what, during):
    scene.before = lambda method: change(scene, what) if method == during else None
    scene.row.tracks.observation = {'stale': True}
    assert not capture(scene) and scene.row.tracks.observation is None
    assert '_file_start_observation' not in scene.data
    assert [method for method, _ in scene.calls] == (['Player.GetActivePlayers'] if during == 'Player.GetActivePlayers'
        else ['Player.GetActivePlayers', 'Player.GetProperties'])


@pytest.mark.parametrize('what', ['actual_request', 'player_path', 'url', 'selection_policy', 'personal_file',
                                 'locator', 'source', 'new_session', 'av_start', 'stop', 'closing', 'profile'])
def test_wrong_or_inactive_request_cannot_query_global_player_properties(scene, what):
    change(scene, what)
    assert not capture(scene)
    assert not scene.calls


@pytest.mark.parametrize('problem', [OSError, TimeoutError, RuntimeError, ValueError, TypeError, AttributeError])
def test_failed_read_abandons_only_facts_without_retrying_or_blocking_history(scene, problem):
    def fail(method):
        if method == 'Player.GetProperties':
            raise problem()
    scene.before = fail
    assert not capture(scene)
    scene.before = lambda _: None
    assert not submission.capture_start(scene.owner, scene.row, rpc=scene.rpc)
    assert len(scene.calls) == 2
    assert scene.files.save(scene.data) and scene.files.get(scene.file['id'])['position'] == 97
    assert '_file_start_observation' not in scene.data


@pytest.mark.parametrize('players', [None, [], [None], [dict(type='video', playerid=True)],
    [dict(type='video', playerid=-1)], [dict(type='video', playerid=1), dict(type='video', playerid=2)],
    [dict(type='audio', playerid=0)]])
def test_ambiguous_video_player_never_gets_a_track_query(scene, players):
    calls = []
    def rpc(method, params):
        calls.append(method)
        return players
    scene.rpc = rpc
    assert not capture(scene)
    assert calls == ['Player.GetActivePlayers']


@pytest.mark.parametrize('elapsed', [.3, .31, 90.])
def test_reply_at_or_past_the_budget_never_becomes_an_observation(scene, elapsed):
    timer = [0.]
    scene.before = lambda method: timer.__setitem__(0, elapsed) if method == 'Player.GetProperties' else None
    assert not capture(scene, timer=lambda: timer[0])
    assert len(scene.calls) == 2 and '_file_start_observation' not in scene.data


@pytest.mark.parametrize('key,bad', [('request_id', 'invalid'), ('_pan_file', 1), ('size', True),
    ('size', 1025), ('url', 'https://other.invalid/stream'), ('_pan_locator', 'bobbipan://quark/wrong')])
def test_bad_input_is_rejected_before_io(scene, key, bad):
    scene.data[key] = bad
    assert not capture(scene) and not scene.calls


def test_only_known_track_fields_are_read_and_no_player_setter_is_called(scene):
    assert capture(scene)
    assert scene.calls == [('Player.GetActivePlayers', {}), ('Player.GetProperties', dict(
        playerid=1, properties=['audiostreams', 'currentaudiostream', 'subtitles', 'currentsubtitle',
                               'subtitleenabled', 'currentvideostream']))]
    saved = deepcopy(scene.data)
    assert not submission.capture_start(scene.owner, scene.row, rpc=scene.rpc)
    assert len(scene.calls) == 2 and scene.data == saved


def test_player_request_tag_fallback_and_no_inference_when_missing(scene):
    player = scene.owner.player
    del player.getPlayingItem
    from types import SimpleNamespace
    player.getVideoInfoTag = lambda: SimpleNamespace(getUniqueID=lambda name: scene.active_request if
                                                      name == 'bobbi_request' else '')
    assert capture(scene)
    scene.active_request = ''
    assert not capture(scene) and len(scene.calls) == 2
