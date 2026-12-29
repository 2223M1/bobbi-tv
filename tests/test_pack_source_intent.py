"""Service-only pack evidence. No accounts, torrent backend or cloud IO."""
from copy import deepcopy
from random import Random

import pytest

from bobbi_core.episode_sequence import build_sequence
from bobbi_core.metadata_cache import file_table_digest, normalized
from bobbi_core.release_identity import bound_family
from bobbi_core.source_intent import checked_body, iter_pack_intents, select_episode, verified_intents
from bobbi_core.torrent_selection import ExactSelectionError, select_exact_file
from bobbi_core.video_context import video_identity
from test_anime_pack_track_labels import DETAILS, TITLE, observed_pack
from test_bobbi_torrent_adapter import HASH
from test_episode_sequence import numbered_edition, series
from test_series_release_identity import PACK, intent, pack_metadata


COORDINATES = [(1, n) for n in range(1, 14)] + [(0, n) for n in range(1, 4)]
PACKS = (
    (observed_pack, TITLE, [2, 5, 8, 11, 14, 17, 20, 23, 26, 30, 33, 36, 39, 42, 45, 48]),
    (pack_metadata, PACK, [4, 7, 10, 13, 16, 19, 22, 25, 28, 31, 34, 37, 40, 43, 46, 49]),
)


def row(info, file_id):
    return next(f for f in info['file_stats'] if f['id'] == file_id)


def source(pack=0, current=1):
    make, title, ids = PACKS[pack]
    info = normalized(make())[0]  # The registered 147 metadata cache drops name.
    Random(17).shuffle(info['file_stats'])
    season, episode = COORDINATES[current - 1]
    body, catalog = intent(DETAILS, episode, title, row(info, ids[current - 1]))
    body['media']['season'] = season
    body['purpose'] = 'manual'
    catalog['episode_sequence'] = build_sequence(*numbered_edition())
    return body, info, 'fixture', '/115open/test', select_exact_file, catalog


def video_key(request, selection):
    item = selection['file']
    return video_identity(request['media_id'], request['version_key'],
        dict(source_info_hash=request['source_info_hash'], torrent_file_id=item['id'],
             torrent_path=item['path'], torrent_file_bytes=item['length']))['key']


@pytest.mark.parametrize('pack', [0, 1])
@pytest.mark.parametrize('current', range(1, 17))
def test_reprove_each_real_pack_file_and_deliver_only_this_window(pack, current):
    args = source(pack, current)
    body, info = args[:2]
    expected = PACKS[pack][2]
    assert len(info['file_stats']) == (48, 54)[pack]
    ids = ['tmdb:tv:34121:s{}:e{}'.format(*coordinate) for coordinate in COORDINATES]
    front = verified_intents(*args, include_next=False)
    assert [(r['media_id'], r['purpose']) for r, _ in front] == [(ids[current - 1], 'manual')]
    window = verified_intents(*args)
    assert [r['media_id'] for r, _ in window] == ids[current - 1:current + 2]
    rest = list(iter_pack_intents(*args))
    assert rest[:len(window) - 1] == window[1:]
    assert all(r['purpose'] == 'next' for r, _ in rest)
    targets = front + rest
    assert len(targets) == len({video_key(*target) for target in targets}) == 16
    assert len({r['version_key'] for r, _ in targets}) == 1
    assert {r['bytes_required'] for r, _ in targets} == {sum(f['length'] for f in info['file_stats'])}
    assert {s['metadata_sha256'] for _, s in targets} == {file_table_digest(info['file_stats'])}
    assert {s['request_id'] for _, s in targets} == {body['request_id']}
    assert len({id(s['work_identity']) for _, s in targets}) == 16
    for request, selection in targets:
        index = ids.index(request['media_id'])
        assert selection['file'] == row(info, expected[index])
        work = selection['work_identity']
        assert work['release_number'] == index + 1
        assert work['following'] == [list(p) for p in COORDINATES[index + 1:index + 3]]
        assert len(work['sequence_sha256']) == 64


def test_different_editions_have_different_keys_and_no_extra_media():
    one, two = [list(iter_pack_intents(*source(pack), include_current=True)) for pack in (0, 1)]
    assert len({video_key(*target) for target in one + two}) == 32
    assert len({r['version_key'] for r, _ in one + two}) == 2
    assert sum(s['file']['length'] for _, s in one) == 21905599901
    assert all('[menu]' not in s['file']['path'] for _, s in two)


@pytest.mark.parametrize('pack', [0, 1])
def test_numbered_special_can_use_a_real_range_directory_without_display_labels(pack):
    body, info, _, _, selector, catalog = source(pack, 14)
    body['media']['release_title'] = info['title'] = 'Baccano!'
    assert select_episode(body['media'], info, selector, catalog) == row(info, PACKS[pack][2][13])


@pytest.mark.parametrize('pack', [0, 1])
def test_explicit_special_in_same_edition_and_numbered_variant_are_a_choice(pack):
    body, info, _, _, selector, catalog = source(pack, 14)
    item = row(info, PACKS[pack][2][13])
    explicit = item['path'].replace(' - 14 ', ' S00E01 ').replace('[14]', '[S00E01]')
    info['file_stats'].append(dict(item, path=explicit, id=100))
    with pytest.raises(ValueError):
        select_episode(body['media'], info, selector, catalog)
    info['file_stats'].remove(item)
    assert select_episode(body['media'], info, selector, catalog)['id'] == 100


@pytest.mark.parametrize('season,episode', [(-1, 1), (False, 1), (0, 0), (0, True), (0, -1), (0, 100001)])
def test_special_handoff_requires_integer_coordinates(season, episode):
    body = source(0, 14)[0]
    checked_body(body)
    body['media'].update(season=season, episode=episode)
    with pytest.raises(ValueError):
        checked_body(body)


@pytest.mark.parametrize('field', ['work_identity', 'following', 'release_number', 'sequence_sha256'])
def test_no_order_evidence_can_be_supplied_by_ipc(field):
    body = source(0, 14)[0]
    for target in (body, body['media'], body['selected']):
        target[field] = [[0, 1]]
        with pytest.raises(ValueError):
            checked_body(body)
        del target[field]


@pytest.mark.parametrize('marker', [' - 14 ', ' S01E14 '])
def test_distributed_14_is_never_regular_episode_14(marker):
    body, info, _, _, selector, catalog = source(0, 14)
    body['media'].update(season=1, episode=14)
    target = row(info, 42)
    target['path'] = target['path'].replace(' - 14 ', marker)
    with pytest.raises(ExactSelectionError, match='target_unresolved'):
        select_episode(body['media'], info, selector, catalog)


@pytest.mark.parametrize('change', [
    (' - 14 ', ' - 01 '), (' - 14 ', ' - 14v2 '), (' - 14 ', ' - 14-15 '),
    (' - 14 ', ' - 14.5 '), (' - 14 ', ' - 14 Part 1 '), (' - 14 ', ' - 14 OVA '),
    (' - 14 ', ' S01E14 '), (' - 14 ', ' S00E04 '), (' - 14 ', ' S02E01 '),
    ('Baccano -', 'Another Work -'), ('Baccano -', 'Baccano 2008 -'),
    ('[Kamigami]', '[Another Group]'), ('1920×1080', '1280×720'), ('.MKV', '.mp4'),
    ('[Kamigami]', 'Sample/[Kamigami]'), ('[Kamigami]', 'S02/[Kamigami]'),
    ('[Kamigami]', 'OVA/[Kamigami]'), ('[Kamigami]', 'Other/[Kamigami]'),
    ('[Kamigami]', '[Kamigami][menu]'), ('Sub(Jap,Eng)', 'Sub(Jap,Another)'),
])
def test_foreign_merged_menu_and_revision_cannot_supply_numbered_special(change):
    args = source(0, 13)
    target = row(args[1], 42)
    if change[1] == ' - 01 ':
        args[1]['file_stats'].remove(row(args[1], 2))
    target['path'] = target['path'].replace(*change)
    result = verified_intents(*args)
    assert [s['file']['id'] for _, s in result] == [39, 45]
    assert result[0][1]['work_identity']['following'][0] == [0, 1]


@pytest.mark.parametrize('issue', ['lost_order', 'wrong_id', 'missing_regular_anchor',
                                   'other_version', 'duplicate_anchor', 'duplicate_special',
                                   'range_begins_late', 'range_ends_early', 'no_range', 'foreign_range',
                                   'ui_title_only', 'ui_plain_range_only'])
def test_no_special_without_unique_confirmed_pack_and_anchor(issue):
    body, info, _, _, selector, catalog = source(0, 14)
    if issue == 'lost_order':
        del catalog['episode_sequence']
    elif issue == 'wrong_id':
        details, pages = numbered_edition()
        pages[0]['episodes'][1]['id'] += 10
        catalog['episode_sequence'] = build_sequence(details, pages)
    elif issue == 'missing_regular_anchor':
        info['file_stats'].remove(row(info, 39))
    elif issue == 'other_version':
        anchor = row(info, 39)
        anchor['path'] = anchor['path'].replace(' - 13 ', ' - 13v2 ')
    elif issue.startswith('duplicate'):
        original = row(info, 39 if issue == 'duplicate_anchor' else 42)
        info['file_stats'].append(dict(original, id=101, path='Alternate/' + original['path']))
    elif issue == 'range_begins_late':
        body['media']['release_title'] = TITLE.replace('01-16', '14-16')
    elif issue == 'range_ends_early':
        info['title'] = TITLE.replace('01-16', '01-13')
    elif issue == 'foreign_range':
        info['title'] = TITLE.replace('永生之酒', '其他作品')
    else:
        info['title'] = 'Baccano!'
        if issue == 'no_range':
            body['media']['release_title'] = 'Baccano!'
        elif issue == 'ui_plain_range_only':
            body['media']['release_title'] = 'Baccano 01-16 Fin'
        for f in info['file_stats']:
            f['path'] = f['path'].split('/')[-1]
    with pytest.raises(ValueError):
        select_episode(body['media'], info, selector, catalog)


def show(counts=(3, 2), current=(1, 3), specials=0, title='Atlas S01-S02'):
    details, pages = series(987654, counts=counts, specials=specials)
    details.update(name='Atlas', original_name='Atlas', first_air_date='2020-01-01')
    rows = [dict(id=10000 * season + n, length=1000,
                 path=f'Atlas/Season {season}/Atlas.S{season:02}E{n:02}.1080p.mkv')
            for season, count in enumerate((specials,) + counts)
            for n in range(1, count + 1)]
    info = dict(hash=HASH, title=title, file_stats=rows)
    body, catalog = intent(details, current[1], title, row(info, current[0] * 10000 + current[1]))
    body['media']['season'] = current[0]
    catalog['episode_sequence'] = build_sequence(details, pages)
    return body, info, 'fixture', '/115open/test', select_exact_file, catalog


def test_regular_season_end_uses_real_next_season_and_its_own_successor():
    args = show()
    first, second, third = verified_intents(*args)
    assert [r['media_id'] for r, _ in (first, second, third)] == [
        'tmdb:tv:987654:s1:e3', 'tmdb:tv:987654:s2:e1', 'tmdb:tv:987654:s2:e2']
    assert [s['work_identity']['following'] for _, s in (first, second, third)] == [
        [[2, 1], [2, 2]], [[2, 2]], []]
    assert len({r['version_key'] for r, _ in (first, second, third)}) == 1


@pytest.mark.parametrize('issue', ['wrong_season', 'missing', 'second_version', 'foreign_work', 'covering_range'])
def test_bad_cross_season_file_does_not_cancel_the_rest(issue):
    args = show()
    info = args[1]
    next_file = row(info, 20001)
    if issue == 'wrong_season':
        next_file['path'] = next_file['path'].replace('Season 2', 'Season 1')
    if issue == 'missing':
        info['file_stats'].remove(next_file)
    if issue == 'second_version':
        info['file_stats'].append(dict(next_file, id=8, path=next_file['path'].replace('1080p', '720p')))
    if issue == 'foreign_work':
        next_file['path'] = next_file['path'].replace('Atlas.S02', 'Foreign.S02')
    if issue == 'covering_range':
        next_file['path'] = next_file['path'].replace('S02E01', 'S02E01-E02')
    assert [s['file']['id'] for _, s in verified_intents(*args)] == [10003, 20002]


def test_explicit_special_needs_its_own_catalogue_row_and_never_gets_implicit_neighbours():
    args = show(current=(0, 1), specials=2, title='Atlas Complete')
    (request, selection), = verified_intents(*args)
    assert request['media_id'] == 'tmdb:tv:987654:s0:e1' and selection['file']['id'] == 1
    assert 'following' not in selection['work_identity']
    assert 'release_number' not in selection['work_identity']
    del args[-1]['episode_sequence']
    with pytest.raises(ValueError):
        verified_intents(*args)


@pytest.mark.parametrize('filename', [
    'Atlas - 01.1080p.mkv', 'Atlas.S01E01.1080p.mkv', 'Atlas.S00E01-E02.mkv',
    'Atlas.S00E01.[NCOP].mkv', 'Atlas.S00E01.[menu].mkv', 'Atlas.S00E01.sample.mkv',
])
def test_regular_file_or_supplement_is_not_an_explicit_special(filename):
    body, info, _, _, selector, catalog = show(current=(0, 1), specials=1, title='Atlas Complete')
    row(info, 1)['path'] = filename
    with pytest.raises(ValueError):
        select_episode(body['media'], info, selector, catalog)
    with pytest.raises(ValueError):
        bound_family('Atlas - 01.1080p.mkv', 0, 1)


def test_one_foreground_selection_and_lazy_linear_harvest_on_resume():
    body, info, account, folder, _, catalog = show((512,), (1, 1), title='Atlas S01')
    calls = []
    def counted(rows, season, episode, *args):
        calls.append((episode, len(rows)))
        return select_exact_file(rows, season, episode, *args)
    args = body, info, account, folder, counted, catalog
    current, = verified_intents(*args, include_next=False)
    assert calls == [(1, 1)]
    calls.clear()
    resumed = iter_pack_intents(*args, include_current=True,
        skip_media_ids={f'tmdb:tv:987654:s1:e{n}' for n in range(1, 171)})
    assert not calls
    assert next(resumed) == current
    assert calls == [(1, 1)]
    assert next(resumed)[1]['file']['id'] == 10171
    assert calls == [(1, 1), (171, 1)]
    assert len(list(resumed)) == 341
    assert calls == [(1, 1)] + [(n, 1) for n in range(171, 513)]


def test_legacy_selection_without_a_verified_page_does_not_authorize_pack_harvest():
    args = show((8,), (1, 1), title='Atlas S01')
    del args[-1]['episode_sequence']
    assert len(verified_intents(*args)) == 3
    assert not list(iter_pack_intents(*args))


@pytest.mark.parametrize('purpose', ['next', 'recommendation'])
def test_other_preparation_requests_do_not_start_a_new_pack(purpose):
    body, *args = show()
    body['purpose'] = purpose
    assert len(verified_intents(body, *args)) == 1
    assert not list(iter_pack_intents(body, *args))


def test_a_ranked_explicit_marker_does_not_decide_between_two_valid_episodes():
    args = show((3,), (1, 1), title='Atlas S01')
    info = args[1]
    info['file_stats'].append(dict(id=4, length=1000, path='Atlas/Season 1/Atlas - 02 [720p].mkv'))
    assert [s['file']['id'] for _, s in verified_intents(*args)] == [10001, 10003]
    info['file_stats'][-1]['path'] = 'Atlas/Season 2/Atlas - 02 [720p].mkv'
    assert [s['file']['id'] for _, s in verified_intents(*args)] == [10001, 10002, 10003]


def test_changing_a_projected_window_cannot_change_the_lazy_service_iterator():
    args = source(0, 12)
    resumed = iter_pack_intents(*args, include_current=True)
    _, selected = next(resumed)
    selected['work_identity']['following'].clear()
    args[0]['request_id'] = 'e' * 32
    args[0]['media']['episode'] = 6
    args[1]['file_stats'].clear()
    request, target = next(resumed)
    assert request['media_id'] == 'tmdb:tv:34121:s1:e13'
    assert target['request_id'] == selected['request_id']
    assert target['file']['id'] == 39
    assert target['work_identity']['following'] == [[0, 1], [0, 2]]


def production_seasons(counts):
    from bobbi_core import episode_order
    args = show((sum(counts),), (1, 1))
    info, catalog = args[1], args[-1]
    group_id = '1' * 24
    listing = dict(id=987654, results=[dict(id=group_id, type=6)])
    groups = []
    n = 0
    for season, count in enumerate(counts, 1):
        rows = []
        for local in range(1, count + 1):
            n += 1
            rows.append(dict(id=1100 + n, show_id=987654, season_number=1, episode_number=n, order=local - 1))
            item = row(info, 10000 + n)
            item['path'] = f'Atlas/Season {season}/Atlas.S{season:02}E{local:02}.1080p.mkv'
        groups.append(dict(order=season, name=f'Season {season}', episodes=rows))
    catalog['episode_order'] = episode_order.validate_group(987654, listing, dict(id=group_id, type=6, groups=groups))
    return args


def test_preexisting_production_seasons_map_all_rows_with_a_single_order_scan(monkeypatch):
    from bobbi_core import episode_order
    args = production_seasons((50, 50))
    catalog = args[-1]
    before = deepcopy(catalog)
    scans = []
    original = episode_order._rows
    def tracked(value):
        scans.append(1)
        return original(value)
    monkeypatch.setattr(episode_order, '_rows', tracked)
    prepared = list(iter_pack_intents(*args, include_current=True))
    assert len(scans) == 1
    assert catalog == before
    assert len(prepared) == 100
    assert prepared[50][0]['media_id'] == 'tmdb:tv:987654:s1:e51'
    assert prepared[50][1]['file']['path'] == 'Atlas/Season 2/Atlas.S02E01.1080p.mkv'


@pytest.mark.parametrize('marker,expected', [
    (' - 03', None), (' - 04', None), (' - 01', 3), (' - 06', 6), ('.S02E03', 5),
])
def test_local_and_continuous_number_collision_cannot_move_one_file_on_restart(marker, expected):
    args = production_seasons((2, 4))
    files = args[1]['file_stats']
    files[2:] = [dict(id=77, path='Atlas/Season 2/Atlas' + marker + '.1080p.mkv', length=800)]
    for skipped in ([], ['tmdb:tv:987654:s1:e3']):
        targets = iter_pack_intents(*args, skip_media_ids=skipped)
        selected = [r['media_id'] for r, s in targets if s['file']['id'] == 77]
        key = f'tmdb:tv:987654:s1:e{expected}'
        assert selected == ([key] if expected and key not in skipped else [])


def test_recovered_original_tuple_is_checked_even_when_skipping_the_anchor():
    body, *args = show()
    changed = deepcopy(body)
    changed['selected']['torrent_file_bytes'] -= 1
    with pytest.raises(ValueError):
        list(iter_pack_intents(changed, *args, skip_media_ids=['tmdb:tv:987654:s1:e3']))
