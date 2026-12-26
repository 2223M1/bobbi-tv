"""Stock Kodi keyboard text, including a remote's transcribed Input.SendText result."""
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from urllib.parse import parse_qs, urlsplit
import xml.etree.ElementTree as ET

import pytest


ROOT = Path(__file__).resolve().parents[1]


def test_keyboard_uses_stock_ime_password_and_remote_edit_controls():
    keyboard = ET.parse(ROOT / 'addons/skin.bobbi.cinema/1080p/DialogKeyboard.xml')
    side = keyboard.find(".//control[@id='9000']")
    assert [inc.findtext("param[@name='id']") for inc in side.findall("include[@content='KbSideButton']")] == [
        '300', '301', '512', '309']
    reveal = side.find("control[@type='radiobutton'][@id='310']")
    assert reveal is not None and reveal.find('visible') is None  # Kodi owns password visibility.
    assert keyboard.find(".//control[@type='edit'][@id='312']") is not None
    for control in ('313', '314'):
        assert keyboard.find(f".//control[@type='label'][@id='{control}']") is not None
    assert keyboard.find(".//control[@type='button'][@id='308']") is not None
    assert side.findtext('onleft') == '8000'
    assert keyboard.findtext(".//control[@id='312']/onright") == '9000'


@pytest.mark.parametrize('active_videos', [False, True])
@pytest.mark.parametrize('confirmed', [False, True])
@pytest.mark.parametrize('text', ['银翼杀手 2049', 'Journey & Return (4K)', '麦田里的守望者'])
def test_stock_keyboard_result_requires_done_and_keeps_return(monkeypatch, active_videos, confirmed, text):
    calls, properties = [], {}
    class Keyboard:
        def __init__(self, initial, heading):
            assert initial == 'previous search'
            assert heading
        def doModal(self): pass
        def isConfirmed(self): return confirmed
        def getText(self):
            assert confirmed, 'cancelled keyboard text must not be read'
            return text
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
    spec = importlib.util.spec_from_file_location('stock_keyboard_search',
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
    assert properties == {'bobbitv.search.last.multi': text, 'BobbiSection': 'search'}
    assert len(calls) == 1
    prefix = 'Container.Update("' if active_videos else 'ActivateWindow(Videos,"'
    suffix = '")' if active_videos else '",return)'
    assert calls[0].startswith(prefix) and calls[0].endswith(suffix)
    url = calls[0][len(prefix):-len(suffix)]
    assert urlsplit(url).netloc == 'plugin.video.bobbi'
    assert parse_qs(urlsplit(url).query) == {
        'action': ['am6b_streaming_search'], 'query': [text], 'section': ['multi'], 'page': ['1']}
