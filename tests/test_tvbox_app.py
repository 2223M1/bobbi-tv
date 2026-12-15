"""Synthetic AppYs responses, exercised through the same client and host as TVBox."""
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from bobbi_core import t4, tvbox_app
from bobbi_core.library_contract import LibraryError
from bobbi_platform.t4_http import resolve_selected, selection


ORIGIN = 'https://app.example.invalid'
BASE = ORIGIN + '/sub/api.php/app/'


def _json(value):
    return json.dumps(value).encode()


def _preview(api='csp_AppYsV2', ext=BASE):
    return t4.preview(_json({'sites': [{
        'name': 'App', 'key': 'app', 'type': 3, 'api': api, 'ext': ext,
        'header': {'User-Agent': 'catalog only'}, 'jar': './unused.jar',
    }]}))


@pytest.mark.parametrize('api,path', [
    ('csp_AppYs', '/sub/api.php/app/'), ('csp_AppYsV2', '/xgapp.php/v1'),
    ('csp_AppYsV2', '/xgapp.php/v2/'), ('csp_AppYsV2', '/xgapp.php/v3/'),
])
def test_app_import_filter_paging_search_and_direct_episode(api, path):
    preview = _preview(api, ORIGIN + path)
    t4.validate_saved(preview.source(''))
    site, = preview.sites
    assert site['protocol'] == 'app' and site['extend'] == '' and 'jar' not in site
    base = ORIGIN + path.rstrip('/') + '/'
    calls = []
    vod = {'vod_id': 78, 'vod_name': 'Demo', 'vod_pic': '/cover.jpg', 'vod_class': 'Drama'}

    def fetch(url):
        assert url.startswith(base)
        method = url[len(base):].partition('?')[0]
        calls.append((method, parse_qs(urlsplit(url).query, keep_blank_values=True)))
        if method == 'nav':
            return _json({'data': [{'type_id': 5, 'type_name': 'Film',
                                    'type_extend': {'area': 'A,B', 'year': '2025,2026', 'pg': '77'}}]})
        if method == 'video':
            return _json({'code': 200, 'data': {'list': [vod], 'total': '37', 'limit': 18}})
        if method == 'search':
            return _json({'list': [vod], 'totalpage': '5'})
        assert method == 'video_detail'
        detail = dict(vod, vod_url_with_player=[
            dict(name='External', parse_api='https://parser.example.invalid/', url='1$opaque'),
            dict(code='main', name='Direct', url='One$/a.mp4?x=a%2Fb&y=c#Two$/b.m3u8'),
            dict(name='Backup', url='/c.mkv'),
        ])
        return _json({'data': {'vod_info': detail} if '/xgapp.php/' in path else detail})

    client = t4.Client(site, fetch)
    home = client.home()
    assert home['class'] == [{'type_id': '5', 'type_name': 'Film'}]
    assert [facet['key'] for facet in home['filters']['5']] == ['area', 'year']
    assert home['filters']['5'][1]['value'][-1] == {'n': '2026', 'v': '2026'}
    page = client.category('5', 2, {'area': 'A', 'year': '2026', 'pg': '77', 'tid': '88'})
    assert page['pagecount'] == 3 and page['total'] == 37
    assert page['list'][0]['vod_pic'] == ORIGIN + '/cover.jpg'
    assert client.search('A & B', 3)['pagecount'] == 5
    detail = client.detail_record('78')
    assert detail['title'] == 'Demo' and detail['type_name'] == 'Drama'
    (name, episodes), (backup, mirrors) = detail['lines']
    assert name == 'main' and backup == 'Backup' and mirrors == [('1', '/c.mkv')]
    assert client.play(name, episodes[0][1]) == (ORIGIN + '/a.mp4?x=a%2Fb&y=c', {})
    assert client.play(name, episodes[1][1]) == (ORIGIN + '/b.m3u8', {})
    assert client.play(name, 'relative.mp4') == (base + 'relative.mp4', {})
    assert calls == [
        ('nav', {'token': ['']}),
        ('video', {'tid': ['5'], 'area': ['A'], 'year': ['2026'], 'class': [''], 'lang': [''],
                   'limit': ['18'], 'pg': ['2']}),
        ('search', {'text': ['A & B'], 'pg': ['3']}),
        ('video_detail', {'id': ['78']}),
    ]


@pytest.mark.parametrize('path', ['/api.php/v1.vod', '/custom_api.php/v1.vod/'])
def test_vod_routes_and_nested_player_info(path):
    site, = _preview('csp_AppYs', ORIGIN + path).sites
    requests = []
    replies = iter([
        {'data': {'list': [{'type_id': 'a', 'type_name': 'Film'}]}},
        {'list': [], 'pagecount': 4}, {'data': []},
        {'data': {'vod_id': 'a+b', 'vod_play_list': [
            {'player_info': {'from': 'A'}, 'url': '1$/film.mp4'},
            {'player_info': {'show': 'B', 'parse2': 'external'}, 'url': '2$/skip.mp4'},
        ]}},
    ])

    def fetch(url):
        parsed = urlsplit(url)
        requests.append((parsed.path, parse_qs(parsed.query)))
        return _json(next(replies))

    client = t4.Client(site, fetch)
    assert client.home()['class'][0]['type_id'] == 'a'
    assert client.category('a', 2)['pagecount'] == 4
    assert client.search('a+b', 1)['list'] == []
    assert client.detail('a+b') == [('A', [('1', '/film.mp4')])]
    base = path.rstrip('/')
    assert requests == [(base + '/types', {}), (base, {'type': ['a'], 'limit': ['18'], 'page': ['2']}),
                        (base, {'wd': ['a+b'], 'page': ['1']}), (base + '/detail', {'vod_id': ['a+b']})]


def test_host_checks_exact_app_id_episode_and_origin():
    source = _preview().source('')
    site = source.metadata['sites'][0]
    choice = selection(site, '7', 'A', '/media.mp4')

    def reply(ident=7, url='/media.mp4'):
        return _json({'data': {'vod_id': ident, 'vod_play_from': 'A', 'vod_play_url': 'One$' + url}})

    assert resolve_selected(source, choice, fetch=lambda _: reply()) == (ORIGIN + '/media.mp4', {}, 'One')
    for raw in (reply(8), reply(url='/other.mp4')):
        with pytest.raises(LibraryError, match='T4_CHANGED'):
            resolve_selected(source, choice, fetch=lambda _: raw)
    other = 'https://elsewhere.example.invalid/movie.mp4'
    with pytest.raises(LibraryError, match='T4_MEDIA_ORIGIN'):
        resolve_selected(source, selection(site, '7', 'A', other), fetch=lambda _: reply(url=other))


@pytest.mark.parametrize('ext', [
    'file:///api.php/app', 'http://127.0.0.1/api.php/app', 'https://a:b@app.example.invalid/api.php/app',
    BASE + '?token=example', BASE + '#fragment', BASE + 'rule.js', BASE + 'nav', ORIGIN + '/app/',
    ORIGIN + '/xgapp.php/v4/', ORIGIN + '/other.vod', './script.py', None,
])
def test_unsupported_app_bases_are_not_importable(ext):
    assert not tvbox_app.supports(ext)
    assert not _preview(ext=ext).sites


@pytest.mark.parametrize('raw', [
    b'{"data":[],"data":[]}', b'<html/>', b'{"code":403,"data":[]}', b'{"data":[null]}',
    _json({'data': [{'type_id': 1, 'type_name': 'One'}] * (t4.MAX_ROWS + 1)}),
])
def test_app_rejects_invalid_responses(raw):
    with pytest.raises(LibraryError):
        t4.Client(_preview().sites[0], lambda _: raw).home()


@pytest.mark.parametrize('provider', [
    {'name': 'A', 'url': '/a.mp4', 'parse_api': 'https://parser.example.invalid/'},
    {'name': 'A', 'url': '/a.mp4', 'player_info': {'parse': 1}},
    {'name': 'A', 'url': '/a.mp4', 'proxy': 'external'},
    {'name': 'A$$$B', 'url': '/a.mp4'}, {'name': 'A', 'url': '/a.mp4$$$/b.mp4'},
])
def test_app_rejects_external_parsers_and_ambiguous_lines(provider):
    calls = []
    raw = _json({'data': {'vod_id': 7, 'vod_url_with_player': [provider]}})
    with pytest.raises(LibraryError, match='T4_PLAY_UNSUPPORTED|T4_LINES'):
        t4.Client(_preview().sites[0], lambda u: calls.append(u) or raw).detail('7')
    assert calls == [BASE + 'video_detail?id=7']


@pytest.mark.parametrize('episode', ['opaque', 'file:///a.mp4', 'https://example.invalid/play?url=a.mp4'])
def test_app_never_fetches_parser_urls(episode):
    with pytest.raises(LibraryError):
        t4.Client(_preview().sites[0], lambda _: pytest.fail('unexpected request')).play('A', episode)
