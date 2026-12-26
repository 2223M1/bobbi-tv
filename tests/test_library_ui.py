from dataclasses import replace
import json
import sys
from types import SimpleNamespace

import pytest

from bobbi_platform import library_ui as ui
from bobbi_platform.libraries import LibraryError, Registry, import_catalog, vfs_source


@pytest.fixture
def context(monkeypatch, tmp_path):
    monkeypatch.setattr(ui.cd2_mounts, 'discover', lambda: ())
    state = SimpleNamespace(inputs=[], selections=[], confirmations=[], paths=[], shown=[],
        input_options=[], keyboard_options=[], builtins=[], raw=b'', closed=0, addon=True, aborted=False)
    state.path = tmp_path / 'libraries.sqlite3'
    state.store = Registry(state.path)

    def input_value(*args, **kwargs):
        state.input_options.append((args, kwargs))
        return state.inputs.pop(0)

    def select(*args):
        state.shown.append(args)
        return state.selections.pop(0)

    class Keyboard:
        def __init__(self, default, heading, hidden):
            state.keyboard_options.append((default, heading, hidden))

        def doModal(self):
            self.result = state.inputs.pop(0)

        def isConfirmed(self):
            return self.result is not None

        def getText(self):
            assert self.isConfirmed(), 'Cancelled keyboard text must not be read'
            return self.result

    state.dialog = SimpleNamespace(input=input_value, select=select,
        browse=lambda *a, **kw: state.paths.pop(0),
        yesno=lambda *a: state.confirmations.pop(0),
        ok=lambda *args: state.shown.append(args))
    stream = SimpleNamespace(readBytes=lambda size: state.raw[:size],
        close=lambda: setattr(state, 'closed', state.closed + 1))
    state.vfs = SimpleNamespace(File=lambda _: stream, exists=lambda _: True,
        listdir=lambda _: ([], ['one.mkv']), translatePath=lambda _: str(tmp_path))
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(ALPHANUM_HIDE_INPUT=917,
        Dialog=lambda: state.dialog))
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        Keyboard=Keyboard,
        Monitor=lambda: SimpleNamespace(abortRequested=lambda: state.aborted),
        getCondVisibility=lambda _: state.addon,
        executebuiltin=lambda command: state.builtins.append(command)))
    monkeypatch.setitem(sys.modules, 'xbmcvfs', state.vfs)
    monkeypatch.setattr(ui, 'registry', lambda _: Registry(state.path))
    yield state
    state.store.close()


def test_smb_wizard_uses_hidden_password_and_saves_after_confirmation(context):
    context.selections = [0]
    context.inputs = ['nas.local/Movies', '我的 NAS', 'me', 'secret-test-value']
    context.confirmations = [True]
    assert ui.add_source(context.dialog, context.vfs, context.store)
    source = context.store.sources()[0]
    assert source.location == 'smb://nas.local/Movies/'
    assert source.password == 'secret-test-value'
    assert context.keyboard_options[-1] == ('', '密码', True)
    assert 'secret-test-value' not in str(context.shown)


def test_saved_share_discovery_is_passive_deduplicated_and_discards_embedded_credentials(context, monkeypatch):
    calls = []
    def rpc(request):
        body = json.loads(request)
        assert body['method'] == 'Files.GetSources'
        calls.append(body['params']['media'])
        assert body['params']['limits'] == {'start': 0, 'end': 64}
        return json.dumps({'result': {'sources': [
            {'file': 'smb://old:do-not-show@nas.home/Films', 'label': 'do-not-show'},
            {'file': 'davs://box.home/Media%20folder/'},
            {'file': 'davs://box.home/unsafe?token=do-not-show'},
            {'file': 'plugin://do-not-show/'},
            {'file': 'smb://nas.home/Films'},
            {'file': '/storage/video'}
        ]}})
    monkeypatch.setattr(sys.modules['xbmc'], 'executeJSONRPC', rpc, raising=False)
    context.vfs.listdir = context.vfs.exists = lambda *_: pytest.fail('Discovery probed a share')
    context.selections = [0]
    context.inputs = ['']
    context.confirmations = [True]
    assert ui.add_source(context.dialog, context.vfs, context.store, kind_key='saved_shares')
    assert calls == ['video', 'files']
    assert context.shown[0][1] == ['SMB · nas.home/Films', 'WebDAV HTTPS · box.home/Media folder']
    assert 'do-not-show' not in str(context.shown)
    source, = context.store.sources()
    assert source.location == 'smb://nas.home/Films/' and not source.username and not source.password


def test_saved_shares_do_not_publish_or_save_after_profile_switch(context, monkeypatch):
    def rpc(request):
        context.vfs.translatePath = lambda _: str(context.path.parent / 'other')
        return json.dumps({'result': {'sources': [{'file': 'davs://box.home/Films/'}]}})
    monkeypatch.setattr(sys.modules['xbmc'], 'executeJSONRPC', rpc, raising=False)
    with pytest.raises(ValueError, match='PROFILE_CHANGED'):
        ui.add_source(context.dialog, context.vfs, context.store, kind_key='saved_shares')
    assert not context.shown and not context.store.sources()


@pytest.mark.parametrize('location,lane', [
    ('/media/local', 'local'), ('/media/mounted/sub', 'mount'),
    ('smb://nas.home/Films', 'network'), ('davs://box.home/Movies', 'network')])
@pytest.mark.parametrize('accept', [True, False])
def test_optional_poster_scan_requires_explicit_choice_and_original_scope(context, monkeypatch, location, lane, accept):
    from bobbi_platform import runtime
    from bobbi_core.typed_ref import request_scope
    source = vfs_source('Movies', location)
    (context.path.parent / 'runtime.json').touch()
    monkeypatch.setattr(ui.cd2_mounts, 'discover', lambda: ('/media/mounted',))
    kind = 'mounted_path' if lane == 'mount' else lane + '_path'
    scope = dict(source_id=source.id, reference_kind=kind, generation='a' * 64, namespace='b' * 64)
    calls = []
    def rpc(action, body, **kw):
        calls.append((action, body))
        return scope if action.endswith('_scope') else dict(task_id='c' * 32)
    monkeypatch.setattr(runtime, 'bind_call', lambda path: rpc)
    context.confirmations = [True, accept]
    assert ui.confirm_folder(context.dialog, context.store, source)
    assert context.store.get(source.id) == source
    expected = [('catalog_' + lane + '_scope', dict(source_id=source.id)),
                ('catalog_' + lane + '_scan', request_scope(scope))]
    assert calls == (expected if accept else [])
    assert not context.confirmations


def test_source_changed_at_poster_prompt_never_starts_scan(context, monkeypatch):
    from bobbi_platform import runtime
    source = vfs_source('My NAS', 'smb://nas.home/Films')
    (context.path.parent / 'runtime.json').touch()
    calls = []
    def rpc(action, body):
        calls.append(action)
        context.store.save(replace(source, name='Changed'))
        return dict(source_id=source.id, reference_kind='network_path')
    monkeypatch.setattr(runtime, 'bind_call', lambda _: rpc)
    context.confirmations = [True, True]
    assert ui.confirm_folder(context.dialog, context.store, source)
    assert calls == ['catalog_network_scope']
    assert context.store.get(source.id).name == 'Changed'


@pytest.mark.parametrize('selection,url', [(0, 'nas.local/Movies'), (2, 'https://nas.example/dav/')])
@pytest.mark.parametrize('credentials', [[None], ['user', None]])
def test_cancelled_credentials_abort_without_confirmation_or_remote_io(context, selection, url, credentials):
    context.selections = [selection]
    context.inputs = [url, 'Cancelled connection', *credentials]
    def forbidden(*args):
        raise AssertionError('Credential cancellation must not access remote media')
    context.vfs.exists = context.vfs.listdir = context.vfs.File = forbidden
    assert not ui.add_source(context.dialog, context.vfs, context.store)
    assert context.store.sources() == ()
    assert context.confirmations == []
    assert context.inputs == []


@pytest.mark.parametrize('selection,url', [(0, 'nas.local/Movies'), (2, 'https://nas.example/dav/')])
@pytest.mark.parametrize('credentials', [[''], ['user', '']])
def test_confirmed_empty_credentials_preserve_anonymous_and_passwordless_sources(context, selection, url, credentials):
    context.selections = [selection]
    context.inputs = [url, 'Intentional empty credentials', *credentials]
    context.confirmations = [True]
    assert ui.add_source(context.dialog, context.vfs, context.store)
    source = context.store.sources()[0]
    assert source.username == credentials[0]
    assert source.password == ''
    assert len(context.keyboard_options) == len(credentials)


@pytest.mark.parametrize('url,confirmations,expected', [
    ('https://nas.example:5006/Movies', [True], 'davs://nas.example:5006/Movies/'),
    ('http://nas.example:5005/Movies', [True, True], 'dav://nas.example:5005/Movies/'),
    ('nas.example/dav', [True], 'davs://nas.example/dav/'),
])
def test_webdav_accepts_browser_form_and_requires_http_confirmation(context, url, confirmations, expected):
    context.selections = [2]
    context.inputs = [url, 'My cloud', '']
    context.confirmations = confirmations
    assert ui.add_source(context.dialog, context.vfs, context.store)
    assert context.store.sources()[0].location == expected


def test_declined_plaintext_webdav_does_not_save(context):
    context.selections = [2]
    context.inputs = ['http://nas.example/dav', 'My cloud', '']
    context.confirmations = [False]
    assert not ui.add_source(context.dialog, context.vfs, context.store)
    assert context.store.sources() == ()


def test_nfs_does_not_ask_for_or_send_password(context):
    context.selections = [1]
    context.inputs = ['nas.local/volume1/video', 'NAS']
    context.confirmations = [True]
    assert ui.add_source(context.dialog, context.vfs, context.store)
    assert len(context.input_options) == 2
    assert not context.keyboard_options
    assert not context.store.sources()[0].password


def test_wrong_protocol_in_smb_wizard_does_not_save(context):
    context.selections = [0]
    context.inputs = ['nfs://nas.local/video']
    with pytest.raises(LibraryError):
        ui.add_source(context.dialog, context.vfs, context.store)
    assert context.store.sources() == ()


def test_cancelled_file_dialog_and_final_confirmation_are_noops(context):
    context.selections = [4]
    context.paths = ['']
    assert not ui.add_source(context.dialog, context.vfs, context.store)
    assert context.closed == 0
    context.selections = [0]
    context.inputs = ['nas.local/Movies', 'My NAS', '']
    context.confirmations = [False]
    assert not ui.add_source(context.dialog, context.vfs, context.store)
    assert context.store.sources() == ()


def test_edit_reuses_id_and_preserves_password_without_prefilling_it(context):
    source = vfs_source('Before', 'smb://nas.local/Movies', 'user', 'keep-secret')
    context.store.save(source)
    context.inputs = ['smb://nas.local/New', 'After']
    context.selections = [0]
    context.confirmations = [True]
    assert ui.edit_source(context.dialog, context.vfs, context.store, source)
    updated = context.store.get(source.id)
    assert updated == replace(source, name='After', location='smb://nas.local/New/')
    assert 'keep-secret' not in str(context.input_options) + str(context.keyboard_options) + str(context.shown)
    assert not context.keyboard_options
    assert len(context.store.sources()) == 1


def test_edit_cancel_leaves_previous_credentials(context):
    source = vfs_source('NAS', 'smb://nas.local/Movies', 'user', 'old-secret')
    context.store.save(source)
    context.inputs = ['smb://nas.local/Movies', 'NAS', 'new-user', 'new-secret']
    context.selections = [1]
    context.confirmations = [False]
    assert not ui.edit_source(context.dialog, context.vfs, context.store, source)
    assert context.store.get(source.id) == source


@pytest.mark.parametrize('credentials', [[None], ['new-user', None]])
def test_edit_cancelled_keyboard_keeps_entire_previous_snapshot(context, credentials):
    source = vfs_source('Before', 'davs://nas.example/Movies', 'user', 'old-secret')
    context.store.save(source)
    observed = context.store.source_snapshot(source.id)
    context.inputs = ['https://nas.example/New', 'After', *credentials]
    context.selections = [1]
    assert not ui.edit_source(context.dialog, context.vfs, context.store, source)
    assert context.store.source_snapshot(source.id) == observed
    assert 'old-secret' not in str(context.keyboard_options)
    assert all(default == '' for default, _, _ in context.keyboard_options)


def test_failed_catalog_update_keeps_existing_and_closes_file(context):
    source = import_catalog(json.dumps({'schema': 'bobbi-library-v1', 'name': 'My list',
        'items': [{'id': '1', 'title': 'One', 'url': 'https://example/one.mkv'}]}))
    context.store.save(source)
    context.raw, context.paths = b'{bad-json', ['new.json']
    with pytest.raises(LibraryError):
        ui.edit_source(context.dialog, context.vfs, context.store, source)
    assert context.store.get(source.id) == source and context.closed == 1


def test_check_is_readonly_and_not_claimed_as_playback(context):
    source = vfs_source('NAS', 'smb://nas/Movies')
    ui.check_source(context.dialog, context.vfs, source)
    assert context.shown[-1][0] == '连接成功'
    assert '文件夹或视频' in context.shown[-1][1] and '选片' in context.shown[-1][1]
    context.vfs.listdir = lambda _: ([], [])
    ui.check_source(context.dialog, context.vfs, source)
    assert context.shown[-1][0] == '目录中没有可显示的内容'
    assert not context.builtins


@pytest.mark.parametrize('confirm', [True, False])
def test_remove_connection_requires_confirmation_and_no_remote_io(context, confirm):
    source = vfs_source('NAS', 'smb://nas/Movies')
    context.store.save(source)
    context.selections = [2, 2, -1]
    context.confirmations = [confirm]
    def forbidden(*args):
        raise AssertionError('Removal must not access remote media')
    context.vfs.exists = context.vfs.listdir = context.vfs.File = forbidden
    ui.manage()
    assert len(context.store.sources()) == (0 if confirm else 1)
    assert context.builtins == (['Container.Refresh'] if confirm else [])


def test_missing_library_plugin_shows_actionable_notice(context):
    context.addon = False
    context.selections = [1, -1]
    ui.manage()
    assert any(row[0] == '片库组件未安装' for row in context.shown)
    assert not context.builtins


def test_registry_initialization_failure_shows_notice_not_traceback(context, monkeypatch):
    def failed(_):
        raise LibraryError('STORAGE_UNAVAILABLE')
    monkeypatch.setattr(ui, 'registry', failed)
    ui.manage()
    assert context.shown[-1][0] == '片库设置暂时不可用'


def test_user_facing_error_never_contains_internal_secret(context):
    assert 'unknown-secret' not in ui.message(RuntimeError('unknown-secret'))


def switch_profile(context):
    old = context.path.parent
    context.vfs.translatePath = lambda _: str(old/'other')


def test_edit_cannot_save_new_credentials_after_the_confirmation_switched_profiles(context):
    source = vfs_source('NAS', 'smb://nas.local/Movies', 'member', 'original')
    context.store.save(source)
    before = context.store.source_snapshot(source.id)
    context.inputs = ['nas.local/New', 'New name', 'new-user', 'new-password']
    context.selections = [1]
    context.dialog.yesno = lambda *a: switch_profile(context) or True
    with pytest.raises(ValueError, match='PROFILE_CHANGED'):
        ui.edit_source(context.dialog, context.vfs, context.store, source)
    assert context.store.source_snapshot(source.id) == before
    assert not context.builtins


def test_remove_or_refresh_cannot_escape_the_profile_that_opened_the_menu(context):
    source = vfs_source('Local', '/mnt/old-profile/Movies')
    context.store.save(source)
    before = context.store.source_snapshot(source.id)
    context.selections = [2, 2, -1]
    context.dialog.yesno = lambda *a: switch_profile(context) or True
    ui.manage()
    assert context.store.source_snapshot(source.id) == before
    assert not context.builtins and not (context.path.parent/'other').exists()


def test_add_captures_profile_before_even_the_source_type_dialog(context):
    context.inputs = ['nas.local/Movies', 'My NAS', '']
    context.confirmations = [True]
    context.dialog.select = lambda *a: switch_profile(context) or 0
    with pytest.raises(ValueError, match='PROFILE_CHANGED'):
        ui.add_source(context.dialog,context.vfs,context.store)
    assert not context.store.sources() and not context.input_options


def test_cd2_choice_cannot_save_or_open_the_other_profiles_mount(context, monkeypatch):
    monkeypatch.setattr(ui.cd2_mounts, 'discover', lambda: ('/mnt/a','/mnt/b'))
    context.dialog.select = lambda *a: switch_profile(context) or 1
    assert not ui.open_existing_cd2(context.dialog)
    assert not context.store.sources() and not context.builtins


@pytest.mark.parametrize('switch_after', [1, 2])
def test_credentials_prompt_cannot_be_followed_by_another_prompt_in_a_new_profile(context,monkeypatch,switch_after):
    source = vfs_source('Private NAS', 'smb://nas.local/Movies', 'user', 'secret')
    context.store.save(source)
    context.inputs = ['nas.local/Movies', 'Renamed', 'new-user', 'password']
    context.selections = [1]
    original = sys.modules['xbmc'].Keyboard
    class Keyboard(original):
        def doModal(self):
            super().doModal()
            if len(context.keyboard_options) == switch_after:
                switch_profile(context)
    monkeypatch.setattr(sys.modules['xbmc'], 'Keyboard', Keyboard)
    context.dialog.yesno = lambda *a: pytest.fail('Private data shown after the profile changed')
    with pytest.raises(ValueError, match='PROFILE_CHANGED'):
        ui.edit_source(context.dialog,context.vfs,context.store,source)
    assert len(context.keyboard_options) == switch_after
    assert context.store.get(source.id) == source


def test_menu_owner_must_not_refresh_the_other_profile_after_a_successful_edit(context):
    source = vfs_source('NAS', 'smb://nas.local/Movies')
    context.store.save(source)
    context.selections = [2,2,-1]
    context.confirmations = [True]
    context.dialog.ok = lambda *a: switch_profile(context)
    ui.manage()
    assert not context.store.sources()
    assert not context.builtins
