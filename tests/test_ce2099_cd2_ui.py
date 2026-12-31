"""Mounted file access stays independent of Bobbi-native account setup."""
from copy import deepcopy
from types import SimpleNamespace
import sys

import pytest

from bobbi_platform import catalog_ui, cd2_mounts, cloud_hub, library_ui, pan_ui
from bobbi_platform.pan_accounts import empty_scope
from test_library_ui import context


@pytest.fixture
def ui(monkeypatch, tmp_path):
    state = SimpleNamespace(choices=[], confirmations=[], menus=[], messages=[], prompts=[],
                            opened=[], mounts=('/mounted-fixture',), rows=[], unavailable=False)
    state.row = dict(provider='quark', account=empty_scope('quark'),
                     capabilities=['qr_login', 'list_files', 'personal_play'])
    state.rows = [state.row]

    state.focus = []
    def select(title, labels, autoclose=0, preselect=-1):
        assert autoclose == 0
        state.focus.append(preselect)
        state.menus.append((title, list(labels)))
        return state.choices.pop(0)

    def yesno(title, message, **kwargs):
        state.prompts.append((title, message, kwargs))
        return state.confirmations.pop(0)

    def status():
        if state.unavailable:
            raise OSError('private-fixture')
        return deepcopy(state.rows)

    def forbidden(*args, **kwargs):
        pytest.fail('Mounted navigation must not start native login or cloud IO')

    state.dialog = SimpleNamespace(select=select, yesno=yesno,
        ok=lambda *args: state.messages.append(args),
        textviewer=lambda *args: state.messages.append(args))
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(Dialog=lambda: state.dialog))
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(Monitor=lambda: SimpleNamespace(
        abortRequested=lambda: False)))
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(translatePath=lambda _: str(tmp_path)))
    monkeypatch.setattr(cd2_mounts, 'discover', lambda: state.mounts)
    monkeypatch.setattr(pan_ui, '_status', status)
    monkeypatch.setattr(pan_ui, 'login', forbidden)
    monkeypatch.setattr(pan_ui, 'call', forbidden)
    monkeypatch.setattr(catalog_ui, 'call', forbidden)
    monkeypatch.setattr(library_ui, 'open_existing_cd2',
        lambda dialog: state.opened.append('cd2') or True)
    monkeypatch.setattr(library_ui, 'open_library',
        lambda dialog: state.opened.append('library') or True)
    monkeypatch.setattr(pan_ui, 'browse',
        lambda row, dialog: state.opened.append(row['provider']) or True)
    return state


def test_native_files_offer_existing_cd2_without_native_login(ui):
    ui.choices = [0]
    assert pan_ui.choose_files(ui.dialog) is True
    assert ui.opened == ['cd2'] and not ui.messages
    assert ui.menus[0][1] == ['打开 CD2 网盘', '管理网盘']
    assert ui.row['account']['authenticated'] is False


def test_mounted_and_native_files_remain_distinct_choices(ui):
    ui.row['account']['authenticated'] = True
    ui.choices = [1]
    assert pan_ui.choose_files(ui.dialog) is True
    assert ui.opened == ['quark']
    assert ui.menus[0][1][1] == '夸克'


@pytest.mark.parametrize('entry', [pan_ui.choose_files, pan_ui.manage])
def test_cancel_mounted_choice_never_opens_or_logs_in(ui, entry):
    ui.choices = [-1]
    assert entry(ui.dialog) is None
    assert not ui.opened and not ui.messages


def test_native_account_page_labels_login_scope_and_links_existing_mount(ui):
    ui.choices = [2]  # Existing provider and support rows retain their indexes.
    assert pan_ui.manage(ui.dialog) is True
    assert ui.opened == ['cd2']
    assert '未登录' in ui.menus[0][1][0]
    assert '打开 CD2 网盘' in ui.menus[0][1][2]
    assert '/mounted-fixture' not in repr(ui.menus)


def test_cancelled_mount_picker_returns_to_native_account_menu(ui, monkeypatch):
    monkeypatch.setattr(library_ui, 'open_existing_cd2', lambda dialog: False)
    ui.choices = [2, -1]
    assert pan_ui.manage(ui.dialog) is None
    assert len(ui.menus) == 2 and not ui.opened
    assert ui.focus == [-1, 2]


def test_support_text_never_counts_mount_as_native_authentication(ui):
    ui.choices = [1, -1]
    pan_ui.manage(ui.dialog)
    text = ui.messages[0][1]
    assert '选择网盘登录' in text and '打开 CD2 浏览文件' in text
    assert '已登录' not in text and '已验证' not in text
    assert ui.row['account']['authenticated'] is False and not ui.opened


@pytest.mark.parametrize('entry', [pan_ui.choose_files, pan_ui.manage])
def test_native_backend_failure_does_not_block_cd2_navigation(ui, entry):
    ui.unavailable = True
    ui.choices = [0]
    assert entry(ui.dialog) is True
    assert ui.opened == ['cd2']
    assert 'private-fixture' not in repr(ui.messages + ui.menus)


def test_unmounted_single_native_account_keeps_direct_browsing(ui):
    ui.mounts = ()
    ui.row['account']['authenticated'] = True
    assert pan_ui.choose_files(ui.dialog) is True
    assert ui.opened == ['quark'] and not ui.menus


def test_no_mount_does_not_offer_or_claim_cd2_access(ui):
    ui.mounts = ()
    ui.choices = [-1]
    pan_ui.choose_files(ui.dialog)
    assert len(ui.menus) == 1 and len(ui.menus[0][1]) == 2
    assert 'CD2' not in repr(ui.menus) and not ui.opened


def test_immediate_account_menu_uses_first_reply_then_observes_an_account_switch(ui, monkeypatch):
    ui.mounts = ()
    first = deepcopy(ui.row)
    second = deepcopy(ui.row)
    second['account']['authenticated'] = True
    replies = iter(([first], [second]))
    monkeypatch.setattr(pan_ui, '_status', lambda: next(replies))
    ui.choices = [1, -1]  # View availability, then return to the refreshed account list.
    pan_ui.choose_files(ui.dialog)
    assert '未登录' in ui.menus[0][1][0] and '已登录' in ui.menus[1][1][0]
    assert not ui.opened


@pytest.mark.parametrize('mounted', [True, False])
def test_index_opens_library_without_extra_scope_prompt(ui, mounted):
    ui.mounts = ui.mounts if mounted else ()
    assert catalog_ui.manage() is True
    assert ui.opened == ['library'] and not ui.prompts and not ui.messages
    assert not ui.row['account']['authenticated']


def test_index_profile_change_does_not_open_library(ui):
    def stale():
        raise ValueError('PROFILE_CHANGED')
    assert catalog_ui.manage(scope_check=stale) is None
    assert not ui.opened and not ui.prompts


def test_cd2_preparation_copy_only_requires_matching_115_for_115_preparation():
    text = cloud_hub.cd2_details({'state': 'WAITING_ACCOUNT'})
    assert text.startswith('115 预加载（CD2）')
    assert '预加载请在 CloudDrive 和波比 TV 登录同一 115 账号' in text and '已挂载的 CD2 可在资料库浏览' in text
    assert '或挂载网盘时' not in text


@pytest.mark.parametrize('mounted', [False, True])
def test_index_browse_navigation_closes_all_parent_management_menus(context, monkeypatch, mounted):
    monkeypatch.setattr(cloud_hub, 'status', lambda: dict(authenticated=False,
        preparation={'state': 'NOT_CONFIGURED'}))
    monkeypatch.setattr(pan_ui, '_status', lambda: [])
    monkeypatch.setattr(cd2_mounts, 'discover', lambda: ('/mounted-fixture',) if mounted else ())
    context.dialog.yesno = lambda *args, **kwargs: True
    context.selections = [4 if mounted else 3, 2, 2]  # Hub -> details -> library -> index scope.
    assert cloud_hub.show(context.dialog) is True
    assert len(context.builtins) == 1
    assert context.builtins[0].startswith('ActivateWindow(Videos,plugin://plugin.video.bobbi.library/')
    assert context.builtins[0] == 'ActivateWindow(Videos,plugin://plugin.video.bobbi.library/)'
    assert not context.store.sources()  # Opening management must not register/scan a mount.
