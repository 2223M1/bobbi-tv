from types import SimpleNamespace
from urllib.parse import urlencode
import json
from unittest.mock import MagicMock

import pytest

from lib.services import navigation_warmer as warmer


def test_url_plan_retains_only_public_identity_not_credentials_or_locator():
    data = dict(ids={'tmdb_id': 42}, mode='tv', tv_data={'season': 3, 'episode': 2},
                url='https://private.invalid/signed', cookie='private')
    url = 'plugin://plugin.video.bobbi/?' + urlencode(dict(action='play_media',
        continue_watching='true', data=json.dumps(data)))
    assert warmer.target_from_url(url) == ('tv', 42, 3)
    assert warmer.target_from_url(url.replace('plugin.video.bobbi', 'untrusted')) is None
    assert warmer.target_from_url(url.replace('play_media', 'transfer')) is None
    assert warmer.target_from_url('plugin://[bad') is None


@pytest.mark.parametrize('value', [None, {}, {'id': True, 'mode': 'tv'},
    {'id': -1, 'mode': 'movies'}, {'id': '42', 'mode': 'unknown'},
    {'id': '42', 'mode': 'tv', 'ids': 'invalid'}])
def test_invalid_speculation_identity_is_rejected(value):
    assert warmer.target(value) is None


def test_future_seasons_not_dropped_and_request_scope_is_account_neutral():
    from lib.clients.tmdb.navigation import regular_seasons
    assert regular_seasons(dict(seasons=[{'season_number': 1}, {'season_number': 2,
        'episode_count': 0, 'air_date': '2030-01-01'}, {'season_number': 0}])) == [1, 2]
    assert regular_seasons({}) == []


def test_focus_debounce_recent_limit_and_cancel_do_not_refresh_or_play(monkeypatch):
    import xbmc
    from lib.db.cached import cache
    clock, focus, busy, jobs = [100.0], [('tv', 42, 2)], [False], []
    monkeypatch.setattr(warmer.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(warmer, 'focused_target', lambda: focus[0])
    monkeypatch.setattr(warmer, 'ready', lambda p: not busy[0])
    monkeypatch.setattr(cache, 'get', lambda *a: None)
    monkeypatch.setattr(xbmc, 'getGlobalIdleTime', lambda: 20)
    monkeypatch.setattr(xbmc, 'executebuiltin', lambda *a: pytest.fail('No UI/player effects'))
    monkeypatch.setattr(warmer, 'recent_targets', lambda: [('movies', 55, None)])
    def warm(value, deadline, cancelled):
        jobs.append(value)
        assert deadline == clock[0] + 8 and not cancelled()
        busy[0] = True
        assert cancelled()  # video/audio/dialog takeover cancels this same task
        busy[0] = False
        return True
    monkeypatch.setattr(warmer, 'warm', warm)
    worker = warmer.NavigationWarmer()
    monitor = SimpleNamespace(abortRequested=lambda: False)
    assert not worker.tick(monitor, None)
    clock[0] += 1
    assert not worker.tick(monitor, None)
    clock[0] += 2
    assert not worker.tick(monitor, None)  # preempted after IO began
    assert jobs == [('tv', 42, 2)]
    assert not worker.tick(monitor, None)
    assert jobs == [('tv', 42, 2), ('movies', 55, None)]
    assert not worker.tick(monitor, None)


@pytest.mark.parametrize('audio,modal', [(True, False), (False, True)])
def test_any_playback_and_modal_work_preempt_background(monkeypatch, audio, modal):
    import xbmc
    monkeypatch.setattr(xbmc, 'getCondVisibility', lambda key: modal if key == 'System.HasVisibleModalDialog' else True)
    monkeypatch.setattr(warmer, 'resources_available', lambda: True)
    assert not warmer.ready(SimpleNamespace(isPlaying=lambda: audio))


def test_cancelled_optional_fetch_does_not_poison_foreground_retry(monkeypatch):
    from lib.clients.tmdb import detail_cache
    from bobbi_core.metadata_transport import request_budget
    import time
    cancelled, data = [False], {}
    cache = SimpleNamespace(get=lambda key: data.get(key),
        set=lambda key, data, expires: pytest.fail('Cancelled work cannot write a cooldown'))
    def fetch(_):
        cancelled[0] = True
        raise OSError('cancel')
    with request_budget(time.monotonic() + 5, lambda: cancelled[0], quiet=True):
        assert detail_cache.get('tv_details', {'id': 984212}, 'zh-CN', cache, fetch) is None


def test_explicit_cache_clear_invalidates_completed_work_cooldown(monkeypatch):
    import xbmc
    from lib.db.cached import cache
    now,epoch,jobs=[100.0],[None],[]
    monkeypatch.setattr(warmer.time,'monotonic',lambda:now[0])
    monkeypatch.setattr(warmer,'ready',lambda p:True)
    monkeypatch.setattr(warmer,'focused_target',lambda:('movies',42,None))
    monkeypatch.setattr(xbmc,'getGlobalIdleTime',lambda:0)
    monkeypatch.setattr(cache,'get',lambda *a:epoch[0])
    monkeypatch.setattr(warmer,'warm',lambda *a:(jobs.append(a[0]),True)[1])
    worker=warmer.NavigationWarmer();monitor=SimpleNamespace(abortRequested=lambda:False)
    assert not worker.tick(monitor,None)
    now[0]+=3
    assert worker.tick(monitor,None)
    assert not worker.tick(monitor,None)
    epoch[0]='new-explicit-clear'
    assert worker.tick(monitor,None)
    assert len(jobs)==2


def test_incomplete_recent_series_does_not_rebuild_related_movies_every_minute(monkeypatch):
    import xbmc
    from lib.db.cached import cache

    item = ('tv', 42, 1)
    now, jobs = [100.0], []
    monkeypatch.setattr(warmer.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(warmer, 'ready', lambda player: True)
    monkeypatch.setattr(warmer, 'focused_target', lambda: None)
    monkeypatch.setattr(warmer, 'recent_targets', lambda: [item])
    monkeypatch.setattr(xbmc, 'getGlobalIdleTime', lambda: 20)
    monkeypatch.setattr(cache, 'get', lambda key: None)
    monkeypatch.setattr(warmer, 'warm', lambda *args: jobs.append(args[0]))
    worker = warmer.NavigationWarmer()
    monitor = SimpleNamespace(abortRequested=lambda: False)
    for timestamp in (100, 161, 222, 283, 344, 399):
        now[0] = timestamp
        assert not worker.tick(monitor, None)
    assert jobs == [item]
    now[0] = 400
    assert not worker.tick(monitor, None)
    assert jobs == [item, item]


def test_recent_poll_reads_each_snapshot_once_and_follows_profile_changes(tmp_path, monkeypatch):
    import pickle
    import xbmc
    import xbmcvfs
    from lib.db.cached import cache

    active, now = ['A'], [100.]
    monkeypatch.setattr(xbmcvfs, 'translatePath', lambda key: str(tmp_path / active[0] / key.split('/')[-1]))
    monkeypatch.setattr(xbmc, 'getGlobalIdleTime', lambda: 20)
    monkeypatch.setattr(warmer.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(warmer, 'ready', lambda player: True)
    monkeypatch.setattr(warmer, 'focused_target', lambda: None)
    monkeypatch.setattr(cache, 'get', lambda key: None)
    jobs, reads = [], []
    monkeypatch.setattr(warmer, 'warm', lambda item, *_: jobs.append(item) or True)

    def save(profile, identifier):
        path = tmp_path / profile / 'plugin.video.bobbi' / 'database.pickle'
        path.parent.mkdir(parents=True, exist_ok=True)
        content = {'jt:lfh': {'title': dict(mode='movie', id=identifier, progress=42)}}
        path.write_bytes(pickle.dumps(content))
        return path

    save('A', 1)
    history = save('B', 2)
    load = pickle.load

    def read(stream):
        reads.append(now[0])
        return load(stream)

    worker = warmer.NavigationWarmer()
    monitor = SimpleNamespace(abortRequested=lambda: False)
    monkeypatch.setattr(pickle, 'load', read)
    assert worker.tick(monitor, None)
    now[0] = 159.
    assert not worker.tick(monitor, None)
    active[0], now[0] = 'B', 161.
    assert worker.tick(monitor, None)
    save('B', 3)
    now[0] = 222.
    assert worker.tick(monitor, None)

    history.write_bytes(b'incomplete')
    now[0] = 283.
    assert not worker.tick(monitor, None) and worker.recent == []
    save('B', 4)
    now[0] = 285.
    assert not worker.tick(monitor, None)
    now[0] = 343.
    assert worker.tick(monitor, None)
    assert reads == [100., 161., 222., 283., 343.]
    assert jobs == [('movies', i, None) for i in (1, 2, 3, 4)]


def test_profile_switch_during_history_read_discards_the_snapshot(tmp_path, monkeypatch):
    import xbmcvfs
    from lib.db import pickle_db

    active = ['A']
    monkeypatch.setattr(xbmcvfs, 'translatePath', lambda key: str(tmp_path / active[0] / key.split('/')[-1]))

    def switch(path):
        active[0] = 'B'
        return {'jt:lfh': {'title': dict(mode='movie', id=42, progress=42)}}

    monkeypatch.setattr(pickle_db, '_read', switch)
    assert warmer.recent_targets() == []
