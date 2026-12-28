"""Offline CE2263 replay of a 48-row pack, with synthetic cache and owner."""
import json
import time

import pytest

from bobbi_core.anime_range_candidates import context, eligible
from episode_request_fixture import produced_request
from test_bobbi_torrent_adapter import (
    Backend, BackendError, Clock, FakeOwner, HASH, RID, Resolver, Response, Session, config, select_file,
)
from bobbi_torrent.resolver import manual_candidates

TITLE = '【诸神片源组】[永生之酒/为酒而狂][01-16合集][1080P][外挂DMZJ简繁+英日文字幕][BD-MKV]★高清收藏版'
ROOT = '[Kamigami-Raws] Baccano 01-16 Fin [BD x264 1920×1080 FLAC(Jap,Eng) MKV Sub(Jap,Eng)]'
NAME = '[Kamigami] Baccano - {} [BD x264 1920×1080 FLAC(Jap,Eng) Sub(Jap,Eng)]'
DETAILS = dict(id=34121, name='永生之酒', original_name='バッカーノ！',
    alternative_titles={'results': [dict(title='Baccano!')]}, first_air_date='2007-07-27',
    genres=[dict(id=16)], seasons=[dict(season_number=1, episode_count=16, air_date='2007-07-27')])
LENGTHS = (
    85802, 1298169734, 63162, 63174, 1314651634, 79050, 79062, 1343480675,
    90038, 90054, 1397458982, 82246, 82262, 1241875081, 77202, 77218, 1158565027,
    84824, 84840, 1093670471, 91974, 91990, 1203504735, 88606, 88622, 1342030888,
    85790, 88280, 88296, 1274780666, 84112, 84128, 1406356175, 80108, 80124,
    1530038461, 49398, 49414, 1509434026, 94522, 94538, 1713730236, 91380, 91396,
    1381467030, 92566, 92582, 1696386080,
)


def observed_pack():
    paths = [NAME.format(f'{episode:02}') + suffix for episode in range(1, 17)
             for suffix in ('.BIG5.ass', '.GB.ass', '.mkv' if episode in (12, 13) else '.MKV')]
    # The actual first BIG5 sidecar has a single 0 and sorts after episode 09.
    paths.pop(0)
    paths.insert(26, NAME.format('0') + '.BIG5.ass')
    rows = [dict(id=i, path=ROOT + '/' + path, length=length)
            for i, (path, length) in enumerate(zip(paths, LENGTHS), 1)]
    return dict(name=ROOT, title=TITLE, hash=HASH, file_stats=rows)


def query(episode=1):
    assert eligible(TITLE, context(DETAILS, 34121, 1, 1, episode), 1, episode)
    request = produced_request(RID, HASH, 1, episode, TITLE, details=DETAILS, restricted_range=True)
    proof = json.loads(request['episode_binding'])
    assert proof['candidate_scope'] == 'unscoped-range-v1'
    assert proof['absolute_episode'] == episode and proof['media_id'] == 'tmdb:34121'
    return request


def test_real_cache_producer_to_final_selection_without_picker_or_fallback():
    info = observed_pack()
    rows = info['file_stats']
    assert len(rows) == 48 and sum(f['path'].lower().endswith('.mkv') for f in rows) == 16
    assert sum(f['length'] for f in rows) == 21908246661
    clock = Clock()
    owner = FakeOwner(clock)
    owner.wait = lambda _: time.sleep(.005)
    owner.choose_file = lambda *_: pytest.fail('Only one verified target')
    session = Session([Response(b'MatriX.147'), Response({'hash': HASH})] + [Response(info)] * 10)
    media = Session([])
    media.files = {f['id']: f['length'] for f in rows}
    backend = Backend(config(), session, clock, media_session_factory=lambda: media)
    result = Resolver(backend, owner, Session([]), clock).resolve(query())
    assert result['file_evidence'] == 'AUTO_VERIFIED_FILE'
    assert result['file'] == rows[1] == dict(id=2, path=ROOT + '/' + NAME.format('01') + '.MKV',
                                           length=1298169734)
    assert owner.targets == [((HASH, rows[1]), {})]


@pytest.mark.parametrize('episode', range(1, 14))
def test_each_mapped_episode_uses_the_unique_number_not_file_order_or_size(episode):
    info = observed_pack()
    info['file_stats'].reverse()
    file = select_file(info, query(episode), HASH, {}, FakeOwner(Clock()).protocol)
    assert file['id'] == (3 * episode - 1 if episode <= 9 else 3 * episode)


@pytest.mark.parametrize('episode', [14, 15, 16, 17])
def test_pack_length_never_extends_the_shipped_regular_episode_map(episode):
    assert context(DETAILS, 34121, 1, 1, episode) is None
    with pytest.raises(ValueError, match='regular episode evidence'):
        produced_request(RID, HASH, 1, episode, TITLE, details=DETAILS, restricted_range=True)


@pytest.mark.parametrize('old,new', [
    ('Baccano -', 'Another Work -'), ('Baccano -', 'Baccano S02 -'),
    ('Baccano -', 'Baccano 2008 -'), (' - 01 ', ' - 02 '), (' - 01 ', ' - 01-02 '),
    (' - 01 ', ' - 01 Part 1 '), (' - 01 ', ' - 01.5 '), (' - 01 ', ' - 01 OVA '),
    ('FLAC(Jap,Eng)', 'FLAC(Jap,OVA)'), ('Sub(Jap,Eng)', 'Sub(Jap,AnotherWork)'),
    ('Sub(Jap,Eng)', 'Sub(Jap,Eng,S02E01)'), ('Sub(Jap,Eng)', 'Sub(Jap,Eng,2008)'),
    ('1920×1080', '1920×1080 2008'), ('1920×1080', '1920×1080Other'),
    ('Baccano 01-16', 'Another Work 01-16'), ('01-16 Fin', '02-16 Fin'),
    ('Baccano 01-16', 'Another Work 02-16TV'), ('Baccano 01-16', 'Another Work 2008 01-16'),
    ('01-16 Fin', '01-16 Fin 02-16'), ('01-16 Fin', '00-16 Fin'),
    ('01-16 Fin', '16-01 Fin'), ('01-16 Fin', '01-16 OVA'),
])
def test_reject_conflicting_or_incomplete_file_and_pack_identity(old, new):
    info = observed_pack()
    target = info['file_stats'][1]
    target['path'] = target['path'].replace(old, new)
    request, protocol = query(), FakeOwner(Clock()).protocol
    with pytest.raises(BackendError) as error:
        select_file(info, request, HASH, {}, protocol)
    assert error.value.category == 'target_unresolved'
    assert manual_candidates(info, request, HASH, {}, protocol) == []


@pytest.mark.parametrize('title', [TITLE.replace('01-16', '02-16'), TITLE.replace('永生之酒', '其他作品')])
def test_conflicting_selected_release_cannot_be_repaired_from_a_matching_file(title):
    assert not eligible(title, context(DETAILS, 34121, 1, 1, 1), 1, 1)
    request, protocol = query(), FakeOwner(Clock()).protocol
    request['release_title'] = title
    with pytest.raises(BackendError, match='TORRENT_EPISODE_FILE_IDENTITY_UNRESOLVED'):
        select_file(observed_pack(), request, HASH, {}, protocol)
    assert manual_candidates(observed_pack(), request, HASH, {}, protocol) == []


@pytest.mark.parametrize('separator', ['-', '–', '—', '~', '～', '至'])
@pytest.mark.parametrize('series,start', [('Other Work', '02'), ('Other Work', '01'), ('Baccano', '02')])
def test_reject_wrong_range_directory_for_exact_and_sole_candidates(separator, series, start):
    info = observed_pack()
    target = info['file_stats'][1]
    directory = f'{series} [{start}{separator}16]'
    target['path'] = target['path'].replace(ROOT, directory)
    request, protocol = query(), FakeOwner(Clock()).protocol
    with pytest.raises(BackendError, match='TORRENT_EPISODE_FILE_IDENTITY_UNRESOLVED'):
        select_file(info, request, HASH, {}, protocol)
    assert manual_candidates(info, request, HASH, {}, protocol) == []


@pytest.mark.parametrize('separator', ['-', '–', '—', '~', '～', '至'])
def test_covering_directories_and_release_keep_the_same_regular_episode(separator):
    info = observed_pack()
    target = info['file_stats'][1]
    target['path'] = target['path'].replace(ROOT, f'Baccano 01{separator}16 Fin')
    title = TITLE.replace('01-16', f'01{separator}16')
    assert eligible(title, context(DETAILS, 34121, 1, 1, 1), 1, 1)
    request = produced_request(RID, HASH, 1, 1, title, details=DETAILS, restricted_range=True)
    protocol = FakeOwner(Clock()).protocol
    assert select_file(info, request, HASH, {}, protocol) == target
    assert manual_candidates(info, request, HASH, {}, protocol) == [target]


@pytest.mark.parametrize('location', ['directory', 'name', 'both'])
@pytest.mark.parametrize('tag', ['Ｓ０２', 'Saison 2', 'Ｓ０２Ｅ０１', 'S02-S03', '第二季', 'Ｓ００', '０２ｘ０１'])
def test_season_label_is_not_a_leading_group(location, tag):
    info = observed_pack()
    target = info['file_stats'][1]
    pack = f'[{tag}] Baccano [01-16]'
    assert not eligible(pack, context(DETAILS, 34121, 1, 1, 1), 1, 1)
    if location != 'name':
        target['path'] = target['path'].replace(ROOT, pack)
    if location != 'directory':
        info['name'] = pack
    request, protocol = query(), FakeOwner(Clock()).protocol
    with pytest.raises(BackendError) as error:
        select_file(info, request, HASH, {}, protocol)
    assert error.value.category == 'target_unresolved'
    assert manual_candidates(info, request, HASH, {}, protocol) == []


@pytest.mark.parametrize('tag', ['Ｓ０２', 'Saison 2', 'Ｓ００', 'Ｓ０２Ｅ０１', '０２ｘ０１'])
def test_excluded_season_directory_is_not_a_sole_candidate_even_without_range(tag):
    info = observed_pack()
    target = info['file_stats'][1]
    target['path'] = f'[{tag}]/' + target['path']
    request, protocol = query(), FakeOwner(Clock()).protocol
    with pytest.raises(BackendError):
        select_file(info, request, HASH, {}, protocol)
    assert manual_candidates(info, request, HASH, {}, protocol) == []


@pytest.mark.parametrize('tag', ['Kamigami-Raws', '异域-11番小队', 'SweetSub&LoliHouse', 'Team 02'])
def test_release_groups_are_not_season_labels(tag):
    info = observed_pack()
    target = info['file_stats'][1]
    info['name'] = f'[{tag}] Baccano [01-16]'
    assert eligible(info['name'], context(DETAILS, 34121, 1, 1, 1), 1, 1)
    target['path'] = target['path'].replace(ROOT, info['name'])
    request, protocol = query(), FakeOwner(Clock()).protocol
    assert select_file(info, request, HASH, {}, protocol) == target
    assert manual_candidates(info, request, HASH, {}, protocol) == [target]


@pytest.mark.parametrize('tag', ['Ｓ０１', 'Saison 1', 'S01-S03', 'Ｓ０１－Ｓ０３'])
def test_covering_season_labels_preserve_the_mapped_file(tag):
    info = observed_pack()
    target = info['file_stats'][1]
    info['name'] = f'[{tag}] Baccano [01-16]'
    target['path'] = target['path'].replace(ROOT, info['name'])
    assert select_file(info, query(), HASH, {}, FakeOwner(Clock()).protocol) == target


@pytest.mark.parametrize('labels', [
    'FLAC(Jpn,Eng) Sub(Eng)', 'AAC(Chi,Jpn) Subs(Chs,Cht)', 'Opus(Kor) Sub(Spa,Fra,Eng)'
])
def test_same_track_and_dimension_grammar_on_an_unrelated_series(monkeypatch, labels):
    import test_anime_range_file_identity as other
    request, protocol = other.producer_request(monkeypatch)
    files = other.observed_files()
    for row in files:
        row['path'] = row['path'].replace(other.TECH, f'[BD 1920×1080 {labels}]')
    assert select_file(dict(name=other.TITLE, file_stats=files), request, other.HASH, {}, protocol) == files[2]


def test_distinct_versions_remain_a_choice():
    info = observed_pack()
    first = info['file_stats'][1]
    second = dict(first, id=49, path=first['path'].replace(' - 01 ', ' - 01v2 '))
    info['file_stats'].append(second)
    request, protocol = query(), FakeOwner(Clock()).protocol
    with pytest.raises(BackendError, match='TORRENT_EXACT_FILE_UNRESOLVED'):
        select_file(info, request, HASH, {}, protocol)
    assert manual_candidates(info, request, HASH, {}, protocol) == [first, second]
