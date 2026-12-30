"""Synthetic Matroska probe results through the offline cloud worker and prepared index."""
from copy import deepcopy
from hashlib import sha256
import json

import pytest

from bobbi_core import prepared_index
from bobbi_core.cloud_qualifier import CloudQualifier
from bobbi_core.ledger import Ledger
from bobbi_core.pack_media_equivalence import compatible_next
from bobbi_core.preparation import PreparationQueue
from bobbi_core.preparation_worker import PreparationWorker
from bobbi_core.prepared_continuity import episode_step
from bobbi_core.prepared_qualification import qualification_token
from bobbi_core.release_identity import bound_family
from bobbi_core.source_intent import verified_intents
from bobbi_core.torrent_selection import select_exact_file
from bobbi_core.video_context import video_identity
from test_anime_pack_track_labels import DETAILS
from test_same_pack_preparation import ACCOUNT, DESTINATION, Cloud
from test_series_release_identity import intent


METHOD, COVERAGE = 'matroska_container_header', 'prefix_to_first_cluster'
FILES = [dict(id=n, length=1300000000 + n,
              path=f'Baccano/[VCB-Studio] Baccano! [{n:02}][Ma10p_1080p][x265_flac{extra}].mkv')
         for n, extra in ((1, '_aac'), (2, ''))]


def profile(episode):
    return dict(schema=1, commentary_count=int(episode == 1), streams_sha256=str(episode) * 64,
                video=dict(codec='hevc', width=1920, height=1080, pixel_format='yuv420p10le',
                           transfer='not_reported', primaries='not_reported', frame_rate=[24000, 1001]),
                main_audio=dict(codec='flac', sample_rate=48000, channels=2, layout='stereo',
                                bits=24, language='jpn'))


def header(binary, size, read, cancelled):
    assert binary is None and not cancelled()
    episode, = [row['id'] for row in FILES if row['length'] == size]
    return dict(method=METHOD, coverage=COVERAGE, pack_profile=profile(episode),
                streams=[dict(codec_type='video', codec_name='hevc', width=1920, height=1080)],
                duration=1440, read_bytes=16384, probe_sha256='f' * 64)


def worker_for_pack(ledger, inspect):
    title = '[VCB-Studio] Baccano! 10-bit 1080p HEVC BDRip'
    request, catalog = intent(DETAILS, 1, title, FILES[0])
    table = dict(hash=request['selected']['source_info_hash'], title=title, file_stats=FILES)
    provider = Cloud()
    provider.add(table)
    qualifier = CloudQualifier(None, 'http://127.0.0.1:19798', 'GetDownloadUrlPath', inspect=inspect)
    qualifier.download_url = provider.url
    queue = PreparationQueue(ledger)
    jobs = verified_intents(request, table, ACCOUNT, DESTINATION, select_exact_file, catalog)
    assert [selection['file'] for _, selection in jobs] == FILES
    tasks = [queue.request(*job)['task_id'] for job in jobs]
    assert tasks[0] == tasks[1]
    worker = PreparationWorker(queue, provider, qualifier)
    action = worker.next_action()
    assert action.kind == 'capacity'
    assert worker.complete(action, worker.perform(action))
    return worker


def publish_pack(root, inspect):
    path = root / 'bobi-prepared.json'
    with Ledger(root / 'resources.sqlite') as ledger:
        worker = worker_for_pack(ledger, inspect)
        for _ in FILES:
            action = worker.next_action()
            assert action.kind == 'qualify'
            result = worker.perform(action)
            assert result['ok'] and result['qualified']
            assert worker.complete(action, result)
        assert worker.next_action() is None and not worker.provider.adds
        prepared_index.publish(worker.queue, path, ACCOUNT)
    return path


@pytest.fixture(scope='module')
def publication(tmp_path_factory):
    return publish_pack(tmp_path_factory.mktemp('pack'), header)


def step(view):
    first = view['titles'][0]['sources'][0]
    current = dict(mode='anime', ids=dict(tmdb_id=DETAILS['id']), tv_data=dict(season=1, episode=1),
                   selection_policy='exact', prepared_resource_id=first['key'],
                   prepared_version_key=first['prepared_version_key'], video_context=first['video_context'],
                   prepared_source_info_hash=first['prepared_source_info_hash'])
    return episode_step(current, view)


def test_commentary_only_difference_survives_reopen_without_promoting_header_to_demux(publication):
    view = prepared_index.load(publication)
    first, second = view['titles'][0]['sources']
    with Ledger(publication.parent / 'resources.sqlite') as ledger:
        queue = PreparationQueue(ledger)
        for episode, entry in enumerate((first, second), 1):
            record = ledger.get(entry['key'])
            proof = record['qualification']
            assert (proof['probe_method'], proof['probe_coverage']) == (METHOD, COVERAGE)
            assert proof['pack_profile'] == entry['prepared_pack_profile'] == profile(episode)
            assert 'media_profile' not in proof and 'prepared_media_profile' not in entry
            digest = entry['prepared_source_info_hash']
            assert qualification_token(queue, record, digest) == entry['prepared_qualification']
            proof.pop('pack_profile')
            assert qualification_token(queue, record, digest) != entry['prepared_qualification']
    assert first['prepared_version_key'] != second['prepared_version_key']
    assert compatible_next(first, second)
    assert step(view).cloud is second
    first['following'] = [[1, 2]]
    back = dict(mode='anime', ids=dict(tmdb_id=DETAILS['id']), tv_data=dict(season=1, episode=2),
                selection_policy='exact', prepared_resource_id=second['key'], _continuation_direction=-1,
                prepared_version_key=second['prepared_version_key'], video_context=second['video_context'],
                prepared_source_info_hash=second['prepared_source_info_hash'])
    assert episode_step(back, view).cloud is first
    first.pop('prepared_pack_profile')
    assert episode_step(back, view).cloud is None


@pytest.mark.parametrize('missing', [1, 2])
def test_incomplete_header_keeps_individual_playback_without_cross_version_handoff(tmp_path, missing):
    def inspect(binary, size, read, cancelled):
        result = header(binary, size, read, cancelled)
        if size == FILES[missing - 1]['length']:
            result.pop('pack_profile')
        return result

    view = prepared_index.load(publish_pack(tmp_path, inspect))
    first, second = view['titles'][0]['sources']
    assert first['state'] == second['state'] == 'qualified'
    assert ('prepared_pack_profile' in first) == (missing != 1)
    assert ('prepared_pack_profile' in second) == (missing != 2)
    assert not compatible_next(first, second)
    assert step(view).cloud is None


@pytest.mark.parametrize('change', ['mixed', 'both', 'language', 'video', 'unknown', 'missing_token', 'account'])
def test_header_cannot_bridge_missing_or_conflicting_proofs(publication, change):
    view = prepared_index.load(publication)
    first, second = view['titles'][0]['sources']
    if change == 'mixed':
        second['prepared_media_profile'] = second.pop('prepared_pack_profile')
    elif change == 'both':
        first['prepared_media_profile'] = profile(1)
    elif change == 'language':
        second['prepared_pack_profile']['main_audio']['language'] = 'eng'
    elif change == 'video':
        second['prepared_pack_profile']['video']['height'] = 720
    elif change == 'unknown':
        second['prepared_pack_profile']['main_audio']['language'] = 'und'
    elif change == 'missing_token':
        second.pop('prepared_qualification')
    elif change == 'account':
        second['prepared_account'] = 'different'
    assert not compatible_next(first, second)
    assert step(view).cloud is None


@pytest.mark.parametrize('change', ['same_file', 'season', 'directory', 'edition', 'no_audio_capsule'])
def test_matching_headers_do_not_override_the_exact_file_pair(publication, change):
    view = prepared_index.load(publication)
    first, second = view['titles'][0]['sources']
    context = second['video_context']
    selected, media = dict(context['selected']), context['media_id']
    if change == 'same_file':
        selected['torrent_file_id'] = first['video_context']['selected']['torrent_file_id']
    elif change == 'season':
        second['season'] = 2
        media = media.replace(':s1:', ':s2:')
    elif change == 'directory':
        selected['torrent_path'] = 'Other/' + second['title']
    else:
        old, new = ('VCB-Studio', 'OtherGroup') if change == 'edition' else ('[x265_flac]', '')
        second['title'] = second['title'].replace(old, new)
        selected['torrent_path'] = 'Baccano/' + second['title']
        second['prepared_version_key'] = sha256(bound_family(second['title'], 1, 2).encode()).hexdigest()
    second['video_context'] = video_identity(media, second['prepared_version_key'], selected)
    assert not compatible_next(first, second)
    assert step(view).cloud is None


def test_matching_second_pack_cannot_substitute_for_the_selected_pack(publication):
    view = prepared_index.load(publication)
    entries = view['titles'][0]['sources']
    first, second = entries
    other = deepcopy(second)
    other.update(key='7' * 64, prepared_source_info_hash='9' * 40, prepared_file_id='other',
                 prepared_qualification='8' * 64, path=DESTINATION + '/Another/' + second['title'])
    context = second['video_context']
    selected = dict(context['selected'], source_info_hash=other['prepared_source_info_hash'])
    other['video_context'] = video_identity(context['media_id'], context['release_key'], selected)
    entries.insert(1, other)
    assert not compatible_next(first, other)
    assert step(view).cloud is second
    entries.remove(second)
    assert step(view).cloud is None


def test_two_existing_demux_profiles_still_compare(publication):
    view = prepared_index.load(publication)
    first, second = view['titles'][0]['sources']
    for entry in (first, second):
        entry['prepared_media_profile'] = entry.pop('prepared_pack_profile')
    assert compatible_next(first, second)
    assert step(view).cloud is second


@pytest.mark.parametrize('bad', [{'schema': 1}, dict(profile(1), video=dict(profile(1)['video'], codec='h264'))])
def test_unusable_comparison_facts_do_not_block_normal_playback(tmp_path, bad):
    def inspect(*args):
        return dict(header(*args), pack_profile=bad)

    with Ledger(tmp_path / 'resources.sqlite') as ledger:
        worker = worker_for_pack(ledger, inspect)
        result = worker.perform(worker.next_action())['qualified']
        assert result['qualification']['video_codec'] == 'hevc'
        assert 'pack_profile' not in result['qualification']


@pytest.mark.parametrize('method,coverage', [(None, None), ('ffprobe', 'bounded_demux'),
                                             ('mp4_container_header', 'moov_and_mdat')])
def test_only_native_matroska_can_supply_the_optional_pack_profile(tmp_path, method, coverage):
    def inspect(*args):
        value = header(*args)
        if method is None:
            value.pop('method')
            value.pop('coverage')
        else:
            value.update(method=method, coverage=coverage)
        return value

    with Ledger(tmp_path / 'resources.sqlite') as ledger:
        worker = worker_for_pack(ledger, inspect)
        result = worker.perform(worker.next_action())['qualified']
        assert 'pack_profile' not in result['qualification']


@pytest.mark.parametrize('changes', [
    pytest.param(dict(probe_method=None, probe_coverage=None), id='legacy'),
    pytest.param(dict(probe_coverage=None), id='missing_coverage'),
    pytest.param(dict(probe_coverage='bounded_demux'), id='wrong_coverage'),
    pytest.param(dict(probe_method='ffprobe', probe_coverage='bounded_demux'), id='ffprobe'),
    pytest.param(dict(probe_method='mp4_container_header', probe_coverage='moov_and_mdat'), id='mp4'),
    pytest.param(dict(media_profile=profile(1)), id='both'),
    pytest.param(dict(video_codec='h264'), id='codec'),
    pytest.param(dict(pack_profile=dict(schema=1)), id='incomplete'),
])
def test_invalid_pack_evidence_cannot_mutate_the_ledger(tmp_path, changes):
    with Ledger(tmp_path / 'resources.sqlite') as ledger:
        worker = worker_for_pack(ledger, header)
        result = worker.perform(worker.next_action())['qualified']
        resource = ledger.register(result['file'], identity_verified=True)
        proof = result['qualification']
        assert 'pack_profile' in proof
        proof = {key: value for key, value in dict(proof, **changes).items() if value is not None}
        with pytest.raises(ValueError):
            ledger.mark_ready(resource, proof)
        assert ledger.get(resource)['state'] == 'observed'
        assert not ledger.db.execute("SELECT 1 FROM audit WHERE action='ready'").fetchone()


def test_invalid_pack_profile_is_rechecked_when_reading_a_snapshot(publication, tmp_path):
    view = prepared_index.load(publication)
    view['titles'][0]['sources'][1]['prepared_pack_profile'].pop('streams_sha256')
    path = tmp_path / 'edited.json'
    path.write_text(json.dumps(view), encoding='utf-8')
    with pytest.raises(ValueError):
        prepared_index.load(path)
