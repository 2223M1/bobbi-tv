from copy import deepcopy
from types import SimpleNamespace

import pytest

from bobbi_core import preparation_client
from bobbi_core.episode_handoff import EpisodeHandoff
from bobbi_core.video_context import video_identity
from lib.utils.player import bt_continuity


@pytest.fixture
def proved(monkeypatch):
    account = dict(account_id='115:' + 'a' * 64, epoch=2, authenticated=True)
    def video(episode):
        return video_identity('tmdb:tv:1:s1:e' + str(episode), 'b' * 64,
            dict(source_info_hash='c' * 40, torrent_file_id=episode * 7,
                 torrent_path='Series S01E{:02} [Group].mkv'.format(episode), torrent_file_bytes=1000))
    anchor, following = video(1), video(2)
    current = dict(request_id='d' * 32, mode='tv', ids={'tmdb_id': 1}, tv_data={'season': 1, 'episode': 1},
        title='Series', source_title=anchor['selected']['torrent_path'], selection_policy='exact', is_torrent=True,
        info_hash='c' * 40, _account=account, _bt_current_selected=anchor['selected'],
        progress=99, subtitles_path=['/old.ass'], stream_subtitles=['old'], resume=120,
        cinema_continuity=True)
    proof = dict(request_id=current['request_id'], anchor=anchor, account='legacy',
        next=dict(video_context=following, source_title=following['selected']['torrent_path'], account='legacy'))
    status = dict(request_id=current['request_id'], state='accepted', result={'source_proof': proof})
    calls = []
    def call(method, body, **kwargs):
        calls.append((method, body, kwargs))
        assert kwargs['expected_account'] == account
        return deepcopy(status)
    monkeypatch.setattr(preparation_client, 'call', call)
    entry = dict(key='e' * 64, state='qualified', season=1, episode=2, title=following['selected']['torrent_path'],
        prepared_version_key='b' * 64, prepared_source_info_hash='c' * 40, prepared_account='legacy',
        prepared_file_id='cloud-file', prepared_qualification='f' * 64, bytes=1000,
        path='/115open/inbox/' + following['selected']['torrent_path'], video_context=following)
    index = dict(account='legacy', generation=2, mount_root=bt_continuity_root(),
                 titles=[dict(kind='tv', tmdb_id=1, sources=[entry])])
    # Explicit request-owned capability; per-test IO substitutions remain
    # dynamic so cancellation and lost-response cases still exercise the body.
    session = SimpleNamespace(
        capture_account=lambda data, allow_capture=False: preparation_client.capture_account(data, allow_capture),
        call=lambda *args, **kw: preparation_client.call(*args, **kw),
        account_current=lambda scope: scope == account,
        resolve_entry=lambda *args, **kw: preparation_client.resolve_entry(*args, **kw),
        load_index=lambda: deepcopy(index))
    return SimpleNamespace(current=current, proof=proof, status=status, calls=calls, index=index, entry=entry,
                           session=session)


def bt_continuity_root():
    return '/storage/videos/Clouddrive/CloudDrive'


def test_service_proved_exact_bt_is_available_before_cloud_and_drops_old_episode_state(proved):
    handoff = EpisodeHandoff.start(proved.current)
    result = bt_continuity.choose_next(handoff, {'titles': []}, fresh=True, session=proved.session)
    assert handoff.reply.proof.selected == proved.proof['next']['video_context']['selected']
    assert result['tv_data'] == {'season': 1, 'episode': 2}
    assert result['is_torrent'] and handoff.reply.proof.transport == 'bt'
    assert result['_account'] == proved.current['_account']
    assert not {'progress', 'resume', 'subtitles_path', 'stream_subtitles'} & set(result)
    assert result['request_id'] != proved.current['request_id']
    assert proved.calls[0][0] == 'status'


@pytest.mark.parametrize('fresh', [False, True])
def test_ready_115_wins_over_exact_bt_and_final_check_is_bounded(proved, monkeypatch, fresh):
    reads = []
    def resolve(data, index, entry, cancelled, budget, pending_on_timeout):
        reads.append((data, budget))
        assert pending_on_timeout
        assert data['_account'] == proved.current['_account']
        return entry
    monkeypatch.setattr(preparation_client, 'resolve_entry', resolve)
    handoff = EpisodeHandoff.start(proved.current)
    result = bt_continuity.choose_next(handoff, proved.index, fresh=fresh, session=proved.session)
    assert handoff.reply.proof.transport == '115'
    assert result['prepared_resource_id'] == proved.entry['key']
    assert '_bt_next_selected' not in result
    assert len(reads) == int(fresh)
    if reads:
        assert reads[0][1] == 1.0


def test_cloud_deleted_after_projection_uses_only_service_proved_bt(proved, monkeypatch):
    monkeypatch.setattr(preparation_client, 'resolve_entry', lambda *a, **kw: None)
    handoff = EpisodeHandoff.start(proved.current)
    result = bt_continuity.choose_next(handoff, proved.index, fresh=True, session=proved.session)
    assert handoff.reply.proof.transport == 'bt'
    proved.status['result'] = {}
    assert bt_continuity.choose_next(proved.current, proved.index, fresh=True, session=proved.session) is None


def test_slow_115_verification_is_pending_not_a_reason_to_fall_back_to_bt(proved, monkeypatch):
    clock = [100.]
    monkeypatch.setattr(preparation_client.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(preparation_client.time, 'sleep', lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    old_call = preparation_client.call
    def call(method, body, **kwargs):
        if method in ('status', 'ping'):
            return old_call(method, body, **kwargs)
        assert method == 'resolve'
        # Model a ready cloud whose fresh verification needs 1.2 seconds,
        # beyond the native reservation's optional IO slice.
        clock[0] += .3
        return {'state': 'pending'}
    monkeypatch.setattr(preparation_client, 'call', call)
    handoff = EpisodeHandoff.start(proved.current)
    result = bt_continuity.choose_next(handoff, proved.index, fresh=True, session=proved.session)
    assert handoff.reply.proof.transport == '115'
    assert handoff.reply.proof.cloud == 'pending'
    assert not handoff.reply.proof.verified
    assert '_bt_next_selected' not in result
    assert clock[0] >= 101.


@pytest.mark.parametrize('change', ['hash', 'id', 'path', 'bytes', 'episode', 'request', 'version'])
def test_unbound_status_or_wrong_file_never_becomes_bt_fallback(proved, change):
    if change == 'episode':
        following = proved.proof['next']['video_context']
        proved.proof['next']['video_context'] = video_identity('tmdb:tv:1:s1:e3', following['release_key'], following['selected'])
    elif change == 'request': proved.status['request_id'] = '1' * 32
    elif change == 'version':
        following = proved.proof['next']['video_context']
        proved.proof['next']['video_context'] = video_identity(following['media_id'], '9' * 64, following['selected'])
    else:
        fields = {'hash': ('source_info_hash', '9' * 40), 'id': ('torrent_file_id', 99),
                  'path': ('torrent_path', 'Other S01E01.mkv'), 'bytes': ('torrent_file_bytes', 999)}
        key, value = fields[change]
        proved.current['_bt_current_selected'] = dict(proved.current['_bt_current_selected'], **{key: value})
    assert bt_continuity.choose_next(proved.current, {'titles': []}, fresh=True, session=proved.session) is None


@pytest.mark.parametrize('moment', ['status', 'resolve'])
def test_cancellation_or_account_switch_during_lookup_cannot_publish_old_next(proved, monkeypatch, moment):
    cancelled = [False]
    def status(*a, **kw):
        cancelled[0] = True
        return proved.status
    def resolve(*a, **kw):
        cancelled[0] = True
        return proved.entry
    if moment == 'status': monkeypatch.setattr(preparation_client, 'call', status)
    else: monkeypatch.setattr(preparation_client, 'resolve_entry', resolve)
    assert bt_continuity.choose_next(proved.current, proved.index, lambda: cancelled[0], fresh=True,
                                     session=proved.session) is None


@pytest.mark.parametrize('change', ['none', 'hash', 'id', 'path', 'bytes'])
def test_standard_bt_resolution_requires_same_real_tuple_without_ui(proved, change):
    handoff = EpisodeHandoff.start(proved.current)
    data = bt_continuity.choose_next(handoff, {'titles': []}, session=proved.session)
    selected = handoff.reply.proof.selected
    actual = dict(id=selected['torrent_file_id'], path=selected['torrent_path'], size=selected['torrent_file_bytes'])
    if change in actual: actual[change] = actual[change] + 1 if change != 'path' else 'other.mkv'
    if change == 'bytes': actual['size'] += 1
    file = SimpleNamespace(**actual)
    def resolve(info_hash, magnet, choose_file, cancelled, budget):
        assert info_hash == selected['source_info_hash'] and budget == 8.0
        assert not cancelled()
        chosen = choose_file([file])
        if chosen is None:
            raise ValueError('Exact file unavailable')
        return dict(info_hash='9' * 40 if change == 'hash' else info_hash, file_id=file.id,
                    file_path=file.path, size=file.size, url='http://127.0.0.1:8090/exact')
    if change == 'none':
        result = bt_continuity.resolve_standard(data, lambda: False, SimpleNamespace(select_source=resolve), proof=handoff.reply.proof)
        assert not result['is_torrent'] and 'magnet' not in result
        assert result['video_context'] == data['video_context']
        assert result['_torrent'] == dict(info_hash=selected['source_info_hash'],
            file=dict(id=file.id, path=file.path, length=file.size))
    else:
        with pytest.raises(ValueError):
            bt_continuity.resolve_standard(data, lambda: False, SimpleNamespace(select_source=resolve), proof=handoff.reply.proof)


@pytest.mark.parametrize('change', ['none', 'manual', 'changed_id', 'changed_path', 'changed_size', 'changed_hash'])
def test_stock_observed_torrent_tuple_is_scoped_to_this_episode(proved, change):
    current = proved.current
    selected = current.pop('_bt_current_selected')
    current.update(resolved_backend='local_torrserver', file_evidence='AUTO_VERIFIED_FILE', is_torrent=False,
                   file_id=selected['torrent_file_id'], torrent_path=selected['torrent_path'],
                   _manual_subtitles=True, _torrent=dict(info_hash=selected['source_info_hash'],
                       file=dict(id=selected['torrent_file_id'], path=selected['torrent_path'],
                                 length=selected['torrent_file_bytes'])))
    if change == 'manual':
        current['file_evidence'] = 'USER_CONFIRMED_FILE'
    elif change == 'changed_id':
        current['_torrent']['file']['id'] += 1
    elif change == 'changed_path':
        current['_torrent']['file']['path'] = 'other.mkv'
    elif change == 'changed_size':
        current['_torrent']['file']['length'] += 1
    elif change == 'changed_hash':
        current['_torrent']['info_hash'] = '9' * 40
    handoff = EpisodeHandoff.start(current)
    outcome = bt_continuity.choose_next(handoff, {'titles': []}, session=proved.session)
    if change == 'none':
        assert outcome['tv_data']['episode'] == 2
        assert '_manual_subtitles' not in outcome and '_torrent' not in outcome
        assert handoff.reply.proof.selected['torrent_file_id'] != current['file_id']
    else:
        assert outcome is None


def _episode(season, episode, file_id, *, source='c', version='b', directory='Series'):
    name = 'Series.S%02dE%02d.%d.mkv' % (season, episode, file_id)
    file = dict(source_info_hash=source * 40, torrent_file_id=file_id, torrent_path=directory + '/' + name,
                torrent_file_bytes=1000 + file_id)
    context = video_identity('tmdb:tv:1:s%d:e%d' % (season, episode), version * 64, file)
    return dict(key='%064x' % file_id, title=name, path='/115open/inbox/' + file['torrent_path'],
                prepared_file_id='file-%d' % file_id, prepared_source_info_hash=source * 40,
                prepared_account='legacy', prepared_version_key=version * 64, prepared_qualification='d' * 64,
                video_context=context, state='qualified', season=season, episode=episode, bytes=file['torrent_file_bytes'])


def _pair(proved, current, target):
    first, other = _episode(*current, 1), _episode(*target, 2)
    first['following'] = [list(target)]
    proved.index.update(prepared_schema=2, account_scope=deepcopy(proved.current['_account']))
    proved.index['titles'][0]['sources'] = [other, first]
    proved.current.pop('_bt_current_selected')
    proved.current.update(tv_data=dict(season=current[0], episode=current[1]), is_torrent=False,
        video_context=deepcopy(first['video_context']), prepared_resource_id=first['key'],
        prepared_source_info_hash=first['prepared_source_info_hash'], prepared_version_key=first['prepared_version_key'],
        url='http://127.0.0.1:19798/static/selected', file_evidence='AUTO_VERIFIED_FILE')
    proved.proof.update(anchor=deepcopy(first['video_context']), following=deepcopy(first['following']),
        next=dict(video_context=deepcopy(other['video_context']), source_title=other['title'], account='legacy'))
    return first, other


@pytest.mark.parametrize('start,target', [((1, 13), (0, 1)), ((0, 1), (0, 2)), ((2, 8), (3, 1))])
@pytest.mark.parametrize('transport', ['bt', '115'])
def test_one_verified_boundary_for_both_transports(proved, monkeypatch, start, target, transport):
    from lib.utils.kodi import utils
    monkeypatch.setattr(utils, 'get_setting', lambda key, _: key == 'include_tvshow_specials')
    first, other = _pair(proved, start, target)
    if transport == '115':
        proved.status['result'].clear()
    else:
        proved.index['titles'].clear()
    handoff = EpisodeHandoff.start(proved.current)
    result = bt_continuity.choose_next(handoff, proved.index, session=proved.session)
    assert result['tv_data'] == {'season': target[0], 'episode': target[1]}
    assert handoff.reply.proof.transport == transport and handoff.reply.proof.recheck
    assert result['video_context'] == other['video_context']
    assert handoff.reply.order == first['following']
    assert '_continuation_order' not in result


@pytest.mark.parametrize('case', [
    'cross_season', 'special', 'hidden', 'missing_order', 'skip', 'missing_file', 'ambiguous',
    'duplicate_coordinate', 'alternate_cut', 'reused_file', 'expired', 'wrong_order', 'bad_direction',
])
def test_back_uses_the_predecessors_own_proved_edge_never_the_next_receipt(proved, monkeypatch, case):
    from lib.utils.player import continuity
    monkeypatch.setattr(continuity, 'specials_visible', lambda: case != 'hidden')
    point = (0, 2) if case in ('special', 'hidden') else (2, 1)
    previous = (0, 1) if point[0] == 0 else (1, 13)
    first, _ = _pair(proved, point, (point[0], point[1] + 1))
    rows = proved.index['titles'][0]['sources']
    before = dict(_episode(*previous, 3), following=[list(point)])
    rows.append(before)
    if case == 'missing_order':
        before.pop('following')
    if case == 'skip':
        before['following'] = [[1, 14], list(point)]
    if case == 'missing_file':
        rows.remove(before)
    if case == 'ambiguous':
        rows.append(dict(_episode(*previous, 4), following=[list(point)]))
    if case == 'duplicate_coordinate':
        rows.append(dict(_episode(1, 14, 4), following=[list(point)]))
    if case == 'alternate_cut':
        before.update(_episode(*previous, 3, version='a'))
    if case == 'reused_file':
        before['prepared_file_id'] = first['prepared_file_id']
    if case == 'expired':
        proved.index['account_scope']['epoch'] += 1
    if case == 'wrong_order':
        before['following'].append([3, 1])
    if case == 'bad_direction':
        with pytest.raises(ValueError, match='episode direction'):
            EpisodeHandoff.start(proved.current, direction=True)
        return
    handoff = EpisodeHandoff.start(proved.current, direction=-1)
    result = bt_continuity.choose_next(handoff, proved.index, session=proved.session)
    assert handoff.reply.order is None
    if case in ('cross_season', 'special'):
        assert result['video_context'] == before['video_context']
        assert handoff.reply.proof.transport == '115'
    else:
        assert result is None
        failure = handoff.reply.failure
        if case in ('ambiguous', 'alternate_cut'):
            assert failure.outcome == 'needs_selection'
            assert failure.selection['tv_data'] == dict(season=previous[0], episode=previous[1])
            assert not {'url', '_account', 'video_context', 'request_id'} & set(failure.selection)
        if case in ('missing_file', 'missing_order', 'skip'):
            assert (failure.outcome, failure.detail) == ('error', 'order_unknown')


@pytest.mark.parametrize('case', ['timeout', 'offline', 'auth', 'identity', 'cancelled'])
def test_final_cloud_check_retains_safe_reason_without_second_job(proved, case):
    from bobbi_core.preparation_client import VerificationFailed
    _pair(proved, (1, 12), (1, 13))
    proved.status['result'].clear()
    calls = []
    def resolve(*args, **options):
        calls.append(options)
        if case == 'timeout':
            raise TimeoutError('private address')
        if case == 'offline':
            raise ConnectionError('private address')
        if case == 'cancelled':
            return None
        raise VerificationFailed('auth_required' if case == 'auth' else 'identity')
    proved.session.resolve_entry = resolve
    handoff = EpisodeHandoff.start(proved.current, direction=1, final=True)
    result = bt_continuity.choose_next(handoff, proved.index, lambda: bool(calls) and case == 'cancelled',
                                       session=proved.session, fresh=True)
    assert result is None and len(calls) == 1
    failure = handoff.reply.failure
    assert failure.outcome == {'timeout': 'offline', 'identity': 'error'}.get(case, case)
    assert 'private' not in repr(failure)


def test_explicit_next_does_not_inherit_legacy_arithmetic(proved):
    first, _ = _pair(proved, (1, 12), (1, 13))
    first.pop('following')
    proved.proof.pop('following')
    assert bt_continuity.choose_next(proved.current, proved.index, session=proved.session)
    manual = EpisodeHandoff.start(proved.current, direction=1)
    assert bt_continuity.choose_next(manual, proved.index, session=proved.session) is None
    assert manual.reply.failure.detail == 'order_unknown'


@pytest.mark.parametrize('case', [
    'other_version', 'back', 'tie', 'mixed', 'cancel', 'cancelled_during_pick', 'invalid_index',
    'account', 'hidden', 'preview', 'automatic', 'same_release', 'bt', 'pinned', 'changed_file',
])
def test_manual_version_choice_is_one_scoped_file_read_without_identity_or_transport_fallback(proved, case):
    first, next_row = _pair(proved, (1, 12), (1, 13))
    rows = proved.index['titles'][0]['sources']
    direction = None if case == 'automatic' else (-1 if case == 'back' else 1)
    manual = EpisodeHandoff.start(proved.current, direction=direction, final=case != 'preview',
                                  video=next_row['video_context'] if case == 'pinned' else None)
    if case not in ('bt', 'tie', 'changed_file'):
        proved.status['result'].clear()
    target = (1, 11 if case == 'back' else 13)
    if case not in ('same_release', 'tie', 'mixed', 'changed_file'):
        rows.remove(next_row)
    if case == 'hidden':
        first['following'] = [[0, 1]]
    version = 'b' if case in ('tie', 'changed_file') else 'e'
    choices = [_episode(*target, n, version=version) for n in (5, 6)]
    if case == 'mixed':
        rows.append(_episode(*target, 4))
        choices[-1] = _episode(*target, 6, source='d', version='a', directory='Other')
    for row in choices:
        row['title'] = 'private-name/token=private-token.1080p.HEVC.mkv'
        row['following'] = [[1, 12]] if case == 'back' else [[1, 14]]
    rows.extend(choices)
    rows.extend([_episode(1, 14, 8), dict(_episode(*target, 9), state='checking')])
    labels, reads, cancelled = [], [], [False]
    def pick(items):
        labels.extend(items)
        if case == 'account':
            proved.session.account_current = lambda _: False
        if case == 'cancelled_during_pick':
            cancelled[0] = True
        return None if case == 'cancel' else True if case == 'invalid_index' else len(items) - 1
    def resolve(data, index, entry, *args, **options):
        reads.append(entry['key'])
        return None if case == 'changed_file' else dict(entry, _caption=dict(mounted=True))
    proved.session.resolve_entry = resolve
    result = bt_continuity.choose_next(manual, proved.index, lambda: cancelled[0],
        fresh=case != 'preview', session=proved.session, pick_version=pick)
    if case in ('preview', 'automatic', 'same_release', 'bt', 'pinned', 'hidden'):
        assert not labels
        if case == 'same_release':
            assert reads == [next_row['key']] and result['video_context'] == next_row['video_context']
        elif case == 'bt':
            assert not reads and manual.reply.proof.transport == 'bt'
        else:
            assert not result and not reads
        return
    assert len(labels) == {'tie': 3, 'changed_file': 3, 'mixed': 4}.get(case, 2)
    assert all(isinstance(label, str) and 'private' not in label and '/' not in label for label in labels)
    assert '1080p' in labels[-1] and f'S01E{target[1]:02}' in labels[-1]
    if case in ('cancel', 'cancelled_during_pick', 'invalid_index', 'account'):
        assert not result and not reads and manual.reply.failure.outcome == 'cancelled'
        return
    assert reads == [choices[-1]['key']]
    if case == 'changed_file':
        assert result is None  # The original BT tuple lost the viewer's explicit choice.
    else:
        assert manual.reply.proof.verified and manual.reply.caption == dict(mounted=True)
        assert result['video_context'] == choices[-1]['video_context']
        assert manual.reply.proof.transport == '115' and 'subtitles_path' in result
        assert not result['subtitles_path'] and not manual.reply.proof.selected


@pytest.mark.parametrize('change', ['hidden', 'legacy-special', 'missing-first', 'ended', 'bad-order',
    'disagree', 'wrong-episode', 'once', 'sole', 'account', 'duplicate', 'foreign-version', 'same-file'])
def test_no_fabricated_adjacency_or_automatic_version_switch(proved, monkeypatch, change):
    from lib.utils.kodi import utils
    monkeypatch.setattr(utils, 'get_setting', lambda *_: change != 'hidden')
    first, other = _pair(proved, (0, 1), (0, 2))
    rows = proved.index['titles'][0]['sources']
    rows.append(_episode(0, 3, 3))  # A later ready episode is not a substitute.
    proved.current.update(following=[[0, 2]], work_identity={'following': [[0, 2]]})
    if change == 'legacy-special':
        first.pop('following')
        proved.proof.pop('following')
    elif change == 'missing-first':
        first['following'].append([0, 3])
        proved.proof['following'].append([0, 3])
        rows.remove(other)
        proved.proof['next'] = None
    elif change in ('ended', 'bad-order'):
        first['following'] = proved.proof['following'] = [] if change == 'ended' else [[0, 3]]
    elif change == 'disagree':
        proved.proof['following'] = []
    elif change == 'wrong-episode':
        proved.current['video_context'] = _episode(1, 1, 1)['video_context']
    elif change in ('once', 'sole'):
        proved.current['file_evidence'] = 'USER_CONFIRMED_FILE' if change == 'once' else 'SOLE_ELIGIBLE_FILE'
    elif change == 'account':
        proved.index['account_scope']['epoch'] += 2
    elif change == 'duplicate':
        rows.append(_episode(0, 2, 4))
    elif change in ('foreign-version', 'same-file'):
        if change == 'foreign-version':
            other.update(_episode(0, 2, 2, version='f'))
        else:
            video = other['video_context']
            other['video_context'] = video_identity(video['media_id'], video['release_key'],
                dict(video['selected'], torrent_file_id=1))
        proved.proof['next']['video_context'] = other['video_context']
    handoff = EpisodeHandoff.start(proved.current)
    assert bt_continuity.choose_next(handoff, proved.index, session=proved.session) is None
    if change == 'ended':
        assert handoff.reply.order == []
    if change == 'missing-first':
        assert handoff.reply.order == [[0, 2], [0, 3]]
    if change in ('bad-order', 'disagree', 'legacy-special'):
        assert handoff.reply.order is None


@pytest.mark.parametrize('damage', ['resource', 'path', 'tuple', 'source', 'token', 'unqualified', 'account'])
def test_current_entry_is_rechecked_before_using_its_order(proved, damage):
    first, other = _pair(proved, (1, 12), (2, 1))
    proved.status['result'].clear()
    if damage == 'resource':
        proved.current['prepared_resource_id'] = other['key']
    elif damage == 'path':
        proved.current['url'] = proved.index['mount_root'] + other['path']
    elif damage == 'tuple':
        proved.current['video_context'] = _episode(1, 12, 7)['video_context']
    elif damage == 'source':
        proved.current['prepared_source_info_hash'] = 'f' * 40
    elif damage == 'token':
        first.pop('prepared_qualification')
    elif damage == 'unqualified':
        first['state'] = 'checking'
    else:
        first['prepared_account'] = 'other'
    assert bt_continuity.choose_next(proved.current, proved.index, session=proved.session) is None


def test_http_picks_the_same_pack_then_its_real_directory_and_never_preview_replacement(proved):
    first, other = _pair(proved, (1, 3), (2, 1))
    proved.status['result'].clear()
    rows = proved.index['titles'][0]['sources']
    mirror = _episode(2, 1, 4, source='a')
    distant = _episode(2, 1, 5, directory='Other')
    rows[:] = [mirror, first, distant, other]
    chosen = bt_continuity.choose_next(proved.current, proved.index, session=proved.session, same_pack_only=True)
    assert chosen['video_context'] == other['video_context']
    rows.remove(other)
    pinned = EpisodeHandoff.start(proved.current, video=chosen['video_context'])
    assert bt_continuity.choose_next(pinned, proved.index, session=proved.session, fresh=True) is None
    assert all(method == 'status' for method, _, _ in proved.calls)
    rows.remove(distant)
    assert bt_continuity.choose_next(proved.current, proved.index, session=proved.session, same_pack_only=True) is None
    result = bt_continuity.choose_next(proved.current, proved.index, session=proved.session)
    assert result['video_context'] == mirror['video_context']


def test_advance_receipt_uses_its_own_request_but_must_still_match_current_episode(proved):
    first, other = _pair(proved, (1, 4), (2, 1))
    proved.index['titles'][0]['sources'].remove(other)
    request = '9' * 32
    proved.status['request_id'] = proved.proof['request_id'] = request
    handoff = EpisodeHandoff.start(proved.current, advance_request=request)
    result = bt_continuity.choose_next(handoff, proved.index, session=proved.session)
    assert handoff.reply.proof.transport == 'bt' and result['video_context'] == other['video_context']
    assert proved.calls[0][1] == {'request_id': request}
    assert result['request_id'] not in (request, proved.current['request_id'])
    proved.proof['anchor'] = other['video_context']
    assert bt_continuity.choose_next(EpisodeHandoff.start(proved.current, advance_request=request), proved.index, session=proved.session) is None


@pytest.mark.parametrize('change', ['none', 'manual', 'id', 'path', 'unscoped', 'stale'])
def test_local_bt_without_intake_only_matches_its_verified_cloud_tuple(proved, change):
    first, other = _pair(proved, (1, 8), (2, 1))
    proved.status['result'].clear()
    selected = first['video_context']['selected']
    for key in ('prepared_version_key', 'prepared_resource_id', 'prepared_source_info_hash', 'video_context'):
        proved.current.pop(key)
    file = dict(id=selected['torrent_file_id'], path=selected['torrent_path'], length=selected['torrent_file_bytes'])
    proved.current.update(resolved_backend='local_torrserver', file_id=file['id'], torrent_path=file['path'],
                          _torrent=dict(info_hash=selected['source_info_hash'], file=file))
    if change == 'manual':
        proved.current['file_evidence'] = 'USER_CONFIRMED_FILE'
    elif change == 'id':
        proved.current['file_id'] = file['id'] = 7
    elif change == 'path':
        proved.current['torrent_path'] = file['path'] = 'Other/Series.mkv'
    elif change == 'unscoped':
        proved.index.pop('account_scope')
    elif change == 'stale':
        proved.session.account_current = lambda _: False
    handoff = EpisodeHandoff.start(proved.current)
    result = bt_continuity.choose_next(handoff, proved.index, session=proved.session, same_pack_only=True)
    if change == 'none':
        assert result['video_context'] == other['video_context'] and handoff.reply.proof.transport == '115'
        assert 'prepared_resource_id' not in proved.current
    else:
        assert result is None


@pytest.mark.parametrize('change', ['none', 'another-folder', 'foreign-url', 'no-anchor', 'prepared', 'mounted'])
def test_legacy_mounted_match_cannot_borrow_qualified_playback(proved, change):
    from lib.utils.player.continuity import next_cloud_data
    def item(n):
        title = 'Series.S01E%02d.1080p.Group.mkv' % n
        return dict(title=title, season=1, episode=n, path='/115open/old/' + title)
    first, second = item(1), item(2)
    rows = proved.index['titles'][0]['sources'] = [first, second]
    current = dict(mode='tv', ids=dict(tmdb_id=1), tv_data=dict(season=1, episode=1),
                   source_title=first['title'], url=proved.index['mount_root'] + first['path'])
    if change == 'another-folder':
        second['path'] = second['path'].replace('/old/', '/other/')
    elif change == 'foreign-url':
        current['url'] = 'https://example.invalid/video'
    elif change == 'no-anchor':
        rows.remove(first)
    elif change == 'prepared':
        second.update(proved.entry, title=second['title'], path=second['path'])
    elif change == 'mounted':
        current['_mounted_path'] = True
    result = next_cloud_data(current, proved.index)
    if change == 'none':
        assert result['url'] == proved.index['mount_root'] + second['path']
        assert 'prepared_resource_id' not in result
    else:
        assert result is None


def test_lost_cloud_candidate_never_opens_a_different_torrent_as_its_fallback(proved):
    _pair(proved, (1, 3), (2, 1))
    mirror = _episode(2, 1, 4, source='a')
    proved.proof['next'].update(video_context=mirror['video_context'], source_title=mirror['title'])
    proved.session.resolve_entry = lambda *args, **kwargs: None
    assert bt_continuity.choose_next(proved.current, proved.index, fresh=True, session=proved.session) is None
