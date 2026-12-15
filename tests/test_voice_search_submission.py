"""The real search route consumes keyboard confirmation and preserves Back return."""
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest


ROOT = Path(__file__).resolve().parents[1]
# The second hypothesis from the official Vosk fixed-audio check, not mock ASR output.
SECOND_CHOICE = 'nine oh two i know'


@pytest.mark.parametrize('active_videos', [False, True])
@pytest.mark.parametrize('confirmed', [False, True])
def test_native_keyboard_result_requires_done_and_keeps_return(monkeypatch, active_videos, confirmed):
    calls, properties = [], {}
    class Keyboard:
        def __init__(self, initial, heading):
            assert initial == 'previous search'
            assert heading
        def doModal(self): pass
        def isConfirmed(self): return confirmed
        def getText(self):
            assert confirmed, 'cancelled keyboard text must not be read'
            return SECOND_CHOICE
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(Keyboard=Keyboard,
        executebuiltin=calls.append, getCondVisibility=lambda _: active_videos))
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(
        Window=lambda _: SimpleNamespace(setProperty=lambda k, v: properties.update({k:v}))))
    for name in ('lib', 'lib.utils', 'lib.utils.kodi', 'lib.cinema'):
        monkeypatch.setitem(sys.modules, name, ModuleType(name))
    utils = ModuleType('lib.utils.kodi.utils')
    utils.get_property = lambda _: 'previous search'
    utils.set_property = lambda k, v: properties.update({k:v})
    monkeypatch.setitem(sys.modules, utils.__name__, utils)
    spec = importlib.util.spec_from_file_location('voice_submission_product',
        ROOT / 'addons/plugin.video.bobbi/lib/clients/cinema_ui.py')
    product = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(product)
    for name in ('video_addons', 'companion_search', 'search_groups'):
        query_spec = importlib.util.spec_from_file_location('lib.cinema.' + name,
            ROOT / ('addons/plugin.video.bobbi/lib/cinema/' + name + '.py'))
        queries = importlib.util.module_from_spec(query_spec)
        monkeypatch.setitem(sys.modules, query_spec.name, queries)
        query_spec.loader.exec_module(queries)
    product.search_prompt({'section': 'multi'})
    if not confirmed:
        assert calls == [] and properties == {}
        return
    assert properties == {'bobbitv.search.last.multi': SECOND_CHOICE, 'BobbiSection': 'search'}
    assert len(calls) == 1
    prefix = 'Container.Update("' if active_videos else 'ActivateWindow(Videos,"'
    suffix = '")' if active_videos else '",return)'
    assert calls[0].startswith(prefix) and calls[0].endswith(suffix)
    url = calls[0][len(prefix):-len(suffix)]
    assert urlsplit(url).netloc == 'plugin.video.bobbi'
    assert parse_qs(urlsplit(url).query) == {
        'action': ['am6b_streaming_search'], 'query': [SECOND_CHOICE], 'section': ['multi'], 'page': ['1']}
