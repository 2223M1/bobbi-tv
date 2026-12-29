"""Drive the public Kodi route with synthetic keyboard input, local storage and a loopback Host."""
from contextlib import closing
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from bobbi_core import source_intake
from bobbi_core.library_contract import LibraryError
from bobbi_platform import i18n, library_ui, source_library_ui, source_setup, t4_ui

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / 'addons/plugin.video.bobbi'
BTIH = 'b' * 40
MAGNET = 'magnet:?xt=urn:btih:' + BTIH + '&dn=private-name&tr=https%3A%2F%2Ftracker.invalid%2Fprivate-token'
SHARE = 'https://115.com/s/sprivate123?password=ABCD#cid=7'
MANIFEST = 'stremio://example.invalid/private-token/manifest.json?key=private-query'


@pytest.mark.parametrize('raw,kind,expected', [
    ('192.168.1.8:32400', 'plex', 'http://192.168.1.8:32400'),
    ('https://media.invalid/plex/web/index.html#!/home', 'plex', 'https://media.invalid/plex'),
    ('https://media.invalid/emby/web/index.html#!/home', 'emby', 'https://media.invalid/emby'),
    ('https://media.invalid/jellyfin/web/', 'jellyfin', 'https://media.invalid/jellyfin'),
    ('192.168.3.3:5244', 'alist', 'http://192.168.3.3:5244/dav'),
    ('https://media.invalid/openlist', 'alist', 'https://media.invalid/openlist/dav'),
    ('webdavs://nas.lan/films', 'webdav', 'davs://nas.lan/films/'),
    ('https://example.invalid/show.mpeg?sig=1', 'video', 'https://example.invalid/show.mpeg?sig=1'),
    ('https://alist.example.invalid', 'alist', 'https://alist.example.invalid/dav'),
    ('https://media.invalid:32400/web/index.html#!/server/01/details?key=%2Ftest', 'plex', 'https://media.invalid:32400'),
    ('stremio://example.invalid/custom', 'stremio', 'https://example.invalid/custom/manifest.json'),
    (MANIFEST, 'stremio', MANIFEST.replace('stremio:', 'https:')),
    (SHARE, 'share115', SHARE),
    (MAGNET, 'magnet', MAGNET),
])
def test_offline_recognition_preserves_only_the_requested_authority(raw, kind, expected):
    assert source_intake.address(raw) == (kind, expected)


@pytest.mark.parametrize('raw', [
    'magnet:?dn=private', 'magnet:?xt=urn:btih:bad', MAGNET + '&xt=urn:btih:' + BTIH,
    MAGNET + '#trailer', MAGNET + '\n', 'stremio://u:p@example.invalid/manifest.json',
    'stremio://localhost/manifest.json', 'https://115.com/s/sprivate123?password=a&password=b',
    'https://115.com/s/sprivate123?password=invalid+value', 'https://115.com/s/bad',
    'https://secret:password@media.invalid/plex', 'nfs://nas/share/../secret',
    'https://media.invalid:32400/web?X-Plex-Token=private', 'https://media.invalid/jellyfin?api_key=private',
])
def test_bad_keyboard_input_is_closed_and_redacted(raw):
    with pytest.raises(LibraryError, match='^INVALID_LOCATION$'):
        source_intake.address(raw)


class Dialog:
    def __init__(self):
        self.inputs, self.choices, self.answers, self.messages = [], [], [], []

    def input(self, prompt, **kwargs):
        self.messages.append(prompt)
        return self.inputs.pop(0)

    def select(self, prompt, rows, **kwargs):
        self.messages.append((prompt, rows))
        return self.choices.pop(0)

    def yesnocustom(self, title, body, custom, cancel, action):
        self.messages.append((title, body, custom, cancel, action))
        return self.answers.pop(0) if self.answers else 1

    def yesno(self, title, body, *buttons):
        self.messages.append((title, body, *buttons))
        return self.answers.pop(0) if self.answers else True

    def ok(self, *args):
        self.messages.append(args)

    textviewer = ok


@pytest.fixture
def keyboard(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(PLUGIN))
    monkeypatch.syspath_prepend(str(ROOT / 'addons/script.module.bobbi.catalog/lib'))
    from lib import router
    dialog = Dialog()
    state = SimpleNamespace(dialog=dialog, root=tmp_path/'A', calls=[], ends=[], played=[], logs=[])
    def translate(path):
        return str(state.root / path.rsplit('/', 1)[-1])
    def item(**kwargs):
        props = {}
        return SimpleNamespace(**kwargs, properties=props, setProperty=props.__setitem__,
                               getVideoInfoTag=SimpleNamespace)
    progress = SimpleNamespace(create=lambda *args:None, close=lambda:None, iscanceled=lambda:False)
    state.xbmc = SimpleNamespace(
        Monitor=lambda:SimpleNamespace(abortRequested=lambda:False),
        Player=lambda:SimpleNamespace(play=lambda url,row:state.played.append((url,row))),
        executebuiltin=state.calls.append, log=lambda *args:state.logs.append(args))
    state.gui = SimpleNamespace(Dialog=lambda:dialog, ListItem=item, DialogProgress=lambda:progress)
    monkeypatch.setitem(sys.modules, 'xbmc', state.xbmc)
    monkeypatch.setitem(sys.modules, 'xbmcgui', state.gui)
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(translatePath=translate))
    monkeypatch.setitem(sys.modules, 'xbmcplugin', SimpleNamespace(
        endOfDirectory=lambda handle, **opts:state.ends.append((handle, opts)),
        setResolvedUrl=lambda *_:pytest.fail('A keyboard action has no playable directory item')))
    monkeypatch.setattr(i18n, 'current_locale', lambda:'zh_cn')
    monkeypatch.setattr(source_library_ui, 'operation', lambda task, **kwargs:task(10**12,lambda:False))
    monkeypatch.setattr(source_setup, 'operation', source_library_ui.operation)
    monkeypatch.setattr(t4_ui, 'read', lambda *_:pytest.fail('Unexpected subscription fetch'))
    monkeypatch.setattr(library_ui, '_credential_input', lambda *args, **kw:'')
    def open_route(value, action='bobbi_paste_intake', handle=-1, more=''):
        dialog.inputs.insert(0, value)
        monkeypatch.setattr(sys, 'argv', ['plugin://plugin.video.bobbi/',str(handle),'?action='+action+more])
        return router.addon_router(prepare_catalog=lambda:pytest.fail('No catalog startup for keyboard'))
    def sources():
        with closing(library_ui.registry(translate)) as store:
            return store.sources()
    state.run, state.sources, state.translate = open_route, sources, translate
    return state


@pytest.mark.parametrize('value', ['', 'not a link', 'https://x.invalid/private.json', MAGNET, SHARE, MANIFEST,
                                  'https://media.invalid/plex', 'smb://nas.lan/share', 'B1-'+'a'*32])
def test_cancel_or_unknown_text_does_no_network_or_writes(keyboard, value, monkeypatch):
    from bobbi_platform import runtime
    monkeypatch.setattr(runtime, 'bind_call', lambda *_:pytest.fail('No Host before consent'))
    keyboard.dialog.answers = [False]
    assert keyboard.run(value) is False
    assert not list(keyboard.root.rglob('*.sqlite3'))
    assert not keyboard.sources() and not keyboard.played and not keyboard.calls
    assert not keyboard.logs and 'private' not in repr(keyboard.dialog.messages)


def test_http_upgrade_never_connects_until_approved(keyboard):
    keyboard.dialog.answers = [False]
    assert not keyboard.run('http://例子.invalid/sub')
    assert 'HTTPS' in str(keyboard.dialog.messages[-1])
    assert not list(keyboard.root.rglob('*.sqlite3'))


def test_router_accepts_no_source_parameters_and_never_passes_secrets_to_commands(keyboard):
    assert not keyboard.run('', more='&url=https%3A%2F%2Fexample.invalid%2Fprivate')
    assert not keyboard.dialog.messages and not keyboard.logs and not keyboard.calls
    assert not keyboard.run('invalid', handle=4)
    assert keyboard.ends == [(4, dict(succeeded=False, cacheToDisc=False))]


@pytest.mark.parametrize('provider', ['emby', 'jellyfin', 'plex'])
def test_keyboard_forwards_exact_server_to_existing_signin(keyboard, monkeypatch, provider):
    from bobbi_platform import server_ui
    received = []
    def register(dialog, store, *, address, selected, quick, current):
        current()
        received.append((address, selected, quick))
        return True
    monkeypatch.setattr(server_ui, 'add', register)
    url = 'https://media.invalid/' + provider
    assert keyboard.run(url + '/web/index.html#!/home')
    assert received == [(url, provider, True)]
    assert keyboard.calls == ['Container.Refresh']


@pytest.mark.parametrize('value,root', [
    ('smb://nas.lan/Movies', 'smb://nas.lan/Movies/'),
    ('nfs://nas.lan/video', 'nfs://nas.lan/video/'),
    ('https://media.invalid/dav/Films', 'davs://media.invalid/dav/Films/'),
    ('192.168.1.90:5244', 'dav://192.168.1.90:5244/dav/'),
])
def test_native_network_source_is_saved_to_original_registry(keyboard, value, root):
    assert keyboard.run(value)
    assert len([m for m in keyboard.dialog.messages if isinstance(m, tuple) and '取消' in m]) == 1
    saved, = keyboard.sources()
    assert saved.kind == 'vfs' and saved.location == root
    assert keyboard.calls == ['Container.Refresh']


@pytest.mark.parametrize('choice', [-1, 0, True, None, 3, '1'])
def test_cancel_pasted_share_before_store_or_credentials(keyboard, monkeypatch, choice):
    monkeypatch.setattr(library_ui, '_credential_input', lambda *a, **kw: pytest.fail('Unexpected keyboard'))
    keyboard.dialog.answers = [choice]
    assert not keyboard.run('smb://nas.lan/SecretFolder')
    assert not list(keyboard.root.rglob('*.sqlite3')) and not keyboard.calls
    assert keyboard.dialog.messages[-1][2:] == ('使用账号', '取消', '匿名添加')
    assert 'SecretFolder' not in repr(keyboard.dialog.messages)


def test_paste_follows_live_language_and_keeps_the_host_only(keyboard, monkeypatch):
    keyboard.dialog.answers = [0, 0]
    monkeypatch.setattr(i18n, 'current_locale', lambda: 'en_gb')
    assert not keyboard.run('smb://nas.lan/SecretFolder')
    assert keyboard.dialog.messages[-1][2:] == ('Sign In', 'Cancel', 'Add as Guest')
    monkeypatch.setattr(i18n, 'current_locale', lambda: 'zh_cn')
    assert not keyboard.run('smb://nas.lan/SecretFolder')
    assert keyboard.dialog.messages[-1][2:] == ('使用账号', '取消', '匿名添加')
    assert 'SecretFolder' not in repr(keyboard.dialog.messages) and not keyboard.calls


def test_anonymous_share_skips_credentials_and_does_not_grant_a_scan(keyboard, monkeypatch):
    monkeypatch.setattr(library_ui, '_credential_input', lambda *a, **kw: pytest.fail('Unexpected keyboard'))
    keyboard.dialog.answers = [1]
    assert keyboard.run('https://nas.lan/dav/Films')
    source, = keyboard.sources()
    assert not source.username and not source.password
    assert keyboard.calls == ['Container.Refresh'] and not keyboard.dialog.answers


@pytest.mark.parametrize('mode', ['ok', 'switched', 'cancel_login', 'cancel_save'])
def test_paste_with_account_waits_for_credentials_and_fresh_consent(keyboard, monkeypatch, mode):
    def credentials(prompt, hidden=False):
        if hidden and mode == 'switched':
            keyboard.root = keyboard.root.parent / 'B'
        if hidden and mode == 'cancel_login':
            return None
        return 'private-password' if hidden else 'member'
    monkeypatch.setattr(library_ui, '_credential_input', credentials)
    keyboard.dialog.answers = [2, mode != 'cancel_save']
    assert bool(keyboard.run('smb://nas.lan/Movies')) is (mode == 'ok')
    assert 'private-password' not in repr((keyboard.dialog.messages, keyboard.logs, keyboard.calls))
    if mode == 'ok':
        source, = keyboard.sources()
        assert source.username == 'member' and source.password == 'private-password'
        assert keyboard.calls == ['Container.Refresh']
    else:
        assert not keyboard.calls and not keyboard.sources()
        keyboard.root = keyboard.root.parent / 'A'
        assert not keyboard.sources()


def test_library_code_uses_webdav_without_publishing_the_code(keyboard, monkeypatch):
    from bobbi_platform import catalog_transfer
    calls = []
    monkeypatch.setattr(catalog_transfer,'transfer',
        lambda dialog, store, *, code, current:calls.append((code,current())) or True)
    code = 'B1-' + 'a'*32
    assert keyboard.run(code)
    assert calls == [(code, None)]
    assert code not in repr((keyboard.dialog.messages, keyboard.logs, keyboard.calls))


def test_direct_link_is_a_catalog_entry_not_a_raw_player_command(keyboard):
    url = 'https://media.invalid/video.mkv?sig=private-key'
    keyboard.dialog.inputs = ['A film']
    assert keyboard.run(url)
    source, = keyboard.sources()
    assert source.kind == 'catalog' and source.items[0].url == url
    assert not keyboard.played and 'private-key' not in repr((keyboard.dialog.messages, keyboard.logs, keyboard.calls))


def test_subscription_reads_once_after_consent_and_saves_after_review(keyboard, monkeypatch):
    url = 'https://example.invalid/films.json?token=private'
    reads=[]
    def read(address, *args):
        reads.append(address)
        assert len(keyboard.dialog.messages) >= 2
        return json.dumps(dict(sites=[dict(type=1, key='one', name='Films', api='https://films.invalid/vod')])).encode()
    monkeypatch.setattr(t4_ui, 'read', read)
    keyboard.dialog.answers = [True, False]
    assert not keyboard.run(url) and not keyboard.sources()
    assert keyboard.run(url)
    assert reads == [url, url] and keyboard.sources()[0].kind == 't4'
    assert 'private' not in repr((keyboard.dialog.messages, keyboard.logs, keyboard.calls))


def test_profile_switch_while_keyboard_or_confirmation_is_open_cancels(keyboard, monkeypatch):
    def changed(title, body):
        keyboard.root = keyboard.root.parent / 'B'
        return True
    monkeypatch.setattr(keyboard.dialog, 'yesno', changed)
    assert not keyboard.run('nfs://nas.lan/Movies')
    assert not keyboard.calls and not keyboard.sources()
    keyboard.root = keyboard.root.parent / 'A'
    assert not keyboard.sources()


@pytest.fixture
def native(keyboard, monkeypatch):
    from test_u06_u11_sources_http_phone_contracts import _setup_plugin_test_env
    # Load Kodi-dependent Stremio helpers with their normal Kodi shims only.
    with monkeypatch.context() as environment:
        _setup_plugin_test_env(environment, keyboard.root)
        from lib.clients.stremio import addon_selection
    keyboard.cache = {}
    monkeypatch.setattr(addon_selection, 'translation', str)
    monkeypatch.setattr(addon_selection, 'cache', SimpleNamespace(get=keyboard.cache.get,
        set=lambda key, value, *_:keyboard.cache.__setitem__(key, value)))
    monkeypatch.setattr(addon_selection, 'kodilog', lambda *args:keyboard.logs.append(args))
    return addon_selection


@pytest.mark.parametrize('action', ['bobbi_paste_intake', 'bobi_paste_intake', 'add_custom_stremio_addon', 'stremio_manage_phone'])
def test_native_stremio_import_has_one_keyboard_one_manifest_and_no_http_listener(keyboard, native, action, monkeypatch):
    from lib.services import webserver
    monkeypatch.setattr(webserver.PhoneServer, 'start', lambda *_:pytest.fail('Website started'))
    fetched = []
    def fetch(address, binding):
        binding.require_current()
        fetched.append(address)
        return dict(id='example', name='Custom', types=['anime', 'tv'], resources=['stream','catalog']), address
    monkeypatch.setattr(native, '_fetch_manifest', fetch)
    assert keyboard.run(MANIFEST, action)
    assert fetched == [MANIFEST.replace('stremio:', 'https:')]
    assert len(keyboard.cache[native.STREMIO_USER_ADDONS]) == 1
    for key in (native.STREMIO_ADDONS_KEY,native.STREMIO_ADDONS_CATALOGS_KEY,native.STREMIO_TV_ADDONS_KEY):
        assert len(native.decode_selected_ids(keyboard.cache[key])) == 1
    assert not keyboard.run(MANIFEST, action)
    assert len(keyboard.cache[native.STREMIO_USER_ADDONS]) == 1
    assert 'private' not in repr((keyboard.logs, keyboard.dialog.messages, keyboard.calls, sys.argv))


@pytest.mark.parametrize('case', ['switched', 'error', 'bad_logo'])
def test_native_stremio_never_commits_an_untrusted_or_late_reply(keyboard, native, case, monkeypatch):
    def fetch(address, binding):
        if case == 'switched':
            keyboard.root = keyboard.root.parent / 'B'
        if case == 'error':
            raise OSError(address)
        logo = 'javascript:private' if case == 'bad_logo' else ''
        return dict(id='example', logo=logo, resources=['catalog']), address
    monkeypatch.setattr(native, '_fetch_manifest', fetch)
    assert not keyboard.run(MANIFEST)
    assert not keyboard.cache and not keyboard.calls
    assert 'private' not in repr((keyboard.logs, keyboard.dialog.messages))


@pytest.fixture
def resident(keyboard, monkeypatch):
    from bobbi_platform.host import Host
    from bobbi_platform.account_manager import AccountManager
    from bobbi_platform.standard_session import StandardSession
    from bobbi_platform.paths import ProfileBinding
    binding = ProfileBinding()
    host = Host(binding.root(), profile_current=binding.is_current)
    host.accounts = AccountManager(binding.root() / 'test-account.json')
    host.accounts.install(dict(app='os_linux', cookies=dict(UID='12345_A', CID='demo', SEID='demo')),
                          host.accounts.snapshot())
    owner = StandardSession(host.accounts)
    monkeypatch.setattr(host, '_owner_request', lambda command, **kwargs:owner.dispatch(command))
    host.runtime.start()
    try:
        yield host, owner
    finally:
        host.close()


@pytest.mark.parametrize('case', ['play', 'cancel', 'takeover', 'helper_error'])
def test_paste_magnet_selects_once_and_cannot_open_for_a_newer_request(keyboard, resident, monkeypatch, case):
    from lib import portable
    from bobbi_platform.torrserver import Cancelled, TorrServerError, VideoFile
    host, owner = resident
    calls = []
    def select(info_hash, *, magnet, choose_file, cancelled, **opts):
        calls.append((info_hash, magnet))
        if case == 'helper_error':
            raise TorrServerError('INVALID_PAIRING')
        files = [VideoFile(1, 'one.mkv', 1111), VideoFile(2, 'two.mkv', 2222)]
        selected = choose_file(files)
        if not selected:
            raise Cancelled('FILE_CHOICE_CANCELLED')
        assert selected.id == 2
        if case == 'takeover':
            owner.select('c' * 32, host.accounts.snapshot())
        return dict(url='http://127.0.0.1:8090/stream/2', info_hash=info_hash,
                    file_path=selected.path, file_id=selected.id)
    monkeypatch.setattr(portable, 'local_client', lambda:SimpleNamespace(select_source=select))
    monkeypatch.setattr(portable, 'xbmcgui', keyboard.gui)
    keyboard.dialog.choices = [-1 if case == 'cancel' else 1]
    assert keyboard.run(MAGNET) is (case == 'play')
    assert calls == [(BTIH, MAGNET)]
    assert 'private' not in repr((keyboard.logs, keyboard.played, keyboard.calls, owner.current))
    if case == 'play':
        assert len(keyboard.played) == 1 and keyboard.played[0][1].label == 'two.mkv'
        assert owner.current['state'] == 'submitted'
    else:
        assert not keyboard.played
        if case == 'takeover':
            assert owner.current['request_id'] == 'c' * 32 and owner.current['state'] == 'selected'


@pytest.mark.parametrize('case', ['play', 'cancel', 'changed_file', 'changed_account', 'changed_profile'])
def test_paste_115_lists_then_rechecks_exact_selection_with_no_public_grant(keyboard, resident, monkeypatch, case):
    from bobbi_catalog.api import Client
    host, owner = resident
    calls = []
    def read(self, path, share, params, deadline, cancelled=None, no_cache=False):
        assert share == {'code':'sprivate123','password':'ABCD'}
        calls.append((path, params))
        if path == '/share/snap':
            assert no_cache and params['cid'] == '7'
            if case == 'changed_account' and len(calls) == 2:
                host.accounts.logout(host.accounts.snapshot())
            if case == 'changed_profile':
                keyboard.root = keyboard.root.parent / 'B'
            size = 1001 if case == 'changed_file' and len(calls) > 1 else 1000
            return dict(count=2, list=[dict(fid=43, n='note.txt', s=77), dict(fid=44, n='Movie.mkv', s=size)])
        assert path == '/os_linux/2.0/share/downurl'
        assert params['file_id'] == '44'
        return dict(fid=44, fn='Movie.mkv', fs=1000, url='https://cdn.115.com/secret?token=private')
    monkeypatch.setattr(Client, 'get', read)
    keyboard.dialog.choices = [-1 if case == 'cancel' else 0]
    assert keyboard.run(SHARE) is (case == 'play')
    assert len(calls) == (1 if case in ('cancel','changed_profile') else 2)
    assert 'private' not in repr((keyboard.logs, keyboard.dialog.messages, keyboard.calls, keyboard.played, owner.current))
    if case != 'play':
        assert not keyboard.played and host.streams is None
        return
    assert keyboard.played[0][0].startswith('http://127.0.0.1:')
    entry = next(iter(host.streams.records.values()))
    assert entry.grant().startswith('https://cdn.115.com/')
    assert 'private' not in repr(entry.body)
    host.accounts.logout(host.accounts.snapshot())
    assert entry.cancelled()
    with pytest.raises(OSError):
        entry.grant()


def test_source_picker_and_devices_menu_open_the_same_action_without_source_text(keyboard, monkeypatch):
    from bobbi_platform import cloud_hub, source_picker
    from bobbi_platform import cd2_mounts, local_spider
    monkeypatch.setattr(source_picker,'available',lambda:False)
    monkeypatch.setattr(cd2_mounts,'discover',lambda:())
    monkeypatch.setattr(local_spider,'installed_sites',lambda:())
    keyboard.dialog.choices = [0]
    handoff = []
    assert source_setup.choose(keyboard.dialog,None,None,None,handoff) is False
    assert handoff == ['NAVIGATED']
    for action in ('device:paste','device:stremio_phone'):
        assert cloud_hub._dispatch_action(action,keyboard.dialog,None) == cloud_hub.NAVIGATED
    assert keyboard.calls == ['RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_paste_intake)']*3


def test_first_keyboard_cancel_starts_no_store_browser_or_provider_runtime(tmp_path):
    """Exercise the literal cold route in a fresh interpreter, with no production modules preloaded."""
    import subprocess
    script = """
import sys
from types import SimpleNamespace
sys.path[:0] = sys.argv[1:4]
root = sys.argv[4]
sys.argv = ['plugin://plugin.video.bobbi/','-1','?action=bobbi_paste_intake']
prompts = []
def input(prompt):
    prompts.append(prompt)
    return ''
sys.modules['xbmc'] = SimpleNamespace(getInfoLabel=lambda key:'Chinese (Simplified)')
sys.modules['xbmcgui'] = SimpleNamespace(Dialog=lambda:SimpleNamespace(input=input))
sys.modules['xbmcvfs'] = SimpleNamespace(translatePath=lambda name:root+'/'+name.rsplit('/',1)[-1])
from lib.router import addon_router
assert addon_router() is False
assert len(prompts)==1 and 'Yatse' in prompts[0]
assert not {'lib.services.webserver','lib.services.phone_management','bobbi_platform.library_ui',
            'lib.clients.stremio.addon_selection','bobbi_platform.runtime','requests','sqlite3','http.server'} & set(sys.modules)
"""
    result = subprocess.run([sys.executable,'-I','-B','-c',script,str(PLUGIN),
        str(ROOT/'addons/script.module.bobbi.core/lib'),str(ROOT/'addons/script.module.bobbi.platform/lib'),str(tmp_path)],
        timeout=10, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert not list(tmp_path.iterdir())


def test_115_pagination_and_folders_never_turn_an_unselected_row_into_playback(keyboard, resident, monkeypatch):
    from bobbi_catalog.api import Client
    folders = []
    def read(self, path, share, params, deadline, cancelled=None, no_cache=False):
        assert path == '/share/snap' and no_cache
        cursor = params['cid'], params['offset']
        folders.append(cursor)
        if cursor == ('7', 0):
            return dict(count=13, list=[dict(fid=str(n+1), n=f'Skip {n}.mkv', s=900) for n in range(12)])
        if cursor == ('7', 12):
            return dict(count=13, list=[dict(cid='42', n='Feature')])
        assert cursor == ('42', 0)
        return dict(count=1, list=[dict(fid='511', n='Selected.mkv', s=12345)])
    monkeypatch.setattr(Client, 'get', read)
    keyboard.dialog.choices = [12, 0, 0]
    assert keyboard.run(SHARE)
    assert folders == [('7',0),('7',12),('42',0),('42',0)]
    assert len(keyboard.played)==1 and keyboard.played[0][1].label=='Selected.mkv'


def test_115_sign_in_is_explicit_and_only_the_new_authenticated_account_can_read(keyboard, resident, monkeypatch):
    from bobbi_catalog.api import Client
    from bobbi_platform import account_dialog, cloud_ui
    host, owner = resident
    host.accounts.logout(host.accounts.snapshot())
    logins = []
    # 115 uses its existing account owner. Generic pan_login_commit cannot install it.
    def poll():
        logins.append('115')
        return 'confirmed', dict(app='os_linux', cookies=dict(UID='54321_B', CID='example', SEID='example'))
    monkeypatch.setattr(keyboard.xbmc, 'Monitor', lambda: SimpleNamespace(
        abortRequested=lambda: False, waitForAbort=lambda _: False))
    monkeypatch.setattr(cloud_ui, 'choose_client', lambda *_: ('os_linux', 'fixture'))
    monkeypatch.setattr(cloud_ui, 'Login', lambda **kw: SimpleNamespace(
        begin=lambda: 'offline', poll=poll, cancel=lambda: None))
    monkeypatch.setattr(account_dialog, 'create', lambda *_: SimpleNamespace(
        show=lambda: None, close=lambda: None, cancelled=False, set_status=lambda *_: None))
    monkeypatch.setattr(account_dialog, 'render_qr', lambda *_: None)
    def read(self, path, share, params, deadline, cancelled=None, no_cache=False):
        assert self.account_scope == host.accounts.snapshot()
        return dict(count=1, list=[dict(fid='511', n='Selected.mkv', s=12345)])
    monkeypatch.setattr(Client, 'get', read)
    keyboard.dialog.answers = [True, False]
    assert not keyboard.run(SHARE)
    assert not logins and not keyboard.played
    keyboard.dialog.choices = [0]
    assert keyboard.run(SHARE)
    assert logins == ['115']
    assert owner.current['account'] == host.accounts.snapshot()


def test_public_share_registration_cannot_forge_a_paste_selection(keyboard, resident):
    host, _ = resident
    with pytest.raises(ValueError, match='SHARE_FIELDS'):
        host.dispatch('share_open', dict(account=host.accounts.snapshot(), _paste=dict(row={'fid':'7'})))
    assert not host.streams.records
