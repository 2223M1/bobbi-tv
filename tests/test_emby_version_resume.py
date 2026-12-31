"""Real native resolve + local Registry + actual-clock reporter, without a box."""
from dataclasses import replace
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import pytest

from bobbi_core.library_contract import LibraryError
from bobbi_platform import emby_version_resume as resume
from bobbi_platform.emby_session import EmbyInvalidationHub, EmbySessionReporter, TICKS_PER_SECOND
from bobbi_platform.libraries import Registry
from test_emby_playback_closed_loop import emby_env
from test_library_plugin import plugin


@pytest.fixture
def local_reporter(emby_env):
    hub = EmbyInvalidationHub(emby_env.tmp_path)
    reporter = EmbySessionReporter(emby_env.tmp_path, hub, start_worker=False)
    try:
        yield reporter
    finally:
        reporter.close()
        hub.close()


def _route(plugin, env, cut=0, user='a', choice=0, mode=None):
    source = getattr(env, 'src_' + user)
    store = Registry(plugin.path)
    try:
        rev = store.source_snapshot(source.id)[1]
    finally:
        store.close()
    env.picks[:] = [cut, choice]
    env.selections.clear()
    params = dict(action='emby_play', source=source.id, revision=rev, id='1001')
    if mode:
        params['resume_mode'] = mode
    plugin.module.execute(17, params)
    _, ok, item = plugin.resolved[-1]
    assert ok, env.dialogs
    rid = item.properties['bobbi.standard.request']
    return item, rid, env.host.owned_tracks[rid]['data']


def _event(reporter, rid, data, kind, pos, *, reason='STOP', observed=True):
    assert reporter.on_playback_event(dict(event=kind, request_id=rid, data=data,
        position=pos, duration=3600.0, paused=False, observed_clock=observed, reason=reason))
    reporter.drain_once()


def _stop(reporter, rid, data, pos, *, reason='STOP'):
    _event(reporter, rid, data, 'AV_START', 0.5)
    _event(reporter, rid, data, 'TERMINAL', pos, reason=reason)


def _activate(plugin, source):
    store = Registry(plugin.path)
    try:
        store.save(source, activate_emby=store.emby_binding()[1])
    finally:
        store.close()


def test_two_cuts_a_b_a_restore_only_the_selected_actual_file(plugin, emby_env, local_reporter):
    env = emby_env
    env.srv.media_etags.update(v4k='"cut-a"', v1080='"cut-b"')
    first, rid, data = _route(plugin, env, 0)
    assert float(first.properties['StartOffset']) == 900  # Server bookmark until this cut has an observed local position.
    assert len(env.selections) == 1
    assert data['_owned_source']['identity_mode'] == 'strong_etag'
    assert len(data['_owned_source']['content_fingerprint']) == 64
    assert urlsplit(first.path).hostname == '127.0.0.1' and '/stream/' in first.path
    assert '|' not in first.path and env.src_a.password not in first.path
    _stop(local_reporter, rid, data, 300)

    second, rid, data_b = _route(plugin, env, 1)
    assert float(second.properties['StartOffset']) == 300
    assert len(env.selections) == 1
    assert data_b['_owned_source']['content_fingerprint'] != data['_owned_source']['content_fingerprint']
    _stop(local_reporter, rid, data_b, 70)
    assert env.srv.items[('ua', '1001')]['UserData']['PlaybackPositionTicks'] == 70 * TICKS_PER_SECOND

    again_a, _, _ = _route(plugin, env, 0, mode='resume')
    assert env.initial_choices[2] == 1  # Last stopped B is highlighted, but the user chose A.
    assert float(again_a.properties['StartOffset']) == 300
    assert len(env.selections) == 1
    again_b, _, _ = _route(plugin, env, 1)
    assert float(again_b.properties['StartOffset']) == 70
    explicit_start, _, _ = _route(plugin, env, 0, mode='start_over')
    assert float(explicit_start.properties['StartOffset']) == 0
    assert len(env.selections) == 1


def test_account_a_b_a_and_old_browse_generation_keep_private_progress(plugin, emby_env, local_reporter):
    env = emby_env
    env.srv.media_etags['v4k'] = '"same-file"'
    _, rid_a, data_a = _route(plugin, env, user='a')
    _event(local_reporter, rid_a, data_a, 'AV_START', 0.5)
    _activate(plugin, env.src_b)
    # A's active playback remains authorized across a browse-only switch.
    _event(local_reporter, rid_a, data_a, 'TERMINAL', 210)
    first_b, rid_b, data_b = _route(plugin, env, user='b')
    assert float(first_b.properties['StartOffset']) == 0
    _stop(local_reporter, rid_b, data_b, 45)
    _activate(plugin, env.src_a)
    again_a, _, _ = _route(plugin, env, user='a')
    assert float(again_a.properties['StartOffset']) == 210
    _activate(plugin, env.src_b)
    again_b, _, _ = _route(plugin, env, user='b')
    assert float(again_b.properties['StartOffset']) == 45


def test_equal_size_replacement_rejected_when_server_ignores_if_match(plugin, emby_env, local_reporter):
    env = emby_env
    env.srv.media_etags['v4k'] = '"before"'
    first, rid, data = _route(plugin, env)
    _stop(local_reporter, rid, data, 300)
    with urlopen(Request(first.path, headers={'Range': 'bytes=0-0'}), timeout=2) as reply:
        assert reply.status == 206 and reply.read() == b'x'
    env.srv.media_etags['v4k'] = '"after"'  # Same ItemId, MediaSourceId, Path and eight-byte length.
    # The real server ignores If-Match; the local gateway must inspect its reply.
    assert env.srv.enforce_if_match is False
    with pytest.raises(HTTPError) as failed:
        urlopen(Request(first.path, headers={'Range': 'bytes=0-0'}), timeout=2)
    assert failed.value.code == 503
    assert failed.value.read() != b'x'
    failed.value.close()
    changed, _, changed_data = _route(plugin, env)
    assert float(changed.properties['StartOffset']) == 0
    assert changed_data['_owned_source']['content_fingerprint'] != data['_owned_source']['content_fingerprint']


@pytest.mark.parametrize('protocol,tag', [('File', None), ('Http', None), ('Http', 'W/"weak"')])
def test_weak_server_file_resumes_from_server_without_inventing_file_evidence(plugin, emby_env, local_reporter, protocol, tag, monkeypatch):
    env = emby_env
    _allow_fixture_http(env, monkeypatch)
    for user in ('ua', 'ub'):
        media = env.srv.items[(user, '1001')]['MediaSources'][0]
        media['Protocol'] = protocol
        if protocol == 'Http':
            media['Path'] = env.srv.base + '/Videos/v4k/stream'
    if tag:
        env.srv.media_etags['v4k'] = tag
    first, rid, data = _route(plugin, env)
    assert float(first.properties['StartOffset']) == 900
    assert data['_owned_source']['identity_mode'] == 'weak_session'
    _stop(local_reporter, rid, data, 120)
    again, _, _ = _route(plugin, env)
    assert float(again.properties['StartOffset']) == 120
    store = Registry(plugin.path)
    try:
        assert not store.db.execute("SELECT 1 FROM metadata WHERE key GLOB 'emby_version_resume:*'").fetchall()
    finally:
        store.close()


def test_eof_clears_only_its_cut_and_observed_zero_clears_resume(plugin, emby_env, local_reporter):
    env = emby_env
    env.srv.media_etags.update(v4k='"a"', v1080='"b"')
    _, rid_a, data_a = _route(plugin, env, 0)
    _stop(local_reporter, rid_a, data_a, 150)
    _, rid_b, data_b = _route(plugin, env, 1)
    _stop(local_reporter, rid_b, data_b, 90)
    _, rid_a, data_a = _route(plugin, env, 0)
    _stop(local_reporter, rid_a, data_a, 3600, reason='NATURAL_EOF')
    again_a, _, _ = _route(plugin, env, 0)
    assert float(again_a.properties['StartOffset']) == 0
    again_b, rid_b, data_b = _route(plugin, env, 1)
    assert float(again_b.properties['StartOffset']) == 90  # Parent is now Played=True.
    _stop(local_reporter, rid_b, data_b, 0)
    assert resume.load(env.tmp_path, data_b['_owned_source']) == 0


def test_late_old_terminal_and_progress_cannot_replace_new_session(plugin, emby_env, local_reporter):
    env = emby_env
    env.srv.media_etags['v4k'] = '"a"'
    _, old_id, old_data = _route(plugin, env)
    _event(local_reporter, old_id, old_data, 'AV_START', 1)
    _, new_id, new_data = _route(plugin, env)
    _stop(local_reporter, new_id, new_data, 123)
    _event(local_reporter, old_id, old_data, 'TERMINAL', 999)
    assert resume.load(env.tmp_path, new_data['_owned_source']) == 123
    assert env.srv.items[('ua', '1001')]['UserData']['PlaybackPositionTicks'] == 123 * TICKS_PER_SECOND
    assert resume.finish(env.tmp_path, old_data['_owned_source'], old_id, 999 * TICKS_PER_SECOND,
                         3600 * TICKS_PER_SECOND) is False
    assert local_reporter.on_playback_event(dict(event='PROGRESS', request_id=old_id,
        data=old_data, position=999, duration=3600, observed_clock=True)) is False


def test_late_cut_terminal_keeps_local_cut_but_not_shared_server_progress(plugin, emby_env, local_reporter):
    env = emby_env
    env.srv.media_etags.update(v4k='"a"', v1080='"b"')
    _, old_id, old_data = _route(plugin, env, 0)
    _event(local_reporter, old_id, old_data, 'AV_START', 1)
    _activate(plugin, env.src_b)  # Browse-only revision changes must not create two item owners.
    _activate(plugin, env.src_a)
    _, new_id, new_data = _route(plugin, env, 1)
    assert old_data['_owned_source']['source_generation'] != new_data['_owned_source']['source_generation']
    _stop(local_reporter, new_id, new_data, 123)
    _event(local_reporter, old_id, old_data, 'TERMINAL', 200)
    assert resume.load(env.tmp_path, old_data['_owned_source']) == 200
    assert resume.load(env.tmp_path, new_data['_owned_source']) == 123
    assert env.srv.items[('ua', '1001')]['UserData']['PlaybackPositionTicks'] == 123 * TICKS_PER_SECOND


def test_offline_old_stop_does_not_replay_when_new_playback_matches_its_baseline(plugin, emby_env, local_reporter):
    env = emby_env
    _, old_id, old_data = _route(plugin, env, 0)
    _event(local_reporter, old_id, old_data, 'AV_START', 10)
    env.srv.fail_stop_network = True
    assert local_reporter.on_playback_event(dict(event='TERMINAL', request_id=old_id,
        data=old_data, position=200, duration=3600, observed_clock=True, reason='STOP'))
    local_reporter.drain_once(flush_pending=False)
    _, new_id, new_data = _route(plugin, env, 1)
    env.srv.fail_stop_network = False
    _event(local_reporter, new_id, new_data, 'AV_START', 10)
    assert env.srv.items[('ua', '1001')]['UserData']['PlaybackPositionTicks'] == 10 * TICKS_PER_SECOND


def test_unavailable_terminal_clock_preserves_prior_observed_bookmark(plugin, emby_env, local_reporter):
    env = emby_env
    env.srv.media_etags['v4k'] = '"a"'
    _, rid, data = _route(plugin, env)
    _stop(local_reporter, rid, data, 150)
    _, rid, data = _route(plugin, env)
    _event(local_reporter, rid, data, 'AV_START', 0, observed=False)
    _event(local_reporter, rid, data, 'TERMINAL', 0, observed=False)
    assert resume.load(env.tmp_path, data['_owned_source']) == 150


@pytest.mark.parametrize('change', ['unlink_readd', 'credential_rotation'])
def test_unlink_and_configuration_epoch_clear_records_and_reject_late_callback(plugin, emby_env, local_reporter, change):
    env = emby_env
    env.srv.media_etags['v4k'] = '"a"'
    _, rid, data = _route(plugin, env)
    _stop(local_reporter, rid, data, 150)
    _, rid, late_data = _route(plugin, env)
    _event(local_reporter, rid, late_data, 'AV_START', 1)
    store = Registry(plugin.path)
    try:
        if change == 'unlink_readd':
            store.remove(env.src_a.id)
            store.save(env.src_a, activate_emby=store.emby_binding()[1])
        else:
            env.srv.users['token-a2'] = dict(user_id='ua', server_id='srv1')
            store.save(replace(env.src_a, password='token-a2'))
        assert not store.db.execute("SELECT 1 FROM metadata WHERE key GLOB ?",
            ('emby_version_resume:' + env.src_a.id + ':*',)).fetchall()
    finally:
        store.close()
    with pytest.raises(LibraryError):
        resume.load(env.tmp_path, data['_owned_source'])
    _event(local_reporter, rid, late_data, 'TERMINAL', 999)
    again, _, _ = _route(plugin, env)
    assert float(again.properties['StartOffset']) == 1  # Server AV_START, never the late 999.


def test_single_file_server_resume_is_preserved_without_local_evidence(plugin, emby_env):
    env = emby_env
    env.srv.items[('ua', '1001')]['MediaSources'] = [env.srv.items[('ua', '1001')]['MediaSources'][0]]
    item, _, _ = _route(plugin, env, mode='resume')
    assert float(item.properties['StartOffset']) == 900


def test_single_weak_http_applies_item_level_server_resume(plugin, emby_env, monkeypatch):
    env = emby_env
    _allow_fixture_http(env, monkeypatch)
    media = dict(env.srv.items[('ua', '1001')]['MediaSources'][0],
                 Protocol='Http', Path=env.srv.base + '/Videos/v4k/stream')
    env.srv.items[('ua', '1001')]['MediaSources'] = [media]
    item, _, _ = _route(plugin, env, mode='resume')
    assert float(item.properties['StartOffset']) == 900


def _allow_fixture_http(env, monkeypatch):
    """Map only this synthetic test media endpoint past the no-loopback CDN guard."""
    from http.client import HTTPConnection
    from bobbi_core import source_endpoint
    from bobbi_platform import source_media_http
    original = source_endpoint.endpoint
    allowed = env.srv.base + '/Videos/v4k/stream'
    monkeypatch.setattr(source_endpoint, 'endpoint',
        lambda url, code='SOURCE_HTTP_URL', **opts: url if url == allowed else original(url, code, **opts))
    monkeypatch.setattr(source_media_http, 'connection', lambda url, remaining: (
        HTTPConnection('127.0.0.1', env.srv.server.server_port, timeout=remaining()), urlsplit(url).path))


@pytest.mark.parametrize('observed_start', [False, True])
def test_actual_eof_clears_its_cut_even_if_final_clock_read_is_unavailable(plugin, emby_env, local_reporter, observed_start):
    env = emby_env
    env.srv.media_etags['v4k'] = '"a"'
    _, rid, data = _route(plugin, env)
    _stop(local_reporter, rid, data, 150)
    _, rid, data = _route(plugin, env)
    _event(local_reporter, rid, data, 'AV_START', 150, observed=observed_start)
    _event(local_reporter, rid, data, 'TERMINAL', 0, reason='NATURAL_EOF', observed=False)
    assert resume.load(env.tmp_path, data['_owned_source']) == 0


def test_resume_prompt_is_opt_in_and_explicit_start_over_always_wins(plugin, emby_env, monkeypatch):
    from bobbi_platform import server_progress
    env = emby_env
    env.srv.items['ua', '1001']['MediaSources'] = env.srv.items['ua', '1001']['MediaSources'][:1]
    monkeypatch.setattr(server_progress, 'ask_before_resume', lambda:True)
    first, _, _ = _route(plugin, env, cut=1)
    assert float(first.properties['StartOffset']) == 0 and len(env.selections) == 1
    resume, _, _ = _route(plugin, env, mode='resume')
    assert float(resume.properties['StartOffset']) == 900 and not env.selections
    start, _, _ = _route(plugin, env, mode='start_over')
    assert float(start.properties['StartOffset']) == 0 and not env.selections
