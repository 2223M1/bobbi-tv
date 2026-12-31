"""Real startup controller, ListItem and OSD against a stock Kodi RPC fixture."""
from pathlib import Path
from threading import Event
from types import SimpleNamespace as NS
import sys

import pytest

from bobbi_platform import kodi
from test_standard_osd import pad, product
from test_standard_product import handoff, selected


@pytest.fixture
def tracks(pad, monkeypatch):
    p = pad
    p.row = p.actor.session.current
    p.row.tracks.controller = None
    p.row.data.pop('subtitles_path', None)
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


@pytest.mark.parametrize('outcome', ['attach', 'embedded', 'no_match', 'changed_file', 'late_index'])
def test_empty_table_starts_one_lookup_but_only_commits_after_embedded_grace(
        tracks, product, tmp_path, monkeypatch, outcome):
    from bobbi_core.subtitle_candidates import publish
    p = tracks
    p.settings['auto_audio'] = False
    embedded = p.sub_rows
    p.sub_rows, p.sub, p.visible = [], None, False
    saved = publish(b'fixture', '.srt', tmp_path)
    lookups = []

    def discover(data, host, deadline, cancelled):
        lookups.append(data['_account'])
        if outcome != 'no_match':
            return dict(file=saved['path'], bytes=saved['bytes'], sha256=saved['sha256'])

    monkeypatch.setattr(product.module, 'discover', discover)
    p.dialog.notification = lambda *a, **kw: None
    start = product.clock[0]
    p.start()
    product.actor.subtitle_worker.join(1)
    assert lookups == [p.row.account]
    product.clock[0] = start + 1.4
    p.actor.tick()
    assert not p.state.subtitles and not p.changes()
    if outcome in ('embedded', 'late_index'):
        p.sub_rows = embedded
        if outcome == 'embedded':
            p.sub = 0
    if outcome == 'changed_file':
        Path(saved['path']).chmod(0o600)
        Path(saved['path']).write_bytes(b'changed')
    product.clock[0] = start + 1.5
    p.actor.tick()
    reads = list(p.reads)
    for _ in range(10):
        p.actor.tick()
    assert p.reads == reads
    if outcome == 'late_index':
        assert not p.state.subtitles and not p.changes()
        p.sub = 0
        p.actor.player.onAVChange()
        p.actor.tick()
    assert p.state.subtitles == ([saved['path']] if outcome == 'attach' else [])
    assert p.changes() == ([SUBTITLE] if outcome in ('embedded', 'late_index') else [])
    product.clock[0] = start + 4
    p.start()
    assert len(lookups) == 1 and p.actor.subtitle_worker is None


@pytest.mark.parametrize('winner', ['embedded', 'manual'])
def test_a_late_embedded_table_or_osd_pick_cancels_the_inflight_lookup(tracks, product, monkeypatch, winner):
    p = tracks
    p.settings['auto_audio'] = False
    embedded = p.sub_rows
    p.sub_rows, p.sub, p.visible = [], None, False
    started, release = Event(), Event()
    checks = []

    def discover(data, host, deadline, cancelled):
        checks.append(cancelled)
        started.set()
        release.wait(3)
        return {'file': 'late.ass'}

    monkeypatch.setattr(product.module, 'discover', discover)
    p.start()
    worker = p.actor.subtitle_worker
    try:
        assert started.wait(1) and not checks[0]()
        p.sub_rows, p.sub, p.visible = embedded, 0, True
        if winner == 'manual':
            p.open()
            p.panel('subtitle')
            p.pick('toggle')
        p.actor.player.onAVChange()
        p.actor.tick()
        assert checks[0]()
    finally:
        release.set()
        worker.join(1)
    p.actor.tick()
    assert not p.row.tracks.candidate and not p.state.subtitles
    assert (SUBTITLE in p.changes()) == (winner == 'embedded')


@pytest.mark.parametrize('change', ['manual', 'profile', 'shutdown', 'same_request'])
def test_finished_empty_table_lookup_is_rechecked_before_the_owner_publishes_it(tracks, change):
    p = tracks
    p.settings['auto_audio'] = False
    p.sub_rows, p.sub, p.visible = [], None, False
    p.start()
    p.actor.subtitle_worker.join(1)
    assert p.actor.subtitle_job['result']
    if change == 'manual':
        p.row.tracks.controller.finish()
    elif change == 'profile':
        p.profile = False
    elif change == 'shutdown':
        p.actor.host.stopping.set()
    else:
        p.actor.session.select(p.row.request_id, p.row.account)
    p.actor.tick()
    assert not p.actor.session.current.tracks.candidate and not p.state.subtitles


@pytest.mark.parametrize('elapsed,outcome', [
    (.5, 'reused_request'), (7.9, 'attach'), (8.1, 'attach'), (11.1, 'attach'),
    (11.1, 'manual'), (11.1, 'phone'), (32.1, 'timeout'),
])
def test_a_slow_previous_episode_lookup_cannot_supply_or_starve_the_next_episode(
        tracks, product, tmp_path, monkeypatch, elapsed, outcome):
    from bobbi_core.subtitle_candidates import publish
    p = tracks
    p.settings['auto_audio'] = False
    p.row.data.update(mode='tv', tv_data=dict(season=1, episode=1))
    p.sub_rows, p.sub, p.visible = [], None, False
    p.dialog.notification = lambda *a, **kw: None
    files = {i: publish(str(i).encode(), '.ass', tmp_path) for i in (1, 2)}
    started, release = Event(), Event()
    episodes = []

    def discover(data, *_):
        episode = data['tv_data']['episode']
        episodes.append(episode)
        if episode == 1:
            started.set()
            release.wait(3)
        saved = files[episode]
        return dict(file=saved['path'], bytes=saved['bytes'], sha256=saved['sha256'])

    monkeypatch.setattr(product.module, 'discover', discover)
    p.start()
    old_worker = p.actor.subtitle_worker
    try:
        assert started.wait(1)
        data = selected(product, 'a' if outcome == 'reused_request' else 'b')
        data.update(url='https://media.example/episode2.mkv', tv_data=dict(season=1, episode=2),
                    _resume_offset_seconds=55)
        handoff(product, data)
        product.clock[0] += elapsed
    finally:
        release.set()
        old_worker.join(1)
    if outcome == 'manual':
        p.actor.session.current.tracks.manual_subtitle = True
    if outcome == 'phone':
        p.sub_rows, p.sub, p.visible = [dict(index=0, language='eng', isdefault=True),
                                      dict(index=1, language='jpn')], 1, True
    p.start()
    if outcome in ('manual', 'phone', 'timeout'):
        assert p.actor.subtitle_worker is None and episodes == [1]
        assert not p.state.subtitles and not p.changes()
        return
    p.actor.subtitle_worker.join(1)
    product.clock[0] += 1.5
    p.actor.tick()
    assert episodes == [1, 2] and p.state.subtitles == [files[2]['path']]


@pytest.fixture
def repeated_bt(tracks, monkeypatch):
    from urllib.parse import quote
    p = tracks
    p.settings['auto_audio'] = False
    p.row.data.pop('_owned_source')
    file = dict(id=7, path='Season 1/第01集.mkv', length=655703121)
    digest = 'a' * 40
    p.bare = 'http://127.0.0.1:18762/stream/' + quote(file['path'])
    p.state.url = p.bare + '?link=' + digest + '&index=7&play'
    p.row.source.ticket = 'bt:' + digest
    p.row.data.update(url=p.state.url, resolved_backend='local_torrserver', info_hash=digest, file_id=7,
                         torrent_path=file['path'], _torrent=dict(info_hash=digest, file=file))
    p.state.item.getPath = lambda: p.state.url
    p.projected = p.bare
    p.lookups = []
    p.actor.start_discovery = lambda row, stop: p.lookups.append(row.request_id) or True
    p.sub_rows = [dict(index=0, language='jpn', isdefault=True), dict(index=1, language='eng')]
    rpc = kodi.rpc
    def read(method, params):
        if method == 'Player.GetItem':
            return dict(item=dict(type='episode', file=p.projected))
        return rpc(method, params)
    monkeypatch.setattr(kodi, 'rpc', read)
    now = p.actor.session.clock()
    p.advance = lambda t: setattr(p.actor.session, 'clock', lambda: now + t)
    return p


@pytest.mark.parametrize('transport', [False, True])
@pytest.mark.parametrize('state', ['fresh', 'resume', 'forced', 'empty'])
def test_a_replayed_local_bt_can_discover_and_attach_one_verified_sidecar(repeated_bt, tmp_path, transport, state):
    import json
    import time
    from lib.cinema.frontend_contract import history_torrent_identity
    from bobbi_core.torrent_subtitles import fetch_candidate
    p = repeated_bt
    if transport:
        p.row.source.ticket = 'transport:' + 'e' * 64
    if state != 'fresh':
        p.row.data['_bobbi_resume_percent'] = 25
        p.visible = False
    if state == 'forced':
        p.sub_rows.extend(dict(index=i, language='eng') for i in range(2, 46))
        p.sub_rows[45].update(language='zho', isforced=True)
        p.sub, p.visible = 45, True
    if state == 'empty':
        p.sub_rows, p.sub = [], None
    p.start()
    assert bool(p.lookups) == (state == 'empty')
    p.advance(1.8)
    p.actor.tick()
    assert p.lookups == [p.row.request_id]
    text = '[Script Info]\n[Events]\nFormat: Start, End, Text\nDialogue: 0:00:02.00,0:00:05.00,字幕对白\n'
    raw = b'\xff\xfe' + text.ljust(42900).encode('utf-16-le')
    data = p.row.data
    meta = data['_torrent']
    def request(url, *_args, **kw):
        if kw['method'] == 'POST':
            return json.dumps(dict(hash=meta['info_hash'], file_stats=[
                meta['file'], dict(id=8, path='Season 1/第01集.gb.ass', length=len(raw))])).encode()
        assert url.endswith('?link=' + meta['info_hash'] + '&index=8&play')
        return raw
    saved = fetch_candidate(None, 'http://127.0.0.1:18762', None, meta,
                            dict(file_identity=history_torrent_identity(data)), dict(duration=None),
                            time.monotonic() + 8, lambda: False, tmp_path, transport=request)['file']
    assert saved['bytes'] == len(raw) == 85802
    p.row.tracks.candidate = dict(file=saved['path'], bytes=saved['bytes'], sha256=saved['sha256'])
    p.dialog.notification = lambda *a, **kw: None
    p.actor.tick()
    p.start()
    assert p.state.subtitles == [saved['path']] and not p.changes()


def test_replayed_bt_rechecks_both_player_paths_after_the_rpc_table(repeated_bt, monkeypatch):
    p = repeated_bt
    p.sub_rows.append(dict(index=2, language='zho'))
    rpc = kodi.rpc
    def change(method, params):
        result = rpc(method, params)
        if method == 'Player.GetProperties':
            p.state.item.getPath = lambda: p.state.url.replace('index=7', 'index=8')
        return result
    monkeypatch.setattr(kodi, 'rpc', change)
    p.start()
    assert not p.changes() and not p.lookups


@pytest.mark.parametrize('change', ['title', 'origin', 'path', 'query', 'resource', 'item', 'missing_request',
                                    'missing_reservation', 'different_hash', 'wrong_id', 'changed_size',
                                    'server', 'missing_metadata', 'manual', 'profile', 'revision', 'resumed_pick'])
def test_bare_rpc_file_never_authorizes_ambiguous_or_stale_startup(repeated_bt, monkeypatch, change):
    p = repeated_bt
    data = p.row.data
    if change == 'title':
        p.projected = '第01集.mkv'
    if change == 'origin':
        p.projected = p.bare.replace('18762', '18763')
    if change == 'path':
        p.projected = p.bare.replace('Season', 'Other')
    if change == 'query':
        p.projected = p.bare + '?link=other'
    if change == 'resource':
        p.projected = p.bare.replace('127.0.0.1', 'media.invalid')
        p.state.url = data['url'] = data['url'].replace('127.0.0.1', 'media.invalid')
    if change == 'item':
        p.state.item.getPath = lambda: p.bare
    if change == 'missing_request':
        p.state.item.setProperty('bobbi.standard.request', '')  # Tag fallback is insufficient here.
    if change == 'missing_reservation':
        p.row.source.ticket = ''
    if change == 'different_hash':
        p.row.source.ticket = 'bt:' + 'b' * 40
    if change == 'wrong_id':
        data['file_id'] = 2
    if change == 'changed_size':
        data['torrent_file_bytes'] = 123
    if change == 'server':
        data['resolved_backend'] = 'other'
    if change == 'missing_metadata':
        data.pop('_torrent')
    if change == 'manual':
        p.row.tracks.manual_subtitle = True
    if change == 'profile':
        p.profile = False
    if change == 'revision':
        rpc = kodi.rpc
        def changing(method, params):
            if method == 'Player.GetProperties':
                p.actor.player.onAVChange()
            return rpc(method, params)
        monkeypatch.setattr(kodi, 'rpc', changing)
    if change == 'resumed_pick':
        data['_bobbi_resume_percent'] = 25
        p.sub = 1  # The phone had already selected a non-default full track.
    p.start()
    p.advance(1.8)
    p.actor.tick()
    assert not p.lookups and not p.changes() and not p.state.subtitles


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


@pytest.mark.parametrize('change', ['settled', 'off', 'phone', 'manual', 'changed_track', 'paused',
                                    'positive_initial', 'advanced', 'resume', 'late'])
def test_only_the_same_foreign_default_hidden_at_zero_can_settle_during_open(
        tracks, product, change):
    p = tracks
    p.settings['auto_audio'] = False
    p.state.position = .1 if change == 'positive_initial' else 0
    p.sub_rows = [dict(index=0, language='jpn', isdefault=True), dict(index=1, language='eng')]
    p.sub, p.visible = 0, False
    if change == 'resume':
        p.row.data['_resume_offset_seconds'] = 15
    lookups = []
    p.actor.start_discovery = lambda row, stop: lookups.append(row.request_id) or True
    p.start()
    product.clock[0] += 3.1 if change == 'late' else .75
    p.visible = True
    if change == 'phone':
        p.sub = 1
    if change == 'manual':
        p.row.tracks.manual_choice('subtitle')
    if change == 'changed_track':
        p.sub_rows[0]['language'] = 'eng'
    if change == 'advanced':
        p.state.position = 1.6
    if change == 'paused':
        p.actor.session.paused = lambda: True
    p.start()
    if change == 'off':
        p.visible = False
    product.clock[0] += 1
    p.start()
    assert lookups == ([p.row.request_id] if change == 'settled' else [])
    assert not p.changes()


@pytest.mark.parametrize('change', ['off', 'manual', 'profile', 'deadline'])
def test_waiting_for_a_subtitle_index_never_revives_a_revoked_choice(tracks, change):
    p = tracks
    p.settings['auto_audio'] = False
    p.sub, p.visible = None, False
    p.start()
    if change == 'off':
        p.row.tracks.manual_subtitle = True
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


@pytest.mark.parametrize('change', ['off', 'picked', 'manual'])
def test_an_explicit_action_after_the_initial_default_is_shown_cancels_discovery(tracks, product, change):
    p = tracks
    p.settings['auto_audio'] = False
    p.state.position = 0
    p.sub_rows = [dict(index=0, language='jpn', isdefault=True), dict(index=1, language='eng')]
    p.sub, p.visible = 0, False
    stops = []
    p.actor.start_discovery = lambda row, stop: stops.append(stop) or True
    p.start()
    for delay, position, p.visible in ((1.65, .677, False), (.38, 1.053, True)):
        product.clock[0] += delay
        p.state.position = position
        p.start()
    assert len(stops) == 1 and not stops[0].is_set()
    if change == 'off':
        p.visible = False
    if change == 'picked':
        p.sub = 1
    if change == 'manual':
        p.row.tracks.manual_choice('subtitle')
    product.clock[0] += .38
    p.start()
    assert stops[0].is_set() and not p.changes() and not p.state.subtitles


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


@pytest.mark.parametrize('reason', ['missing_original', 'commentary', 'impaired', 'forced',
                                    'manual', 'invalid_default', 'off', 'unknown_preference'])
def test_an_unproven_original_or_non_default_selection_cannot_override_audio(tracks, reason):
    p = tracks
    if reason == 'missing_original':
        p.audio_rows[5].pop('isoriginal')  # A track name alone cannot attest original language.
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
        p.row.data['_manual_subtitles'] = True
    if case == 'attached':
        p.row.data['subtitles_path'] = ['/fixture/manual.ass']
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
    assert getattr(p.row.tracks, 'manual_' + case) is True
    p.actions.clear()
    p.start()
    assert p.changes() == ([SUBTITLE] if case == 'audio' else [AUDIO])


@pytest.mark.parametrize('case', ['audio', 'subtitle'])
def test_an_obsolete_panel_cannot_claim_a_manual_pick_for_the_current_request(tracks, case):
    p = tracks
    p.panel(case)
    (p.audio_rows if case == 'audio' else p.sub_rows)[1]['name'] = 'replacement'
    p.pick('1')
    assert not p.changes() and not getattr(p.row.tracks, 'manual_' + case)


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


@pytest.mark.parametrize('case', ['default', 'no_event', 'stale_index', 'phone', 'osd', 'expired', 'slow', 'settings'])
def test_audio_table_can_precede_its_cached_current_index(tracks, product, monkeypatch, case):
    p = tracks
    p.settings['subtitle_automation'] = False
    original = kodi.rpc
    samples = []
    start = product.clock[0]

    def rpc(method, params):
        result = original(method, params)
        if method == 'Player.GetProperties' and 'audiostreams' in params['properties']:
            elapsed = product.clock[0] - start
            samples.append(elapsed)
            if elapsed < 1 or case == 'expired':
                result['currentaudiostream'] = {'index': 99} if case == 'stale_index' else {}
            elif case == 'slow':
                product.clock[0] = start + 2.1
        return result

    monkeypatch.setattr(kodi, 'rpc', rpc)
    p.start()
    for milliseconds in range(50, 1000, 50):
        product.clock[0] = start + milliseconds / 1000
        p.actor.tick()
    assert not p.changes() and 1 <= len(samples) <= 3
    if case == 'phone':
        p.audio = 3
    if case == 'osd':
        p.row.tracks.manual_audio = True
    if case == 'settings':
        p.settings['auto_audio'] = False
    product.clock[0] = start + 1.2
    if case != 'no_event':
        p.actor.player.onAVChange()
    p.actor.tick()
    assert p.changes() == ([AUDIO] if case in ('default', 'no_event', 'stale_index') else [])
    reads = list(samples)
    p.audio = 0
    product.clock[0] = start + (2.1 if case in ('expired', 'slow') else 1.6)
    for _ in range(5):
        p.start()
    assert samples == reads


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
                        p.row.data['subtitles_path'] = ['/fixture/saved.srt']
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
    data = p.row.data
    data.pop('_owned_source', None)
    data.update(values)
    p.sub, p.visible = 10, False
    p.sub_rows[0]['isdefault'] = False
    p.sub_rows[10]['isdefault'] = True
    item = kodi.make_item(data['url'], data)
    assert bool(item.getProperty('StartPercent') or float(item.getProperty('StartOffset') or 0)) == continuing
    p.start()
    assert p.changes() == ([] if continuing else [AUDIO, SUBTITLE])
    if continuing:
        reads = list(p.reads)
        p.start()
        assert p.reads == reads and not p.visible and not p.changes()


@pytest.mark.parametrize('forced', [False, True])
@pytest.mark.parametrize('visible', [False, True])
@pytest.mark.parametrize('resume', [False, True])
def test_large_table_recovers_chinese_over_foreign_defaults_and_forced_tracks(
        tracks, forced, visible, resume):
    p = tracks
    p.sub_rows.extend(dict(index=i, language='eng') for i in range(len(p.sub_rows), 46))
    p.sub, p.visible = (11 if forced else 0), visible
    if resume:
        p.row.data['_resume_offset_seconds'] = 92
    p.start()
    assert p.changes() == ([] if resume else [AUDIO]) + [SUBTITLE]
    p.sub, p.visible = 3, False
    p.start()
    assert p.changes().count(SUBTITLE) == 1 and not p.visible


@pytest.mark.parametrize('current,other,language', [
    ('Series.BIG5.ass', 'Series.GB.ass', 'und'),
    ('Series [GB+BIG5].BIG5.ass', 'Series [GB+BIG5].GB.ass', 'und'),
    ('Series.tc.ass', 'Series.sc.ass', 'und'),
    ('Series.tc.ass', 'Series.sc.ass', 'srd'),
    ('BIG5 双语 (External)', 'GB (External)', ''),
    ('tc (External)', '(External)', 'srd'),
    ('DBD tc （外挂）', 'DBD （外挂）', 'srd'),
    ('Chinese (Traditional)', 'Chinese (Simplified)', 'chi'),
])
def test_simplified_sidecar_beats_a_traditional_default(tracks, monkeypatch, current, other, language):
    p = tracks
    if current.endswith('（外挂）'):
        monkeypatch.setattr(sys.modules['xbmc'], 'getLocalizedString', lambda key: '（外挂）', raising=False)
    p.settings['auto_audio'] = False
    p.sub_rows[0].update(name=current, language='und')
    p.sub_rows[10].update(name=other, language=language)
    p.start()
    assert p.changes() == [SUBTITLE]


@pytest.mark.parametrize('case', ['sardinian', 'different_group', 'multiple', 'foreign', 'foreign_tc', 'forced'])
def test_a_sardinian_code_or_ambiguous_label_alone_is_not_chinese(tracks, case):
    p = tracks
    p.settings['auto_audio'] = False
    p.sub_rows[0].update(name='tc (External)' if case != 'different_group' else 'Other tc (External)', language='')
    p.sub_rows[10].update(name='(External)', language='srd')
    if case == 'sardinian':
        p.sub_rows[0].update(name='English', language='eng')
    if case == 'multiple':
        p.sub_rows[9].update(name='(External)', language='srd')
    if case == 'foreign':
        p.sub_rows[10].update(name='简体中文', language='eng')
    if case == 'foreign_tc':
        p.sub_rows[0].update(language='eng')
    if case == 'forced':
        p.sub_rows[10]['isforced'] = True
    p.start()
    assert not p.changes() and not p.state.subtitles


@pytest.mark.parametrize('language,name', [('chi', '简体双语'), ('zh-cn', '简中双语'), ('und', 'GB 双语 (External)')])
def test_equivalent_full_chinese_keeps_the_current_track(tracks, language, name):
    p = tracks
    p.settings['auto_audio'] = False
    p.sub_rows[0].update(language=language, name=name)
    p.start()
    assert not p.changes() and p.actor.subtitle_worker is None


@pytest.mark.parametrize('case', ['missing', 'manual', 'attached', 'sc', 'hidden', 'gb', 'remembered_off', 'other'])
def test_an_automatic_listitem_attachment_is_confirmed_against_the_actual_table(tracks, case):
    p = tracks
    p.settings['auto_audio'] = False
    name = 'a' * 32
    path = '/profile/Series.sc.ass' if case == 'sc' else '/profile/' + name + '.ass'
    p.row.data.update(_auto_subtitles=True, subtitles_path=[path])
    if case in ('missing', 'manual'):
        p.row.data.update(_resume_offset_seconds=271, _manual_subtitles=case == 'manual')
        p.sub_rows, p.sub, p.visible = [], None, False
    elif case == 'sc':
        p.sub_rows[10].update(name='(External)', language='srd')
    elif case == 'gb':
        p.row.data['subtitles_path'] = ['/profile/Series.GB.ass']
        p.sub_rows[10].update(name='GB (External)', language='')
        p.sub, p.visible = 10, False
    elif case in ('hidden', 'remembered_off', 'other'):
        p.row.data['subtitles_path'] = ['/profile/' + name + '.zh.srt']
        p.sub_rows[10].update(name=name + ' (External)', language='chi')
        p.sub, p.visible = (3 if case == 'other' else 10), False
        if case == 'remembered_off':
            p.row.data['_resume_offset_seconds'] = 200
    else:
        p.sub_rows[10].update(name=name + ' (External)', language='und')
    p.start()
    assert bool(p.actor.subtitle_worker) == (case == 'missing')
    assert p.changes() == ([SUBTITLE] if case in ('attached', 'sc', 'hidden', 'gb') else [])


@pytest.mark.parametrize('visible', [True, False])
def test_a_phone_pick_before_the_first_read_wins_even_without_default_flags(tracks, visible):
    p = tracks
    p.sub_rows[0].pop('isdefault')
    p.sub, p.visible = 3, visible
    p.start()
    assert p.changes() == [AUDIO] and p.actor.subtitle_worker is None


@pytest.mark.parametrize('pick', ['off', 'forced', 'default'])
def test_observed_phone_change_during_external_file_verification_wins(repeated_bt, monkeypatch, pick):
    from bobbi_core import manual_subtitle
    p = repeated_bt
    p.sub_rows[1]['isforced'] = True
    if pick == 'default':
        p.sub = 1
    p.start()
    p.advance(1.6)
    p.actor.tick()
    assert p.lookups == [p.row.request_id]
    p.row.tracks.candidate = dict(file='fresh.ass')

    def verify(*args):
        if pick == 'off':
            p.visible = False
        else:
            p.sub = 1 if pick == 'forced' else 0
        return True

    monkeypatch.setattr(manual_subtitle, 'matches', verify)
    p.actor.tick()
    p.sub, p.visible = (1 if pick == 'default' else 0), True
    p.start()
    assert not p.state.subtitles and not p.changes() and p.row.tracks.controller.stop.is_set()


@pytest.mark.parametrize('populated', [False, True])
def test_phone_off_during_an_empty_table_lookup_cancels_the_ready_attachment(repeated_bt, tmp_path, populated):
    from bobbi_core.subtitle_candidates import publish
    p = repeated_bt
    p.sub_rows, p.sub, p.visible = [], None, True
    p.start()
    assert p.lookups == [p.row.request_id]
    saved = publish(b'fixture', '.ass', tmp_path)
    p.row.tracks.candidate = dict(file=saved['path'], bytes=saved['bytes'], sha256=saved['sha256'])
    p.visible = False
    if populated:
        p.sub_rows = [dict(index=0, language='eng', isdefault=True), dict(index=1, language='zho')]
        p.sub = 0
    p.advance(2)
    p.actor.tick()
    assert not p.changes() and not p.state.subtitles and p.row.tracks.controller.stop.is_set()


@pytest.mark.parametrize('fault', ['account', 'candidate'])
def test_a_candidate_revoked_during_the_final_phone_check_cannot_attach(repeated_bt, tmp_path, monkeypatch, fault):
    from bobbi_core.subtitle_candidates import publish
    p = repeated_bt
    p.start()
    p.advance(2)
    p.actor.tick()
    saved = publish(b'fixture', '.ass', tmp_path)
    p.row.tracks.candidate = dict(file=saved['path'], bytes=saved['bytes'], sha256=saved['sha256'])
    reads = []
    original = kodi.rpc

    def change(method, params):
        if method == 'Player.GetProperties':
            reads.append(True)
            if len(reads) == 2:
                if fault == 'account':
                    p.actor._candidate_current = lambda _: False
                else:
                    p.row.tracks.candidate = None
        return original(method, params)

    monkeypatch.setattr(kodi, 'rpc', change)
    p.actor.tick()
    assert len(reads) == 2 and not p.state.subtitles and not p.changes()


@pytest.mark.parametrize('evidence', ['episode', 'digest'])
def test_a_previous_episode_attachment_cannot_block_or_win_on_replay(tracks, evidence):
    p = tracks
    p.row.data.update(mode='tv', tv_data=dict(season=1, episode=2), _resume_offset_seconds=45)
    if evidence == 'episode':
        p.sub_rows[0].update(name='Series S01E01 GB (External)', language='und')
        p.sub_rows[10].update(name='Series S01E02 TC (External)', language='und')
    else:
        p.row.data.update(_auto_subtitles=True, subtitles_path=['/profile/' + 'b' * 32 + '.zh.ass'])
        p.sub_rows[0].update(name='a' * 32 + ' (External)', language='chi')
        p.sub_rows[10].update(name='b' * 32 + ' (External)', language='chi')
    p.start()
    assert p.changes() == [SUBTITLE]


def test_every_saved_track_option_maps_to_an_actual_stream_language(tracks):
    from bobbi_platform.track_preferences import _LANGUAGES
    from lib.clients.subtitle.utils import get_language_code, language_code_to_name

    for option in _LANGUAGES:
        code = get_language_code(option)
        assert code and len(code) == 3, option
        assert get_language_code(language_code_to_name(code)) == code
    assert get_language_code('Indonesian') == get_language_code('Indonesia')

@pytest.mark.parametrize('codec,channels,name,expected', [
    ('truehd', 6, 'Feature', 7), ('flac', 2, 'Feature', 7),
    ('ac3', 8, 'Feature', 7), ('aac', 2, 'Feature', 5),
    ('truehd', 8, 'Director commentary', 5),
])
def test_best_original_prefers_lossless_and_channels_before_stream_order(tracks, codec, channels, name, expected):
    p = tracks
    p.audio_rows[5].update(channels=2)
    p.audio_rows[7].update(isoriginal=True, language='jpn', name=name, codec=codec, channels=channels)
    p.start()
    assert p.changes() == [('Player.SetAudioStream', dict(playerid=1, stream=expected)), SUBTITLE]


def test_no_original_flag_and_no_default_uses_best_regular_audio(tracks):
    p = tracks
    p.audio_rows[5].pop('isoriginal')
    p.audio_rows[0].update(codec='aac', isdefault=False)
    p.audio_rows[3].update(codec='dts-hd ma', channels=6)
    p.start()
    assert p.changes() == [('Player.SetAudioStream', dict(playerid=1, stream=3)), SUBTITLE]


def test_first_nonforced_track_when_explicit_language_is_missing(tracks):
    p = tracks
    p.settings.update(auto_audio=False, subtitle_language='Japanese')
    p.sub_rows[0].update(isforced=True)
    p.start()
    assert p.changes() == [('Player.SetSubtitle', dict(playerid=1, subtitle=1, enable=True))]


@pytest.mark.parametrize('name', ['简中', '中文', '繁中'])
def test_simplified_bilingual_beats_lower_ranked_chinese_default(tracks, name):
    p = tracks
    p.sub_rows[0].update(language='chi', name=name)
    p.start()
    assert p.changes() == [AUDIO, SUBTITLE]


@pytest.mark.parametrize('elapsed', [3.2, 11])
@pytest.mark.parametrize('manual', [True, False])
def test_failed_chinese_search_falls_back_after_the_worker_even_if_slow(tracks, product, elapsed, manual):
    p = tracks
    p.settings['auto_audio'] = False
    p.sub_rows = [dict(index=0, language='eng', isdefault=True, name='Forced'),
                  dict(index=1, language='eng', isforced=True),
                  dict(index=2, language='eng', name='Commentary'),
                  dict(index=3, language='eng', name='Dialogue')]
    p.sub, p.visible = 0, True
    starts = []
    p.actor.start_discovery = lambda row, stop: starts.append(stop) or True
    p.start()
    product.clock[0] += 1.6
    p.start()
    assert len(starts) == 1 and not p.changes()
    if manual:
        p.visible = False
    product.clock[0] += elapsed - 1.6
    p.start()
    assert p.changes() == ([] if manual else [('Player.SetSubtitle', dict(playerid=1, subtitle=3, enable=True))])
    assert starts[0].is_set()


@pytest.mark.parametrize('lands', [True, False])
def test_slow_opening_resume_waits_for_clock_landing_before_enabling_chinese(tracks, product, lands):
    p = tracks
    p.settings['auto_audio'] = False
    p.sub_rows = [dict(index=i, language='eng', isdefault=False, isforced=False) for i in range(46)]
    p.sub_rows.append(dict(index=46, language='chi', isdefault=False, isforced=False))
    p.sub, p.visible = 0, False
    p.row.data['_resume_offset_seconds'] = 86.803
    p.row.clock.resume_target = 86.803
    p.row.clock._progress_at = None
    p.row.clock.position = 0.0
    p.row.clock.duration = 0.0
    p.state.position, p.state.total = 0.0, 0.0
    p.start()
    # Stay in DialogBusy (duration=0) past the normal 8s cutoff, then expose
    # duration before StartOffset lands at 86.8s.
    for delta, pos, total in ((4.0, 0.0, 0.0), (5.0, 0.0, 0.0), (5.0, 0.0, 3765.28)):
        product.clock[0] += delta
        p.state.position, p.state.total = pos, total
        p.actor.tick()
    assert not p.changes() and not p.reads
    assert not p.row.tracks.controller.stop.is_set()
    if lands:
        product.clock[0] += 2.0
        p.state.position, p.state.total = 86.808, 3765.28
        p.actor.tick()
        assert p.changes() == [('Player.SetSubtitle', dict(playerid=1, subtitle=46, enable=True))]
        assert p.row.tracks.controller.stop.is_set()
    else:
        product.clock[0] += 20.0
        p.actor.tick()
        assert not p.changes() and not p.reads
        assert p.row.tracks.controller.stop.is_set()
