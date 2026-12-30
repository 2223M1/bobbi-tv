"""Audio/video takeover, optional subtitle IO and stock Kodi EOF."""
import ast
from copy import deepcopy
from pathlib import Path
import sys
from threading import Event
from types import SimpleNamespace

import pytest
from test_standard_product import product, selected, handoff
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'addons/script.module.bobbi.core/lib'))


def test_external_audio_finishes_before_eof_budget_never_resumes_old_video(product):
    data = selected(product)
    product.actor.session.next_loader = None
    handoff(product, data)
    product.state.position = 99
    product.actor.tick()
    from test_standard_session import preview
    preview(product.actor.session, dict(data, request_id='b'*32, url='https://media.example/B.mkv'))
    product.state.playing = False
    product.actor.player.onPlayBackEnded()
    product.actor.tick()
    assert product.actor.session.handoff_pending
    product.state.playing = True
    product.actor.player.isPlayingVideo = lambda: False
    product.actor.player.getVideoInfoTag = lambda: pytest.fail('audio has no video tag')
    product.actor.player.getPlayingItem = lambda: pytest.fail('audio request property is not needed')
    product.state.url = 'https://audio.example/song.flac'
    product.actor.tick()
    assert product.actor.session.current['state'] == 'retired'
    product.clock[0] += 5
    product.state.playing = False
    product.actor.player.onPlayBackEnded()
    product.actor.tick()
    assert len(product.state.opened) == 1
    assert not product.actor.session.handoff_pending


def test_late_media_does_not_spend_last_second_on_subtitles(product, monkeypatch):
    data = selected(product)
    product.actor.session.next_loader = None
    handoff(product, data)
    product.state.position = 99
    product.actor.tick()
    product.state.playing = False
    product.actor.player.onPlayBackEnded()
    product.actor.tick()
    product.clock[0] += 19.3
    monkeypatch.setattr(product.module, 'next_data', lambda *a, session=None, host=None: dict(data, url='https://media.example/B.mkv'))
    monkeypatch.setattr(product.module, 'discover', lambda *a: pytest.fail('no subtitle time remains'))
    assert product.actor.next_with_subtitle(data, lambda: False)['url'].endswith('/B.mkv')
