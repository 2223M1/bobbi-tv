"""Sensitive text stays in the masked Kodi keyboard, including during diagnostics."""
import sys
from types import SimpleNamespace

import pytest

from bobbi_platform import private_input


@pytest.mark.parametrize('debug', [True, False])
@pytest.mark.parametrize('value', ['synthetic-private', ''])
def test_prompt_never_logs_or_reads_the_host_log(monkeypatch, debug, value, capsys):
    operations = []
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(ALPHANUM_HIDE_INPUT=9))
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        getCondVisibility=lambda _: debug, log=lambda *args: pytest.fail('unexpected log access')))
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(
        translatePath=lambda p: pytest.fail('no kodi.log preflight')))
    dialog = SimpleNamespace(input=lambda title, **kw: operations.append((title, kw)) or value)
    assert private_input.prompt(dialog, 'PIN') == value
    assert operations == [('PIN', dict(option=9))]
    assert capsys.readouterr() == ('', '')
