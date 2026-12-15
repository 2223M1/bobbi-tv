"""Offline MacCMS Provide contracts. No service, network, or Kodi process required."""
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from bobbi_core import t4, tvbox_cms
from bobbi_core.library_contract import LibraryError, MAX_CATALOG_BYTES, Source
from bobbi_platform.t4_http import resolve_selected, selection


API = 'https://vod.example.invalid/api/vod/?sig=a%2fb+z%2B'
SITE = dict(key='cms', name='CMS', protocol='cms1', api=API, extend='', searchable=True)
XML = '''<?xml version="1.0" encoding="utf-8"?>
<rss version="5.1">
 <list page="2" pagecount="3" pagesize="10" recordcount="23">
  <video><id>7</id><tid>2</tid><name><![CDATA[海 & 风]]></name>
   <type>电影</type><pic>../cover.jpg</pic><year>2024</year>
   <note>已完结</note><des><![CDATA[雨天。]]></des>
   <dl>
    <dd flag="高清"><![CDATA[上$/a.mp4?key=z%2Fb&quality=1#下$ep2.m3u8]]></dd>
    <dd flag="备用">//cdn.example.invalid/v.mkv</dd>
   </dl>
  </video>
 </list>
 <class><ty id="2">电影</ty></class>
</rss>'''.encode()
JSON = json.dumps({
    'code': 1, 'page': 2, 'pagecount': 3, 'limit': '10', 'total': 23,
    'class': [{'type_id': 2, 'type_name': '电影'}],
    'list': [{'vod_id': 7, 'vod_name': '海 & 风', 'type_name': '电影', 'vod_pic': '../cover.jpg',
              'vod_year': '2024', 'vod_remarks': '已完结', 'vod_content': '雨天。',
              'vod_play_from': '高清,备用',
              'vod_play_url': '上$/a.mp4?key=z%2Fb&quality=1#下$ep2.m3u8$$$//cdn.example.invalid/v.mkv'}],
}).encode()


@pytest.mark.parametrize('protocol,raw,detail', [('cms0', XML, 'videolist'), ('cms1', JSON, 'detail')],
                         ids=['xml', 'json'])
def test_cms_client_requests_navigation_and_direct_playback(protocol, raw, detail):
    calls = []

    def fetch(url):
        assert url.startswith(API + '&')
        calls.append(parse_qs(urlsplit(url).query))
        return raw

    config = dict(key='cms', name='CMS', type=int(protocol[-1]), api=API + '&ac=list',
                  headers={'User-Agent': 'CMS-API-only'}, ext='https://other.invalid/ignored.json')
    source = t4.preview(json.dumps(config).encode()).source('')
    t4.validate_saved(source)
    site, = source.metadata['sites']
    assert site['protocol'] == protocol
    client = t4.Client(site, fetch)
    home = client.home()
    category = home['class'][0]
    assert category['type_name'] == '电影'
    assert home['list'][0]['vod_pic'] == 'https://vod.example.invalid/api/cover.jpg'
    assert client.category(t4.identifier(category['type_id']), 2)['pagecount'] == 3
    assert client.search('海 & 风', 2)['total'] == 23
    record = client.detail_record('7')
    assert (record['title'], record['year'], record['plot'], record['remarks']) == ('海 & 风', '2024', '雨天。', '已完结')
    assert record['poster'] == home['list'][0]['vod_pic']
    (line, episodes), (other, mirror) = record['lines']
    assert (line, other, [name for name, _ in episodes]) == ('高清', '备用', ['上', '下'])
    assert client.play(line, episodes[0][1]) == ('https://vod.example.invalid/a.mp4?key=z%2Fb&quality=1', {})
    assert client.play(line, episodes[1][1]) == ('https://vod.example.invalid/api/vod/ep2.m3u8', {})
    assert client.play(other, mirror[0][1]) == ('https://cdn.example.invalid/v.mkv', {})
    assert len(calls) == 4
    assert [q['ac'] for q in calls] == [['list'], [detail], ['list' if protocol == 'cms0' else 'detail'], [detail]]
    assert calls[1]['t'] == ['2'] and calls[1]['pg'] == ['2']
    assert calls[2]['wd'] == ['海 & 风'] and calls[2]['pg'] == ['2']
    assert calls[3]['ids'] == ['7']
    assert all(q.get('at') == (['xml'] if protocol == 'cms0' else None) for q in calls)
    assert all(not {'quick', 'filter', 'ext', 'extend', 'play'} & q.keys() for q in calls)


@pytest.mark.parametrize('suffix', ['/at/xml/', '?at=xml&sig=a%2Fb'])
@pytest.mark.parametrize('spider', [False, True])
def test_explicit_xml_format_and_zero_parser_flags(suffix, spider):
    api = 'https://vod.example.invalid/api.php/provide/vod' + suffix
    row = dict(key='cms', type=0, api=api, parse='0', jx='0')
    if spider:
        row.update(type=3, api='csp_MacCMS', ext=api)
    raw = json.dumps({'sites': [row]}).encode()
    site, = t4.preview(raw).sites
    assert site['protocol'] == 'cms0'
    calls = []
    client = t4.Client(site, lambda url: calls.append(url) or XML)
    assert client.home()['class'] == [{'type_id': '2', 'type_name': '电影'}]
    assert calls == [api + ('&' if '?' in api else '?') + 'ac=list']


@pytest.mark.parametrize('kind', [0, 1, 3])
def test_cms_import_rejects_parser_prefix(kind):
    api = 'https://vod.example.invalid/api.php/provide/vod/'
    row = dict(key='cms', type=kind, api=api, playUrl='https://parser.invalid/?url=')
    if kind == 3:
        row.update(api='csp_MacCMS', ext=api)
    raw = json.dumps({'sites': [row]}).encode()
    assert not t4.preview(raw).sites
    assert not t4.diagnose_config(raw)['can_save']


def test_host_rechecks_cms_episode_and_origin_without_resolver_request():
    source = Source('a' * 32, 'CMS', 't4', metadata={'sites': [SITE]})
    choice = selection(SITE, '7', '高清', 'ep2.m3u8')
    calls = []
    assert resolve_selected(source, choice, fetch=lambda u: calls.append(u) or JSON) == (
        'https://vod.example.invalid/api/vod/ep2.m3u8', {}, '下')
    assert len(calls) == 1 and 'ids=7' in calls[0]
    with pytest.raises(LibraryError, match='T4_CHANGED'):
        resolve_selected(source, choice, fetch=lambda u: JSON.replace(b'ep2.', b'ep3.'))
    cdn_choice = selection(SITE, '7', '备用', '//cdn.example.invalid/v.mkv')
    with pytest.raises(LibraryError, match='T4_MEDIA_ORIGIN'):
        resolve_selected(source, cdn_choice, fetch=lambda u: JSON)


def test_bare_signed_media_keeps_dollars_and_invalid_art_is_optional():
    row = dict(vod_id=7, vod_pic='plugin://invalid/poster', vod_play_url='clip.mp4?sig=a$b%2Fc')
    client = t4.Client(SITE, lambda _: json.dumps({'list': [row]}).encode())
    record = client.detail_record('7')
    assert record['poster'] == ''
    (line, episodes), = record['lines']
    assert episodes == [('1', 'clip.mp4?sig=a$b%2Fc')]
    assert client.play(line, episodes[0][1]) == ('https://vod.example.invalid/api/vod/clip.mp4?sig=a$b%2Fc', {})


def test_rejects_excessive_playlists_before_splitting_into_unbounded_entries():
    for urls in ('$$$'.join(['a.mp4'] * (t4.MAX_SITES + 1)), '#'.join(['a.mp4'] * 2001)):
        with pytest.raises(LibraryError, match='T4_LINES'):
            tvbox_cms.normalize_lines(dict(vod_play_url=urls))


@pytest.mark.parametrize('raw', [
    b'<!DOCTYPE rss SYSTEM "https://other.example.invalid/external"><rss><list/></rss>',
    b'<!DOCTYPE rss [<!ENTITY a "text">]><rss><list>&a;</list></rss>',
    b'<rss xmlns:xi="http://www.w3.org/2001/XInclude"><list><xi:include href="file:///bad"/></list></rss>',
    '<rss><list/></rss>'.encode('utf-16'), b'<rss>\xff</rss>', b'<html/>', b'<rss/>',
    b'<rss><list/><list/></rss>', b'<rss><list><video><id>1</id><id>2</id></video></list></rss>',
    b'<rss><list><video><dl><dd parse="1">clip.mp4</dd></dl></video></list></rss>',
    b'<rss><list>' + b'<video/>' * (t4.MAX_ROWS + 1) + b'</list></rss>',
    b'<rss><list>' + b'<a>' * 33 + b'</a>' * 33 + b'</list></rss>',
    b' ' * (MAX_CATALOG_BYTES + 1),
], ids=['external', 'entity', 'include', 'utf16', 'utf8', 'html', 'empty', 'lists', 'identity',
        'parser', 'rows', 'depth', 'size'])
def test_xml_refuses_dtd_ambiguous_or_unbounded_documents(raw):
    with pytest.raises(LibraryError):
        tvbox_cms.call(dict(SITE, protocol='cms0'), lambda _: raw, {'filter': 'true'})


@pytest.mark.parametrize('raw', [
    b'{"list":[],"list":[]}', b'{"list":[null]}', b'{"code":0,"list":[]}', b'{"list":{}}',
    b'{"list":[],"jx":1}', b'{"list":[{"vod_id":"7","playUrl":"https://parser.invalid/"}]}',
])
def test_json_refuses_ambiguous_or_parser_documents(raw):
    with pytest.raises(LibraryError):
        tvbox_cms.call(SITE, lambda _: raw, {'ids': '7'})


@pytest.mark.parametrize('url', [
    'opaque', 'watch.html', 'https://parser.example.invalid/?url=video.mp4', 'plugin://addon/v.mp4',
    'http://127.0.0.1/v.mp4', 'https://user:pw@a.invalid/v.mp4', '/v.mp4|Cookie=bad',
    'https:/bad.mp4', '//[bad/a.mp4', '../v.strm', '/playlist.m3u', '/v.mpd',
])
def test_play_never_fetches_parser_or_opaque_episode(url):
    with pytest.raises(LibraryError):
        tvbox_cms.call(SITE, pytest.fail, {'play': url})


def test_site_parser_cannot_override_direct_playback():
    with pytest.raises(LibraryError, match='T4_PLAY_UNSUPPORTED'):
        tvbox_cms.call(dict(SITE, playerUrl='https://parser.invalid/'), pytest.fail, {'play': '/v.mp4'})
