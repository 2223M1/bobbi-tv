"""Private media enters only the captured local index. No metadata transport."""
import json
from types import SimpleNamespace
from urllib.parse import unquote
from uuid import uuid4

import pytest

from bobbi_core.catalog_match import NFO_BYTES, automatic, parse_nfo
from bobbi_core.disc_media import disc_entry
from bobbi_platform.playback import check_media, UnsupportedPlayback
from bobbi_platform import catalog_ui
from bobbi_core.catalog_query import opaque
from test_catalog_segments import segment_command
from test_catalog_service import service, wait
from test_local_catalog_source import files, local, prepare, scan
from test_media_library_index import command
from test_network_catalog_source import dispatch, files as remote_files, network, scan as remote_scan


def local_action(local, action, **args):
    owner, source, _, _ = local
    return owner.dispatch('catalog_local_' + action, dict(source_id=source.id, **args))


@pytest.mark.parametrize('raw', [
    b'<movie><title>no end</title>', b'<movie><title>//host/path</title></movie>',
    b'<!DOCTYPE movie [<!ENTITY x "text">]><movie><title>&x;</title></movie>',
    b'<movie><tmdbid>12</tmdbid><uniqueid type="tmdb">13</uniqueid></movie>',
    b'<movie><tmdbid>-1</tmdbid></movie>', b'<movie><year>0</year><title>name</title></movie>',
    b' ' * (NFO_BYTES + 1), b'\xff\xfe<\x00m\x00', b'<movie><title>name</title><year>1904</year></movie>' + b' ' * NFO_BYTES,
], ids=['broken', 'path', 'doctype', 'conflict', 'negative', 'year', 'oversize', 'encoding', 'oversize-valid'])
def test_optional_malformed_untrusted_or_oversized_nfo_is_ignored(raw):
    assert parse_nfo(raw) is None


def test_nfo_is_private_scan_evidence_and_never_overwrites_a_manual_correction(local):
    owner, source, media, _ = local
    nfo = media / 'Movie.nfo'
    nfo.write_text('<movie><title>试片</title><year>2020</year><uniqueid type="tmdb">32</uniqueid>'
                   '<art><poster>https://private.invalid/file?secret=1</poster></art></movie>', encoding='utf-8')
    assert scan(local)['state'] == 'completed'
    work, = local_action(local, 'query', query=dict(review_state='auto_matched'))['items']
    assert (work['display_title'], work['year'], work['metadata_key']) == ('试片', 2020, 'tmdb:movie:32')
    file, = local_action(local, 'query', query=dict(view='files', parent_entity_id=work['entity_id']))['items']
    record = local_action(local, 'item', file_id=file['entity_id'])
    assert record['state'] == 'auto_matched' and record['mapping'] is None and record['revision'] == 0
    assert record['automatic']['tmdb_id'] == 32 and record['reason'] == 'nfo'
    assert 'private.invalid' not in json.dumps(record)
    nfo.unlink()
    assert scan(local)['state'] == 'completed'
    assert not local_action(local, 'query', query=dict(review_state='auto_matched'))['items']
    nfo.write_bytes(b'<movie><title>Other</title><tmdbid>32</tmdbid></movie>')
    scan(local)
    change = command(record['file'], title='Correct title')
    change['mapping'].update(kind='movie', tmdb_id=15)
    assert local_action(local, 'preview', commands=[change])['items'][0]['status'] == 'ready'
    local_action(local, 'apply', request_id=uuid4().hex, commands=[change])
    nfo.write_bytes(b'<movie><title>Conflict</title><tmdbid>999</tmdbid></movie>')
    scan(local)
    corrected, = local_action(local, 'query', query=dict(review_state='confirmed'))['items']
    assert (corrected['display_title'], corrected['metadata_key']) == ('Correct title', 'tmdb:movie:15')
    assert 'automatic' not in local_action(local, 'item', file_id=file['entity_id'])
    local_action(local, 'apply', request_id=uuid4().hex, commands=[command(record['file'], 1, 'unbind')])
    scan(local)
    assert not local_action(local, 'query', query=dict(media_kind='movie'))['items']
    assert not owner.pans.calls and not owner.mounted.tickets


def test_show_id_only_from_series_and_episode_must_be_unambiguous(local):
    _, _, media, _ = local
    folder = media / '特别篇'
    episode = folder / 'Show.S00E01.nfo'
    episode.write_bytes(b'<episodedetails><uniqueid type="tmdb">72</uniqueid>'
                        b'<season>0</season><episode>1</episode></episodedetails>')
    scan(local)
    assert all(row['metadata_key'] is None for row in files(local))
    (folder / 'tvshow.nfo').write_bytes(b'<tvshow><title>Show</title><tmdbid>42</tmdbid></tvshow>')
    (folder / 'Show.S00E03-E04.mkv').write_bytes(b'two episodes')
    scan(local)
    matched, = [row for row in files(local) if row['review_state'] == 'auto_matched']
    assert (matched['metadata_key'], matched['season'], matched['episode']) == ('tmdb:tv:42', 0, 1)
    episode.write_bytes(b'<episodedetails><season>2</season><episode>1</episode></episodedetails>')
    scan(local)
    assert not [row for row in files(local) if row['review_state'] == 'auto_matched']


@pytest.mark.parametrize('marker', [
    'E04', 'E04v2', 'EP04-E05', 'E03-04', 'E03E04', 'E03v2+04', '[03-04]', ' - 03-04',
    'S02E03.E03-04', 'S02E03.EP04', 'S02E03 [04]', 'Season.1.E03', 'S02E03.S01',
    'Saison.1.E03', 'S00.EP03', '第04集', 'S02E03[第04话]', '第03至04集', 'E03至04',
])
def test_single_episode_nfo_cannot_override_a_conflicting_or_combined_file(marker):
    description = parse_nfo(b'<episodedetails><showtmdbid>42</showtmdbid>'
                            b'<season>2</season><episode>3</episode></episodedetails>')
    result = automatic(dict(name=f'Show.{marker}.mkv'), [dict(origin='nfo', description=description)], None)
    assert result == dict(state='ambiguous', reason='IDENTITY_CONFLICT')


@pytest.mark.parametrize('field', ['<season>0</season>', '<episode>4</episode>'])
def test_partial_episode_sidecar_can_veto_but_never_complete_an_identity(field):
    description = parse_nfo(f'<episodedetails><showtmdbid>42</showtmdbid>{field}</episodedetails>'.encode())
    hints = [dict(origin='nfo', description=description)]
    for marker in ('S02E03', 'E03'):
        assert automatic(dict(name=f'Show.{marker}.mkv'), hints, None)['state'] == 'ambiguous'


def test_combined_episode_does_not_join_single_versions_or_override_a_manual_edit(local):
    from bobbi_platform.catalog_picker import project
    owner, source, media, _ = local
    for marker in ('S02E03.1920x1080.DDP5.1.x264', 'E03', 'E04-E05'):
        (media / f'Show.{marker}.mkv').write_bytes(b'video')
        (media / f'Show.{marker}.nfo').write_bytes(
            b'<episodedetails><showtmdbid>42</showtmdbid><showtitle>Show</showtitle>'
            b'<season>2</season><episode>3</episode></episodedetails>')
    assert scan(local)['state'] == 'completed'
    expected = local_action(local, 'scope')
    target = dict(key='tmdb:tv:42', season=2, episode=3)
    page = project(owner.index, expected, target, {source.id: source.name})
    assert sorted(row['name'] for row in page['items']) == ['Show.E03.mkv', 'Show.S02E03.1920x1080.DDP5.1.x264.mkv']
    combined, = [row for row in files(local) if row['file_name'] == 'Show.E04-E05.mkv']
    assert combined['review_state'] == 'ambiguous' and combined['metadata_key'] is None
    change = command(dict(id=combined['entity_id']), title='Chosen episode')
    change['mapping'].update(kind='tv', tmdb_id=42, season=2, episode=4)
    local_action(local, 'apply', commands=[change], request_id=uuid4().hex)
    assert scan(local)['state'] == 'completed'
    row, = project(owner.index, expected, dict(target, episode=4), {source.id: source.name})['items']
    assert row['file'] == combined['entity_id'] and row['reviewed']
    assert not owner.pans.calls and not owner.mounted.tickets


@pytest.mark.parametrize('folder,marker,format_name', [
    ('BDMV', 'index.bdmv', 'BDMV'), ('VIDEO_TS', 'VIDEO_TS.IFO', 'DVD')])
def test_real_local_disc_is_one_rechecked_entry_with_separate_iso(local, folder, marker, format_name):
    owner, source, media, _ = local
    root = media / '原盘 2024'
    structure = root / folder
    (structure / 'STREAM').mkdir(parents=True)
    index = structure / marker
    index.write_bytes(b'index')
    (structure / 'STREAM' / '00001.m2ts').write_bytes(b'clip')
    (structure / 'VTS_01_1.VOB').write_bytes(b'clip')
    (root / 'movie.nfo').write_bytes(b'<movie><title>Film</title><tmdbid>4</tmdbid></movie>')
    (media / 'Film.2024.{tmdb-4}.iso').write_bytes(b'iso')
    assert scan(local)['state'] == 'completed'
    rows = files(local)
    assert len(rows) == 4
    assert {row.get('disc') for row in rows} == {None, format_name, 'ISO'}
    row, = [row for row in rows if row.get('disc') == format_name]
    assert row['disc_title'] == '原盘 2024' and row['metadata_key'] == 'tmdb:movie:4'
    work, = local_action(local, 'query', query=dict(media_kind='movie'))['items']
    assert work['variant_count'] == 2
    selected = owner.dispatch('catalog_local_claim', dict(ticket=prepare(local, row['entity_id'])))
    assert selected['relative'] == '原盘 2024/' + folder + '/' + marker
    assert selected['object_id'] == row['entity_id'] and not selected['resume_supported']
    pending = prepare(local, row['entity_id'])
    index.write_bytes(b'changed')
    with pytest.raises(ValueError, match='FILE_CHANGED'):
        owner.dispatch('catalog_local_claim', dict(ticket=pending))


def test_bluray_protocol_only_generated_from_local_paths_and_no_external_nested_schemes():
    ref = '/var/media/片 名/BDMV/index.bdmv'
    assert disc_entry(ref) == 'BDMV'
    result = check_media(dict(url=ref))
    assert result.startswith('bluray://') and unquote(result).endswith('/片 名//BDMV/index.bdmv')
    with pytest.raises(UnsupportedPlayback):
        check_media(dict(url='bluray://smb%3A%2F%2Fserver/menu'))
    for path in ('smb://user:pass@host/BDMV/index.bdmv', '/var/media/DVD/VIDEO_TS/VIDEO_TS.IFO',
                 '/var/media/Film.iso', '/var/media/other/index.bdmv'):
        assert check_media(dict(url=path)) == path


def test_network_disc_folds_the_existing_directory_without_new_probes_or_credentials(network):
    owner, source, wire, _ = network
    wire.tree[''].append(('BDMV', True, None, None))
    wire.tree['BDMV'] = [('index.bdmv', False, 512, '2026-01-02 03:04:05'), ('STREAM', True, None, None)]
    assert remote_scan(network)['state'] == 'completed'
    assert len(wire.calls) == 3
    disc, = [row for row in remote_files(network) if row.get('disc')]
    assert 'private-user' not in repr(disc) and disc['disc'] == 'BDMV'
    ticket = dispatch(network, 'prepare', object_id=disc['entity_id'], intent='play', request_id=uuid4().hex)
    assert owner.dispatch('catalog_network_claim', ticket)['relative'] == 'BDMV/index.bdmv'


def test_cloud_scan_uses_only_public_ids_and_unique_cached_aliases_never_private_queries(tmp_path):
    names = ['Film.2020.1080p.mkv', 'Film.2021.1080p.mkv', 'Film.2022.1080p.mkv',
             'Series.{tmdb-44}.S02E03.mkv', 'Unknown.{tmdb-5}.{tmdb-6}.mkv', 'private.mkv']
    owner, source, account = service(tmp_path, lambda *_: dict(items=[dict(directory=False,
        file_id=str(i), name=name, size=111) for i, name in enumerate(names)], has_more=False))
    lookups = []
    def cache(identities):
        lookups.append(identities)
        return {'tmdb:movie:%d' % i: dict(kind='movie', aliases=['Film'], year=year, tmdb_id=i, poster_path='/safe.jpg')
                for i, year in enumerate((2020, 2021, 2021), start=1)}
    owner.catalog_titles = cache
    try:
        owner.start_scan(account, source)
        assert wait(owner)['state'] == 'completed'
        rows = owner.dispatch('catalog_query', dict(expected=account, query=dict(view='files')))['items']
        by_name = {row['file_name']: row for row in rows}
        assert [by_name[name]['metadata_key'] for name in names] == [
            'tmdb:movie:1', None, None, 'tmdb:tv:44', None, None]
        assert by_name[names[4]]['review_state'] == 'ambiguous'
        result = owner.dispatch('catalog_describe', dict(expected=account, file_ids=[by_name[names[0]]['entity_id']]))
        assert result['items'][0]['poster_path'] == '/safe.jpg'
        assert lookups == [None, ['tmdb:movie:1']]
        assert owner.pans.calls == [('root', 1, None)]
        assert not owner.index.manual_records(account)['items']
        owner.catalog_titles = lambda _: {}
        owner.start_scan(account, source)
        assert wait(owner)['state'] == 'completed'
        row, = owner.dispatch('catalog_query', dict(expected=account,
            query=dict(text='Film.2020')))['items']
        assert row['metadata_key'] == 'tmdb:movie:1'
        owner.catalog_titles = lambda _: {**cache(None), 'tmdb:movie:4': dict(
            kind='movie', aliases=['Film'], year=2020, tmdb_id=4)}
        owner.start_scan(account, source)
        assert wait(owner)['state'] == 'completed'
        row, = owner.dispatch('catalog_query', dict(expected=account,
            query=dict(text='Film.2020')))['items']
        assert row['metadata_key'] is None and row['review_state'] == 'ambiguous'
    finally:
        owner.close()


@pytest.mark.parametrize('changed', ['claim', 'file'])
def test_confirm_match_compares_the_original_candidate_and_file_inside_apply(local, changed):
    _, _, media, _ = local
    nfo = media / 'Movie.nfo'
    nfo.write_bytes(b'<movie><title>Film</title><tmdbid>12</tmdbid></movie>')
    scan(local)
    record, = local_action(local, 'items', state='auto_matched')['items']
    action = dict(file_id=record['file']['id'], expected_revision=0, action='confirm_match',
                  mapping=dict(candidate_key=opaque(record['file']['observation_key'], record['automatic'])))
    preview, = local_action(local, 'preview', commands=[action])['items']
    assert preview['before_state'] == 'auto_matched' and preview['after_state'] == 'confirmed'
    if changed == 'claim':
        nfo.write_bytes(b'<movie><title>Other</title><tmdbid>19</tmdbid></movie>')
    else:
        (media / 'Movie.mkv').write_bytes(b'another file')
    scan(local)
    reply, = local_action(local, 'apply', request_id=uuid4().hex, commands=[action])['items']
    assert reply['status'] == 'failed'
    current = local_action(local, 'item', file_id=action['file_id'])
    assert current['state'] == 'auto_matched' and current['mapping'] is None and current['revision'] == 0


def test_tv_offline_approval_and_undo_use_the_same_current_candidate_and_receipts(local):
    owner, source, media, _ = local
    (media / 'Movie.nfo').write_bytes(b'<movie><title>Film</title><tmdbid>12</tmdbid></movie>')
    scan(local)
    current, = local_action(local, 'items', state='auto_matched')['items']
    expected = local_action(local, 'scope')
    binding = SimpleNamespace(require_current=lambda: None, root=lambda: owner.root)
    def invoke(action, **args):
        assert action in ('catalog_apply', 'catalog_preview')
        return local_action(local, action[8:], **args)
    previews = []
    dialog = SimpleNamespace(select=lambda _, choices: len(choices) - 1, notification=lambda *a: previews.append(a),
                             textviewer=lambda title, message: previews.append(message))
    saved = catalog_ui.review_item(dialog, expected, current, context=(binding, invoke))
    assert saved['complete'] and previews == [('整理资料库','已保存 1 项')]
    file_id = current['file']['id']
    record = local_action(local, 'item', file_id=file_id)
    assert record['state'] == 'confirmed' and record['mapping'] == current['automatic']
    assert record['provenance'] == 'manual' and 'automatic' not in record
    undo = command(current['file'], 1, 'undo')
    preview, = local_action(local, 'preview', commands=[undo])['items']
    assert preview['after_state'] == 'auto_matched'
    assert local_action(local, 'apply', request_id=uuid4().hex, commands=[undo])['items'][0]['status'] == 'applied'
    restored = local_action(local, 'item', file_id=file_id)
    assert restored['state'] == 'auto_matched' and restored['mapping'] is None
    assert restored['automatic'] == current['automatic'] and restored['revision'] == 2
    assert not owner.index.manual_records(expected)['items']
    assert source.id == expected['source_id']


def test_adding_a_manual_segment_does_not_approve_or_remove_the_work(local):
    owner, _, media, _ = local
    (media / 'Movie.nfo').write_bytes(b'<movie><title>Film</title><tmdbid>12</tmdbid></movie>')
    scan(local)
    current, = local_action(local, 'items', state='auto_matched')['items']
    expected = local_action(local, 'scope')
    edit = segment_command(owner.index, current['file'], expected=expected)
    assert local_action(local, 'apply', request_id=uuid4().hex, commands=[edit])['items'][0]['status'] == 'applied'
    updated, = local_action(local, 'items', state='auto_matched')['items']
    assert updated['segments']['state'] == 'matched' and updated['mapping'] is None
    assert updated['automatic'] == current['automatic']
    exported, = owner.index.manual_records(expected)['items']
    assert exported['state'] == 'unmatched' and exported['segments'] and exported['mapping'] is None


def test_full_scan_groups_only_safe_episode_siblings_and_withdraws_stale_inference(local):
    owner, source, media, _ = local
    names = ['Story.2020.S01E01.{tmdb-tv-321}.mkv', 'Story.2020.S01E02.mkv',
             'Story.2021.S01E03.mkv', 'Story.2020.S02E03.mkv', 'Other.2020.S01E04.mkv',
             'Story.2020.S01E05E06.mkv']
    for name in names:
        (media / name).write_bytes(b'fixture')
    assert scan(local)['state']=='completed'
    rows = {row['display_title']:row for row in files(local)}
    assert rows[names[0]]['metadata_key']==rows[names[1]]['metadata_key']=='tmdb:tv:321'
    assert all(not rows[name]['metadata_key'] for name in names[2:])
    file_id = rows[names[1]]['entity_id']
    row = local_action(local,'item',file_id=file_id)
    assert row['revision']==0 and row['reason']=='folder_series' and row['automatic']['episode']==2
    assert not owner.index.manual_records(local_action(local,'scope'))['items']
    (media / 'Story.2020.S01E07.{tmdb-tv-999}.mkv').write_bytes(b'conflict')
    assert scan(local)['state']=='completed'
    row = local_action(local,'item',file_id=file_id)
    assert row['state']=='proposed' and not row['mapping'] and 'automatic' not in row
