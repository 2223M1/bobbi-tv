"""Stock Kodi needs no APK-specific RPC. Pairing is an explicit local choice."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from bobbi_platform import pairing

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def stock(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'addons/plugin.video.bobbi.torrent/lib'))
    from bobbi_torrent import backend
    active = [tmp_path / 'profile-a' / 'addon_data']
    def translated(path):
        assert path.startswith('special://profile/addon_data/')
        return str(active[0] / path.rsplit('/', 1)[-1])
    def forbidden(*args, **kwargs):
        pytest.fail('Reading the selected backend must never launch an app, contact Kodi or open a socket')
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        getCondVisibility=lambda name: name == 'System.Platform.Android',
        executeJSONRPC=forbidden, executebuiltin=forbidden))
    monkeypatch.setitem(sys.modules, 'xbmcaddon', SimpleNamespace(Addon=lambda addon:
        SimpleNamespace(getAddonInfo=lambda key: 'special://profile/addon_data/' + addon)))
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(translatePath=translated, exists=forbidden))
    monkeypatch.setattr('socket.create_connection', forbidden)
    return SimpleNamespace(backend=backend, active=active,
        config=active[0] / backend.ADDON_ID / 'backend.json',
        pair=active[0] / 'script.module.bobbi.platform' / 'helper-pairing.json')


def helper():
    return pairing.Pairing('http://127.0.0.1:8090', 'bobbi_' + '1' * 12, '2' * 48)


def test_empty_profile_neither_configures_nor_starts_a_backend(stock):
    with pytest.raises(stock.backend.BackendError, match='NOT_CONFIGURED'):
        stock.backend.playback_config()
    assert not stock.active[0].exists()


def test_pairing_is_shared_between_selected_playback_and_subtitle_reads(stock):
    saved = helper()
    pairing.save(stock.pair, saved)
    before = stock.pair.read_bytes()
    assert stock.backend.playback_config()['endpoint'] == saved.endpoint
    assert stock.backend.subtitle_connection() == (saved.endpoint, (saved.username, saved.password))
    assert stock.pair.read_bytes() == before and not stock.config.exists()
    with pytest.raises(stock.backend.BackendError, match='NOT_CONFIGURED'):
        stock.backend.load_config(stock.config)  # Explicit backend inspection never borrows a pairing.


@pytest.mark.parametrize('endpoint', ['http://127.0.0.1:18765', 'http://[::1]:8090', 'https://localhost:8888'])
def test_existing_local_backend_has_priority_even_if_pairing_is_damaged(stock, endpoint):
    stock.config.parent.mkdir(parents=True)
    config = dict(schema=1, endpoint=endpoint, metadata_seconds=20, buffering_seconds=60, auth=None)
    stock.config.write_text(json.dumps(config))
    stock.pair.parent.mkdir(parents=True)
    stock.pair.write_text('invalid')
    assert stock.backend.playback_config() == config


@pytest.mark.parametrize('endpoint', ['http://192.168.1.10:8090', 'https://example.invalid:443',
                                      'http://user:secret@127.0.0.1:8090', 'http://127.0.0.1:8090/?token=a'])
def test_invalid_explicit_config_never_falls_back_or_exposes_a_secret(stock, endpoint):
    pairing.save(stock.pair, helper())
    stock.config.parent.mkdir(parents=True)
    stock.config.write_text(json.dumps(dict(schema=1, endpoint=endpoint, metadata_seconds=20,
                                           buffering_seconds=60, auth=None)))
    with pytest.raises(stock.backend.BackendError, match='CONFIG_INVALID') as denied:
        stock.backend.playback_config()
    assert endpoint not in str(denied.value)


def test_profile_change_during_pairing_read_rejects_old_result(stock, monkeypatch, tmp_path):
    pairing.save(stock.pair, helper())
    load = pairing.load
    def switched(path):
        value = load(path)
        stock.active[0] = tmp_path / 'profile-b' / 'addon_data'
        return value
    monkeypatch.setattr(pairing, 'load', switched)
    with pytest.raises(stock.backend.BackendError, match='CONFIG_INVALID'):
        stock.backend.playback_config()
    with pytest.raises(stock.backend.BackendError, match='NOT_CONFIGURED'):
        stock.backend.playback_config()
    assert not stock.active[0].exists()


def test_profile_change_during_explicit_backend_read_rejects_old_result(stock, monkeypatch, tmp_path):
    stock.config.parent.mkdir(parents=True)
    stock.config.write_text(json.dumps(dict(schema=1, endpoint='http://localhost:8090',
                                            metadata_seconds=30, buffering_seconds=90, auth=None)))
    read = Path.read_text
    def switched(path, *args, **kwargs):
        value = read(path, *args, **kwargs)
        if path == stock.config:
            stock.active[0] = tmp_path / 'profile-b' / 'addon_data'
        return value
    monkeypatch.setattr(Path, 'read_text', switched)
    with pytest.raises(stock.backend.BackendError, match='CONFIG_INVALID'):
        stock.backend.playback_config()


@pytest.mark.parametrize('checks', [(True,), (False, True)])
def test_cancelled_owner_does_not_receive_a_configuration(stock, checks):
    pairing.save(stock.pair, helper())
    with pytest.raises(stock.backend.BackendError, match='TORRENT_CANCELLED'):
        stock.backend.playback_config(cancelled=iter(checks).__next__)


def test_vs10_detection_remains_independent_of_android_and_kodi_rpc(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'addons/plugin.video.bobbi'))
    from lib.portable_runtime import _detect_vs10_support
    assert not _detect_vs10_support(sys_root=tmp_path, platform_name='linux')
    (tmp_path / 'module/amdolby_vision').mkdir(parents=True)
    assert _detect_vs10_support(sys_root=tmp_path, platform_name='linux')
    assert not _detect_vs10_support(sys_root=tmp_path, platform_name='win32')
