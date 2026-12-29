"""Exercise automatic next-episode discovery without contacting Jackett or peers."""
import base64
from types import SimpleNamespace
from urllib.parse import quote
from xml.sax.saxutils import escape

import pytest

from bobbi_core.jackett_protocol import JackettProtocol, SearchResult, parse_candidates
from bobbi_core.next_discovery import discover
from bobbi_core.torrent_selection import select_exact_file
from test_rolling_preparation import CATALOG, anchored_job, queue, source


HASH = 'b' * 40
OTHER = 'c' * 40
MAGNET = 'magnet:?xt=urn:btih:' + HASH
DOWNLOAD = 'https://nyaa.si/download/123.torrent'


def item(link=MAGNET, extra='', station='nyaasi', guid='https://nyaa.si/view/123'):
    return (f'<item><title>Series S01E03 [Group]</title><jackettindexer id="{station}">Series</jackettindexer>'
            f'<link>{escape(link)}</link><guid>{escape(guid)}</guid>{extra}</item>')


def rss(rows):
    return f'<rss xmlns:torznab="urn:torznab"><channel>{rows}</channel></rss>'.encode()


def replay(queue, inventory, rows):
    discovery, job, _ = anchored_job(queue)
    searcher = JackettProtocol('http://127.0.0.1:9117', 'fixture')
    queries, probes = [], []

    def request(path, *_):
        if 't=indexers' in path:
            return f'<indexers>{inventory}</indexers>'.encode()
        queries.append(path.split('/indexers/')[1].split('/')[0])
        return rss(rows)

    def metadata(info_hash, **_):
        probes.append(info_hash)
        return source((3,), current=3, source_hash=info_hash)[1]

    searcher._request = request
    result = discover(job, CATALOG, searcher, metadata, select_exact_file, mappings={})
    assert 'magnet:' not in str(result) and 'fixture' not in str(result) and 'private-key' not in str(result)
    if result['state'] == 'SOURCE_PROVED_NOT_CLOUD_READY':
        accepted = discovery.accept(job['id'], job['nonce'], result['request'], result['selection'])
        assert accepted['state'] == 'queued'
    return queries, probes, queue.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0]


@pytest.mark.parametrize('station,tracker', [
    ('knaben', 'udp://tracker.opentrackr.org:1337/announce'),
    ('dmhy', 'https://t-115.rhcloud.com/only_for_ylbud'),
    ('nyaasi', 'http://nyaa.tracker.wf:7777/announce'),
    ('bangumi-moe', 'udp://tr.bangumi.moe:6969/announce'),
    ('mikan', 'wss://open.example.org/announce'),
])
def test_public_magnet_with_details_guid_survives(queue, station, tracker):
    inventory = f'<indexer configured="true" id="{station}"><type>public</type></indexer>'
    link = MAGNET + '&dn=Series+S01E03&tr=' + quote(tracker, safe='')
    rows = item(link, f'<enclosure url="{escape(link)}" length="1000"/>', station)
    assert replay(queue, inventory, rows) == ([station], [HASH], 2)


@pytest.mark.parametrize('field', ['guid', 'enclosure', 'magneturl'])
def test_existing_public_magnet_carriers_preserve_the_advertised_hash(field):
    encoded = base64.b32encode(bytes.fromhex(HASH)).decode()
    link = 'magnet:?xt=urn%3Abtih%3A' + encoded
    carrier = {'guid': f'<guid>{link}</guid>', 'enclosure': f'<enclosure url="{link}"/>',
               'magneturl': f'<torznab:attr name="magneturl" value="{link}"/>'}[field]
    row = (f'<item><title>Series S01E03</title>{carrier}'
           f'<torznab:attr name="infohash" value="{HASH.upper()}"/></item>')
    candidate, = parse_candidates(rss(row), 'nyaasi')
    assert (candidate.info_hash, candidate.link) == (HASH, link)


@pytest.mark.parametrize('inventory', [
    '<indexer configured="true" id="unknown"/>',
    '<indexer configured="true" id="nyaasi"><type>private</type></indexer>',
    '<indexer configured="true" id="nyaasi" type="semi-private"/>',
    '<indexer configured="true" id="nyaasi" private="true"/>',
], ids=['unknown', 'private', 'semi-private', 'private-flag'])
def test_restricted_inventory_is_never_queried(queue, inventory):
    assert replay(queue, inventory, item()) == ([], [], 1)


@pytest.mark.parametrize('rows', [
    item(extra='<torznab:attr name="private" value="1"/>'),
    item(extra='<isPublic>false</isPublic>'),
    item(extra='<privacy>private</privacy>'),
    item(station='another'),
    item(MAGNET + '&tr=https://tracker.example.org/announce?passkey=private-key'),
    item(MAGNET + '&tr=http://127.0.0.1/announce'),
    item(MAGNET + '&xs=https://private.example.org/other'),
    item(extra=f'<torznab:attr name="magneturl" value="{MAGNET}&amp;tr=https://x.example.org/private-key/announce"/>'),
    item(DOWNLOAD, f'<torznab:attr name="infohash" value="{HASH}"/>'),
    item(DOWNLOAD, guid=MAGNET),
    item(extra=f'<enclosure url="{DOWNLOAD}"/>'),
    item('', f'<torznab:attr name="infohash" value="{HASH}"/>', guid=''),
    item(extra=f'<torznab:attr name="infohash" value="{OTHER}"/>'),
], ids=['private', 'not-public', 'privacy', 'wrong-station', 'passkey', 'lan', 'secondary-url',
        'mixed-trackers', 'url-hash', 'url-guid', 'url-enclosure', 'hash-only', 'conflicting-hash'])
def test_private_or_unverified_item_never_reaches_metadata_or_queue(queue, rows):
    assert replay(queue, '<indexer configured="true" id="nyaasi"/>', rows) == (['nyaasi'], [], 1)


def test_private_sibling_cannot_displace_an_independent_public_result(queue):
    inventory = ('<indexer configured="true" id="dmhy"><type>private</type></indexer>'
                 '<indexer configured="true" id="nyaasi"/>')
    rows = item(MAGNET.replace(HASH, OTHER), extra='<private>true</private>') + item()
    assert replay(queue, inventory, rows) == (['nyaasi'], [HASH], 2)


@pytest.mark.parametrize('fields', [
    {}, dict(indexer='nyaasi', link=DOWNLOAD), dict(indexer='unknown', link=MAGNET),
    dict(indexer='nyaasi', link=MAGNET.replace(HASH, OTHER)),
])
def test_probe_rechecks_origin_and_magnet_before_metadata(queue, fields):
    _, job, _ = anchored_job(queue)
    row = SimpleNamespace(key='candidate', info_hash=HASH, title='Series S01E03 [Group]', **fields)
    searcher = SimpleNamespace(search_tv=lambda *a, **kw: SearchResult((row,), (), (), True))
    result = discover(job, CATALOG, searcher, lambda *a, **kw: pytest.fail('unexpected metadata probe'),
                      select_exact_file, mappings={})
    assert result['state'] == 'UNAVAILABLE' and not result['evidence']['probes']
