"""Stock Kodi language preferences and external subtitle ownership, no player patch."""
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_standard_osd import pad, product
from bobbi_core.subtitle_candidates import publish
from bobbi_platform import kodi


@pytest.fixture
def enabled(pad, monkeypatch):
    row = pad.actor.session.current
    row.pop('tracks', None)
    row['data'].pop('subtitles_path', None)
    pad.settings = dict(subtitle_language='Chinese', auto_audio=False, auto_audio_language='None')
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', SimpleNamespace(get_setting=pad.settings.get))
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.settings', SimpleNamespace(subtitle_automation_enabled=lambda: True))
    pad.sub_rows[0]['isdefault'] = True
    pad.audio_rows[0]['isdefault'] = True
    return pad


def test_visible_default_chooses_one_real_full_chinese_track_then_respects_off(enabled):
    pad = enabled
    pad.actor.player.onAVStarted()
    pad.actor.tick()
    assert pad.actions == [('Player.SetSubtitle', dict(playerid=1, subtitle=10, enable=True))]
    pad.visible = False
    pad.actor.player.onAVChange()
    pad.actor.tick()
    pad.actor.player.onAVStarted()
    pad.actor.tick()
    assert len(pad.actions) == 1


@pytest.mark.parametrize('reason', ['manual_off', 'manual_track', 'uploaded', 'profile', 'file',
                                    'account', 'track_table', 'changed_during_read', 'forced_only'])
def test_no_auto_override_or_guess_after_user_choice_or_uncertain_observation(enabled, monkeypatch, reason):
    pad = enabled
    if reason in ('manual_off', 'manual_track'):
        pad.sub_rows[10]['isforced'] = True
        pad.actor.tick()
        pad.sub_rows[10]['isforced'] = False
    if reason == 'manual_off':
        pad.visible = False
    if reason == 'manual_track':
        pad.sub = 1
    if reason == 'uploaded':
        pad.actor.session.current['data']['_manual_subtitles'] = True
    if reason == 'profile':
        pad.profile = False
    if reason == 'file':
        pad.state.url = '/other.mkv'
    if reason == 'account':
        pad.actor.session.accounts.is_current = lambda _: False
    if reason == 'forced_only':
        pad.sub_rows[10]['isforced'] = True
    if reason in ('track_table', 'changed_during_read'):
        original = kodi.rpc
        calls = []
        def change(method, body):
            if method == 'Player.GetProperties':
                calls.append(method)
                if len(calls) == 2:
                    if reason == 'track_table':
                        pad.sub_rows[10]['name'] = 'other'
                    else:
                        pad.visible = False
            return original(method, body)
        monkeypatch.setattr(kodi, 'rpc', change)
    pad.actor.player.onAVStarted()
    pad.actor.tick()
    assert not pad.actions


@pytest.mark.parametrize('track,language', [('original','None'), ('jpn','Japanese')])
def test_confirmed_unique_audio_preference_uses_the_observed_index(enabled, track, language):
    pad = enabled
    pad.actor.session.current['data']['_manual_subtitles'] = True
    pad.settings.update(auto_audio=True, auto_audio_language=language)
    pad.visible = False
    if track == 'original':
        pad.audio_rows[5]['isoriginal'] = True
    else:
        pad.audio_rows[5]['language'] = track
    pad.actor.player.onAVStarted()
    pad.actor.tick()
    assert pad.actions == [('Player.SetAudioStream', dict(playerid=1, stream=5))]


def test_no_auto_switch_when_more_than_one_track_qualifies(enabled):
    pad = enabled
    pad.actor.session.current['data']['_manual_subtitles'] = True
    pad.settings.update(auto_audio=True, auto_audio_language='English')
    pad.visible = False
    pad.actor.player.onAVStarted()
    pad.actor.tick()
    assert not pad.actions


def test_disabled_automation_neither_queries_nor_modifies_playback(enabled, monkeypatch):
    pad = enabled
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.settings', SimpleNamespace(subtitle_automation_enabled=lambda: False))
    pad.actor.player.onAVStarted()
    pad.actor.tick()
    assert not pad.actions and not pad.reads


def test_cached_prepared_subtitle_is_rechecked_at_offer(pad, tmp_path):
    descriptor = publish(b'fixture', '.srt', tmp_path)
    scope = {'account_id': 'fixture', 'epoch': 3}
    row = pad.actor.session.current
    row['subtitle'] = dict(file=descriptor['path'], bytes=descriptor['bytes'],
                           sha256=descriptor['sha256'], account_scope=scope)
    message = dict(operation='subtitle_candidate', request_id=row['request_id'])
    assert pad.actor.dispatch(message) == {}


def test_unreadable_export_cannot_reach_kodi(pad, tmp_path):
    from lib.services.subtitle_fallback import kodi_candidate
    descriptor = publish(b'fixture', '.srt', tmp_path)
    record = dict(file=dict(descriptor, sha256='0'*64))
    provider = SimpleNamespace(candidate_current=lambda _: True)
    assert kodi_candidate(record, provider, tmp_path, lambda: False) is None
    assert not pad.state.subtitles and not pad.actions
