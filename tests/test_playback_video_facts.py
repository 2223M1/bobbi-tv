"""Stock Kodi video observations with real file history and catalogue reads."""
from copy import deepcopy
from pathlib import Path
from threading import Event, Thread

import pytest

from bobbi_core.playback_start_facts import checked
from bobbi_core.catalog_display import media_facts_text
from bobbi_core.catalog_query import opaque
from test_ce2097_file_history import database, history
from test_playback_start_facts import scene, capture, card, stored_facts

VIDEO = dict(codec='hevc', width=1920, height=1080)


@pytest.fixture(autouse=True)
def video(scene):
    scene.raw['currentvideostream'] = dict(index=0, **VIDEO, name='SECRET-LOCAL-NAME', hdr='SECRET-HDR')


def test_video_fence_through_real_start_history_restart_and_readonly_catalog(scene):
    assert capture(scene)
    assert [op for op, _ in scene.calls] == ['Player.GetActivePlayers', 'Player.GetProperties']
    assert scene.files.save(scene.data)
    path = Path(scene.db._database_path)
    before = path.read_bytes()
    reopened = history.FileHistory(scene.storage.PickleDatabase(profile_root=path.parent))
    assert reopened.get(scene.file['id'])['version'] == 1
    assert reopened.media_facts([scene.file])[scene.file['id']]['playback_start']['facts']['video'] == VIDEO
    text = media_facts_text(card(scene))
    assert '启动时：1 条音轨 · 1 条字幕' in text and '视频：1920 × 1080 · hevc' in text
    assert not any(k in text for k in ('未知', 'HDR', '转码', 'SECRET', opaque(scene.file)))
    assert '选中音轨：aac' in text and '选中字幕：zho' in text
    assert b'SECRET' not in before and b'currentvideostream' not in before
    assert path.read_bytes() == before


@pytest.mark.parametrize('properties', [None, [], {}, {'currentvideostream': None},
    {'currentvideostream': {}}, {'currentvideostream': {'index': -1}},
    {'currentvideostream': {'index': True}}, {'currentvideostream': {'index': 256}},
    {'currentvideostream': {'index': 0, 'codec': 'https://secret'}},
    {'currentvideostream': {'index': 0, 'codec': 'a' * 33}},
    {'currentvideostream': {'index': 0, 'codec': 'hevc\nSECRET'}},
    {'currentvideostream': {'index': 0, 'width': True}},
    {'currentvideostream': {'index': 0, 'height': 1080.0}},
    {'currentvideostream': {'index': 0, 'height': -1}},
    {'currentvideostream': {'index': 0, 'width': 65536}},
])
def test_empty_invalid_and_sensitive_video_properties_do_not_poison_audio(scene, properties):
    scene.raw.pop('currentvideostream')
    if isinstance(properties, dict):
        scene.raw.update(properties)
    assert capture(scene)
    facts = scene.data['_file_start_observation']['facts']
    assert 'video' not in facts and facts['audio']['codec'] == 'aac'


@pytest.mark.parametrize('raw,expected', [
    ({'index': 0}, dict(codec=None, width=None, height=None)),
    ({'index': 0, 'codec': '', 'width': 0, 'height': 0}, dict(codec=None, width=None, height=None)),
    ({'index': 0, 'codec': 'av1', 'height': 1080}, dict(codec='av1', width=None, height=1080)),
    ({'index': 0, 'width': 1920, 'height': 1080}, dict(codec=None, width=1920, height=1080)),
])
def test_missing_metadata_never_inherits_previous_snapshot_or_guesses_filename(scene, raw, expected):
    assert capture(scene) and scene.files.save(scene.data)
    scene.data['_file_history'] = scene.files.begin(scene.file)
    scene.raw['currentvideostream'] = dict(raw, name='8K-DolbyVision-HEVC.mkv')
    assert capture(scene) and scene.files.save(scene.data)
    assert stored_facts(scene)['observation']['facts']['video'] == expected
    text = media_facts_text(card(scene))
    video_lines = [line for line in text.splitlines() if line.startswith('视频：')]
    if expected['codec']:
        assert video_lines == ['视频：av1']
    elif expected['width'] and expected['height']:
        assert video_lines == ['视频：1920 × 1080']
    else:
        assert not video_lines
    assert '选中音轨：aac' in text and not any(k in text for k in ('8K', 'HDR', '未知', 'hevc'))


@pytest.mark.parametrize('video', [None, {}, {'codec': 'hevc'}, dict(VIDEO, extra='SECRET'),
                                  dict(VIDEO, width=0), dict(VIDEO, height=True), dict(VIDEO, codec='')])
def test_new_optional_saved_shape_is_strict_without_changing_history_v1(scene, video):
    assert capture(scene)
    scene.data['_file_start_observation']['facts']['video'] = video
    with pytest.raises(ValueError):
        checked(scene.data['_file_start_observation']['facts'])
    assert scene.files.save(scene.data)
    assert scene.files.get(scene.file['id'])['version'] == 1
    assert 'playback_start' not in card(scene)['media_facts']


@pytest.mark.parametrize('field,value', [('size', 99999), ('name', 'Replaced-8K-AV1.mkv'), ('parent', 'other')])
@pytest.mark.parametrize('duration', [100, None])
def test_replaced_same_file_id_never_displays_old_video_as_current(scene, field, value, duration):
    scene.data.update(total_time=duration, current_time=0)
    assert capture(scene) and scene.files.save(scene.data)
    replacement = dict(scene.file, **{field: value})
    facts = scene.files.media_facts([replacement])[replacement['id']]
    assert facts['duration_seconds'] == duration and facts['playback_start']['facts']['video'] == VIDEO
    text = media_facts_text(dict(media_facts=facts, observation_key=opaque(replacement)))
    assert text == '文件记录已变化，旧播放信息不适用'
    for old in ('0:01:40', '1920 × 1080', 'hevc', 'aac', 'zho', '待重新核验'):
        assert old not in text


def test_late_old_generation_and_sequence_cannot_replace_new_file_video(scene):
    assert capture(scene) and scene.files.save(scene.data)
    old = deepcopy(scene.data)
    scene.data['_file_history'] = scene.files.begin(scene.file)
    scene.data['_file_history_sequence'] = 2
    scene.raw['currentvideostream'] = dict(index=0, codec='av1', width=3840, height=2160)
    assert capture(scene) and scene.files.save(scene.data)
    accepted = stored_facts(scene)
    old['_file_history_sequence'] = 999
    assert scene.files.save(old)
    late = deepcopy(scene.data)
    late['_file_history_sequence'] = 1
    late['_file_start_observation']['facts']['video'] = VIDEO
    assert scene.files.save(late)
    assert stored_facts(scene) == accepted


def test_later_sound_change_with_missing_video_never_inherits_old_video(scene):
    assert capture(scene) and scene.files.save(scene.data)
    scene.data['_file_history'] = scene.files.begin(scene.file)
    scene.raw['audiostreams'][0]['codec'] = 'flac'
    scene.raw['subtitles'][0]['language'] = 'eng'
    scene.raw['currentvideostream'] = None
    assert capture(scene) and scene.files.save(scene.data)
    value = card(scene)
    facts = value['media_facts']['playback_start']['facts']
    assert 'video' not in facts and facts['audio']['codec'] == 'flac' and facts['subtitle']['language'] == 'eng'
    text = media_facts_text(value)
    assert '选中音轨：flac' in text and '选中字幕：eng' in text
    assert '视频：' not in text and 'hevc' not in text and '未知' not in text



@pytest.mark.parametrize('old_video', [False, True])
def test_previous_scoped_observation_is_readable_but_cannot_be_resubmitted(scene, old_video):
    assert capture(scene) and scene.files.save(scene.data)
    entry = stored_facts(scene)
    record = entry['observation']
    record.update(schema=1, expected=dict(boot_id='1'*32, epoch=2, request_id=scene.data['request_id'],
        native_instance='12345678-1234-1234-1234-123456789abc', file_sha256='a'*64, selection_epoch=4,
        expected_sequence=1, user_intent=0, subtitle_intent=0, audio_intent=0))
    if not old_video:
        record['facts'].pop('video')
    scene.db.set_item(history.FACTS_KEY, scene.file['id'], entry)
    path = Path(scene.db._database_path)
    before = path.read_bytes()
    reopened = history.FileHistory(scene.storage.PickleDatabase(profile_root=path.parent))
    displayed = reopened.media_facts([scene.file])[scene.file['id']]['playback_start']
    assert displayed == dict(recorded_at=record['recorded_at'], facts=record['facts'])
    assert path.read_bytes() == before
    replay = dict(scene.data, _file_history_sequence=2, _file_start_observation=record)
    assert reopened.save(replay)
    assert reopened.get(scene.file['id'])['sequence'] == 2
    assert 'playback_start' not in reopened.media_facts([scene.file])[scene.file['id']]


@pytest.mark.parametrize('change', ['unchanged', 'switch', 'aba', 'logout', 'renew'])
def test_slow_io_does_not_hold_an_account_lock_or_publish_a_revoked_result(scene, change):
    from bobbi_platform.account_manager import AccountManager
    manager = AccountManager(scene.root / 'account.json')
    def credential(user='123', suffix='A1_fixture'):
        return dict(app='os_linux', cookies=dict(UID=user + '_' + suffix, CID='fixture', SEID='fixture'))
    account = manager.install(credential(), manager.snapshot())
    scene.owner.session.current_request = lambda _: manager.is_current(account)
    entered, release, changed = Event(), Event(), Event()
    results = []
    def block(method):
        if method == 'Player.GetProperties':
            entered.set()
            assert release.wait(5)
    scene.before = block
    worker = Thread(target=lambda: results.append(capture(scene)))
    worker.start()
    assert entered.wait(3)

    def update():
        if change == 'unchanged':
            assert manager.is_current(account)
        elif change == 'logout':
            manager.logout(manager.snapshot())
        else:
            manager.install(credential('456' if change in ('switch', 'aba') else '123', 'B1_fixture'), manager.snapshot())
            if change == 'aba':
                manager.install(credential(), manager.snapshot())
        changed.set()
    mutation = Thread(target=update)
    mutation.start()
    try:
        assert changed.wait(2), 'Video IO retained the account lock'
    finally:
        release.set()
        worker.join(3)
        mutation.join(3)
    assert not worker.is_alive() and not mutation.is_alive()
    assert results == [change in ('unchanged', 'renew')]
    assert ('_file_start_observation' in scene.data) == results[0]
