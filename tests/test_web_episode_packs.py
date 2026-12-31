"""Sanitized single and season video rows. No provider, account or media IO."""
from copy import deepcopy
import hashlib
from pathlib import PurePosixPath
from types import SimpleNamespace

import pytest

from bobbi_core.candidate_titles import matches
from bobbi_core.episode_scope import check_episode_scope, release_scope
from bobbi_core.episode_sequence import build_sequence
from bobbi_core.ledger import Ledger
from bobbi_core.metadata_cache import MetadataCache
from bobbi_core.next_source import project
from bobbi_core.pack_media_equivalence import compatible_next, web_successor
from bobbi_core.preparation import PreparationQueue
from bobbi_core.preparation_client import playback_intent
from bobbi_core.preparation_host import Session
from bobbi_core.release_identity import bound_family
from bobbi_core.source_intent import iter_pack_intents, verified_intents
from bobbi_core.torrent_selection import select_exact_file
from bobbi_core.video_context import video_identity
from episode_request_fixture import produced_request
from test_bobbi_torrent_adapter import BackendError, Clock, FakeOwner, HASH, RID, Resolver, Response, config
from test_episode_sequence import series
from test_series_release_identity import intent
from test_standard_product import product
from bobbi_torrent.offline_115 import prepared_media
from bobbi_torrent.resolver import manual_candidates, select_file


DETAILS, PAGES = series(250307, (15,))
DETAILS.update(name='The Pitt', original_name='The Pitt', first_air_date='2025-01-09')
DETAILS['seasons'][0]['air_date'] = '2025-01-09'
for episode in PAGES[1]['episodes']:
    episode['air_date'] = '2025-01-09'
SINGLE = 'The Pitt S01E01 7 00 A M 2160p MAX WEB-DL DDP5 1 Atmos DV HDR H 265-FLUX'
PACK = 'The.Pitt.2025.S01.2160p.10bit.ATVP.WEBRip.DDP5.1.HEVC.x265-Vyndros'
DIRECTORY = 'The Pitt (2025) Season 1 S01 (2160p MAX WEB-DL x265 HEVC 10bit DDP 5.1 Vyndros)'
SIX = 'The.Pitt.S01.Complete.1080p.10bit.WEBRip.6CH.x265.HEVC-PSA'
SIZES = {
    'clock': (2881380322, 2633191933, 2820008411, 2623872315, 2557313938,
              2600999908, 2421916335, 2520662197, 2717424422, 2759684512,
              2892850578, 2698392972, 2986951919, 2656353224, 2980568738),
    'six': (687243012, 621870617, 608216850, 620958709, 606575994,
            581786503, 570094308, 595111946, 615920167, 626889115,
            664762046, 655212037, 702582846, 613388385, 800659421),
}


def table(kind):
    if kind == 'single':
        return dict(hash=HASH, title=SINGLE, name='www.fixture.example    -    ' + SINGLE,
                    file_stats=[dict(id=1, path=SINGLE + '.mkv', length=8494612273)])
    title, folder = (PACK, DIRECTORY) if kind == 'clock' else (SIX.replace('.', ' '), SIX)
    rows = []
    for n, size in enumerate(SIZES[kind], 1):
        if kind == 'clock':
            period = 'A.M' if n < 6 else 'PM' if n == 8 else 'P.M'
            time = f'{(n + 5) % 12 + 1}.00.{period}'
            tail = time + '.2160p.10bit.MAX.WEB-DL.DDP5.1.HEVC-Vyndros'
        else:
            tail = '1080p.10bit.WEBRip.6CH.x265.HEVC-PSA'
        rows.append(dict(id=n, length=size, path=f'{folder}/The.Pitt.S01E{n:02}.{tail}.mkv'))
    return dict(hash=HASH, title=title, name=folder, file_stats=rows)


def source(info, number=1):
    selected = next(row for row in info['file_stats'] if row['id'] == number)
    body, catalog = intent(DETAILS, number, info['title'], selected)
    catalog.update(episode_sequence=build_sequence(DETAILS, PAGES), season_years={1: 2025})
    return body, info, 'b' * 64, '/115open/fixture', select_exact_file, catalog


@pytest.mark.parametrize('kind', ['single', 'clock', 'six'])
def test_each_web_episode_reaches_the_exact_file_and_keeps_its_own_version(kind):
    info = table(kind)
    assert matches(info['title'], ['The Pitt'], 'tv', 1)
    protocol = FakeOwner(Clock()).protocol
    info['file_stats'].reverse()
    for row in info['file_stats']:
        n = row['id']
        request = produced_request(RID, HASH, 1, n, info['title'], details=DETAILS)
        assert select_file(info, request, HASH, {}, protocol) == row
        assert manual_candidates(info, request, HASH, {}, protocol) == [row]
        (job, selected), = verified_intents(*source(info, n), include_next=False)
        assert selected['file'] == row
        family = bound_family(PurePosixPath(row['path']).name, 1, n)
        assert job['version_key'] == hashlib.sha256(family.encode()).hexdigest()
    targets = list(iter_pack_intents(*source(info), include_current=True))
    assert [s['file'] for _, s in targets] == info['file_stats'][::-1]
    assert len({job['version_key'] for job, _ in targets}) == (15 if kind == 'clock' else 1)


@pytest.mark.parametrize('kind', ['single', 'clock', 'six'])
@pytest.mark.parametrize('manual', [False, True])
def test_stock_selector_and_service_agree_before_local_buffer_or_115_handoff(tmp_path, kind, manual):
    info, clock = table(kind), Clock()
    target = info['file_stats'][0]
    body, _, account, destination, selector, catalog = source(info)
    request = produced_request(RID, HASH, 1, 1, info['title'], details=DETAILS)
    data = dict(request_id=RID, selection_policy='exact', is_torrent=True, info_hash=HASH,
                mode='tv', ids={'tmdb_id': DETAILS['id']}, tv_data=dict(season=1, episode=1),
                _account={'epoch': 1}, title=DETAILS['name'], source_title=info['title'])
    owner = FakeOwner(clock)
    owner.choose_file = lambda *_: pytest.fail('Only one proved file')
    backend = SimpleNamespace(config=config(), ready=lambda *_: None, add=lambda *_: None,
                              status=lambda *_: info)
    service = SimpleNamespace(
        lease=SimpleNamespace(check=lambda: None, valid=lambda: True, commit=lambda run: run()),
        metadata_cache=MetadataCache(tmp_path), selector=selector,
        config=dict(account=account, destination=destination, torrserver_endpoint='http://127.0.0.1:8090'),
        torrent_session=SimpleNamespace(
            get=lambda *a, **kw: Response(b'MatriX.147' if manual else b'MatriX.144.1'),
            post=lambda *a, **kw: Response(info)),
        catalog=SimpleNamespace(lookup=lambda _: catalog))
    calls, published = [], []
    def submit(method, value):
        calls.append((method, value))
        selected = Session._validate(service, value)
        assert selected[0][1]['file'] == target
        assert selected[0][0]['media_id'] == 'tmdb:tv:250307:s1:e1'
        published.append(qualified(*selected[0]))
        return dict(state='accepted', request_id=RID)

    if manual:
        owner.offline_data = data
        owner.active = lambda: dict(request_id=RID, selection_identity='bt:' + HASH,
                                    account=data['_account'], generation=1, state='selected')
        owner.cancelled = lambda: False
        owner.check_cancelled = lambda: None
        owner.prepared_session = SimpleNamespace(
            verified_entry=lambda *_a, **_kw: ({}, published[0], owner.active()) if published else None,
            account_current=lambda account: account == data['_account'], call=submit)
        with pytest.raises(BackendError, match='TORRENT_PREPARED_READY'):
            Resolver(backend, owner, SimpleNamespace(), clock).resolve(request)
        assert calls == [('prepare_selected', dict(body, purpose='manual'))]
        ready = prepared_media(owner, owner.ready_probe.ready)
        assert ready['_torrent'] == dict(info_hash=HASH, file=target)
        assert ready['prepared_version_key'] == published[0]['prepared_version_key']
    else:
        # Model completion of the opening without reading a multi-GB file.
        class Opening:
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def snapshot(self): return True, 0, 0, True
            def detail(self): return {}
        backend.selected_opening = lambda *_: Opening()
        backend.stream_url = lambda *_: 'http://127.0.0.1:8090/stream/fixture'
        result = Resolver(backend, owner, SimpleNamespace(), clock).resolve(request)
        assert result['file_evidence'] == 'AUTO_VERIFIED_FILE'
        assert owner.targets == [((HASH, target), {})]
        data.update(file_evidence=result['file_evidence'], resolved_backend='local_torrserver',
                    file_id=target['id'], torrent_path=target['path'], _torrent=dict(info_hash=HASH, file=result['file']))
        submit('prepare', playback_intent(data))
        assert calls == [('prepare', body)]


@pytest.mark.parametrize('clock', ['7:00 A.M.', '7 00 AM', '12.59.P.M.', '01.00.PM'])
def test_clock_and_spaced_labels_are_work_independent(clock):
    title = f'Different Show S02E04 {clock} 1080p 10bit NF WEB DL AAC5 1 H 264-Group'
    assert release_scope(title, ['Different Show'], 2) == 'matched'


def test_spaced_codec_and_channel_group_keep_the_complete_alias_and_suffix():
    title = 'Another Show S01E02 Long Road Home 1080p MAX WEB-DL x 265 DDP 5 1-Group'
    assert release_scope(title, ['Another Show'], 1) == 'matched'
    assert release_scope(title, ['Show'], 1) != 'matched'
    assert release_scope(title.replace('5 1', '5 9'), ['Another Show'], 1) != 'matched'


@pytest.mark.parametrize('suffix', [
    '.1080p.NF.WEB',
    '.New.Road.1080p.WEB.DDP5.1.H.264-Group',
    '.New.Road.2160p.DV.HDR10+.WEB-Group',
    ' - New Road 2160p MAX WEB DDP5 1 Atmos DV HDR10+ H 265-Group',
    ' - East-West - New Road - 2160p HDR10+ MAX WEB-DL H265-Group',
    '-New.Road.2160p.MAX.WEB-DL.DV.HDR10+-Group',
    '.-.New.Road.2160p.MAX.WEB.DV.HDR10+[Ben The Men]',
    ' – New Road 2160p MAX DV HDR10+ WEB H265-Group',
    ' — New Road 2160p NF WEBRip DV HDR10+ H 265-Group',
    ' - New Road',
    '.New.Road.1080p.WEB-DL.x264-GROUP [BTM]',
    '.New.Road.1080p.WEB-DL.x264-GROUP[BTM]',
])
def test_web_variants_agree_on_card_selected_file_and_preparation(suffix):
    title = 'The Pitt - S01E02' + suffix
    target = dict(id=2, length=1234567, path=title + '.mkv')
    other = dict(target, id=1, path=target['path'].replace('E02', 'E01'))
    info = dict(hash=HASH, title=title, name=title, file_stats=[other, target])
    request = produced_request(RID, HASH, 1, 2, title, details=DETAILS)
    protocol = FakeOwner(Clock()).protocol
    assert matches(title, ['The Pitt'], 'tv', 1)
    assert select_file(info, request, HASH, {}, protocol) == target
    assert manual_candidates(info, request, HASH, {}, protocol) == [target]
    (job, selected), = verified_intents(*source(info, 2), include_next=False)
    assert selected['file'] == target and job['media_id'] == 'tmdb:tv:250307:s1:e2'


@pytest.mark.parametrize('name', [
    'Show - S01E02 - Name.mkv',
    'Show.S01E02.Name.1080p.WEB-DL.x264-GROUP [BTM].mkv',
    'Show.S01E02.Name.1080p.WEB-DL.x264-GROUP[BTM].mkv',
])
def test_episode_title_keeps_the_selected_file_and_ancestors_bound(name):
    check_episode_scope(name, [], ['Show'], 1, episode=2)
    for path in (name.replace('E02', 'E03'), 'Show S02/' + name, 'Other S01/' + name):
        with pytest.raises(ValueError):
            check_episode_scope(path, [], ['Show'], 1, episode=2)


@pytest.mark.parametrize('name', ['Show - S01E02 - S01E03.mkv', 'Show.S01E02[第03集].mkv', 'Show.S01E02至03.mkv'])
def test_combined_or_conflicting_basename_cannot_prove_one_selected_episode(name):
    with pytest.raises(ValueError):
        check_episode_scope(name, [], ['Show'], 1, episode=2)


@pytest.mark.parametrize('title', [
    'The Pitt UK - S01E02 - New Road', 'Other - S01E02 - The Pitt',
    'Other The Pitt - S01E02 - New Road', 'The Pitt - S01E02 - Part Two',
    'The Pitt - S01E02 - Directors Cut', 'The Pitt - S01E02 - Behind the Scenes',
    'The Pitt - S01E02 - Trailer', 'The Pitt - S01E02 - Special',
    'The Pitt - S01E02 - Alternate Ending', 'The Pitt - S01E02 - Theatrical Version',
    'The Pitt - S01E02 - Teaser', 'The Pitt - S01E02 - Another The Pitt',
    'The Pitt - S01E02 - Other - S01E03', 'The Pitt - S01E02 - New Road [BTM]',
    'The Pitt - S01E02 - 03', 'The Pitt - S02E02 - Pilot',
    'The.Pitt.S01E02.Name.1080p.WEB-DL.x264-GROUP[Other]',
    'The.Pitt.S01E02.Name.1080p.WEB-DL.x264-GROUP[BTM][S02E01]',
    'The.Pitt.S01E02.Name.1080p.WEB-DL.x264-GROUP.Other.Title[BTM]',
    'The.Pitt.S01E02.Name.1080p.WEB-DL.x264-Directors.Cut[BTM]',
])
def test_episode_title_and_site_tag_never_substitute_for_release_scope(title):
    assert not matches(title, ['The Pitt'], 'tv', 1)


@pytest.mark.parametrize('old, new', [
    ('The Pitt', 'The Pitt UK'), ('The Pitt', 'Another Show'), ('The Pitt', 'The Pitt 1998'),
    ('S01E02', 'S01E01'), ('S01E02', 'S02E02'), ('S01E02', 'S01E03-E04'),
    ('New Road', 'New Road - E03'),
    ('New Road', 'Movie'), ('New Road', 'Special'), ('HDR10+', 'HDR10+-Group.E03'),
    ('HDR10+', 'HDR10+ H265-Group.E03'), ('HDR10+', 'HDR10+ H265-Trailer'),
])
def test_web_dash_never_masks_conflicting_files_even_in_the_single_file_fallback(old, new):
    title = 'The Pitt S01E02 - New Road 2160p MAX WEB DDP5 1 DV HDR10+'
    row = dict(id=2, length=1234567, path=title.replace(old, new) + '.mkv')
    info = dict(hash=HASH, title=title, name=title, file_stats=[row])
    request = produced_request(RID, HASH, 1, 2, title, details=DETAILS)
    protocol = FakeOwner(Clock()).protocol
    with pytest.raises(BackendError):
        select_file(info, request, HASH, {}, protocol)
    assert manual_candidates(info, request, HASH, {}, protocol) == []
    with pytest.raises(ValueError):
        verified_intents(*source(info, 2), include_next=False)


@pytest.mark.parametrize('marker', [
    'S01E02-E03', 'S01E02—03', 'S01E02至03', 'S01E02v2—03v2', 'S01E02E03', 'S01E02 - 03',
    'S01E02 - E03', 'S01E02 - S01E03',
])
def test_dash_in_a_combined_file_keeps_only_play_once_eligibility(marker):
    title = 'The Pitt S01'
    row = dict(id=2, length=1234567, path=f'The Pitt {marker} - New Road 2160p MAX WEB DV HDR10+.mkv')
    info = dict(hash=HASH, title=title, name=title, file_stats=[row])
    request = produced_request(RID, HASH, 1, 2, title, details=DETAILS)
    protocol = FakeOwner(Clock()).protocol
    with pytest.raises(BackendError):
        select_file(info, request, HASH, {}, protocol)
    assert manual_candidates(info, request, HASH, {}, protocol) == [row]
    with pytest.raises(ValueError):
        verified_intents(*source(info, 2), include_next=False)


@pytest.mark.parametrize('old, new', [
    ('New Road', 'Part Two'), ('New Road', 'Directors Cut'), ('New Road', 'The Final Season'),
    ('New Road', 'Part 2'), ('New Road', '13 00 PM'), ('New Road', 'AD MULTi VFF Unknown'),
    ('MAX', 'MAXX'), ('MAX', 'Other'), ('WEB', 'WEBX'), ('WEB', 'WEB Unknown'),
    ('DDP5 1', 'DDP5 9'), ('HDR10+', 'HDR10++'), ('HDR10+', 'HDR11+'),
    ('HDR10+', 'HDR10+-Season'), ('HDR10+', 'HDR10+-Group.Other'),
])
def test_unknown_web_labels_are_not_episode_proof(old, new):
    title = 'The Pitt S01E02 - New Road 2160p MAX WEB DDP5 1 DV HDR10+'
    row = dict(id=2, length=1234567, path=title.replace(old, new) + '.mkv')
    assert not matches(row['path'], ['The Pitt'], 'tv', 1)
    info = dict(hash=HASH, title=title, name=title, file_stats=[row])
    request = produced_request(RID, HASH, 1, 2, title, details=DETAILS)
    with pytest.raises(BackendError):
        select_file(info, request, HASH, {}, FakeOwner(Clock()).protocol)


@pytest.mark.parametrize('year', ['', ' 1998', ' 2025'])
def test_dashed_episode_title_does_not_disambiguate_a_same_name_work(year):
    title = 'The Pitt' + year + ' S01E02 - Long Road 2160p MAX WEB DV HDR10+-Group'
    row = dict(id=2, length=1234567, path=title + '.mkv')
    info = dict(hash=HASH, title=title, name=title, file_stats=[row])
    args = source(info, 2)
    args[-1]['ambiguous'] = True
    if year == ' 2025':
        assert verified_intents(*args)[0][1]['file'] == row
    else:
        with pytest.raises(ValueError):
            verified_intents(*args)


@pytest.mark.parametrize('spec', ['2160p MAX WEB DV HDR10+-Group', '2160p DV HDR10+ WEB-Group',
                                  '2160p MAX WEB DDP5 1 HDR10+ H 265-Group'])
def test_dashed_pack_titles_keep_distinct_episode_keys_and_exact_technical_suffix(spec):
    folder = 'The Pitt S01 ' + spec
    rows = [dict(id=n, length=1234567, path=f'{folder}/The Pitt S01E{n:02} - {name} {spec}.mkv')
            for n, name in enumerate(('Start', 'Long Road', 'Home'), 1)]
    info = dict(hash=HASH, title=folder, name=folder, file_stats=rows)
    assert matches(folder, ['The Pitt'], 'tv', 1)
    jobs = verified_intents(*source(info))
    assert [selection['file'] for _, selection in jobs] == rows
    assert len({job['version_key'] for job, _ in jobs}) == 3
    rows[1]['path'] = rows[1]['path'].replace('Group.mkv', 'Other.mkv')
    rows[2]['path'] = rows[2]['path'].replace('Home 2160p', 'Home 1080p')
    assert [selection['file'] for _, selection in verified_intents(*source(info))] == rows[:1]


@pytest.mark.parametrize('old, new', [
    ('7 00 A M', '13 00 PM'), ('7 00 A M', '0 00 AM'), ('7 00 A M', '9 60 PM'),
    ('7 00 A M', '7 00'), ('7 00 A M', '7 00 A M 2'), ('7 00 A M', 'Part 2'),
    ('7 00 A M', 'OVA'), ('7 00 A M', 'Special'), ('7 00 A M', 'Movie'),
    ('DDP5 1', 'DDP5 9'), ('DDP5 1', '99CH'), ('DDP5 1', '6CH Other'),
    ('MAX', 'Unknown'), ('The Pitt', 'The Pitt UK'), ('S01E01', 'S02E01'),
    ('S01E01', 'S01E02'), ('S01E01', 'S01E01-E02'), ('S01E01', '2024 S01E01'),
])
def test_web_format_does_not_authorize_unknown_or_conflicting_files(old, new):
    info = table('single')
    info['name'] = info['title']
    info['file_stats'][0]['path'] = SINGLE.replace(old, new) + '.mkv'
    request = produced_request(RID, HASH, 1, 1, SINGLE, details=DETAILS)
    with pytest.raises(BackendError):
        select_file(info, request, HASH, {}, FakeOwner(Clock()).protocol)


@pytest.mark.parametrize('old, new', [
    ('Vyndros)', 'Other)'), ('Season 1', 'Season 2'), ('(2025)', '(2024)'),
    ('The Pitt', 'The Pitt UK'), ('DDP 5.1', 'DDP 5.1 Other'),
])
def test_technical_directory_cannot_be_confirmed_by_an_unrelated_group_or_work(old, new):
    info = table('clock')
    info['name'] = DIRECTORY.replace(old, new)
    request = produced_request(RID, HASH, 1, 1, PACK, details=DETAILS)
    with pytest.raises(BackendError):
        select_file(info, request, HASH, {}, FakeOwner(Clock()).protocol)


def test_site_prefix_cannot_hide_a_different_name_and_pack_year_cannot_identify_a_remake():
    info = table('single')
    info['name'] = info['name'].replace('The Pitt', 'The Pitt UK')
    request = produced_request(RID, HASH, 1, 1, SINGLE, details=DETAILS)
    with pytest.raises(BackendError):
        select_file(info, request, HASH, {}, FakeOwner(Clock()).protocol)
    args = source(table('clock'))
    args[-1]['ambiguous'] = True
    with pytest.raises(ValueError):
        verified_intents(*args)


@pytest.mark.parametrize('old, new', [
    ('HEVC-Vyndros', 'HEVC-Other'), ('MAX.WEB-DL', 'ATVP.WEB-DL'), ('DDP5.1', 'DDP2.0'),
    ('10bit.MAX', '8bit.MAX'), ('2160p.10bit', '1080p.10bit'), ('8.00.A.M', 'Directors.Cut'),
    ('8.00.A.M', '8.60.A.M'), ('8.00.A.M', 'Part.2'), ('S01E02', 'S01E02-E03'),
    ('S01E02', 'S01E02v2'), ('The.Pitt.S01E02', 'Other.Work.S01E02'), ('.mkv', '.mp4'),
    ('/The.Pitt.', '/Other/The.Pitt.'),
])
def test_time_titles_cannot_bridge_editions_or_replace_a_bad_neighbour(old, new):
    info = table('clock')
    item = info['file_stats'][1]
    item['path'] = item['path'].replace(old, new)
    jobs = verified_intents(*source(info))
    assert [s['file']['id'] for _, s in jobs] == [1, 3]


def qualified(job, selection):
    file = selection['file']
    context = video_identity(job['media_id'], job['version_key'], dict(source_info_hash=HASH,
        torrent_file_id=file['id'], torrent_path=file['path'], torrent_file_bytes=file['length']))
    return dict(key=f"{file['id']:064x}", title=PurePosixPath(file['path']).name, state='qualified',
                season=1, episode=file['id'], bytes=file['length'], video_context=context,
                prepared_account=job['account'], prepared_version_key=job['version_key'],
                prepared_source_info_hash=HASH, prepared_qualification='f' * 64)


def test_adjacent_web_edition_keeps_the_original_proofs_and_account():
    targets = verified_intents(*source(table('clock')))
    first, second, third = [qualified(*pair) for pair in targets]
    assert compatible_next(first, second)
    assert not compatible_next(first, third)
    for field, changed in (('state', 'pending'), ('prepared_account', 'other'), ('prepared_qualification', ''),
                           ('title', 'other.mkv'), ('episode', 3), ('bytes', 1)):
        assert not compatible_next(first, dict(second, **{field: changed}))
    a, b = first['video_context'], second['video_context']
    assert a['release_key'] != b['release_key'] and web_successor(a, b)
    assert not web_successor(a, dict(b, selected=dict(b['selected'], torrent_file_bytes=1)))
    for change in ('hash', 'file_id', 'version', 'work', 'group', 'directory'):
        selected = dict(b['selected'])
        version, media = b['release_key'], b['media_id']
        if change == 'hash':
            selected['source_info_hash'] = 'e' * 40
        elif change == 'file_id':
            selected['torrent_file_id'] = a['selected']['torrent_file_id']
        elif change == 'version':
            version = 'e' * 64
        elif change == 'work':
            media = 'tmdb:tv:123:s1:e2'
        elif change == 'directory':
            selected['torrent_path'] = 'Another/' + selected['torrent_path']
        else:
            selected['torrent_path'] = selected['torrent_path'].replace('-Vyndros', '-Other')
            version = hashlib.sha256(bound_family(PurePosixPath(selected['torrent_path']).name, 1, 2).encode()).hexdigest()
        altered = video_identity(media, version, selected)
        assert not web_successor(a, altered)
        assert not compatible_next(first, dict(second, video_context=altered, prepared_version_key=version,
            title=PurePosixPath(selected['torrent_path']).name, prepared_source_info_hash=selected['source_info_hash']))


def test_accepted_pack_projects_only_its_actual_adjacent_bt_file(tmp_path, product):
    from lib.utils.player import bt_continuity
    args = source(table('clock'))
    body, info = args[:2]
    with Ledger(tmp_path / 'ledger.sqlite') as ledger:
        queue = PreparationQueue(ledger)
        tasks = []
        for job, selection in verified_intents(*args):
            receipt = queue.request(job, selection)
            tasks.append(dict(task_id=receipt['task_id'], media_id=job['media_id'], version_key=job['version_key']))
        proof = project(ledger.db, body, dict(tasks=tasks))
        assert proof['next']['video_context']['selected']['torrent_file_id'] == 2
        assert len({item['task_id'] for item in tasks}) == 1
        assert not queue.generation()
    current = dict(request_id=RID, mode='tv', ids={'tmdb_id': DETAILS['id']}, title=DETAILS['name'],
                   tv_data=dict(season=1, episode=1), selection_policy='exact', _account={'epoch': 1},
                   resolved_backend='local_torrserver', file_evidence='AUTO_VERIFIED_FILE', info_hash=HASH,
                   file_id=1, torrent_path=body['selected']['torrent_path'],
                   _torrent=dict(info_hash=HASH, file=info['file_stats'][0]))
    session = SimpleNamespace(capture_account=lambda data, **kw: data['_account'], account_current=lambda _: True,
        call=lambda *_a, **_kw: dict(request_id=RID, state='accepted', result=dict(source_proof=proof)))
    from bobbi_core.episode_handoff import EpisodeHandoff
    lookup = EpisodeHandoff.start(current)
    result = bt_continuity.choose_next(lookup, {'titles': []}, fresh=True, session=session)
    assert lookup.reply.proof.transport == 'bt' and result['tv_data'] == dict(season=1, episode=2)
    assert result['video_context'] == proof['next']['video_context']
    original = deepcopy(proof['next']['video_context'])
    proof['next']['video_context'] = video_identity(original['media_id'], original['release_key'],
        dict(original['selected'], source_info_hash='a' * 40))
    assert bt_continuity.choose_next(current, {'titles': []}, fresh=True, session=session) is None
