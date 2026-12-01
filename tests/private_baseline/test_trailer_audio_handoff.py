import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def resolver(monkeypatch):
    path = Path(__file__).resolve().parents[2] / 'addons/plugin.video.bobbi/lib/clients/youtube_resolver.py'
    for name, parent in {
        'lib.clients.tmdb.trailers': SimpleNamespace(resolve_tmdb_trailer=None),
        'lib.utils.kodi.utils': SimpleNamespace(kodilog=lambda *_: None),
    }.items():
        monkeypatch.setitem(sys.modules, name, parent)
    spec = importlib.util.spec_from_file_location('trailer_audio_contract', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_raw_adaptive_tracks_do_not_displace_a_complete_trailer(resolver):
    split = [{'url': 'video-only', 'height': 2160, 'mimeType': 'video/mp4'},
             {'url': 'audio-only', 'mimeType': 'audio/mp4'}]
    wrong = {'url': 'silent', 'height': 2160, 'mimeType': 'video/mp4; codecs="avc1.42"'}
    muxed = {'url': 'complete', 'height': 720, 'mimeType': 'video/mp4; codecs="avc1.42, mp4a.40.2"'}
    def choose(**data):
        return resolver.select_best_stream({'streamingData': {'adaptiveFormats': split, **data}})
    assert choose(formats=[wrong]) is None
    assert choose(formats=[wrong, muxed]) == {'source_type': 'progressive', 'video_url': 'complete'}
    assert choose(dashManifestUrl='manifest') == {'source_type': 'dash', 'video_url': 'manifest'}
    assert choose(hlsManifestUrl='master')['video_url'] == 'master'


def test_unavailable_dash_reader_allows_the_next_client_response(resolver, monkeypatch):
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(getCondVisibility=lambda _: False))
    watch = SimpleNamespace(text='"INNERTUBE_API_KEY":"fixture"', raise_for_status=lambda: None)
    session = SimpleNamespace(get=lambda *_args, **_kwargs: watch)
    transports = iter([{'dashManifestUrl':'no-reader'}, {'hlsManifestUrl':'playable'}])
    monkeypatch.setattr(resolver, '_call_player_api', lambda **_: {
        'playabilityStatus': {'status':'OK'}, 'streamingData': next(transports)})
    assert resolver.resolve_trailer_playback('abcdefgh123', session=session)['video_url'] == 'playable'
