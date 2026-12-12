"""UI-03 regression tests: bilingual zh_cn/en_gb localization of deep-directory continuation prompts."""
from __future__ import annotations

import ast
from pathlib import Path
import re
import sys
from types import ModuleType, SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / 'addons/plugin.video.bobbi'
PLATFORM = ROOT / 'addons/script.module.bobbi.platform/lib'

for _p in (str(PLATFORM), str(PLUGIN)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _run_prepare_ticket(monkeypatch, *, language: str, pages_scanned, user_continue: bool, cancel_second: bool = False):
    source = PLUGIN / 'lib/pan_playback.py'
    nodes = [
        n for n in ast.parse(source.read_text(encoding='utf-8')).body
        if isinstance(n, ast.FunctionDef) and n.name in ('_msg', '_cancel_hint', '_prepare_ticket')
    ]

    class PanError(Exception):
        pass

    request = 'a' * 32
    observed = []
    rpc_calls = []
    replies = iter([
        {
            'status': 'incomplete',
            'can_continue': True,
            'continuation': 'c' * 32,
            'pages_scanned': pages_scanned,
        },
        {'ticket': request},
    ])

    def fake_wait(action, body, timeout, progress, current, rpc):
        rpc_calls.append(dict(body))
        if cancel_second and len(rpc_calls) >= 2:
            raise PanError('CATALOG_SELECTION_CANCELLED')
        return next(replies)

    class Progress:
        def create(self, title, message):
            observed.append(('progress', title, message))

        def close(self):
            pass

    def yesno(title, message):
        observed.append(('yesno', title, message))
        return user_continue

    fake_xbmc = ModuleType('xbmc')
    fake_xbmc.Monitor = lambda: SimpleNamespace(abortRequested=lambda: False)
    fake_xbmc.getInfoLabel = lambda name: language if name == 'System.Language' else ''
    fake_xbmc.getLanguage = lambda *a, **k: language
    fake_xbmc.getCondVisibility = lambda cond: True
    fake_xbmcgui = ModuleType('xbmcgui')
    fake_xbmcgui.DialogProgress = Progress
    fake_xbmcgui.Dialog = lambda: SimpleNamespace(yesno=yesno)
    monkeypatch.setitem(sys.modules, 'xbmc', fake_xbmc)
    monkeypatch.setitem(sys.modules, 'xbmcgui', fake_xbmcgui)
    monkeypatch.delitem(sys.modules, 'xbmcaddon', raising=False)

    ns = {'re': re, 'PanError': PanError, '_wait_result': fake_wait}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), 'exec'), ns)
    ok = ns['_prepare_ticket'](
        'pan_prepare_history_play',
        {'history_id': '0' * 64, 'request_id': request},
        request,
        'Resume' if language == 'English' else '继续观看原文件',
        None,
        SimpleNamespace(is_current=lambda: True),
    )
    return ok, observed, rpc_calls


@pytest.mark.parametrize('pages', [150, None])
def test_ui03_continuation_prompts_localized_in_english_and_chinese(monkeypatch, pages):
    ok_en, obs_en, calls_en = _run_prepare_ticket(
        monkeypatch, language='English', pages_scanned=pages, user_continue=True
    )
    assert ok_en is True
    assert len(calls_en) == 2 and calls_en[1].get('continuation') == 'c' * 32
    en_yesno = [msg for kind, _, msg in obs_en if kind == 'yesno'][0]
    en_progress = [msg for kind, _, msg in obs_en if kind == 'progress']
    assert not re.search(r'[\u4e00-\u9fff]', en_yesno), f'CJK leaked in English prompt: {en_yesno!r}'
    assert en_progress == ['Press Back to cancel.'] * 2
    assert 'Keep looking?' in en_yesno and 'Choose No' in en_yesno and 'My Files' in en_yesno
    if pages is not None:
        assert str(pages) in en_yesno

    ok_zh, obs_zh, calls_zh = _run_prepare_ticket(
        monkeypatch, language='Chinese (Simple)', pages_scanned=pages, user_continue=True
    )
    assert ok_zh is True
    assert len(calls_zh) == 2 and calls_zh[1].get('continuation') == 'c' * 32
    zh_yesno = [msg for kind, _, msg in obs_zh if kind == 'yesno'][0]
    zh_progress = [msg for kind, _, msg in obs_zh if kind == 'progress']
    assert zh_progress == ['按返回取消'] * 2
    assert '继续查找？' in zh_yesno and '选「否」可回到「我的文件」自行选择。' in zh_yesno
    if pages is not None:
        assert str(pages) in zh_yesno


@pytest.mark.parametrize('language', ['English', 'Chinese (Simple)'])
def test_ui03_no_and_back_cancel_never_start_playback(monkeypatch, language):
    ok_no, _, calls_no = _run_prepare_ticket(
        monkeypatch, language=language, pages_scanned=80, user_continue=False
    )
    assert ok_no is False
    assert len(calls_no) == 1

    ok_cancel, _, calls_cancel = _run_prepare_ticket(
        monkeypatch, language=language, pages_scanned=80, user_continue=True, cancel_second=True
    )
    assert ok_cancel is False
    assert len(calls_cancel) == 2


def test_ui03_po_catalogs_define_all_three_continuation_entries():
    from bobbi_platform.i18n import parse_po_file

    en = parse_po_file(PLUGIN / 'resources/language/English/strings.po')
    zh = parse_po_file(PLUGIN / 'resources/language/resource.language.zh_cn/strings.po')
    for code in (91992, 91993, 91994):
        assert code in en and (en[code][1] or en[code][0])
        assert code in zh and zh[code][1]
        assert not re.search(r'[\u4e00-\u9fff]', en[code][1] or en[code][0])
        assert re.search(r'[\u4e00-\u9fff]', zh[code][1])
    assert '%d' in (en[91992][1] or en[91992][0])
    assert '%d' in zh[91992][1]
