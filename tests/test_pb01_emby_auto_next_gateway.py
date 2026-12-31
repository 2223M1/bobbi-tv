"""PB-01 positive regression suite: Emby auto-next unified Host media gateway admission.

Covers loopback Emby server, real Registry/Host/SourceStreams, EmbySessionReporter,
emby_version_resume and stock Kodi StandardPlayback.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import pytest

from fake_kodi_host import ListItem

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'addons/script.module.bobbi.core/lib'))

from bobbi_platform import emby_version_resume
from bobbi_platform.emby_session import (
    EmbyInvalidationHub,
    EmbySessionReporter,
    TICKS_PER_SECOND,
    resolve_next_episode_data,
    resolve_next_episode_result,
)
from bobbi_platform.libraries import Registry
from bobbi_platform.owned_playback import next_selection_identity, resolve_owned_next_result
from test_emby_playback_closed_loop import emby_env
from test_library_plugin import plugin


def _start_manual_ep3(plugin, env):
    plugin.module.execute(17, {
        'action': 'emby_play',
        'source': env.src_a.id,
        'revision': env.rev_a,
        'id': 'ep3',
    })
    assert plugin.resolved[-1][:2] == (17, True), env.dialogs
    item = plugin.resolved[-1][2]
    req_id = item.properties['bobbi.standard.request']
    return item, req_id, env.host.owned_tracks[req_id]['data']


def _load_plugin_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _allow_http_url(env, url, monkeypatch):
    from http.client import HTTPConnection
    from bobbi_core import source_endpoint
    from bobbi_platform import source_media_http
    orig_ep = source_endpoint.endpoint
    monkeypatch.setattr(
        source_endpoint,
        'endpoint',
        lambda target, code='SOURCE_HTTP_URL', **opts: target if target == url else orig_ep(target, code, **opts),
    )
    monkeypatch.setattr(
        source_media_http,
        'connection',
        lambda target, remaining: (
            HTTPConnection('127.0.0.1', env.srv.server.server_port, timeout=remaining()),
            urlsplit(target).path + (('?' + urlsplit(target).query) if urlsplit(target).query else ''),
        ),
    )


# ---------------------------------------------------------------------------
# 1. Prefetch vs final admission + gateway URL + equal-size ETag swap guard
# ---------------------------------------------------------------------------

def test_ep3_to_ep4_prefetch_no_session_then_gateway_admission_and_etag_swap_rejected(plugin, emby_env):
    env = emby_env
    env.srv.media_etags.update(ms3='"episode-3"', ms4='"episode-4-before"')
    ep3_item, _, ep3_data = _start_manual_ep3(plugin, env)
    assert '/stream/' in ep3_item.path
    assert ep3_data['_owned_source']['identity_mode'] == 'strong_etag'

    # 1. Prefetch (open_session=False) MUST NOT call PlaybackInfo, open gateway, or emit raw /Videos/ URL.
    pb_info_before = [c for c in env.srv.calls if c[1].endswith('/PlaybackInfo')]
    media_before = len(env.srv.media_requests)
    prefetch = resolve_next_episode_result(ep3_data, ep3_data['_owned_next'], lambda: False, open_session=False)
    assert prefetch.outcome == 'candidate'
    assert prefetch.candidate['_next_recheck'] is True
    assert prefetch.candidate['url'] == ''
    assert prefetch.candidate['_owned_source']['play_session_id'] == ''
    assert 'identity_mode' not in prefetch.candidate['_owned_source']
    assert 'content_fingerprint' not in prefetch.candidate['_owned_source']
    assert [c for c in env.srv.calls if c[1].endswith('/PlaybackInfo')] == pb_info_before
    assert len(env.srv.media_requests) == media_before
    assert not any(c[1].startswith('/Sessions/') for c in env.srv.calls)

    # 2. Final admission (open_session=True) routes through Host media gateway with fresh E04 metadata.
    cand = resolve_next_episode_data(ep3_data, ep3_data['_owned_next'], lambda: False)
    assert cand is not None
    assert cand['_next_recheck'] is False
    parsed = urlsplit(cand['url'])
    assert parsed.scheme == 'http' and parsed.hostname == '127.0.0.1' and '/stream/' in parsed.path
    assert '|' not in cand['url'] and '/Videos/' not in cand['url']
    assert env.src_a.password not in cand['url']
    meta = cand['_owned_source']
    assert meta['user_id'] == 'ua' and meta['source_id'] == env.src_a.id
    assert meta['item_id'] == 'ep4' and meta['media_source_id'] == 'ms4'
    assert meta['play_session_id'] == 'ps-ua-ep4-ms4'
    assert meta['identity_mode'] == 'strong_etag'
    assert len(meta['content_fingerprint']) == 64
    assert meta['content_fingerprint'] != ep3_data['_owned_source']['content_fingerprint']
    assert emby_version_resume.key(meta) is not None

    # 3. Normal Range read and seek/re-read through Host gateway succeed.
    for rng, expected_len in [('bytes=0-0', 1), ('bytes=4-7', 4), ('bytes=0-3', 4)]:
        with urlopen(Request(cand['url'], headers={'Range': rng}), timeout=2) as reply:
            assert reply.status == 206 and len(reply.read()) == expected_len

    # 4. Equal-size ETag swap rejected by Host gateway even when server ignores If-Match!
    assert env.srv.enforce_if_match is False
    env.srv.media_etags['ms4'] = '"episode-4-after"'
    with pytest.raises(HTTPError) as failed:
        urlopen(Request(cand['url'], headers={'Range': 'bytes=0-0'}), timeout=2)
    assert failed.value.code == 503
    assert failed.value.read() != b'x'
    failed.value.close()


# ---------------------------------------------------------------------------
# 2. Auto E04 stops at 180s -> server adds new version -> original resumes 180s, new cut starts at 0
# ---------------------------------------------------------------------------

def test_auto_next_e04_stop_180s_resumes_original_cut_after_alternate_cut_added(plugin, emby_env):
    env = emby_env
    env.srv.media_etags.update(ms3='"episode-3"', ms4='"episode-4-original"', **{'ms4-alt': '"episode-4-alt"'})
    _, _, ep3_data = _start_manual_ep3(plugin, env)
    cand = resolve_next_episode_data(ep3_data, ep3_data['_owned_next'], lambda: False)
    assert cand is not None
    assert cand['_owned_source']['identity_mode'] == 'strong_etag'

    hub = EmbyInvalidationHub(env.tmp_path)
    reporter = EmbySessionReporter(env.tmp_path, hub, start_worker=False)
    try:
        for kind, pos in [('AV_START', 0.5), ('TERMINAL', 180.0)]:
            assert reporter.on_playback_event(dict(
                event=kind, request_id='c' * 32, data=cand, position=pos, duration=1200.0,
                observed_clock=True, reason='STOP', paused=False,
            ))
            reporter.drain_once()
        episode = env.srv.items[('ua', 'ep4')]
        assert episode['UserData']['PlaybackPositionTicks'] == 180 * TICKS_PER_SECOND

        # Server adds a second version to ep4.
        episode['MediaSources'].append(dict(
            episode['MediaSources'][0], Id='ms4-alt', Name='Alternate Cut', Path='/tv/s02e04-alt.mkv',
        ))

        # Re-open ep4 selecting original cut (index 0) and choosing Resume (index 0) -> StartOffset=180!
        env.picks[:] = [0, 0]
        env.selections.clear()
        plugin.module.execute(17, dict(action='emby_play', source=env.src_a.id, revision=env.rev_a, id='ep4'))
        assert plugin.resolved[-1][:2] == (17, True)
        assert float(plugin.resolved[-1][2].properties['StartOffset']) == 180.0
        assert len(env.selections) == 1

        # New alternate has no exact bookmark yet, so the authenticated item supplies it.
        env.picks[:] = [1]
        env.selections.clear()
        plugin.module.execute(17, dict(action='emby_play', source=env.src_a.id, revision=env.rev_a, id='ep4'))
        assert plugin.resolved[-1][:2] == (17, True)
        assert float(plugin.resolved[-1][2].properties['StartOffset']) == 180.0
        assert len(env.selections) == 1
    finally:
        reporter.close()
        hub.close()


# ---------------------------------------------------------------------------
# 3. Honest degradation (no/weak ETag), multi-version, final ep, cancel, new origin
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('tag', [None, 'W/"weak-ep4"'])
def test_auto_next_honestly_degrades_without_strong_etag_and_never_hashes_full_file(plugin, emby_env, tag):
    env = emby_env
    env.srv.media_etags['ms3'] = '"episode-3"'
    if tag is not None:
        env.srv.media_etags['ms4'] = tag
    else:
        env.srv.media_etags.pop('ms4', None)
    _, _, ep3_data = _start_manual_ep3(plugin, env)

    before = len(env.srv.media_requests)
    cand = resolve_next_episode_data(ep3_data, ep3_data['_owned_next'], lambda: False)
    assert cand is not None
    assert '/stream/' in cand['url']
    assert cand['_owned_source']['identity_mode'] == 'weak_session'
    assert cand['_owned_source']['content_fingerprint'] == ''
    assert emby_version_resume.key(cand['_owned_source']) is None
    # Probe used single-byte Range only (no full-file download/hash!).
    ep4_probes = [r for r in env.srv.media_requests[before:] if r[0] == 'ms4']
    assert ep4_probes and all(r[1] == 'bytes=0-0' and r[2] is None for r in ep4_probes)
    # Normal Range read still works through Host gateway without sending If-Match.
    with urlopen(Request(cand['url'], headers={'Range': 'bytes=0-3'}), timeout=2) as reply:
        assert reply.status == 206 and reply.read() == b'xxxx'
    assert env.srv.media_requests[-1][2] is None


def test_auto_next_multi_version_final_episode_cancel_and_unapproved_http_origin(plugin, emby_env, monkeypatch):
    env = emby_env
    env.srv.media_etags.update(ms3='"ep3"', ms4='"ep4"')
    _, _, ep3_data = _start_manual_ep3(plugin, env)

    # 1. Cancelled prefetch / final returns cancelled with zero gateway open.
    cancelled_res = resolve_next_episode_result(ep3_data, ep3_data['_owned_next'], lambda: True, open_session=True)
    assert cancelled_res.outcome == 'cancelled'

    # Public CDN previews and final gateway requests need no dialog.
    ep4 = env.srv.items[('ua', 'ep4')]
    orig_ms = deepcopy(ep4['MediaSources'])
    cdn_url = 'https://other-cdn.example/Videos/ms4/stream'
    ep4['MediaSources'] = [dict(orig_ms[0], Protocol='Http', Path=cdn_url)]
    dialogs_before = len(env.dialogs)
    selections_before = len(env.selections)
    with monkeypatch.context() as local:
        _allow_http_url(env, cdn_url, local)
        for open_flag in (False, True):
            res_http = resolve_next_episode_result(ep3_data, ep3_data['_owned_next'], lambda: False, open_session=open_flag)
            assert res_http.outcome == 'candidate'
    assert len(env.dialogs) == dialogs_before and len(env.selections) == selections_before

    # Same-origin Http MediaSource succeeds through Host emby_http gateway without dialogs!
    same_origin_url = env.srv.base + '/Videos/ms4/stream'
    _allow_http_url(env, same_origin_url, monkeypatch)
    ep4['MediaSources'] = [dict(orig_ms[0], Protocol='Http', Path=same_origin_url)]
    http_pre = resolve_next_episode_result(ep3_data, ep3_data['_owned_next'], lambda: False, open_session=False)
    assert http_pre.outcome == 'candidate' and http_pre.candidate['_next_recheck'] is True
    http_final = resolve_next_episode_result(ep3_data, ep3_data['_owned_next'], lambda: False, open_session=True)
    assert http_final.outcome == 'candidate' and '/stream/' in http_final.candidate['url']
    assert http_final.candidate['_owned_source']['identity_mode'] == 'strong_etag'
    assert len(env.dialogs) == dialogs_before

    # 3. Automatic and preview resolution use the same deterministic version.
    ep4['MediaSources'] = orig_ms + [dict(orig_ms[0], Id='ms4-2', Name='Second Cut', Path='/tv/s02e04-2.mkv')]
    multi = resolve_next_episode_result(ep3_data, ep3_data['_owned_next'], lambda: False, open_session=True)
    assert multi.outcome == 'candidate' and multi.candidate['_owned_source']['media_source_id'] == 'ms4'

    # 4. Restore single version -> E04 resolves, then E04 -> E05 returns confirmed_end!
    ep4['MediaSources'] = orig_ms
    e04 = resolve_next_episode_data(ep3_data, ep3_data['_owned_next'], lambda: False)
    assert e04 is not None
    end_res = resolve_next_episode_result(e04, e04['_owned_next'], lambda: False, open_session=True)
    assert end_res.outcome == 'confirmed_end'


@pytest.mark.parametrize('emby_env', ('emby', 'jellyfin'), indirect=True)
def test_explicit_steps_return_to_the_exact_bookmark_and_propagate_expired_login(plugin, emby_env):
    env = emby_env
    env.srv.media_etags.update(ms3='"original"', ms4='"first"', **{'ms4-alt': '"alt"'})
    _, request, ep3 = _start_manual_ep3(plugin, env)
    meta = ep3['_owned_source']
    assert emby_version_resume.begin(env.tmp_path, meta, request)
    assert emby_version_resume.finish(env.tmp_path, meta, request, 180 * TICKS_PER_SECOND, 1200 * TICKS_PER_SECOND)

    def step(current, direction, pick=None, **extra):
        return resolve_owned_next_result(dict(current, _continuation_direction=direction, **extra),
            current['_owned_next'], lambda: False, pick_version=pick)

    versions = env.srv.items['ua', 'ep4']['MediaSources']
    versions.append(dict(versions[0], Id='ms4-alt', Name='Alt', Path='/tv/s02e04-alt.mkv'))
    before = len(env.srv.media_requests)
    assert step(ep3, 1, lambda _: -1).outcome == 'cancelled'
    assert len(env.srv.media_requests) == before
    selected = step(ep3, 1, lambda _: 1)
    assert selected.outcome == 'candidate'
    ep4 = selected.candidate
    assert ep4['_owned_source']['media_source_id'] == 'ms4-alt'
    assert env.srv.media_requests[before:] == [('ms4-alt', 'bytes=0-0', None)]
    assert ep4['_resume_offset_seconds'] == 0

    originals = env.srv.items['ua', 'ep3']['MediaSources']
    originals.insert(0, dict(originals[0], Id='ms3-alt', Name='Another', Path='/tv/s02e03-alt.mkv'))
    old = next_selection_identity(ep3)
    back = step(ep4, -1, _continuation_owned_identity=old).candidate
    assert back['_owned_source']['media_source_id'] == 'ms3'
    assert back['_resume_offset_seconds'] == 180 and not back['_bobbi_start_over']
    originals.pop(0)
    originals[0]['RunTimeTicks'] = 1200 * TICKS_PER_SECOND
    env.srv.items['ua', 'ep3']['UserData']['PlaybackPositionTicks'] = 180 * TICKS_PER_SECOND
    env.srv.media_etags['ms3'] = '"replacement"'
    changed = step(ep4, -1, _continuation_owned_identity=old, _continuation_owned_return=True).candidate
    assert changed['_resume_offset_seconds'] == 0 and changed['_bobbi_start_over']
    env.srv.auth_revoked_tokens.add(env.src_a.password)
    before = len(env.srv.media_requests)
    assert step(ep4, -1).outcome == 'auth'
    assert len(env.srv.media_requests) == before


def test_emby_directory_and_episode_return_bind_the_same_alternate_item(plugin, emby_env):
    env = emby_env
    main = env.srv.items['ua', 'ep3']
    first = main['MediaSources'][0]
    first['ItemId'] = 'ep3'
    main['MediaSources'].append(dict(first, ItemId='other', Id='alt', Name='Alt', Path='/tv/alt.mkv'))
    alternate = dict(deepcopy(main), Id='other')
    alternate['UserData']['PlaybackPositionTicks'] = 42 * TICKS_PER_SECOND
    env.srv.items['ua', 'other'] = alternate
    env.picks[:] = [1]
    _, _, current = _start_manual_ep3(plugin, env)
    meta = current['_owned_source']
    assert meta['item_id'] == 'other' and meta['media_source_id'] == 'alt'
    assert int(meta['initial_ticks']) == 42 * TICKS_PER_SECOND
    assert current['_resume_offset_seconds'] == 42  # From the authenticated alternate, not the parent.
    following = resolve_owned_next_result(dict(current, _continuation_direction=1),
        current['_owned_next'], lambda: False).candidate
    identity = next_selection_identity(current)
    back = resolve_owned_next_result(dict(following, _continuation_direction=-1,
        _continuation_owned_identity=identity, _continuation_owned_return=True),
        following['_owned_next'], lambda: False, pick_version=lambda _: pytest.fail('known edition'))
    assert next_selection_identity(back.candidate) == identity
    assert back.candidate['_owned_source']['play_session_id'] == 'ps-ua-other-alt'


# ---------------------------------------------------------------------------
# 4. Browse A->B isolation vs source deletion, credential rotation, service close
# ---------------------------------------------------------------------------

def test_browse_a_to_b_keeps_a_gateway_alive_while_delete_rotate_or_close_revokes(plugin, emby_env):
    env = emby_env
    env.srv.media_etags.update(ms3='"ep3"', ms4='"ep4"')
    _, _, ep3_data = _start_manual_ep3(plugin, env)
    cand = resolve_next_episode_data(ep3_data, ep3_data['_owned_next'], lambda: False)
    assert cand is not None

    # Browse A -> B does NOT kill A's authorized auto-next gateway playback!
    store = Registry(plugin.path)
    try:
        store.save(env.src_b, activate_emby=store.emby_binding()[1])
    finally:
        store.close()
    with urlopen(Request(cand['url'], headers={'Range': 'bytes=0-0'}), timeout=2) as reply:
        assert reply.status == 206 and reply.read() == b'x'

    # Credential replacement on A immediately invalidates A's auto-next gateway stream!
    store = Registry(plugin.path)
    try:
        env.srv.users['token-a-rotated'] = dict(user_id='ua', server_id='srv1')
        store.save(replace(env.src_a, password='token-a-rotated'))
    finally:
        store.close()
    with pytest.raises(HTTPError) as rot_err:
        urlopen(Request(cand['url'], headers={'Range': 'bytes=0-0'}), timeout=2)
    assert rot_err.value.code == 503
    rot_err.value.close()
    # Stale generation cannot open another auto-next stream either.
    assert resolve_next_episode_data(ep3_data, ep3_data['_owned_next'], lambda: False) is None

    # Re-open under current rotated source, then delete source -> revoked immediately.
    store = Registry(plugin.path)
    try:
        new_rev = store.source_snapshot(env.src_a.id)[1]
    finally:
        store.close()
    ep3_rotated = deepcopy(ep3_data)
    ep3_rotated['_owned_source']['source_generation'] = new_rev
    assert resolve_next_episode_data(ep3_rotated, ep3_rotated['_owned_next'], lambda: False) is None
    ep3_rotated['_account']['generation'] = new_rev
    cand2 = resolve_next_episode_data(ep3_rotated, ep3_rotated['_owned_next'], lambda: False)
    assert cand2 is not None
    with urlopen(Request(cand2['url'], headers={'Range': 'bytes=0-0'}), timeout=2) as reply:
        assert reply.status == 206
    store = Registry(plugin.path)
    try:
        store.remove(env.src_a.id)
    finally:
        store.close()
    with pytest.raises(HTTPError) as del_err:
        urlopen(Request(cand2['url'], headers={'Range': 'bytes=0-0'}), timeout=2)
    assert del_err.value.code == 503
    del_err.value.close()


def test_host_shutdown_closes_auto_next_gateway_stream(plugin, emby_env):
    env = emby_env
    env.srv.media_etags.update(ms3='"ep3"', ms4='"ep4"')
    _, _, ep3_data = _start_manual_ep3(plugin, env)
    cand = resolve_next_episode_data(ep3_data, ep3_data['_owned_next'], lambda: False)
    assert cand is not None
    with urlopen(Request(cand['url'], headers={'Range': 'bytes=0-0'}), timeout=2) as reply:
        assert reply.status == 206
    env.host.close()
    with pytest.raises((URLError, OSError)):
        urlopen(Request(cand['url'], headers={'Range': 'bytes=0-0'}), timeout=1)


# ---------------------------------------------------------------------------
# 5. Stock Kodi admission through StandardPlayback and StandardSession.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('emby_env', ('emby', 'jellyfin'), indirect=True)
def test_standard_consumer_auto_next_prefetch_then_gateway_handoff_and_user_takeover(plugin, emby_env, monkeypatch):
    env = emby_env
    env.srv.media_etags.update(ms3='"ep3"', ms4='"ep4-std"')
    _, ep3_req, ep3_data = _start_manual_ep3(plugin, env)

    monkeypatch.syspath_prepend(str(ROOT / 'addons/plugin.video.bobbi'))
    std_mod = _load_plugin_module('_pb01_standard_playback', 'addons/plugin.video.bobbi/lib/services/standard_playback.py')
    clock = [100.0]
    playing = [True]
    opened_urls = []

    class _FakePlayer:
        def isPlaying(self):
            return playing[0]

        def isPlayingVideo(self):
            return playing[0]

        def getPlayingFile(self):
            return ep3_data['url']

        def getTime(self):
            return 1150.0

        def getTotalTime(self):
            return 1200.0

        def play(self, url, item=None):
            opened_urls.append((url, item))

    fake_window = SimpleNamespace(getProperty=lambda k: '', setProperty=lambda *a: None, clearProperty=lambda *a: None)
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        Player=_FakePlayer,
        getCondVisibility=lambda _: False,
    ))
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(
        Window=lambda _: fake_window,
        ListItem=ListItem,
    ))
    monkeypatch.setitem(sys.modules, 'xbmcplugin', SimpleNamespace(setResolvedUrl=lambda *a: None))
    monkeypatch.syspath_prepend(str(ROOT / 'addons/plugin.video.bobbi'))
    from lib.services import next_episode_summary
    monkeypatch.setattr(next_episode_summary, 'Display',
                        lambda _: SimpleNamespace(clear=lambda: None, publish=lambda _: None))

    # Avoid real HistoryWriter thread touching disk during this focused contract test.
    monkeypatch.setattr(std_mod, 'HistoryWriter', lambda *a, **kw: SimpleNamespace(save=lambda *_: True, close=lambda: None))
    actor = std_mod.StandardPlayback(env.host)
    actor.session.next_policy = lambda prefetch: True  # Explicitly enable prefetch and automatic next.
    actor.session.clock = lambda: clock[0]
    try:
        # 1. Start E03 on standard session & observe near-end (1150 / 1200s -> 50s remaining <= 120s).
        actor.session.select(ep3_req, ep3_data['_account'])
        assert actor.session.register(ep3_req, ep3_data)['accepted']
        assert actor.session.observe(ep3_req, ep3_data['url'], 1150.0, 1200.0)

        # Prefetch runs with open_session=False: ZERO PlaybackInfo for ep4!
        pb_before = [c for c in env.srv.calls if c[1] == '/Items/ep4/PlaybackInfo']
        actor.session.tick(playing=True)
        assert actor.session.worker is not None
        actor.session.worker.join(3)
        actor.session.tick(playing=True)
        assert [c for c in env.srv.calls if c[1] == '/Items/ep4/PlaybackInfo'] == pb_before
        assert actor.session.current.next_episode.candidate is not None
        assert actor.session.current.next_episode.candidate['_next_recheck'] is True

        # 2. Reach NATURAL_EOF -> final scan opens Host gateway & submits /stream/ URL!
        clock[0] += 49.5
        assert actor.session.observe(ep3_req, ep3_data['url'], 1199.5, 1200.0)
        playing[0] = False
        assert actor.session.terminal(ep3_req, 'ENDED', playing=False) is True
        actor.session.tick(playing=False)
        assert actor.session.worker is not None
        actor.session.worker.join(3)
        clock[0] += 0.3
        actor.session.tick(playing=False)

        assert len(opened_urls) == 1
        std_url, item = opened_urls[0]
        assert item.offscreen and item.path == std_url
        assert '/stream/' in std_url and '/Videos/' not in std_url and '|' not in std_url
        child_row = actor.session.current
        assert child_row.data['_owned_source']['identity_mode'] == 'strong_etag'
        assert len(child_row.data['_owned_source']['content_fingerprint']) == 64
        assert child_row.data['_owned_source']['play_session_id'] == 'ps-ua-ep4-ms4'

        # ETag swap on standard submitted URL is rejected by Host gateway!
        with urlopen(Request(std_url, headers={'Range': 'bytes=0-0'}), timeout=2) as reply:
            assert reply.status == 206 and reply.read() == b'x'
        env.srv.media_etags['ms4'] = '"ep4-std-swapped"'
        with pytest.raises(HTTPError) as swap_err:
            urlopen(Request(std_url, headers={'Range': 'bytes=0-0'}), timeout=2)
        assert swap_err.value.code == 503
        swap_err.value.close()

        # 3. User clicks another item right after EOF -> cancels auto-next (never opens E04).
        opened_urls.clear()
        env.srv.media_etags['ms4'] = '"ep4-std-2"'
        other_req = '9' * 32
        actor.session.select(ep3_req, ep3_data['_account'])
        actor.session.register(ep3_req, ep3_data)
        actor.session.observe(ep3_req, ep3_data['url'], 1199.5, 1200.0)
        actor.session.terminal(ep3_req, 'ENDED', playing=False)
        # User selects another item before continuation fires!
        actor.session.select(other_req, ep3_data['_account'])
        clock[0] += 0.5
        actor.session.tick(playing=False)
        assert opened_urls == []
        assert actor.session.current.request_id == other_req

        # 4. Defense in depth: open_next rejects raw upstream /Videos/ URL.
        actor.open_next(dict(
            child_row.data,
            request_id='8' * 32,
            url=env.srv.base + '/Videos/ep4/stream?Static=true&MediaSourceId=ms4',
        ))
        assert opened_urls == []
    finally:
        actor.close()
