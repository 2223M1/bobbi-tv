"""Optional phone-entered service URLs stay private until the TV reviews the upload."""
import base64
from contextlib import closing
from hashlib import sha256
import json
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from bobbi_platform import source_library_ui, t4_ui
from bobbi_platform.libraries import Registry
from test_tvbox_import_and_bridge import PLUGIN, ROOT, _load_mod, import_server


RAW = json.dumps({'sites': [
    {'key': 'folders', 'name': 'Files', 'type': 3, 'api': 'csp_AListSh',
     'ext': [{'server': 'http://unreachable.invalid', 'startPage': '/Media'}]},
    {'key': 'custom', 'name': 'Custom', 'type': 3, 'api': 'csp_Custom'},
]}).encode()
ALIST = '192.168.20.5:5244/private-folders'
BRIDGE = 'https://bridge.invalid/t3/private-bridge'
BEGIN = dict(upload_id='a' * 32, file_name='source.json', total_bytes=len(RAW), sha256=sha256(RAW).hexdigest(),
             alist_url=ALIST, bridge_url=BRIDGE)


@pytest.fixture
def rpc(import_server):
    server = import_server
    _, headers, pair = server.post('/manage/api/pair', {'code': server.manager.pairing_url.split('#')[1]})
    auth = {'Cookie': headers['Set-Cookie'].split(';')[0], 'X-Bobbi-CSRF': pair['csrf']}

    def call(action, status=200, **params):
        code, _, reply = server.post('/manage/api', dict(action='source_import_' + action, params=params), auth)
        assert code == status
        assert not any(value in str(reply) for value in ('private-', '192.168.', 'bridge.invalid', '://'))
        return reply

    return call


def _upload(rpc, upload_id='a' * 32):
    uid = rpc('begin', **dict(BEGIN, upload_id=upload_id))['upload_id']
    rpc('chunk', upload_id=uid, offset=0, data_b64=base64.b64encode(RAW).decode())
    result = rpc('commit', upload_id=uid)
    assert result['diagnosis']['alist_needs_server'] == 1
    assert result['diagnosis']['pending_count'] == 2
    assert rpc('status')['diagnosis'] == result['diagnosis']
    return uid


@pytest.mark.parametrize('connect,approve', [(False, False), (True, False), (True, True)])
def test_only_tv_can_connect_and_persist_phone_addresses(import_server, rpc, monkeypatch, connect, approve):
    server = import_server
    root = server.binding.root('script.module.bobbi.platform')
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(executebuiltin=lambda cmd: None))
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(translatePath=lambda _: str(root)))
    monkeypatch.setitem(sys.modules, 'lib.gui.qr_progress_dialog', SimpleNamespace(QRProgressDialog=object))
    monkeypatch.setitem(sys.modules, 'lib.utils.debrid.qrcode_utils', SimpleNamespace(make_qrcode=lambda _: ''))
    launcher = _load_mod('phone_address_handoff', PLUGIN / 'lib/services/companion_drop.py')
    prompts, requests = [], []

    def confirm(title, body):
        assert 'private-' not in title + body
        prompts.append(body)
        if body.startswith('https://bridge.invalid\n'):
            assert '搜索词' in body or 'search terms' in body
            return approve
        return True

    def discover(url, *args):
        assert connect and approve and len(prompts) == 1
        assert prompts[0].startswith('https://bridge.invalid\n')
        requests.append(url)
        return b'{"sites":["custom"]}'

    monkeypatch.setattr(t4_ui, 'read', discover)
    monkeypatch.setattr(source_library_ui, 'operation', lambda task: task(10**12, lambda: False))
    _upload(rpc)
    assert not requests and not (root / 'libraries.sqlite3').exists()
    dialog = SimpleNamespace(select=lambda *_: int(connect), yesno=confirm, textviewer=confirm,
                             input=lambda _: pytest.fail('Phone already supplied the address'))
    submitted = server.manager.review_import()
    assert submitted['addresses'] == {'alist_url': 'http://' + ALIST, 'bridge_url': BRIDGE}
    assert launcher._review_phone_import(dialog, server.binding, submitted, server.manager) == 'saved'
    assert rpc('status')['state'] == 'saved'
    assert requests == ([BRIDGE + '?bobbi=sites'] if approve else [])
    with closing(Registry(root / 'libraries.sqlite3')) as reg:
        source, = reg.sources()
        assert [s['api'] for s in source.metadata['sites']] == ['http://' + ALIST] + ([BRIDGE] if approve else [])


def test_address_change_restarts_upload_and_cancellation_discards_hints(import_server, rpc):
    manager = import_server.manager
    uid = rpc('begin', **BEGIN)['upload_id']
    rpc('chunk', upload_id=uid, offset=0, data_b64=base64.b64encode(RAW[:20]).decode())
    assert manager._staged['path'].read_bytes() == RAW[:20]
    retry = dict(BEGIN, upload_id='b' * 32)
    assert rpc('begin', **retry)['offset'] == 20
    changed = rpc('begin', **dict(retry, bridge_url=''))
    assert changed['offset'] == 0 and changed['upload_id'] != uid
    assert manager._staged['addresses'] == {'alist_url': 'http://' + ALIST}
    rpc('cancel', upload_id=changed['upload_id'])
    assert manager._staged is None
    assert rpc('begin', status=409, **BEGIN)['error'] == 'UPLOAD_ALREADY_USED'
    rpc('cancel', upload_id=_upload(rpc, 'c' * 32))
    assert manager.consume_committed_import() is None
    assert rpc('status')['state'] == 'idle'


@pytest.mark.parametrize('field,invalid', [
    ('alist_url', 'http://127.0.0.1:123/private-address'), ('alist_url', 'https://files.invalid/?token=private-x'),
    ('bridge_url', 'file:///private-address'), ('bridge_url', 'https://a:private-x@bridge.invalid/'),
    ('bridge_url', 'https://bridge.invalid/\r\nprivate-x'), ('bridge_url', 'x' * 2049), ('alist_url', 42),
])
def test_bad_addresses_rejected_without_echo_or_staging(import_server, rpc, field, invalid):
    reply = rpc('begin', status=400, **dict(BEGIN, **{field: invalid}))
    assert reply['error'] == 'INVALID_IMPORT_ADDRESS'
    assert import_server.manager._staged is None


@pytest.mark.parametrize('filename', ['tvbox.url', 'TVBOX.URL', 'my.url ', 'old.strm', 'config.json.url'])
def test_stale_phone_link_upload_is_rejected_before_staging_or_network(import_server, rpc, filename):
    data = b'https://bridge.invalid/secret.json?token=private-secret'
    reply = rpc('begin', status=400, upload_id='c'*32, file_name=filename,
                total_bytes=len(data), sha256=sha256(data).hexdigest())
    assert reply == {'error': 'INVALID_REQUEST'}
    assert rpc('status') == {'state': 'idle'}
    assert import_server.manager.review_import() is None


def test_mobile_controls_are_optional_masked_and_cleared():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required for browser event harness')
    script = r"""
    const {boot, calls, find, response} = require('./tests/frontend/catalog_test_dom.cjs');
    const assert = require('node:assert/strict');
    (async () => {
      const api = await boot({handlers:{
        '/manage/api/pair':()=>response({csrf:'test',scopes:['source_import']}),
        source_import_status:()=>response({state:'idle'}),
        source_import_begin:({params})=>response({upload_id:params.upload_id,offset:0}),
        source_import_chunk:()=>response({}),
        source_import_commit:()=>response({diagnosis:{ok:true,pending_count:1}}),
        source_import_cancel:()=>response({cancelled:true})
      }});
      const rows=api.element('rows'), card=rows.children[0], section=card.children.find(c=>c.tag==='details');
      assert.ok(section&&!section.open);
      const [original,...fields]=section.children.filter(c=>c.tag==='label').map(c=>c.children[0]);
      assert.equal(fields.length,2);
      for(const input of [original,...fields]) {
        assert.equal(input.type,'password');assert.equal(input.autocomplete,'off');assert.equal(input.maxLength,2048);
      }
      const [file]=card.children.filter(c=>c.tag==='label').map(c=>c.children[0]);
      assert.equal(card.children.filter(c=>c.tag==='label').length,1);
      assert.equal(file.type,'file');
      file.files=[{size:2,name:'source.json',arrayBuffer:async()=>new Uint8Array([123,125]).buffer}];
      const send=find(rows,'发送到电视');
      fields[0].value='https://files.invalid/private-alist';fields[1].value='https://bridge.invalid/private-key';
      await send.fire();
      const params=calls(api,'source_import_begin')[0].body.params;
      assert.equal(params.alist_url,'https://files.invalid/private-alist');
      assert.equal(params.bridge_url,'https://bridge.invalid/private-key');
      assert.ok(fields.every(input=>!input.value));assert.doesNotMatch(api.text('rows')+api.text('status'),/private-/);
      await send.fire();
      const again=calls(api,'source_import_begin')[1].body.params;
      assert.ok(!('bridge_url' in again||'alist_url' in again));
      fields[0].value='private-value';await find(rows,'撤回上传').fire();assert.equal(fields[0].value,'');
      file.files=[];
      original.value='https://test.invalid/private-value';
      await send.fire();
      assert.equal(calls(api,'source_import_begin').length,2);
      assert.doesNotMatch(api.text('rows')+api.text('status'),/private-value/);
      file.files=[{size:2,name:'source.json',arrayBuffer:async()=>new Uint8Array([123,125]).buffer}];
      original.value='https://test.invalid/relative.json';
      await send.fire();
      assert.equal(calls(api,'source_import_begin')[2].body.params.base_url,'https://test.invalid/relative.json');
      assert.equal(original.value,'');
      fields[1].value='private-value';await api.click('revoke');assert.equal(fields[1].value,'');
    })().catch(e=>{console.error(e);process.exitCode=1;});
    """
    subprocess.run([node, '-e', script], cwd=ROOT, check=True, timeout=15)
