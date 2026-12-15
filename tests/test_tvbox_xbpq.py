"""Literal, local HTML fixtures for the data-only XBPQ path."""
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from bobbi_core import t4, tvbox_xbpq
from bobbi_core.library_contract import LibraryError, MAX_CATALOG_BYTES
from bobbi_platform.t4_http import resolve_selected, selection_with_play_token, _opaque
from bobbi_platform.t4_tokens import T4TokenStore


ROOT = 'https://catalog.example.invalid'
RULE = {
    '主页url': ROOT, '分类': '电影$1#剧集$tv', '分类url': '/show/{cateId}/{catePg}.html',
    '数组': '<article&&</article>', '标题': 'title="&&"', '链接': 'href="&&"',
    '图片': 'data-src="&&"', '副标题': '<em>&&</em>',
    '搜索模式': '1', '搜索url': '/find?query={wd}&pg={catePg}', '搜索数组': '<li>&&</li>',
    '搜索标题': '<b>&&</b>', '简介': '<p>&&</p>', '影片年代': '<time>&&</time>',
    '线路数组': '<h2&&</h2>', '线路标题': '<span>&&</span>',
    '播放数组': '<ul class="episodes"&&</ul>', '播放列表': '<a&&/a>',
    '播放标题': '>&&<', '播放链接': 'href="&&"',
}
CARD = '''<article><a title="风 &amp; 海" href="/items/7.html"><img data-src="../cover.jpg"></a>
<em>全两集</em></article>'''.encode()
DETAIL = '''<p>风起时。</p><time>2026</time>
<h2><span>主线</span></h2><h2><span>备份</span></h2>
<ul class="episodes"><a href="../video/1.mp4">上</a><a href="2.m3u8?s=a%2Fb&amp;q=1">下</a></ul>
<ul class="episodes"><a href="/backup.mkv">全片</a></ul>'''.encode()


def _document(ext):
    row = dict(type=3, key='reader', name='示例', api='csp_XBPQ', ext=ext, jar='./unused.jar')
    return json.dumps({'sites': [row]}).encode()


def _client(fetch, rules=RULE):
    site, = t4.preview(_document(rules)).sites
    return t4.Client(site, fetch)


def test_missing_home_and_relative_template_offer_base_instead_of_requiring_runtime():
    doc = _document({k:v for k,v in RULE.items() if k != '主页url'})
    assert t4.diagnose_config(doc)['missing_base_count'] == 1
    assert t4.preview(doc, ROOT + '/config.json').sites == t4.preview(_document(RULE)).sites
    assert not t4.diagnose_config(_document({'分类url':'/broken'}))['missing_base_count']


@pytest.mark.parametrize('ext', [RULE, json.dumps(RULE)], ids=['inline', 'json-string'])
def test_literal_categories_search_multiline_direct_play_and_host_reresolution(tmp_path, ext):
    source = t4.preview(_document(ext)).source('')
    t4.validate_saved(source)
    site, = source.metadata['sites']
    assert site['protocol'] == 'xbpq' and site['api'] == ROOT and site['searchable']
    assert 'jar' not in site
    calls = []
    def fetch(url):
        calls.append(url)
        if url == ROOT + '/show/tv/2.html':
            return CARD
        if url == ROOT + '/items/7.html':
            return DETAIL
        assert urlsplit(url).path == '/find'
        assert parse_qs(urlsplit(url).query) == {'query': ['风 & 海+山'], 'pg': ['3']}
        return '<li><a href="/items/7.html"><b>风 &amp; 海</b></a></li>'.encode()

    client = t4.Client(site, fetch)
    assert client.home()['class'] == [{'type_id': '1', 'type_name': '电影'}, {'type_id': 'tv', 'type_name': '剧集'}]
    assert calls == []
    card, = client.category('tv', 2)['list']
    assert card['vod_name'] == '风 & 海' and card['vod_pic'] == ROOT + '/show/cover.jpg'
    assert card['vod_remarks'] == '全两集'
    assert client.search('风 & 海+山', 3)['list'][0]['vod_id'] == card['vod_id']
    record = client.detail_record(card['vod_id'])
    assert record['title'] == card['vod_name'] and record['year'] == '2026' and record['plot'] == '风起时。'
    (line, episodes), (backup, mirrors) = record['lines']
    assert (line, backup, [name for name, _ in episodes]) == ('主线', '备份', ['上', '下'])
    assert client.play(backup, mirrors[0][1]) == (ROOT + '/backup.mkv', {})
    assert client.play(line, episodes[1][1]) == (ROOT + '/items/2.m3u8?s=a%2Fb&q=1', {})
    assert len(calls) == 3
    scope = source.id, 'c' * 64, _opaque(site['key'])
    with T4TokenStore(tmp_path / 'tokens.db') as tokens:
        item = tokens.put_item(*scope, card['vod_id'])
        token = tokens.put_play(*scope, item, line, episodes[0][1], record['title'])
        choice = selection_with_play_token(site, token)
        assert ROOT not in repr(choice)
        assert resolve_selected(source, choice, generation=scope[1], token_store=tokens, fetch=fetch) == (
            ROOT + '/video/1.mp4', {}, '上')
        assert len(calls) == 4
        with pytest.raises(LibraryError, match='T4_CHANGED'):
            resolve_selected(source, choice, generation=scope[1], token_store=tokens,
                             fetch=lambda _: DETAIL.replace(b'1.mp4', b'changed.mp4'))


def test_direct_video_and_unpaged_category_without_search_or_detail_fetch():
    rules = {'分类': '样片&短片', '分类值': 'a&b', '分类url': ROOT + '/{cateId}',
             '数组': '<li>&&</li>', '标题': '>&&<', '链接': 'href="&&"', '直接播放': 1}
    calls = []
    client = _client(lambda u: calls.append(u) or b'<li><a href="/sample.mkv">Demo</a></li>', rules)
    card, = client.category('b', 1)['list']
    (name, episodes), = client.detail(card['vod_id'])
    assert client.play(name, episodes[0][1]) == (ROOT + '/sample.mkv', {})
    assert not client.site['searchable']
    with pytest.raises(LibraryError, match='T4_NO_SEARCH'):
        client.search('demo', 1)
    with pytest.raises(LibraryError):
        client.category('b', 2)
    assert calls == [ROOT + '/b']


def test_relative_config_literal_scope_and_next_page_need_matching_links():
    rules = dict(RULE, 主页url='../media/', 分类url='category/{cateId}/{catePg}.html',
                 数组二次截取='<section>&&</section>')
    base = ROOT + '/config/sub.json'
    source = t4.preview(_document(rules), base).source(base)
    t4.validate_saved(source)
    calls = []
    def fetch(url):
        calls.append(url)
        card = CARD.replace(b'../cover.jpg', b'//external.invalid/pixel.jpg')
        more = b"<a href='2.html'>Next</a>" if url.endswith('/1.html') else b''
        return b'<section>' + card + b'</section>' + more + b'<article>unrelated</article>'
    client = t4.Client(source.metadata['sites'][0], fetch)
    first, last = client.category('1', 1), client.category('1', 2)
    assert first['pagecount'] == last['pagecount'] == 2
    assert first['list'][0]['vod_pic'] == ''
    assert calls == [ROOT + '/media/category/1/1.html', ROOT + '/media/category/1/2.html']


@pytest.mark.parametrize('change', [
    {'分类': 'no-id'}, {'分类': 'A$1#B$1'}, {'分类url': '/{cateId}/{year}'},
    {'分类url': '/{cateId}/{catePg};;x'}, {'搜索url': '/search;post;wd={wd}'},
    {'主页url': 'http://127.0.0.1'}, {'搜索url': 'https://other.invalid/?q={wd}'},
    {'数组': '<a*&&</a>'}, {'标题': 'x&&y[替换:1>>2]'}, {'链接': 'js:run()'},
    {'链接': 'Base64(x&&y)'}, {'嗅探词': '.mp4'}, {'跳转播放链接': 'url="&&"'},
    {'播放列表': ''}, {'播放数组': ''}, {'播放链接': 'href="&&"+suffix'},
    {'请求头': 'Cookie: private'}, {'编码': 'GBK'}, {'正则': '(.*)'}, {'数组': 'x&&y&&z'},
])
def test_unimplemented_syntax_is_pending_or_uses_explicitly_registered_bridge(change):
    raw = _document(dict(RULE, **change))
    assert not t4.preview(raw).sites
    assert len(t4.diagnose_config(raw)['pending_spiders']) == 1
    site, = t4.preview(raw, bridge_url='https://bridge.invalid/api', bridge_keys=['reader']).sites
    assert site['protocol'] == 't3bridge' and site['extend'] == ''


def test_external_rules_are_never_loaded_and_saved_templates_cannot_change_origins():
    for ext in ('./rule.json', 'https://other.invalid/script.js', '{"分类":"A","分类":"B"}'):
        assert tvbox_xbpq.config(ext, ROOT) is None
    site = _client(pytest.fail).site
    with pytest.raises(LibraryError, match='INVALID_SOURCE'):
        tvbox_xbpq.validate('https://other.invalid', site['extend'])
    with pytest.raises(LibraryError, match='INVALID_SOURCE'):
        tvbox_xbpq.validate(ROOT, site['extend'].replace('/find', 'https://other.invalid/find'))


def test_dynamic_category_and_detail_links_cannot_fetch_another_origin():
    calls = []
    client = _client(lambda u: calls.append(u) or CARD.replace(b'/items/7.html', b'//other.invalid/film'))
    with pytest.raises(LibraryError):
        client.category('../admin', 1)
    with pytest.raises(LibraryError, match='T4_URL'):
        client.category('1', 1)
    with pytest.raises(LibraryError, match='T4_URL'):
        client.detail(json.dumps(['x', '//other.invalid/film']))
    assert calls == [ROOT + '/show/1/1.html']


@pytest.mark.parametrize('html', [b'<html>login</html>', b'\xff', b'x' * (MAX_CATALOG_BYTES + 1),
                                  CARD * (t4.MAX_ROWS + 1)], ids=['no-cards', 'encoding', 'size', 'count'])
def test_invalid_or_unbounded_listing_is_not_a_successful_catalog(html):
    with pytest.raises(LibraryError):
        _client(lambda _: html).category('1', 1)


@pytest.mark.parametrize('html', [
    DETAIL.replace(b'1.mp4', b'parser?url=1.mp4'), DETAIL.replace(b'1.mp4', b'watch.html'),
    DETAIL.replace(b'1.mp4', b'a.mp4|Cookie=private'), DETAIL.replace(b'<h2>', b'<p>', 1),
    DETAIL.replace(b'episodes', b'ignore'), b'<html>no match</html>',
], ids=['parser', 'page', 'header', 'line-count', 'no-groups', 'no-match'])
def test_non_media_or_ambiguous_episodes_never_trigger_a_second_fetch(html):
    requests = []
    client = _client(lambda url: requests.append(url) or html)
    with pytest.raises(LibraryError):
        client.detail(json.dumps(['Movie', ROOT + '/item']))
    assert requests == [ROOT + '/item']
