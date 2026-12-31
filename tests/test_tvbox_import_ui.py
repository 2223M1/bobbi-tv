"""TVBox import uses one local review for files, subscriptions and paired uploads."""
import base64
from contextlib import closing
from hashlib import sha256
import json
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from bobbi_core import t4
from bobbi_core.library_contract import LibraryError
from bobbi_platform import i18n, paths, source_library_ui, t4_ui
from bobbi_platform.libraries import Registry
from test_tvbox_import_and_bridge import PLUGIN, ROOT, _load_mod, import_server


BASE = 'https://config.invalid/folder/list.json?token=private-value'
T4 = dict(type=4, key='direct', name='Film', api='https://tv.invalid/private-value?auth=private-value')
CMS = dict(type=1, key='cms', name='Films', api='https://cms.invalid/provide/vod')
SPIDER = dict(type=3, key='one', name='https://hidden.invalid/private-value', api='csp_Custom',
              jar='./private-value.jar', ext={'token': 'private-value'})
ALIST = dict(type=3, key='drives', name='Folders', api='csp_AListSh', ext=[
    dict(name='A', server='http://old.invalid', startPage='/Films'),
    dict(name='B', server='http://old.invalid', startPage='/Series'),
])


def config(*sites):
    return json.dumps({'sites': sites}).encode()


class Dialog:
    def __init__(self, *, choices=(), inputs=(), answers=()):
        self.choices, self.inputs, self.answers = map(iter, (choices, inputs, answers))
        self.messages = []

    def select(self, title, options):
        self.messages.extend([title, *options])
        return next(self.choices)

    def input(self, label, defaultt=''):
        self.messages.append(label)
        return next(self.inputs)

    def yesno(self, title, body, *buttons):
        self.messages.extend([title, body])
        return next(self.answers)

    def ok(self, title, body):
        self.messages.extend([title, body])

    notification = ok
    textviewer = ok

    def browse(self, *args, **kwargs):
        return 'config.json'


@pytest.fixture
def local(monkeypatch, tmp_path):
    # The baseline Kodi mock returns a truthy mock for an unspecified abort state.
    # Model a running TV explicitly. The two shutdown tests override this monitor.
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(
        Monitor=lambda: SimpleNamespace(abortRequested=lambda: False)))
    monkeypatch.setattr(i18n, 'current_locale', lambda: 'zh_cn')
    monkeypatch.setattr(paths, 'ProfileBinding', lambda: SimpleNamespace(require_current=lambda: None))
    monkeypatch.setattr(source_library_ui, 'operation', lambda task: task(10**12, lambda: False))
    monkeypatch.setattr(t4_ui, 'read', lambda *a: pytest.fail('Unexpected network read'))
    with closing(Registry(tmp_path / 'libraries.sqlite3')) as store:
        yield store


def from_file(store, dialog, raw, previous=None):
    vfs = SimpleNamespace(File=lambda _: SimpleNamespace(readBytes=lambda size: raw[:size], close=lambda: None))
    return t4_ui.add(dialog, vfs, store, previous=previous)


def test_live_only_file_skips_vod_error_and_keeps_original_entry_index(local, monkeypatch):
    dialog = Dialog(choices=[1, 1], answers=[True])
    wanted = 'https://play.invalid/b'
    raw = b'{"lives":[null,{"url":"https://play.invalid/a"},false,{"url":"https://play.invalid/b"},]}'
    calls = []
    def read(url, *_):
        calls.append(url)
        return b'TV,https://test.invalid/live.m3u8'
    monkeypatch.setattr(t4_ui, 'read', read)
    assert not from_file(local, dialog, raw)
    assert not local.sources() and calls == [wanted]
    assert '未导入 TVBox 站点' not in dialog.messages
    assert len(list((local.path.parent / 'exports').glob('*.m3u8'))) == 1


def test_depot_reads_only_chosen_subscription_reuses_child_location_and_rejects_recursion(local, monkeypatch):
    raw = json.dumps({'urls':[{'name':'A','url':'child.json'},
                              {'name':'B','url':'more/second.json?token=private-value'}]}).encode()
    requests = []
    expected = 'https://config.invalid/folder/more/second.json?token=private-value'
    def read(url, *_):
        requests.append(url)
        return config(dict(CMS, api='movies')) if len(requests)<=2 else raw
    monkeypatch.setattr(t4_ui, 'read', read)
    for _ in range(2):
        dialog = Dialog(choices=[1, 1], inputs=[BASE], answers=[True])
        assert from_file(local, dialog, raw)
        assert 'private-value' not in str(dialog.messages)
    source, = local.sources()
    assert source.location==expected
    assert source.metadata['sites'][0]['api']=='https://config.invalid/folder/more/movies'
    assert not from_file(local, Dialog(choices=[1, 1], inputs=[BASE]), raw)
    assert requests==[expected]*3 and local.sources()==(source,)


def test_file_base_url_mixed_preview_and_replacement_consent(local):
    raw = config(dict(T4, api='./video?token=private-value'), CMS, SPIDER, dict(CMS, key='other', type=99))
    dialog = Dialog(choices=[1, 0], inputs=[BASE], answers=[True])
    assert from_file(local, dialog, raw)
    source, = local.sources()
    assert source.location == BASE
    assert [s['key'] for s in source.metadata['sites']] == ['direct', 'cms']
    assert source.metadata['sites'][0]['api'] == 'https://config.invalid/folder/video?token=private-value'
    text = '\n'.join(dialog.messages)
    assert '已添加 2 个站点' in text and 'https://cms.invalid' not in text
    assert all(v not in text for v in ('private-value', 'hidden.invalid', 'csp_Custom', 'type-3', 'type-4'))
    original = local.source_snapshot(source.id)
    declined = Dialog(choices=[1], answers=[False])
    assert not from_file(local, declined, config(T4), previous=source)
    assert '将移除 1 个站点' in '\n'.join(declined.messages)
    assert local.source_snapshot(source.id) == original


def test_quit_while_confirm_is_open_never_saves_default_button(local, monkeypatch):
    abort = [False]
    monitor = SimpleNamespace(abortRequested=lambda: abort[0])
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(Monitor=lambda: monitor))
    dialog = Dialog(choices=[1])
    def yesno(*_):
        abort[0] = True
        return True
    dialog.yesno = yesno
    abort[0] = True
    assert not from_file(local, dialog, config(T4))
    assert not local.sources()


def test_quit_between_validation_and_commit_stops_without_confirmation(local, monkeypatch):
    # Kodi only signals monitors that already existed when shutdown began.
    monitors = []

    class Monitor:
        def __init__(self):
            self.aborted = False
            monitors.append(self)

        def abortRequested(self):
            was = self.aborted
            self.aborted = True
            return was

    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(Monitor=Monitor))
    dialog = Dialog(choices=[1])
    reviewed = []

    def close_viewer(title, body):
        reviewed.append(body)
        for monitor in monitors:
            monitor.aborted = True

    dialog.textviewer = close_viewer
    dialog.yesno = lambda *_: pytest.fail('Confirmation opened after Kodi quit')
    assert not from_file(local, dialog, config(T4, CMS))
    assert not reviewed
    assert not local.sources()


def test_local_alist_replacement_uses_one_address_for_all_affected_folders(local):
    dialog = Dialog(choices=[1], inputs=['192.168.1.4:5244'], answers=[True])
    assert from_file(local, dialog, config(ALIST))
    sites = local.sources()[0].metadata['sites']
    assert [s['extend'] for s in sites] == ['/Films', '/Series']
    assert {s['api'] for s in sites} == {'http://192.168.1.4:5244'}
    assert all(s['protocol'] == 'alist' for s in sites)
    assert 'old.invalid' not in str(dialog.messages)
    assert '已添加 2 个站点' in str(dialog.messages)


@pytest.mark.parametrize('approve', [False, True])
def test_alist_https_keyboard_accepts_or_cancels_address_once(local, approve):
    drives = [dict(name=f'Group {i}', server='http://files.invalid:5678/', startPage=f'/set/{i % 10}')
              for i in range(11)]
    raw = config(dict(ALIST, ext=drives), *(dict(SPIDER, key=f'custom-{i}') for i in range(49)))
    dialog = Dialog(choices=[1, 0], answers=[approve])
    inputs = []

    def accept_hint(prompt, defaultt):
        assert 'AList' in prompt and '11' in prompt
        inputs.append(defaultt)
        return defaultt if approve else ''

    dialog.input = accept_hint
    assert not t4.preview(raw).sites and not t4.diagnose_config(raw)['can_save']
    assert 'files.invalid' not in str(t4.diagnose_config(raw)) + repr(t4.preview(raw))
    assert from_file(local, dialog, raw) is approve
    assert inputs == ['https://files.invalid:5678']
    assert 'https://files.invalid:5678' not in str(dialog.messages)
    if not approve:
        assert not local.sources()
        return
    saved, = local.sources()
    t4.validate_saved(saved)
    assert [s['name'] for s in saved.metadata['sites']] == [d['name'] for d in drives]
    assert [s['extend'] for s in saved.metadata['sites']] == [d['startPage'] for d in drives]
    assert {s['api'] for s in saved.metadata['sites']} == set(inputs)
    assert 'http://' not in str(saved.metadata)


@pytest.mark.parametrize('answer', ['', 'http://files.invalid'])
def test_cleared_or_unsafe_alist_address_does_not_install_the_suggestion(local, answer):
    dialog = Dialog(choices=[1, 0], inputs=[answer], answers=[True])
    assert from_file(local, dialog, config(T4, ALIST))
    saved, = local.sources()
    assert [site['key'] for site in saved.metadata['sites']] == ['direct']
    assert 'old.invalid' not in str(dialog.messages)


@pytest.mark.parametrize('server,expected', [
    ('http://Files.invalid:80', 'https://files.invalid'),
    ('http://files.invalid', 'https://files.invalid'),
    ('https://files.invalid', ''),
    ('http://192.168.2.3:5244', ''),
    ('http://files.invalid/private-value', ''),
    ('http://files.invalid?token=private-value', ''),
    ('http://user:secret@files.invalid', ''),
    ('http://files.invalid#private-value', ''),
    ('http://127.0.0.1:9000', ''),
    ('http://localhost', ''),
    ('http://files.invalid:0', ''),
    ('http://files.invalid:65536', ''),
    ('http://bad host', ''),
])
def test_alist_candidate_only_contains_a_valid_origin(server, expected):
    raw = config(dict(ALIST, ext=dict(server=server)))
    assert t4.preview(raw).alist_https_hint == expected
    assert 'private-value' not in str(t4.diagnose_config(raw))


def test_alist_multiple_blocked_origins_cannot_share_an_https_candidate_or_mapping():
    raw = config(dict(ALIST, ext=[dict(server='http://one.invalid'), dict(server='http://two.invalid')]))
    assert not t4.preview(raw).alist_https_hint
    assert not t4.diagnose_config(raw, alist_url='https://mapped.invalid')['ok']


def test_annotated_inline_alist_string_remains_declarative(local):
    encoded = '/* guest */ [{"server":"https://guest.invalid","startPage":"/Films",}, // note\n]'
    dialog = Dialog(choices=[1, 0], answers=[True])
    assert from_file(local, dialog, config(dict(ALIST, ext=encoded), SPIDER))
    saved, = local.sources()
    site, = saved.metadata['sites']
    assert (site['api'], site['extend']) == ('https://guest.invalid', '/Films')
    assert not t4.preview(config(dict(ALIST, ext='[{"server":"https://x.invalid","server":"https://y.invalid"}]'))).sites
    assert not t4.preview(config(dict(ALIST, ext='/* comment */ doSomething()'))).sites
    external = config(dict(ALIST, ext='//remote.invalid/private-list.json'))
    assert not t4.preview(external).sites
    bridged, = t4.preview(external, bridge_url='https://bridge.invalid', bridge_keys=['drives']).sites
    assert bridged['protocol'] == 't3bridge' and 'remote.invalid' not in str(bridged)


def test_same_file_reuses_identity_and_revision_without_merging_distinct_files(local):
    for _ in range(2):
        assert from_file(local, Dialog(choices=[1], answers=[True]), config(T4))
        source, = local.sources()
        snapshot = local.source_snapshot(source.id)
        if not _:
            first = snapshot
        assert snapshot == first
    assert from_file(local, Dialog(choices=[1], answers=[True]), config(dict(T4, api='https://other.invalid')))
    assert len(local.sources()) == 2 and local.source_snapshot(source.id) == first


@pytest.mark.parametrize('registered', [None, set(), {'one'}, {'unrelated'}])
def test_bridge_discovers_matching_keys_only_and_keeps_direct_sites(local, monkeypatch, registered):
    calls = []

    def discover(addr, end, stop):
        calls.append(addr)
        if registered is None:
            raise LibraryError('T4_NETWORK')
        return json.dumps({'sites': sorted(registered)}).encode()

    monkeypatch.setattr(t4_ui, 'read', discover)
    dialog = Dialog(choices=[1, 1], inputs=['https://bridge.invalid/root'], answers=[True, True])
    assert from_file(local, dialog, config(T4, SPIDER, dict(SPIDER, key='two')))
    assert calls == ['https://bridge.invalid/root?bobbi=sites']
    sites = local.sources()[0].metadata['sites']
    assert sites[0]['key'] == 'direct'
    assert [s['key'] for s in sites[1:]] == (['one'] if registered == {'one'} else [])
    text = '\n'.join(dialog.messages)
    assert 'private-value' not in text and '已添加' in text
    if registered == {'one'}:
        assert sites[1]['extend'] == '' and sites[1]['protocol'] == 't3bridge'
        assert sites[1]['api'] == 'https://bridge.invalid/root' and 'jar' not in sites[1]
        assert '已添加 2 个站点' in text
    elif registered is None:
        assert '无法读取 T3 服务' in text
    else:
        assert '没有匹配的站点' in text


def test_no_implicit_service_and_no_unusable_sources_saved(local):
    dialog = Dialog(choices=[1, 0])
    assert not from_file(local, dialog, config(SPIDER))
    assert not local.sources()
    duplicate = Dialog(choices=[1])
    assert not from_file(local, duplicate, config(SPIDER, SPIDER))
    assert '重复' in str(duplicate.messages) and 'private-value' not in str(duplicate.messages)


def test_long_origin_list_is_summarized_in_english(local, monkeypatch):
    monkeypatch.setattr(i18n, 'current_locale', lambda: 'en_gb')
    dialog = Dialog(choices=[1], answers=[False])
    raw = config(*(dict(T4, key=str(i), api=f'https://s{i}.invalid/private-value') for i in range(10)))
    dialog.textviewer = dialog.yesno = lambda *a: pytest.fail('Domain review must not block')
    assert from_file(local, dialog, raw)
    text = '\n'.join(dialog.messages)
    assert 'Added 10 sites' in text and 'private-value' not in text
    assert not any('https://' in msg for msg in dialog.messages)
    assert len(local.sources()[0].metadata['sites']) == 10
    assert not any('\u4e00' <= ch <= '\u9fff' for ch in text)


def upload(server, raw):
    uid = 'a2' * 16
    _, headers, pair = server.post('/manage/api/pair', {'code': server.manager.pairing_url.split('#')[1]})
    auth = {'Cookie': headers['Set-Cookie'].split(';')[0], 'X-Bobbi-CSRF': pair['csrf']}

    def rpc(action, **params):
        status, _, result = server.post('/manage/api', dict(action='source_import_' + action, params=params), auth)
        assert status == 200
        return result

    rpc('begin', upload_id=uid, file_name='file.json', total_bytes=len(raw), sha256=sha256(raw).hexdigest())
    rpc('chunk', upload_id=uid, offset=0, data_b64=base64.b64encode(raw).decode())
    result = rpc('commit', upload_id=uid)
    assert rpc('status')['diagnosis'] == result['diagnosis']
    return result, rpc


@pytest.mark.parametrize('withdraw', [False, True])
def test_phone_non_t4_review_can_be_withdrawn_at_confirmation(import_server, monkeypatch, withdraw):
    server = import_server
    result, rpc = upload(server, config(dict(CMS, name='https://hidden.invalid/private-value'), SPIDER))
    public = result['diagnosis']
    assert result['awaiting_tv_confirm'] and public['can_save'] and not public['can_save_t4']
    assert public['ready_count'] == public['pending_count'] == public['protocols']['cms'] == 1
    assert not any(s in str(result) for s in ('private-value', '://', 'csp_Custom', 'summary_zh'))
    plat = server.binding.root('script.module.bobbi.platform')
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(executebuiltin=lambda cmd: None))
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(translatePath=lambda _: str(plat)))
    monkeypatch.setitem(sys.modules, 'lib.gui.qr_progress_dialog', SimpleNamespace(QRProgressDialog=object))
    monkeypatch.setitem(sys.modules, 'lib.utils.debrid.qrcode_utils', SimpleNamespace(make_qrcode=lambda _: ''))
    launcher = _load_mod('tvbox_phone_ui', PLUGIN / 'lib/services/companion_drop.py')
    submitted = server.manager.review_import()
    dialog = Dialog(choices=[0])

    original = server.manager.finish_import_review
    def finish(*args, **kwargs):
        assert rpc('status')['state'] == 'reviewing'
        if withdraw:
            rpc('cancel', upload_id=submitted['upload_id'])
        return original(*args, **kwargs)
    monkeypatch.setattr(server.manager, 'finish_import_review', finish)
    dialog.yesno = lambda *args: pytest.fail('unexpected second confirmation')
    expected = 'withdrawn' if withdraw else 'saved'
    assert launcher._review_phone_import(dialog, server.binding, submitted, server.manager) == expected
    assert rpc('status')['state'] == expected
    assert server.manager.consume_committed_import() is None
    with closing(Registry(plat / 'libraries.sqlite3')) as reg:
        assert len(reg.sources()) == (0 if withdraw else 1)


@pytest.mark.parametrize('site,field,count', [
    (SPIDER, 'pending_count', 1), (ALIST, 'alist_needs_server', 2),
    (dict(T4, api='./vod'), 'missing_base_count', 1),
])
def test_phone_keeps_config_for_optional_tv_completion_only(import_server, site, field, count):
    raw = config(site)
    result, rpc = upload(import_server, raw)
    assert not result['awaiting_tv_confirm'] and result['diagnosis'][field] == count
    assert not rpc('status')['awaiting_tv_confirm']
    assert import_server.manager.committed_import['raw_bytes'] == raw
    rpc('cancel', upload_id=import_server.manager.committed_import['upload_id'])
    assert import_server.manager.review_import() is None
    assert not (import_server.binding.root('script.module.bobbi.platform') / 'libraries.sqlite3').exists()


def test_phone_browser_shows_counts_and_receipt_without_diagnostics():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required for the browser event harness')
    script = r"""
    const {boot, find, response} = require('./tests/frontend/catalog_test_dom.cjs');
    const assert = require('node:assert/strict');
    (async () => {
      let state='committed';
      const diagnosis={ok:true,can_save:true,ready_count:2,pending_count:1,missing_base_count:3,alist_needs_server:4,
        protocols:{cms:1,alist:1}, summary_zh:'private-value',type3_names:['private-value']};
      const api=await boot({handlers:{
        '/manage/api/pair':()=>response({csrf:'test',scopes:['source_import']}),
        source_import_status:()=>response({state,diagnosis,upload_id:'a'.repeat(32)})
      }});
      const row=api.text('rows');
      for(const label of ['2 个站点可直接导入','1 个站点需要 T3 服务','3 个站点需要原配置地址','4 个目录','电视将自动导入'])
        assert.ok(row.includes(label),row);
      assert.doesNotMatch(row,/SHA|private-value|分片|Spider|type-3|关闭二维码|核对上传/);
      api.visibility(true);await api.tick(2000);api.visibility(false);
      state='saved';await api.tick(2000);
      assert.match(api.text('status'),/已保存到电视/);
      assert.equal(find(api.element('rows'),'撤回上传').disabled,true);
    })().catch(err=>{console.error(err);process.exitCode=1;});
    """
    subprocess.run([node, '-e', script], cwd=ROOT, check=True, timeout=15)
