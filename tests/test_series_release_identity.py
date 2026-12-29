"""Offline replays of web episodes and a 54-row TV pack with numbered menus."""
import json
from types import SimpleNamespace

import pytest

from bobbi_core.candidate_titles import matches
from bobbi_core.episode_identity import catalog_identity
from bobbi_core.episode_scope import release_scope
from bobbi_core.preparation_host import IntentValidationError, Session
from bobbi_core.source_intent import SourceIntentError, verified_intents
from bobbi_core.torrent_selection import ExactSelectionError, select_exact_file
from episode_request_fixture import produced_request
from test_anime_pack_track_labels import DETAILS
from test_bobbi_torrent_adapter import (
    Backend, BackendError, Clock, FakeOwner, HASH, RID, Resolver, Response, Session as TorrentSession, config,
)
from bobbi_torrent.resolver import manual_candidates, select_file


# Catalogue dates and lengths are fixtures. No network or playback is used.
SERIES = dict(id=224377, name='哈利·波特', original_name='Harry Potter',
              first_air_date='2026-12-01', seasons=[dict(season_number=1, air_date='2026-12-01')])
WEB = (
    '1080p.HMAX.WEB-DL.DDP5.1.ENG.Atmos.ITA.H265-TBK',
    'The.Sorting.Hat.1080p.WEBRip.10Bit.DDP5.1.x265-NeoNoir',
    '2160p.AMZN.WEB-DL.DV.HDR10+[Ben The Men]',
    '2160p.HMAX.WEB-DL.DD+5.1.Atmos.DV.HDR10+.H.265-Group',
)
ROOT = '[DBD-Raws][永生之酒][01-16TV全集][1080P][BDRip][HEVC-10bit][简繁外挂][FLACx2][MKV]'
PACK = ROOT.replace('永生之酒', '永生之酒/为酒而狂/Baccano!') + '(バッカーノ!)'


def intent(details, episode, release, selected):
    body = dict(request_id=RID, purpose='current',
        media=dict(kind='tv', tmdb_id=details['id'], anime=bool(details.get('genres')),
                   season=1, episode=episode, title=details['name'], release_title=release),
        selected=dict(source_info_hash=HASH, torrent_file_id=selected['id'],
                      torrent_path=selected['path'], torrent_file_bytes=selected['length']))
    identity = catalog_identity(details, details['id'])
    catalog = dict(provider='tmdb', id=details['id'], kind='tv', year=identity['year'],
                   aliases=identity['aliases'], response_sha256='c' * 64, ambiguous=False)
    return body, catalog


def prepare(details, episode, release, info, selected):
    body, catalog = intent(details, episode, release, selected)
    return verified_intents(body, info, 'fixture', '/fixture', select_exact_file, catalog)


@pytest.mark.parametrize('episode', [1, 2])
@pytest.mark.parametrize('suffix', WEB)
def test_web_source_card_exact_file_and_preparation_agree(episode, suffix):
    if episode == 1:
        suffix = suffix.replace('The.Sorting.Hat', 'The.Boy.Who.Lived')
    title = f'Harry.Potter.S01E{episode:02}.' + suffix
    query = produced_request(RID, HASH, 1, episode, title, details=SERIES)
    target = dict(id=8, path=title + '.mkv', length=123456)
    info = dict(hash=HASH, name=target['path'], title=title, file_stats=[target])
    protocol = FakeOwner(Clock()).protocol
    assert select_file(info, query, HASH, {}, protocol) == target
    assert matches(title, ['Harry Potter'], 'tv', 1)
    assert manual_candidates(info, query, HASH, {}, protocol) == [target]
    result = prepare(SERIES, episode, title, info, target)
    assert [selection['file'] for _, selection in result] == [target]


@pytest.mark.parametrize('work, title', [
    ('Breaking Bad', 'Breaking.Bad.S01E01.Pilot.1080p.NF.WEB-DL.DDP5.1.x264-NTb'),
    ('Severance', 'Severance.S01E01.Good.News.About.Hell.1080p.ATVP.WEB-DL.DDP5.1.Atmos.H.264-FLUX'),
])
def test_web_provider_episode_reaches_card_and_verified_file(work, title):
    details = dict(SERIES, id=987654, name=work, original_name=work)
    query = produced_request(RID, HASH, 1, 1, title, details=details)
    target = dict(id=1, path=title + '.mkv', length=10000)
    wrong = dict(target, id=2, path=target['path'].replace('E01', 'E02'))
    info = dict(hash=HASH, title=title, file_stats=[wrong, target])
    protocol = FakeOwner(Clock()).protocol
    assert matches(title, [work], 'tv', 1)
    assert select_file(info, query, HASH, {}, protocol) == target
    assert manual_candidates(info, query, HASH, {}, protocol) == [target]
    assert prepare(details, 1, title, info, target)[0][1]['file'] == target
    with pytest.raises(BackendError):
        select_file(dict(info, file_stats=[wrong]), query, HASH, {}, protocol)


@pytest.mark.parametrize('provider', ['NF', 'ATVP', 'DSNP', 'Hulu', 'MAX', 'CR'])
def test_streaming_provider_is_a_complete_token_in_the_web_source_slot(provider):
    title = f'Series.S01E01.Pilot.1080p.{provider}.WEB-DL.DDP5.1.x264-Group'
    assert release_scope(title, ['Series'], 1) == 'matched'
    for invalid in (f'{provider}X.WEB-DL', f'{provider}.Other.WEB-DL', f'WEB-DL.{provider}'):
        assert release_scope(title.replace(f'{provider}.WEB-DL', invalid), ['Series'], 1) != 'matched'


@pytest.mark.parametrize('change', [
    'Harry.Potter.and.the.Philosophers.Stone.S01E02.', 'Harry.Potter.Movie.S01E02.',
    'Harry.Potter.2001.S01E02.', 'Other.Series.S01E02.', 'Harry.Potter.S02E02.',
    'Harry.Potter.S01E01.', 'Harry.Potter.S01E02-E03.', 'Harry.Potter.S01E02.Movie.',
    'Harry.Potter.S01E02.Special.', 'Harry.Potter.S01E02.Part.2.', 'Harry.Potter.S01E02.E03.',
    'Harry.Potter.S01E02.2001.', 'Harry.Potter.S01E02.[Other.Title].',
    'Harry.Potter.S01E02.Remake.', 'Harry.Potter.S01E02.The.Final.Season.',
])
def test_web_episode_prose_does_not_hide_work_season_year_or_episode_conflicts(change):
    title = 'Harry.Potter.S01E02.' + WEB[1]
    query = produced_request(RID, HASH, 1, 2, title, details=SERIES)
    row = dict(id=2, path=change + WEB[1] + '.mkv', length=10000)
    with pytest.raises(BackendError):
        select_file(dict(hash=HASH, title=title, file_stats=[row]), query, HASH, {}, FakeOwner(Clock()).protocol)


def test_web_episode_works_for_other_catalogue_names_without_changing_the_year_rule():
    name = "The.Menu.2026.S02E03.It's.Showtime.1080p.HMAX.WEB-DL.DDP5.1.Atmos.H.264-Group"
    assert release_scope(name, ['The Menu'], 2, (2024, 2026)) == 'matched'
    assert release_scope(name, ['The Menu'], 2, 2024) == 'conflict'
    assert release_scope(name, ['Menu'], 2, 2026) != 'matched'
    assert release_scope(name, ['Showtime'], 2, 2026) != 'matched'


@pytest.mark.parametrize('suffix', [
    'Unknown.Arc.1080p.WEBRip.DDP5.1.x265-Group',
    'Pilot.1080p.WEBRip.DDP5.1.Unknown.Audio.x265-Group',
    'Pilot.1080p.Unknown.WEB-DL.DDP5.1.x265-Group',
    'Pilot.1080p.WEB-DL.DDP5.1E02.x265-Group',
    'Pilot.1080p.WEB-DL.DDP5.1.AtmosOther.x265-Group',
    'Pilot.1080p.WEB-DL.DDP5.1.Atmos.x265[Other Title]',
    'Pilot.1080p.AMZN.WEB-DL.DV.HDR10+[Season Two]',
    'Pilot.1080p.AMZN.WEB-DL.DV.HDR10+[Movie]',
    'Pilot.1080p.AMZN.WEB-DL.DV.HDR10+[S02E01]',
    'Pilot.1080p.AMZN.WEB-DL.DV.HDR10+[2001]',
])
def test_unknown_technical_or_semantic_labels_are_not_accepted_as_web_metadata(suffix):
    assert release_scope('Series.S01E01.' + suffix, ['Series'], 1, 2026) != 'matched'


@pytest.mark.parametrize('field', ['name', 'title', 'release_title', 'directory'])
def test_explicit_single_episode_release_conflict_is_not_a_sole_file(field):
    title = 'Harry.Potter.S01E02.' + WEB[0]
    other = title.replace('E02', 'E01')
    query = produced_request(RID, HASH, 1, 2, title, details=SERIES)
    row = dict(id=8, path=title + '.mkv', length=123456)
    info = dict(hash=HASH, name=title, title=title, file_stats=[row])
    if field == 'directory':
        row['path'] = other + '/' + row['path']
    elif field == 'release_title':
        query[field] = other
    else:
        info[field] = other
    protocol = FakeOwner(Clock()).protocol
    with pytest.raises(BackendError):
        select_file(info, query, HASH, {}, protocol)
    assert manual_candidates(info, query, HASH, {}, protocol) == []


@pytest.mark.parametrize('label', ['S01E01.S01E02', 'S01-S02', 'S01 [01-08]'])
def test_multi_episode_release_does_not_assign_the_first_number_to_every_file(label):
    title = 'Harry Potter ' + label
    query = produced_request(RID, HASH, 1, 2, title, details=SERIES)
    rows = [dict(id=i, path=f'Harry.Potter.S01E{i:02}.' + WEB[0] + '.mkv', length=123456) for i in (1, 2)]
    info = dict(hash=HASH, title=title, file_stats=rows)
    assert select_file(info, query, HASH, {}, FakeOwner(Clock()).protocol) == rows[1]


def pack_metadata():
    # Only the shape, ordering and labels are relevant. Even a larger menu
    # cannot override a regular episode, or supply a missing one.
    def video(tag, audio='FLAC'):
        return f'[DBD-Raws][Baccano!][{tag}][1080P][BDRip][HEVC-10bit][{audio}]'
    names = ['Fonts.rar'] + ['NCOP&NCED/' + video(tag) + '.mkv' for tag in ('NCED', 'NCOP')]
    names += [video(f'{number:02}', 'FLACx2') + ext for number in range(1, 17)
              for ext in ('.mkv', '.sc.ass', '.tc.ass')]
    names += [video(f'menu][{number:02}') + '.mkv' for number in range(1, 4)]
    rows = [dict(id=i, path=ROOT + '/' + name, length=1000000 + i)
            for i, name in enumerate(names, 1)]
    return dict(hash=HASH, title=ROOT, name=ROOT, file_stats=rows)


@pytest.mark.parametrize('episode', range(1, 14))
def test_regular_pack_ignores_numbered_menus_in_playback_and_preparation(episode):
    info = pack_metadata()
    rows = info['file_stats']
    assert len(rows) == 54
    target = rows[episode * 3]
    rows.reverse()
    query = produced_request(RID, HASH, 1, episode, PACK, details=DETAILS, restricted_range=True)
    protocol = FakeOwner(Clock()).protocol
    assert select_file(info, query, HASH, {}, protocol) == target
    assert manual_candidates(info, query, HASH, {}, protocol) == [target]
    targets = prepare(DETAILS, episode, PACK, info, target)
    assert [s['file']['id'] for _, s in targets] == [
        3 * n + 1 for n in range(episode, min(episode + 3, 14))]
    assert targets[0][0]['bytes_required'] == sum(row['length'] for row in rows)


@pytest.mark.parametrize('pack', [False, True])
def test_verified_resolver_handoff_and_fresh_manual_preparation_keep_the_same_tuple(pack, tmp_path):
    from bobbi_core.metadata_cache import MetadataCache, SELECTED_BACKEND
    if pack:
        details, release, info = DETAILS, PACK, pack_metadata()
        target = info['file_stats'][3]
    else:
        details = SERIES
        release = 'Harry.Potter.S01E01.' + WEB[1].replace('The.Sorting.Hat', 'The.Boy.Who.Lived')
        target = dict(id=1, path=release + '.mkv', length=1000000)
        info = dict(hash=HASH, title=release, name=target['path'], file_stats=[target])
    info.update(preloaded_bytes=100, preload_size=100)
    request = produced_request(RID, HASH, 1, 1, release, details=details, restricted_range=pack)
    clock = Clock()
    owner = FakeOwner(clock)
    owner.choose_file = lambda *_: pytest.fail('Expected one verified regular episode')
    responses = [Response(b'MatriX.147'), Response({'hash': HASH}), Response(info),
                 Response(b''), Response(info), Response(info)]
    backend = Backend(config(), TorrentSession(responses), clock)
    result = Resolver(backend, owner, TorrentSession([]), clock).resolve(request)
    assert result['file_evidence'] == 'AUTO_VERIFIED_FILE'
    assert result['file'] == target and owner.targets == [((HASH, target), {})]

    body, catalog = intent(details, 1, release, result['file'])
    body['purpose'] = 'manual'
    service = SimpleNamespace(
        lease=SimpleNamespace(check=lambda: None, valid=lambda: True, commit=lambda run: run()),
        metadata_cache=MetadataCache(tmp_path), selector=select_exact_file,
        config=dict(account='fixture', destination='/fixture', torrserver_endpoint='http://127.0.0.1:8090'),
        torrent_session=SimpleNamespace(get=lambda *a, **kw: Response(b'MatriX.147'),
                                        post=lambda *a, **kw: Response(info)),
        catalog=SimpleNamespace(lookup=lambda _: catalog))
    result = Session._validate(service, body)
    assert [(job['purpose'], selection['file']) for job, selection in result] == [('manual', target)]
    assert service.metadata_cache.load(HASH) is None
    assert service.metadata_cache.load(HASH, backend=SELECTED_BACKEND)['file_stats'] == info['file_stats']


@pytest.mark.parametrize('tag', ['menu', 'MENU', 'NCOP', 'NCED'])
def test_supplemental_tags_cannot_supply_a_regular_episode_even_alone(tag):
    info = pack_metadata()
    row = info['file_stats'][51]
    row['path'] = row['path'].replace('[menu]', f'[{tag}]')
    info['file_stats'] = [row]
    with pytest.raises(ExactSelectionError):
        select_exact_file([row], 1, 1, 'Series S01')
    query = produced_request(RID, HASH, 1, 1, PACK, details=DETAILS, restricted_range=True)
    assert manual_candidates(info, query, HASH, {}, FakeOwner(Clock()).protocol) == []
    with pytest.raises(ValueError):
        prepare(DETAILS, 1, PACK, info, row)


def test_numbered_bonus_directories_and_explicit_menus_do_not_mask_two_real_versions():
    row = dict(id=7, path='[Group][The Menu][01][1080p].mkv', length=10000)
    bonus = dict(row, id=6, path='NCOP&NCED/' + row['path'])
    menu = dict(row, id=3, path=row['path'].replace('[01]', '[menu][01]'))
    rows = [bonus, row, menu]
    assert select_exact_file(rows, 1, 1, 'The Menu S01') == row
    with pytest.raises(ExactSelectionError):
        select_exact_file(rows + [dict(row, id=8, path='Other/' + row['path'])], 1, 1, 'The Menu S01')
    special = dict(row, path='The Menu S00E01 [NCOP].mkv')
    assert select_exact_file([special], '0', '1') == special


@pytest.mark.parametrize('reason', [
    'intent_invalid', 'source_hash_mismatch', 'file_table_invalid', 'episode_order_unresolved',
    'selector_no_candidate', 'selector_target_unresolved', 'selected_file_mismatch',
    'work_identity_unresolved', 'release_family_unresolved',
])
def test_service_failure_receipt_identifies_the_check_without_file_or_provider_text(reason):
    info = pack_metadata()
    row = info['file_stats'][3]
    body, catalog = intent(DETAILS, 1, PACK, row)
    selector = select_exact_file
    if reason == 'intent_invalid':
        body['media']['extra'] = 'private-value'
    elif reason == 'source_hash_mismatch':
        info['hash'] = 'd' * 40
    elif reason == 'file_table_invalid':
        info['file_stats'].append(dict(row))
    elif reason == 'episode_order_unresolved':
        catalog['episode_order'] = dict(schema=1, tmdb_id=DETAILS['id'], seasons=[])
    elif reason == 'selector_no_candidate':
        info['file_stats'] = info['file_stats'][:1]
    elif reason == 'selector_target_unresolved':
        info['file_stats'].append(dict(row, id=55, path='private-value/' + row['path']))
    elif reason == 'selected_file_mismatch':
        body['selected']['torrent_path'] = 'private-value.mkv'
    elif reason == 'work_identity_unresolved':
        catalog['ambiguous'] = True  # A same-name work needs a year in the actual file.
    elif reason == 'release_family_unresolved':
        # Independently refuse a bad version even if an adapter selected it.
        body['media']['episode'] = 2
        selector = lambda *args: row
    reports, receipts = [], []
    service = SimpleNamespace(lease=SimpleNamespace(check=lambda: None), selector=selector,
        config=dict(account='private-value', destination='/private-value'),
        metadata_cache=SimpleNamespace(load=lambda _: info),
        catalog=SimpleNamespace(lookup=lambda _: catalog), report=reports.append,
        intake=SimpleNamespace(finish=lambda _, result, ok: receipts.append((result, ok))))
    with pytest.raises(IntentValidationError) as caught:
        Session._validate(service, body)
    Session._failed(service, 'intent', body, caught.value)
    assert receipts == [(dict(stage='identity', reason=reason,
        error='ExactSelectionError' if reason.startswith('selector_') else 'SourceIntentError'), False)]
    diagnostic = json.dumps([reports, receipts, vars(caught.value)], ensure_ascii=False)
    for private in ('Baccano', 'DBD-Raws', '永生之酒', HASH, 'private-value', 'mkv'):
        assert private not in diagnostic


@pytest.mark.parametrize('error', [
    SourceIntentError('private-value'), ExactSelectionError('private-value'),
    type('private-value', (ValueError,), {})('private-value'),
])
def test_unknown_failure_codes_and_exception_names_cannot_be_exported(error):
    receipt = IntentValidationError('identity', error)
    assert receipt.reason == 'validation_failed'
    assert 'private-value' not in repr(vars(receipt))


def test_selector_binding_failure_is_distinct_from_a_missing_episode():
    error = IntentValidationError('identity', ExactSelectionError('invalid_binding'))
    assert error.reason == 'selector_invalid_binding'
