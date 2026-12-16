"""TVBox subscription transport and format boundaries. No network or remote code."""
import base64
import json
import zlib
from types import SimpleNamespace

import pytest

from bobbi_core import t4
from bobbi_core.library_contract import LibraryError
from bobbi_platform import t4_http, t4_ui
from test_tvbox_import_ui import BASE, CMS, SPIDER, Dialog, config, local


def wrap(raw):
    def chunk(tag, value):
        crc = zlib.crc32(tag + value)
        return len(value).to_bytes(4, 'big') + tag + value + crc.to_bytes(4, 'big')
    header = b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', b'\0\0\0\1' * 2 + b'\x08\x02\0\0\0')
    image = chunk(b'tEXt', b'test\0IENDignored**') + chunk(b'IDAT', zlib.compress(b'\0' * 4))
    return header + image + chunk(b'IEND', b'') + b'AbCdEF17**' + base64.b64encode(raw)


def test_image_subscription_is_config_only_and_does_not_execute_parsers():
    raw = b'{"sites":[' + json.dumps(SPIDER).encode() + b',],//' + b' ignored\n"parses":[{"url":"a\nb\tc"}]}'
    diag = t4.diagnose_config(wrap(raw))
    assert diag['ok'] and len(diag['pending_spiders']) == 1 and not diag['can_save']
    assert t4.document(wrap(raw), config=True)['parses'][0]['url'] == 'a\nb\tc'
    for data in (raw, wrap(raw), wrap(config(CMS))):
        with pytest.raises(LibraryError, match='INVALID_DOCUMENT'):
            t4.document(data)


@pytest.mark.parametrize('bad', [
    lambda b: b + b'!',
    lambda b: b.replace(b'AbCdEF17**', b'**'),
    lambda b: b.replace(b'IHDR', b'DATA'),
    lambda b: b.replace(b'IEND', b'NOPE'),
    lambda b: b[:8] + b'\xff' * 4 + b[12:],
    lambda b: b[:20] + b'X' + b[21:],
    lambda b: b[:-8],
    lambda b: wrap(b),
    lambda b: wrap(b'{"sites":[],"sites":[]}'),
    lambda b: wrap(b'{"sites":[],"value":"a\x01"}'),
])
def test_not_an_arbitrary_binary_or_nested_decoder(bad):
    assert not t4.diagnose_config(bad(wrap(config(CMS))))['ok']


def test_subscription_line_breaks_do_not_make_invalid_endpoints_valid():
    raw = config(CMS).replace(b'cms.invalid', b'cms.\ninvalid')
    assert not t4.diagnose_config(raw)['can_save']
    raw = config(dict(CMS, header={'User-Agent': 'safe'})).replace(b'safe', b'x\r\nCookie:x')
    assert not t4.diagnose_config(raw)['can_save']


@pytest.mark.parametrize('key', ['api', 'url'])
def test_explicit_cms_and_non_declarative_t3_are_distinguished(key):
    site = dict(SPIDER, api='csp_MacCMS', ext={key: CMS['api']})
    other = dict(site, key='two', ext={key: CMS['api'], 'script': 'unknown'})
    diag = t4.diagnose_config(config(site, other, dict(CMS, type=True)))
    assert diag['counts']['type3'] == 2 and diag['counts']['unsupported_type'] == 1
    assert [v['protocol'] for v in diag['importable_sites']] == ['cms1']
    assert [v['key'] for v in diag['pending_spiders']] == ['two']


@pytest.mark.parametrize('url', ['http://127.0.0.1/', 'http://localhost/', 'http://user@例子.invalid/',
                                 'http://例子.invalid:8080/', 'http://例子.invalid:/', 'https://invalid\\site',
                                 'https://例子.invalid/\nnext', 'https://例子.invalid/#fragment',
                                 'https://127。0。0。1/', 'http://[::1]/', 'http://＠例子.invalid/'])
def test_invalid_input_is_never_an_https_suggestion(url):
    with pytest.raises(LibraryError, match='T4_URL'):
        t4.subscription_url(url)


START = 'http://例子.invalid:80/片单?token=private-value%2F'
TLS = 'https://xn--fsqu00a.invalid/%E7%89%87%E5%8D%95?token=private-value%2F'
FINAL = 'https://xn--fsqu00a.invalid/list/vod.json'


def test_confirmation_precedes_each_request_and_preserves_identity(local, monkeypatch):
    assert t4.subscription_url(START) == (TLS, True)
    assert t4.subscription_url('http://192.168.0.2/a') == ('http://192.168.0.2/a', False)
    requested = []

    def read(url, *_):
        requested.append(url)
        if url == TLS:
            raise t4_http.SubscriptionRedirect(url, '/list/vod.json')
        assert url == FINAL
        return config(dict(CMS, api='./provide/vod'))

    monkeypatch.setattr(t4_ui, 'read', read)
    for answers, expected in (([False], []), ([True, False], [TLS]), ([True, True, False], [TLS, FINAL])):
        requested.clear()
        dialog = Dialog(choices=[0], inputs=[START], answers=answers)
        assert not t4_ui.add(dialog, None, local)
        assert not local.sources() and requested == expected
        assert 'private-value' not in str(dialog.messages)
    for _ in range(2):
        dialog = Dialog(choices=[0], inputs=[START], answers=[True, True, True])
        assert t4_ui.add(dialog, None, local)
    src, = local.sources()
    assert src.location == TLS
    assert src.metadata['sites'][0]['api'] == 'https://xn--fsqu00a.invalid/list/provide/vod'


@pytest.mark.parametrize('target', ['http://config.invalid/path', 'https://config.invalid:444/',
                                    '//other.invalid/path', 'https://bad@config.invalid/', '/with\nsecret',
                                    'http://192.168.1.2/', 'javascript:example', '#fragment', ''])
def test_no_cross_origin_or_downgrade(target):
    with pytest.raises(LibraryError, match='T4_REDIRECT'):
        t4_http.SubscriptionRedirect(BASE, target)


def test_ordinary_reads_never_follow_a_redirect(monkeypatch):
    calls = []
    response = SimpleNamespace(status=302, getheader=lambda *_: '/private-value')
    conn = SimpleNamespace(request=lambda *a, **kw: calls.append(a), getresponse=lambda: response, close=lambda: None)
    monkeypatch.setattr(t4_http, 'connection', lambda *_: (conn, '/'))
    for opts in ({}, {'expected_origin': BASE}, {'payload': {}}):
        with pytest.raises(LibraryError, match='T4_REDIRECT') as exc:
            t4_http.read(BASE, 10**12, lambda: False, **opts)
        assert isinstance(exc.value, t4_http.SubscriptionRedirect) == (not opts)
        assert 'private-value' not in str(exc.value)
    assert len(calls) == 3


@pytest.mark.parametrize('loop', [True, False])
def test_redirects_are_bounded(local, monkeypatch, loop):
    calls = []

    def read(url, *_):
        calls.append(url)
        raise t4_http.SubscriptionRedirect(url, BASE if loop else '/' + str(len(calls)))

    monkeypatch.setattr(t4_ui, 'read', read)
    with pytest.raises(LibraryError, match='T4_REDIRECT'):
        t4_ui.add(Dialog(choices=[0], inputs=[BASE], answers=[True, True]), None, local)
    assert len(calls) == (1 if loop else 3) and not local.sources()


@pytest.mark.parametrize('service', [BASE, BASE.replace('config.invalid', 'CONFIG.invalid:443'), 'https://other.invalid'])
def test_subscription_is_not_a_bridge(local, monkeypatch, service):
    calls = []
    monkeypatch.setattr(t4_ui, 'read', lambda url, *_: calls.append(url) or config(SPIDER))
    dialog = Dialog(choices=[0, 1], inputs=[BASE, service], answers=[True])
    assert not t4_ui.add(dialog, None, local)
    assert '这是 TVBox 订阅网址' in str(dialog.messages)
    assert 'private-value' not in str(dialog.messages)
    assert calls == ([BASE, service + '?bobbi=sites'] if service == 'https://other.invalid' else [BASE])
    assert not local.sources()
