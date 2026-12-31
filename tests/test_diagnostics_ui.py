"""Actual menu/preview/export code, without starting a player or any network IO."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'addons/script.module.bobbi.core/lib'))
from bobbi_core import search_trace
from bobbi_platform import diagnostics_ui


@pytest.fixture
def screen(tmp_path, monkeypatch):
    from bobbi_platform import paths
    state = SimpleNamespace(choices=[], dialogs=[], previews=[], files=[], choose_folder=str(tmp_path/'out'),
                            confirm=True, written=True)
    monkeypatch.setattr(search_trace, '_sink', None)
    monkeypatch.setattr(paths, 'profile', lambda *args: tmp_path)
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        Monitor=lambda: SimpleNamespace(abortRequested=lambda: False)))
    class File:
        def __init__(self, path, mode):
            state.files.append(path)
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            self.stream = Path(path).open('xb')
        def write(self, raw):
            return self.stream.write(raw) if state.written is True else state.written
        def close(self): self.stream.close()
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(
        exists=lambda path: Path(path).exists(), File=File,
        translatePath=lambda path: str(tmp_path / path.rsplit('/',1)[-1])))
    state.dialog = SimpleNamespace(
        select=lambda title, choices: state.choices.pop(0),
        ok=lambda *args: state.dialogs.append(args),
        notification=lambda *args: state.dialogs.append(args),
        yesno=lambda *args: pytest.fail('no confirmation for temporary logs'),
        textviewer=lambda *args: state.previews.append(args),
        browse=lambda *args: state.choose_folder)
    state.root = tmp_path
    return state


def test_optimization_toggle_persists_and_remains_separate_from_search(screen):
    from bobbi_platform import optimization
    root = screen.root / 'script.module.bobbi.platform'
    assert optimization.status(root) == (True, 0)
    optimization.record(root, '0.1.98', 'emby_play', 'handoff', 1.1)
    screen.choices = [5, 1, 5, 0, -1]
    diagnostics_ui.show(screen.dialog)
    assert '默认开启' in screen.previews[0][0]
    assert optimization.status(root) == (False, 0)
    assert not search_trace.enabled(screen.root)
    screen.choices = [5, 0, -1]
    diagnostics_ui.show(screen.dialog)
    assert optimization.status(root) == (True, 0)


def record(root):
    search_trace.set_enabled(root, True)
    search_trace.configure(root, 'a'*32)
    search_trace.observe('visible', [])
    search_trace.observe_providers('a'*32, {'sharelib:1': dict(state='PARTIAL', count=2,
        completion=dict(planned=2, succeeded=1, failed=0, timed_out=1, stale=1,
                        truncated=1, snapshot_age=7200))})


def test_menu_enables_and_disables_without_export_or_other_effects(screen):
    screen.choices = [1, 1, -1]
    diagnostics_ui.show(screen.dialog)
    assert not search_trace.enabled(screen.root)
    assert not screen.files and not screen.previews
    assert '已开启' in screen.dialogs[0][1] and '已关闭' in screen.dialogs[1][1]


def test_preview_explains_incomplete_queries_and_stale_snapshot(screen):
    record(screen.root)
    screen.choices = [2, 0, -1]
    diagnostics_ui.show(screen.dialog)
    text = screen.previews[0][1]
    assert '超时 1' in text and '120 分钟' in text and '仅显示部分结果' in text
    assert '补查失败来源' in text and '不包含手动筛选和播放结果' not in text
    assert not screen.files


@pytest.mark.parametrize('cancel_at', ['selector', 'folder'])
def test_cancel_export_at_any_user_boundary_creates_nothing(screen, cancel_at):
    record(screen.root)
    if cancel_at == 'folder': screen.choose_folder = ''
    screen.choices = [3, -1 if cancel_at == 'selector' else 0, -1]
    diagnostics_ui.show(screen.dialog)
    assert not screen.files


def test_export_is_explicit_and_matches_the_sanitized_preview(screen):
    record(screen.root)
    expected = search_trace.read_report(search_trace.reports(screen.root)[0])
    screen.choices = [3, 0, -1]
    diagnostics_ui.show(screen.dialog)
    assert len(screen.files) == 1 and not screen.previews
    assert json.loads(Path(screen.files[0]).read_bytes()) == expected
    assert '诊断已保存' in screen.dialogs[-1][0]
    assert 'invocation' not in Path(screen.files[0]).read_text()


@pytest.mark.parametrize('written', [False, None, 0, 1])
def test_failed_export_never_claims_saved(screen, written):
    record(screen.root)
    screen.written = written
    screen.choices = [3, 0, -1]
    diagnostics_ui.show(screen.dialog)
    assert '诊断未完成' in screen.dialogs[-1][0]
    assert '诊断已保存' not in str(screen.dialogs)


def test_clear_is_immediate_and_preserves_other_files(screen):
    record(screen.root)
    (screen.root/'config.json').write_text('KEEP')
    screen.choices = [4, -1]
    diagnostics_ui.show(screen.dialog)
    assert not search_trace.reports(screen.root) and not search_trace.enabled(screen.root)
    assert (screen.root/'config.json').read_text() == 'KEEP'


def test_full_report_quota_has_a_user_recovery_path(screen):
    search_trace.set_enabled(screen.root, True)
    for index in range(8): search_trace.configure(screen.root, format(index, '032x'))
    search_trace.set_enabled(screen.root, False)
    screen.choices = [1, 4, 1, -1]
    diagnostics_ui.show(screen.dialog)
    assert '记录已满' in screen.dialogs[0][0]
    assert search_trace.enabled(screen.root) and not search_trace.reports(screen.root)


def test_profile_switch_while_choosing_export_folder_creates_nothing(screen):
    import xbmcvfs
    record(screen.root)
    screen.choices = [3, 0, -1]
    def switch(*args):
        xbmcvfs.translatePath = lambda path: str(screen.root / 'other' / path.rsplit('/', 1)[-1])
        return screen.choose_folder
    screen.dialog.browse = switch
    diagnostics_ui.show(screen.dialog)
    assert not screen.files and not screen.previews
