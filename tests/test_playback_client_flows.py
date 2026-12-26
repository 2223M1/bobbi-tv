"""Real compatibility operations and entry-to-resolution binding propagation."""
import ast
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any, Dict, Optional

import pytest

from bobbi_platform import playback_client

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / 'addons/plugin.video.bobbi'


def functions(relative, names, namespace):
    path = PLUGIN / relative
    tree = ast.parse(path.read_text(encoding='utf-8'))
    body = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    assert {node.name for node in body} == set(names)
    exec(compile(ast.Module(body=body, type_ignores=[]), str(path), 'exec'), namespace)
    return namespace


def test_stremio_to_torrent_resolution_keeps_client_outside_payload(monkeypatch):
    client, seen = object(), []
    def final(magnet, url, data, *, playback_client):
        assert playback_client is client
        json.dumps(data)
        seen.append((magnet, url))
        return 'plugin://fixture'
    namespace = dict(Any=Any, Dict=Dict, Optional=Optional,
        IndexerType=SimpleNamespace(DIRECT='direct', STREMIO_DEBRID='debrid'),
        Players=SimpleNamespace(JACKTORR='jacktorr', ELEMENTUM='elementum', TORREST='torrest'),
        is_supported_debrid_type=lambda _: False,
        get_setting=lambda key: 'jacktorr' if key == 'torrent_client' else True,
        get_jacktorr_url=final)
    functions('lib/utils/player/utils.py',
        ['resolve_playback_url', 'get_torrent_url', 'get_torrent_url_for_client'], namespace)
    monkeypatch.setitem(sys.modules, 'lib.utils.player.utils', SimpleNamespace(
        resolve_playback_url=namespace['resolve_playback_url']))
    stremio = dict(Any=Any, Dict=Dict, Optional=Optional, canonicalize_stremio_playback_payload=lambda data: data)
    functions('lib/clients/stremio/playback.py', ['resolve_stremio_playback_url'], stremio)
    data = dict(magnet='magnet:?xt=urn:btih:'+'a'*40, url='', selection_policy='exact')
    result = stremio['resolve_stremio_playback_url'](data, playback_client=client)
    assert result['url'] == 'plugin://fixture' and seen == [(data['magnet'], '')]
    assert 'playback_client' not in result


@pytest.mark.parametrize('inherited', [None, 'bound-client'])
def test_resume_picker_and_search_entry_do_not_recapture_inherited_failure(monkeypatch, inherited):
    monkeypatch.setattr(playback_client, 'capture', lambda: pytest.fail('inherited entry recaptured'))
    seen = []
    monkeypatch.setitem(sys.modules, 'lib.clients.cinema_ui', SimpleNamespace(is_ui_action=lambda: False))
    namespace = dict(json=json, _CAPTURE_PLAYBACK=object(),
        xbmc=SimpleNamespace(getSkinDir=lambda: 'skin.bobbi.cinema'),
        normalize_tv_data=lambda value: value, safe_json_loads=lambda value: json.loads(value or '{}'),
        _normalize_search_variant=lambda value: value, SearchVariant=SimpleNamespace(DEFAULT='default'),
        _normalize_title_language_mode=lambda value: value, TITLE_LANGUAGE_LOCALIZED_FIRST='localized',
        get_setting=lambda key, default=None: default, set_content_type=lambda *a: None,
        set_watched_title=lambda *a, **kw: None, _preferred_stremio_results=lambda values: [],
        _run_progressive_source_entry=lambda *a, **kw: seen.append(kw['playback_client']))
    functions('lib/search.py', ['run_search_entry'], namespace)
    monkeypatch.setitem(sys.modules, 'lib.search', SimpleNamespace(run_search_entry=namespace['run_search_entry']))
    navigation = dict(json=json, _CAPTURE_PLAYBACK=object(),
        _resume_search_params=lambda *a: dict(query='Movie', ids='{"tmdb_id":1}', mode='movies'))
    functions('lib/navigation.py', ['_open_resume_picker'], navigation)
    assert navigation['_open_resume_picker']({}, {}, playback_client=inherited) is True
    assert seen == [inherited]
