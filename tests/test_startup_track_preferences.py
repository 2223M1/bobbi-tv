"""Real startup controller, ListItem and OSD against a stock Kodi RPC fixture."""
from types import SimpleNamespace as NS
import sys

import pytest

from bobbi_platform import kodi
from test_standard_osd import pad, product


@pytest.fixture
def tracks(pad, monkeypatch):
    p = pad
    p.row = p.actor.session.current
    p.row.pop('tracks', None)
    p.row['data'].pop('subtitles_path', None)
    p.settings = dict(auto_audio=True, auto_audio_language='None',
                      subtitle_automation=True, subtitle_language='None')
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', NS(get_setting=p.settings.get))
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.settings',
                        NS(subtitle_automation_enabled=lambda: p.settings['subtitle_automation']))
    p.sub_rows[0]['isdefault'] = p.audio_rows[0]['isdefault'] = True
    p.audio_rows[5].update(isoriginal=True, language='jpn')
    p.start = lambda: (p.actor.player.onAVStarted(), p.actor.tick())
    p.changes = lambda: [r for r in p.actions if isinstance(r, tuple)]
    return p


AUDIO = ('Player.SetAudioStream', dict(playerid=1, stream=5))
SUBTITLE = ('Player.SetSubtitle', dict(playerid=1, subtitle=10, enable=True))


@pytest.mark.parametrize('initial', ['visible', 'hidden', 'partial', 'already_ready'])
def test_subtitle_index_can_lag_the_table_and_audio_cache_during_startup(tracks, monkeypatch, initial):
    p = tracks
    p.state.position = 0
    p.sub_rows = [p.sub_rows[0], dict(p.sub_rows[10], index=1)]
    p.audio_rows = [p.audio_rows[0], dict(p.audio_rows[5], index=1)]
    original = kodi.rpc
    def rpc(method, params):
        result = original(method, params)
        if method == 'Player.GetProperties' and p.sub is None:
            result['currentsubtitle'] = {}  # Kodi returns no index before the current stream is published.
            if initial == 'partial':
                result['subtitles'] = p.sub_rows[:1]
        return result
    monkeypatch.setattr(kodi, 'rpc', rpc)
    start = p.actor.session.clock()
    p.actor.session.clock = lambda: start + elapsed / 1000
    # Cached indices can briefly revert even after the single setter was queued.
    first = 0 if initial == 'already_ready' else None
    audio = ('Player.SetAudioStream', dict(playerid=1, stream=1))
    subtitle = ('Player.SetSubtitle', dict(playerid=1, subtitle=1, enable=True))
    for elapsed, p.audio, p.sub, p.visible in (
            (0, 0, first, initial == 'visible'), (325, 0, first, False), (993, 1, first, False),
            (1137, 1, 0, False), (1421, 1, 0, False), (1822, 0, 1, False), (1972, 0, 0, False),
            (2543, 0, 0, True), (2994, 1, 1, True)):
        if elapsed >= 1822:
            p.actor.player.onAVChange()
        p.actor.tick()
        if p.sub is None:
            assert p.changes() == [audio]
        elif elapsed >= 1421 or initial == 'already_ready':
            assert p.changes() == [audio, subtitle]


@pytest.mark.parametrize('change', ['off', 'manual', 'profile', 'deadline'])
def test_waiting_for_a_subtitle_index_never_revives_a_revoked_choice(tracks, change):
    p = tracks
    p.settings['auto_audio'] = False
    p.sub, p.visible = None, False
    p.start()
    if change == 'off':
        p.row['manual_subtitle'] = True
    elif change == 'manual':
        p.visible = True
    elif change == 'profile':
        p.profile = False
    else:
        now = p.actor.session.clock()
        p.actor.session.clock = lambda: now + 8.1
    p.sub = 3 if change == 'manual' else 0
    p.start()
    assert not p.changes()


@pytest.mark.parametrize('change', ['transient', 'off', 'picked', 'lost_reply'])
def test_a_temporary_index_gap_preserves_the_last_valid_baseline(tracks, monkeypatch, change):
    p = tracks
    p.settings['auto_audio'] = False
    p.sub_rows[10]['isforced'] = True
    p.start()  # A known visible default with no full Chinese track yet.
    p.sub, p.visible = None, change != 'off'
    p.actor.player.onAVChange()
    p.actor.tick()
    assert not p.changes()
    if change == 'lost_reply':
        original = kodi.rpc
        def rpc(method, params):
            result = original(method, params)
            if method == 'Player.SetSubtitle':
                raise RuntimeError('lost acknowledgement')
            return result
        monkeypatch.setattr(kodi, 'rpc', rpc)
    p.sub, p.visible = (3 if change == 'picked' else 0), True
    p.sub_rows[10]['isforced'] = False
    p.start()
    p.sub = 0
    p.start()
    assert p.changes() == ([SUBTITLE] if change in ('transient', 'lost_reply') else [])


@pytest.mark.parametrize('audio,subtitle', [(True, True), (True, False), (False, True), (False, False)])
def test_original_audio_and_full_chinese_are_independent_single_decisions(tracks, audio, subtitle):
    p = tracks
    p.settings.update(auto_audio=audio, subtitle_automation=subtitle)
    p.start()
    assert p.changes() == ([AUDIO] if audio else []) + ([SUBTITLE] if subtitle else [])
    if not audio and not subtitle:
        assert not p.reads
    reads = list(p.reads)
    p.audio, p.sub, p.visible = 3, 6, False
    p.actor.player.onAVChange()
    p.start()
    assert p.reads == reads and p.audio == 3 and not p.visible


@pytest.mark.parametrize('reason', ['missing_original', 'ambiguous', 'commentary', 'impaired', 'forced',
                                    'manual', 'invalid_default', 'off', 'unknown_preference'])
def test_an_unproven_original_or_non_default_selection_cannot_override_audio(tracks, reason):
    p = tracks
    if reason == 'missing_original':
        p.audio_rows[5].pop('isoriginal')  # A track name alone cannot attest original language.
    if reason == 'ambiguous':
        p.audio_rows[7]['isoriginal'] = True
    if reason == 'commentary':
        p.audio_rows[5]['name'] = 'Director commentary'
    if reason == 'impaired':
        p.audio_rows[5]['isimpaired'] = True
    if reason == 'forced':
        p.audio_rows[5]['isforced'] = True
    if reason == 'manual':
        p.audio = 4
    if reason == 'invalid_default':
        p.audio_rows[0]['isdefault'] = 'true'
    if reason == 'off':
        p.settings['auto_audio'] = 'false'
    if reason == 'unknown_preference':
        p.settings['auto_audio_language'] = 'unsupported'
    p.start()
    assert p.changes() == [SUBTITLE]


@pytest.mark.parametrize('audio,code,subtitle,subcode', [
    ('Korean', 'kor', 'Japanese', 'jpn'),
    ('Hindi', 'hin', 'Indonesia', 'ind'),
    ('Indonesia', 'ind', 'Hindi', 'hin'),
    ('German', 'ger', 'French', 'fre'),
    ('Greek', 'gre', 'Dutch', 'dut'),
])
def test_two_explicit_language_preferences_override_the_defaults(tracks, audio, code, subtitle, subcode):
    p = tracks
    p.settings.update(auto_audio_language=audio, subtitle_language=subtitle)
    p.audio_rows[8]['language'] = code
    p.sub_rows[7]['language'] = subcode
    p.start()
    assert p.changes() == [('Player.SetAudioStream', dict(playerid=1, stream=8)),
                           ('Player.SetSubtitle', dict(playerid=1, subtitle=7, enable=True))]


@pytest.mark.parametrize('case', ['manual', 'attached', 'non_default', 'no_chinese'])
def test_manual_or_external_subtitles_and_no_matching_embedded_track_keep_their_choice(tracks, case):
    p = tracks
    if case == 'manual':
        p.row['data']['_manual_subtitles'] = True
    if case == 'attached':
        p.row['data']['subtitles_path'] = ['/fixture/manual.ass']
    if case == 'non_default':
        p.sub = 3
    if case == 'no_chinese':
        p.sub_rows[10]['isforced'] = True
    p.start()
    assert p.changes() == [AUDIO] and not p.state.subtitles


@pytest.mark.parametrize('case', ['audio', 'subtitle'])
def test_an_osd_pick_before_the_first_populated_table_wins_for_its_own_track(tracks, case):
    p = tracks
    p.open()
    p.panel(case)
    p.pick('0' if case == 'audio' else 'toggle')
    assert p.row.get('manual_' + case) is True
    p.actions.clear()
    p.start()
    assert p.changes() == ([SUBTITLE] if case == 'audio' else [AUDIO])


@pytest.mark.parametrize('case', ['audio', 'subtitle'])
def test_an_obsolete_panel_cannot_claim_a_manual_pick_for_the_current_request(tracks, case):
    p = tracks
    p.panel(case)
    (p.audio_rows if case == 'audio' else p.sub_rows)[1]['name'] = 'replacement'
    p.pick('1')
    assert not p.changes() and not p.row.get('manual_' + case)


def test_a_host_without_a_profile_check_never_changes_tracks_or_reports_a_failure(tracks):
    p = tracks
    del p.actor.host.check_profile
    before = list(p.state.reports)
    p.start()
    assert not p.changes() and not p.reads and p.state.reports == before


def test_empty_audio_table_does_not_keep_polling_after_startup(tracks, monkeypatch):
    p = tracks
    p.settings['subtitle_automation'] = False
    original = kodi.rpc
    calls = []
    def rpc(method, params):
        if method == 'Player.GetProperties':
            calls.append(method)
            return dict(audiostreams=[], currentaudiostream=None)
        return original(method, params)
    monkeypatch.setattr(kodi, 'rpc', rpc)
    p.start()
    start = p.actor.session.clock()
    p.actor.session.clock = lambda: start + 2.1
    for _ in range(12):
        p.start()
    assert len(calls) == 1 and not p.changes()


@pytest.mark.parametrize('case', ['settings', 'profile', 'table', 'foreign_file', 'lost_reply', 'late'])
def test_late_audio_initialization_is_bounded_and_never_replays_an_uncertain_choice(tracks, monkeypatch, case):
    p = tracks
    original = kodi.rpc
    p.settings['subtitle_automation'] = False
    attempts = []
    p.empty = True
    def rpc(method, params):
        if method == 'Player.GetItem' and not p.empty and case == 'foreign_file':
            return dict(item=dict(type='movie', file='/new/file.mkv'))
        if method == 'Player.GetProperties' and 'audiostreams' in params['properties']:
            if p.empty:
                return dict(audiostreams=[], currentaudiostream=None)
            attempts.append(True)
            if len(attempts) == 2:
                if case == 'profile':
                    p.profile = False
                if case == 'settings':
                    p.settings['auto_audio'] = False
                if case == 'table':
                    p.audio_rows[5]['name'] = 'New track'
        result = original(method, params)
        if case == 'lost_reply' and method == 'Player.SetAudioStream':
            raise RuntimeError('lost acknowledgement')
        return result
    monkeypatch.setattr(kodi, 'rpc', rpc)
    p.start()
    assert not p.changes()
    p.empty = False
    p.start()
    p.audio = 0
    p.start()
    assert p.changes() == ([AUDIO] if case in ('late', 'lost_reply') else [])


@pytest.mark.parametrize('case', ['audio_error', 'disabled', 'language_change', 'external'])
def test_a_failed_audio_probe_or_a_late_subtitle_decision_are_checked_separately(tracks, monkeypatch, case):
    p = tracks
    original = kodi.rpc
    checks = []
    def rpc(method, params):
        if method == 'Player.GetProperties':
            if 'audiostreams' in params['properties'] and case == 'audio_error':
                raise RuntimeError('no audio table')
            if 'subtitles' in params['properties']:
                checks.append(True)
                if len(checks) == 2:
                    if case == 'disabled':
                        p.settings['subtitle_automation'] = False
                    if case == 'language_change':
                        p.settings['subtitle_language'] = 'Japanese'
                    if case == 'external':
                        p.row['data']['subtitles_path'] = ['/fixture/saved.srt']
        return original(method, params)
    monkeypatch.setattr(kodi, 'rpc', rpc)
    p.start()
    p.start()
    assert p.changes() == ([SUBTITLE] if case == 'audio_error' else [AUDIO])


@pytest.mark.parametrize('values,continuing', [
    (dict(_resume_offset_seconds=230), True),
    (dict(_pan_file=True, _file_resume_position=62), True),
    (dict(_bobbi_resume_percent=25), True),
    (dict(trakt_resume_progress=27), True),
    (dict(_resume_offset_seconds=0), False),
    (dict(_bobbi_start_over=True, _resume_offset_seconds=200), False),
    (dict(_mounted_path=True, _resume_offset_seconds=200), False),
    (dict(_resume_offset_seconds=True), False),
    (dict(_bobbi_resume_percent=100), False),
])
def test_only_a_real_submitted_resume_preserves_kodis_remembered_tracks_and_off(tracks, values, continuing):
    p = tracks
    data = p.row['data']
    data.pop('_owned_source', None)
    data.update(values)
    p.visible = False
    item = kodi.make_item(data['url'], data)
    assert bool(item.getProperty('StartPercent') or float(item.getProperty('StartOffset') or 0)) == continuing
    p.start()
    assert p.changes() == ([] if continuing else [AUDIO, SUBTITLE])
    if continuing:
        assert not p.reads and not p.visible


def test_every_saved_track_option_maps_to_an_actual_stream_language(tracks):
    from bobbi_platform.track_preferences import _LANGUAGES
    from lib.clients.subtitle.utils import get_language_code, language_code_to_name

    for option in _LANGUAGES:
        code = get_language_code(option)
        assert code and len(code) == 3, option
        assert get_language_code(language_code_to_name(code)) == code
    assert get_language_code('Indonesian') == get_language_code('Indonesia')
