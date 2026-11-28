import sys
from types import SimpleNamespace
from urllib.parse import urlsplit, parse_qs

from lib.cinema.companion_search import juku_search


def test_optional_title_handoff_only_no_command_interpolation(monkeypatch):
    name = '片名，(2) "&q=other,中文'
    visible = [False]
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(getCondVisibility=lambda cond: visible[0] and cond == 'System.AddonIsEnabled(plugin.video.juku)'))
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', SimpleNamespace(translation=lambda _: '聚库'))
    assert not juku_search(name)
    visible[0] = True
    assert not juku_search(' \n ') and not juku_search('bad\nname')
    (label, cmd), = juku_search(name)
    prefix, suffix = 'ActivateWindow(Videos,"', '",return)'
    assert label == '聚库' and cmd.startswith(prefix) and cmd.endswith(suffix) and cmd.count('"') == 2
    url = urlsplit(cmd[len(prefix):-len(suffix)])
    assert (url.scheme, url.netloc) == ('plugin', 'plugin.video.juku')
    assert parse_qs(url.query) == {'action': ['search'], 'q': [name]}
