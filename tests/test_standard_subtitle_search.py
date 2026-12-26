"""Exercise stock subtitle entry, query, explicit user confirmation and stale callbacks."""
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from bobbi_platform import kodi, paths, runtime
from bobbi_platform.standard_subtitle_ui import SubtitleVisit, offer
from test_manual_subtitle_ui import Dialogs, NoLock, Progress, Provider, context, ui
from test_standard_osd import pad, product

ROOT = Path(__file__).resolve().parents[1] / 'addons/script.bobbi.opensubtitles'


@pytest.fixture
def visit(pad, monkeypatch):
    def call(action, body, timeout=None):
        assert pad.profile, 'retired binding tried to reach the runtime'
        assert action == 'standard_playback'
        return pad.actor.dispatch(body)
    pad.call = call
    pad.visit = SubtitleVisit(pad.actor.player, call)
    pad.dialogs = Dialogs()
    pad.provider = Provider(None)
    pad.provider.shared_search = True
    pad.monitor = SimpleNamespace(abortRequested=lambda: False)
    return pad


def run(visit, tmp_path):
    return ui.run(kodi.rpc, visit.dialogs, Progress, visit.monitor,
                  lambda _: visit.provider, str(tmp_path), str(tmp_path), lock_factory=NoLock,
                  current=lambda: visit.profile, visit=visit.visit)


def test_standard_uses_title_year_and_real_tracks_without_a_private_rpc(visit, tmp_path):
    snapshot = context.capture(kodi.rpc, visit=visit.visit)
    assert snapshot['title'] == 'Series' and snapshot['year'] == 2024
    assert not snapshot['tmdb'] and not snapshot['imdb']
    assert 'https://' not in json.dumps(visit.visit.metadata)
    assert 'session-old' not in json.dumps(visit.visit.metadata)
    assert run(visit, tmp_path) == 'loaded'
    assert len(visit.state.subtitles) == 1 and Path(visit.state.subtitles[0]).exists()
    assert set(visit.reads) <= {'Player.GetItem', 'Player.GetActivePlayers', 'Player.GetProperties'} and not visit.actions


def test_older_script_start_fails_before_touching_another_film(visit):
    old = visit.visit.key
    visit.actor.player.onAVStarted()
    with pytest.raises(ValueError, match='PLAYBACK_CHANGED'):
        SubtitleVisit(visit.actor.player, visit.call, old)


@pytest.mark.parametrize('stage', ['search', 'pick', 'download', 'load'])
@pytest.mark.parametrize('change', ['profile', 'account', 'item', 'visibility', 'selected', 'same_url_reopen'])
def test_manual_entry_never_applies_late_results(visit, tmp_path, stage, change):
    def replace():
        if change == 'profile':
            visit.profile = False
        elif change == 'account':
            visit.actor.session.accounts.is_current = lambda _: False
        elif change == 'item':
            visit.state.item.setProperty('bobbi.standard.request', '9' * 32)
        elif change == 'visibility':
            visit.visible = False
        elif change == 'selected':
            visit.sub = 3
        elif change == 'same_url_reopen':
            visit.actor.player.onAVStarted()
    if stage == 'search':
        visit.provider.onsearch = replace
    elif stage == 'pick':
        visit.dialogs.onselect = replace
    elif stage == 'download':
        visit.provider.ondownload = replace
    else:
        visit.dialogs.onyes = replace
    assert run(visit, tmp_path) == 'cancelled'
    assert not visit.state.subtitles and not visit.actions
    if stage in ('search', 'pick'):
        assert visit.provider.downloads == 0


def test_confirmed_alias_is_reverified_and_download_only_does_not_load(visit, tmp_path):
    visit.dialogs.browse = False
    assert run(visit, tmp_path) == 'downloaded'
    assert not visit.state.subtitles
    visit.dialogs.browse = True
    def replace_file():
        path = next(tmp_path.glob('*.srt'))
        path.chmod(0o600)
        path.write_bytes(b'changed')
    visit.dialogs.onyes = replace_file
    assert run(visit, tmp_path) == 'failed'
    assert not visit.state.subtitles


def test_off_during_late_candidate_confirmation_wins(visit):
    visit.actor.session.current['subtitle'] = dict(file='/safe/subtitle.srt')
    visit.dialogs.onselect = lambda: setattr(visit, 'visible', False)
    assert offer(visit.actor.player, visit.dialogs, visit.call, visit.visit.current)
    assert not visit.state.subtitles


def test_real_script_entry_keeps_stock_adapter_and_binds_once(visit, tmp_path, monkeypatch):
    name = 'test_stock_subtitles_entry'
    spec = importlib.util.spec_from_file_location(name, ROOT / 'script.py')
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    captures = []
    def bind(path):
        captures.append(path)
        return visit.call

    monkeypatch.setattr(paths, '_translated_profile_root', lambda addon: tmp_path / addon)
    monkeypatch.setattr(runtime, 'bind_call', bind)
    monkeypatch.setattr(sys.modules['xbmcgui'], 'Dialog', lambda: visit.dialogs)
    monkeypatch.setattr(sys.modules['xbmcgui'], 'DialogProgress', Progress, raising=False)
    monkeypatch.setattr(sys.modules['xbmc'], 'Monitor', lambda: visit.monitor)
    monkeypatch.setitem(sys.modules, 'xbmcaddon', SimpleNamespace(Addon=lambda: SimpleNamespace(getSetting=lambda _: '')))
    monkeypatch.setitem(sys.modules, 'resources.lib.ui', ui)
    monkeypatch.setitem(sys.modules, 'resources.lib.provider', SimpleNamespace(Provider=Provider))
    monkeypatch.setitem(sys.modules, 'resources.lib.shared_search',
                        SimpleNamespace(SharedSearch=lambda *a: visit.provider))
    root = tmp_path / 'plugin.video.bobbi' / 'subtitle-browser'
    root.mkdir(parents=True)
    monkeypatch.setattr(sys, 'argv', ['script.bobbi.opensubtitles', 'bobbi_context=' + visit.visit.key])
    assert script.main() == 'loaded'
    assert captures == [tmp_path / 'script.module.bobbi.platform' / 'runtime.json']
    assert len(visit.state.subtitles) == 1 and Path(visit.state.subtitles[0]).parent == root


@pytest.mark.parametrize('change', ['profile','shutdown','valid'])
def test_unavailable_subtitle_result_never_blocks_or_crosses_profiles(visit, tmp_path, change):
    def offline(*args):
        if change == 'profile':
            visit.profile = False
        if change == 'shutdown':
            visit.monitor.abortRequested = lambda: True
        raise OSError('provider unavailable')

    visit.provider.search = offline
    assert run(visit, tmp_path) == 'failed'
    assert len(visit.dialogs.messages) == int(change == 'valid')
    assert not visit.state.subtitles and not visit.actions
