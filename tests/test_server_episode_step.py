"""The same provider lookup serves previews, autoplay and explicit episode changes."""
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace

import pytest

from bobbi_core.next_episode_summary import media, same_series
from bobbi_platform import emby_session, owned_playback
from bobbi_platform.pan_accounts import PanError


def episode(season, index, *versions, **extra):
    name = f's{season}e{index}'
    return dict(Id=name, Type='Episode', SeriesId='show', SeasonId=f's{season}',
                ParentIndexNumber=season, IndexNumber=index, Name=name,
                MediaSources=[dict(Id=v, Name=v, Protocol='File') for v in versions or (name + 'v',)], **extra)


@pytest.fixture
def series(tmp_path, monkeypatch, request):
    provider = getattr(request, 'param', 'emby')
    saved = dict(provider=provider, server_id='server', user_id='user')
    scope = owned_playback.emby_source_scope(source_id='a' * 32, generation='b' * 64, **saved)
    rows = {0: [episode(0, 1), episode(0, 2)], 1: [episode(1, 1), episode(1, 2)],
            2: [episode(2, 1), episode(2, 2), episode(2, 3)]}
    directory = [dict(Type='Season', Id=f's{s}', IndexNumber=s, SeriesId='show') for s in (2, 0, 1)]
    opened = []

    def listing(parent, page, size, *, display=False):
        values = directory if parent == 'folder:show' else rows[int(parent.removeprefix('folder:s'))]
        return deepcopy(values[(page - 1) * size:page * size]), len(values)

    def details(item):
        return deepcopy(next(row for season in rows.values() for row in season if row['Id'] == item))

    client = SimpleNamespace(session=SimpleNamespace(budget=lambda _: nullcontext()), _identity=lambda **kw: None,
        _item=details, page_rows=listing, season_episode_page=lambda sid, p, n: listing('folder:' + sid, p, n))
    monkeypatch.setattr(emby_session, '_load_emby_client', lambda *_: (client, saved))

    def gateway(action, body, timeout):
        assert action == 'source_stream_open' and body['source_id'] == scope['source_id']
        opened.append(body['selection'])
        return dict(url='http://127.0.0.1:8096/stream/' + body['request_id'] + '/video.mkv',
                    size=8, play_session_id='new', identity_mode='weak_session', mime='video/x-matroska')

    def current(season=2, number=2):
        row = rows[season][number - 1]
        reservation = owned_playback.OwnedPlaybackReservation(binding=None, host_call=None, adapter='standard',
            request_id='c' * 32, account_scope=scope)
        return reservation.build_data('http://127.0.0.1:8096/stream/' + 'c' * 32 + '/video.mkv',
            title=row['Name'], source_meta=dict(**saved, source_id=scope['source_id'],
                source_generation=scope['generation'], item_id=row['Id'], media_source_id=row['MediaSources'][0]['Id']),
            info=dict(season=season, episode=number), next_candidate=dict(resolver='emby_same_season',
                profile_root=str(tmp_path), series_id='show', season_id=f's{season}', season=season, episode=number))

    def resolve(data, direction=1, *, final=True, pick=None, cancelled=lambda: False):
        if direction is not None:
            data = dict(data, _continuation_direction=direction)
        return owned_playback.resolve_owned_next_result(data, data['_owned_next'], cancelled, open_session=final,
            request_id='d' * 32, host_call=gateway, **({'pick_version': pick} if pick else {}))

    return SimpleNamespace(rows=rows, client=client, directory=directory, current=current,
                           resolve=resolve, opened=opened, gateway=gateway)


@pytest.mark.parametrize('series', ('emby', 'jellyfin', 'plex'), indirect=True)
@pytest.mark.parametrize('start,direction,target', [
    ((2, 2), -1, (2, 1)), ((2, 2), 1, (2, 3)), ((2, 1), -1, (1, 2)), ((1, 2), 1, (2, 1)),
    ((1, 2), None, (2, 1)), ((0, 2), -1, (0, 1)), ((0, 1), 1, (0, 2)),
])
def test_step_and_recheck_through_original_gateway(series, start, direction, target):
    data = series.current(*start)
    preview = series.resolve(data, direction, final=False)
    assert preview.outcome == 'candidate' and not preview.candidate['url'] and not series.opened
    assert same_series(media(data), media(preview.candidate))
    result = series.resolve(data, direction)
    assert result.outcome == 'candidate'
    selected = result.candidate
    season, number = target
    assert selected['tv_data'] == {'season': season, 'episode': number}
    assert selected['_owned_next']['season_id'] == f's{season}'
    assert selected['_owned_next']['episode'] == number
    assert selected['_owned_source']['item_id'] == series.opened[0]['item_id'] == f's{season}e{number}'
    assert selected['_account'] == data['_account'] and selected['prepared_version_key'] is None
    assert len(series.opened) == 1


@pytest.mark.parametrize('start,direction', [((1, 1), -1), ((2, 3), 1), ((0, 1), -1), ((0, 2), 1)])
def test_boundaries_never_connect_specials_implicitly(series, start, direction):
    assert series.resolve(series.current(*start), direction).outcome == 'confirmed_end'
    assert not series.opened


@pytest.mark.parametrize('direction', [True, False, 0, 2, '-1', -1.0])
def test_direction_is_private_and_strict(series, direction):
    assert series.resolve(series.current(), direction).outcome == 'error'
    assert not series.opened


@pytest.mark.parametrize('issue', ['gap', 'different_current', 'same_id', 'malformed_index', 'missing_media',
                                  'duplicate', 'incomplete', 'different_show', 'movie', 'virtual', 'season_conflict'])
def test_do_not_hide_a_gap_or_trust_a_changed_item(series, issue):
    data = series.current()
    row = series.rows[2][2]
    if issue == 'gap':
        row['IndexNumber'] = 4
        result = series.resolve(data)
        assert result.candidate['tv_data']['episode'] == 4 and len(series.opened) == 1
        return
    elif issue == 'different_current':
        series.rows[2][1]['Id'] = 'replacement'
    elif issue == 'same_id':
        row['Id'] = 's2e2'
    elif issue == 'malformed_index':
        row['IndexNumber'] = True
    elif issue == 'missing_media':
        row['MediaSources'] = []
    elif issue == 'duplicate':
        series.rows[2].append(dict(row, Id='duplicate'))
    elif issue == 'incomplete':
        row['MediaSourceCount'] = 2
    elif issue == 'virtual':
        row['LocationType'] = 'Virtual'
    else:
        changed = {'movie': dict(Type='Movie'), 'different_show': dict(SeriesId='other'),
                   'season_conflict': dict(SeasonId='others')}[issue]
        series.client._item = lambda _: dict(row, **changed)
    result = series.resolve(data)
    assert result.outcome in ('error', 'needs_selection') and not series.opened


@pytest.mark.parametrize('error,expected', [
    ('PAN_SERVER_UNAUTHORIZED', 'auth'), ('PAN_AUTH_REQUIRED', 'auth'), ('PAN_SERVER_FORBIDDEN', 'auth'),
    ('PAN_NETWORK_ERROR', 'offline'), ('PAN_OPERATION_CANCELLED', 'cancelled'), ('PAN_ACCOUNT_CHANGED', 'cancelled'),
])
def test_provider_reasons_survive_resolution(series, error, expected):
    def failed(**kwargs):
        raise PanError(error)
    series.client._identity = failed
    assert series.resolve(series.current()).outcome == expected
    assert not series.opened


def test_manual_version_choice_is_target_bound_and_never_runs_in_preview_or_autoplay(series):
    data = series.current()
    series.rows[2][-1] = episode(2, 3, 'first', 'second')
    labels = []

    def pick(options):
        labels.extend(options)
        return 1

    for direction, final in ((1, False), (None, False), (None, True)):
        result = series.resolve(data, direction, final=final, pick=pick)
        assert result.outcome == 'candidate'
        assert result.candidate['tv_data']['episode'] == 3
        assert result.candidate['_owned_source']['media_source_id'] == 'first'
    assert not labels and len(series.opened) == 1
    series.opened.clear()
    assert series.resolve(data, pick=lambda _: -1).outcome == 'cancelled'
    assert not series.opened
    result = series.resolve(data, pick=pick)
    assert len(labels) == 2 and 'second' in labels[1]
    assert result.candidate['_owned_source']['media_source_id'] == 'second'
    assert [entry['media_source_id'] for entry in series.opened] == ['second']
    expected = owned_playback.next_selection_identity(result.candidate)
    data['_continuation_owned_identity'] = expected
    series.rows[2][-1]['MediaSources'].reverse()
    assert series.resolve(data, pick=pick).candidate['_owned_source']['media_source_id'] == 'second'
    assert len(labels) == 2
    series.rows[2][-1]['MediaSources'].pop(0)
    assert series.resolve(data, pick=pick).outcome == 'needs_selection'
    assert len(series.opened) == 2


def test_cancel_during_version_choice_never_opens_a_stream(series):
    series.rows[2][-1] = episode(2, 3, 'first', 'second')
    cancelled = []
    def pick(labels):
        cancelled.append(True)
        return 0
    result = series.resolve(series.current(), pick=pick, cancelled=lambda: bool(cancelled))
    assert result.outcome == 'cancelled' and not series.opened


@pytest.mark.parametrize('change', ['removed_cut', 'other_episode', 'expired_login', 'changed_origin'])
def test_choice_rechecks_the_account_episode_and_version_before_obtaining_a_ticket(series, change):
    series.rows[2][-1] = episode(2, 3, 'a', 'b')

    def pick(labels):
        row = series.rows[2][-1]
        if change == 'removed_cut':
            row['MediaSources'].pop()
        elif change == 'other_episode':
            row['IndexNumber'] = 4
        elif change == 'changed_origin':
            row['MediaSources'][1]['Path'] = '/new.mkv'
        else:
            def expired(**kwargs):
                raise PanError('PAN_SERVER_UNAUTHORIZED')
            series.client._identity = expired
        return 1

    result = series.resolve(series.current(), pick=pick)
    assert result.outcome in (('auth',) if change == 'expired_login' else ('needs_selection', 'error'))
    assert not series.opened


def test_combined_episodes_use_declared_span_in_both_directions(series):
    series.rows[2] = [episode(2, 1, IndexNumberEnd=2), episode(2, 3)]
    current = series.current(2, 1)
    following = series.resolve(current).candidate
    assert following['tv_data']['episode'] == 3
    assert series.resolve(following, -1).candidate['tv_data']['episode'] == 1


@pytest.mark.parametrize('problem', ['duplicate_season', 'foreign_series', 'missing_season',
                                     'duplicate_target', 'no_premiere', 'premiere_missing'])
def test_no_cross_season_when_either_edge_is_uncertain(series, problem):
    if problem == 'duplicate_season':
        series.directory.append(dict(series.directory[0], Id='another'))
    elif problem == 'foreign_series':
        series.directory[0]['SeriesId'] = 'other'
    elif problem == 'missing_season':
        series.directory[0].update(Id='s3', IndexNumber=3)
    elif problem == 'duplicate_target':
        series.rows[2].insert(0, dict(episode(2, 1), Id='another'))
    elif problem == 'no_premiere':
        series.rows[2] = []
    else:
        series.rows[2].pop(0)
        assert series.resolve(series.current(1, 2)).candidate['tv_data'] == dict(season=2, episode=2)
        return
    assert series.resolve(series.current(1, 2)).outcome in ('needs_selection', 'error')
    assert not series.opened


@pytest.mark.parametrize('field', ['user_id', 'server_id', 'provider', 'generation', 'source_id'])
def test_scope_must_agree_with_the_registered_original(series, field):
    data = series.current()
    data['_account'][field] = 'different'
    assert series.resolve(data).outcome == 'cancelled'
    assert not series.opened


def test_socket_checks_use_lightweight_interrupt_but_a_late_account_change_still_wins(series):
    checks, invalid = [], []

    def cancelled():
        checks.append(1)
        return bool(invalid)

    cancelled.interrupted = lambda: False
    original = series.client._item

    def refresh(item):
        before = len(checks)
        assert not any(series.client.session.cancelled() for _ in range(100))
        assert len(checks) == before
        invalid.append(True)
        return original(item)

    series.client._item = refresh
    assert series.resolve(series.current(), cancelled=cancelled).outcome == 'cancelled'
    assert not series.opened


@pytest.mark.parametrize('fast', [True, False])
@pytest.mark.parametrize('conflict', ['current_item_parts', 'current_file_parts', 'target_parts', 'combined',
                                     'duplicate', 'overlap', 'changed_detail', 'invalid_end'])
def test_forward_slice_and_paginated_directory_check_the_same_evidence(series, fast, conflict):
    data = series.current()
    data['_owned_next']['episode_end'] = 2
    rows = series.rows[2]
    if conflict == 'current_item_parts':
        rows[1]['PartCount'] = 2
    elif conflict == 'current_file_parts':
        rows[1]['MediaSources'][0]['PartCount'] = 2
    elif conflict == 'target_parts':
        rows[2]['PartCount'] = 2
    elif conflict == 'combined':
        data['_owned_next']['episode_end'] = 3  # Details at playback start proved E02-E03.
        rows[1]['IndexNumberEnd'] = None
    elif conflict == 'duplicate':
        rows.append(dict(rows[2], Id='other'))
    elif conflict == 'overlap':
        rows[2]['IndexNumberEnd'] = 4
        rows.append(episode(2, 4))
    elif conflict == 'changed_detail':
        series.client._item = lambda _: dict(rows[2], IndexNumberEnd=4)
    else:
        rows[2]['IndexNumberEnd'] = False
    if fast:
        series.client.season_episodes_from = lambda *args: (deepcopy(rows[1:]), len(rows) - 1)
    result = series.resolve(data)
    if conflict == 'target_parts':
        assert result.candidate['_owned_next']['part_number'] == 1 and len(series.opened) == 1
        return
    assert result.outcome in ('error', 'needs_selection') and not series.opened


def test_legacy_unbound_span_uses_the_ordered_directory_instead_of_a_partial_suffix(series):
    data = series.current()
    series.rows[2][1]['IndexNumberEnd'] = 3
    series.client.season_episodes_from = lambda *args: ([episode(2, 2), episode(2, 3)], 2)
    assert series.resolve(data).outcome != 'candidate' and not series.opened


def test_selected_span_survives_delivery_and_keeps_one_list_read_per_step(series):
    data = series.current()
    data['_owned_next']['episode_end'] = 2
    rows = series.rows[2]
    rows[2]['IndexNumberEnd'] = 4
    rows.append(episode(2, 5))
    calls = []

    def tail(show_id, season_id, current_id, size):
        calls.append(current_id)
        start = next(i for i, row in enumerate(rows) if row['Id'] == current_id)
        return deepcopy(rows[start:]), len(rows) - start

    series.client.season_episodes_from = tail
    series.client.season_episode_page = lambda *_: pytest.fail('valid suffix should require only one list request')
    merged = series.resolve(data).candidate
    assert merged['_owned_next']['episode_end'] == 4
    assert series.resolve(merged).candidate['tv_data']['episode'] == 5
    assert calls == ['s2e2', 's2e3']


@pytest.mark.parametrize('where', ['item', 'media'])
def test_a_selected_split_file_stays_split_when_a_light_listing_omits_the_flag(series, where):
    data = series.current()
    detail = deepcopy(series.rows[2][1])
    media = detail['MediaSources'][0]
    (detail if where == 'item' else media)['PartCount'] = 2
    data['_owned_next'] = owned_playback.episode_spec(data['_owned_next']['profile_root'], detail, media)
    series.client.season_episode_page = lambda *_: pytest.fail('no directory needed for a known split file')
    assert series.resolve(data).detail == 'multi_part' and not series.opened


@pytest.mark.parametrize('direction', [-1, 1])
@pytest.mark.parametrize('case', [
    'known', 'no_identity', 'preview_identity', 'preview', 'autoplay', 'played', 'unknown_played',
    'at_end', 'negative', 'no_duration', 'duration_changed', 'size_changed', 'other_item',
    'other_user', 'http', 'multiple', 'alternates',
])
def test_server_bookmark_works_on_authenticated_edition_with_or_without_etag(series, direction, case):
    data = series.current()
    target = 3 if case == 'autoplay' else 2 + direction
    prior = series.current(2, target)
    data['_continuation_owned_identity'] = owned_playback.next_selection_identity(prior)
    data['_continuation_owned_return'] = True
    row = series.rows[2][target - 1]
    user = dict(Played=False, PlaybackPositionTicks=447_500_000)
    row.update(RunTimeTicks=1_200_000_000, UserData=user)
    media = row['MediaSources'][0]
    media.update(Size=8, RunTimeTicks=row['RunTimeTicks'])
    if case == 'no_identity':
        data.pop('_continuation_owned_identity')
    elif case == 'preview_identity':
        data.pop('_continuation_owned_return')
    elif case == 'played':
        user['Played'] = True
    elif case == 'unknown_played':
        user.pop('Played')
    elif case == 'at_end':
        user['PlaybackPositionTicks'] = row['RunTimeTicks']
    elif case == 'negative':
        user['PlaybackPositionTicks'] = -1
    elif case == 'no_duration':
        row.pop('RunTimeTicks')
    elif case == 'duration_changed':
        media['RunTimeTicks'] += 1
    elif case == 'size_changed':
        media['Size'] += 1
    elif case == 'other_item':
        media['ItemId'] = 'other'
    elif case == 'other_user':
        user['UserId'] = 'other'
    elif case == 'http':
        media['Protocol'] = 'Http'
    elif case == 'multiple':
        row['MediaSources'].append(dict(media, Id='second'))
    elif case == 'alternates':
        row['AlternateMediaSources'] = [dict(media, Id='second')]
    result = series.resolve(data, None if case == 'autoplay' else direction, final=case != 'preview')
    assert result.outcome == 'candidate'
    resume = case not in ('preview', 'played', 'negative', 'at_end', 'other_user', 'other_item')
    assert result.candidate['_resume_offset_seconds'] == (44.75 if resume else 0)
    assert result.candidate['_bobbi_start_over'] is not resume


def emby_editions(series):
    """Emby 4.10 can pick A for StartItemId and B for the ordered season."""
    a = episode(2, 2, 'mA', 'mB')
    a['Id'] = 'A'
    for source, entry in zip(a['MediaSources'], ('A', 'B')):
        source.update(ItemId=entry, Name='same', Type='Default' if entry == 'A' else 'Grouping')
    b = dict(deepcopy(a), Id='B')
    for source in b['MediaSources']:
        source['Type'] = 'Default' if source['ItemId'] == 'B' else 'Grouping'
    series.rows[2][1] = b
    original = series.client._item
    series.client._item = lambda entry: deepcopy(a) if entry == 'A' else original(entry)

    def tail(show, season, start, size):
        if start == 'B':
            return [], 0
        rows = [series.rows[2][0], dict(a, MediaSources=[]), series.rows[2][2]]
        start = next(i for i, row in enumerate(rows) if row['Id'] == start)
        return deepcopy(rows[start:]), len(rows) - start

    series.client.season_episodes_from = tail
    return a, b


@pytest.mark.parametrize('direction,pick,entry', [(1, 1, 'B'), (-1, 0, 'A')])
def test_emby_alias_keeps_the_same_file_across_both_directions(series, direction, pick, entry):
    emby_editions(series)
    data = series.current(2, 2 - direction)
    data['_owned_next']['episode_end'] = 2 - direction
    selected = series.resolve(data, direction, pick=lambda _: pick).candidate
    assert selected['_owned_source']['item_id'] == series.opened[-1]['item_id'] == entry
    assert selected['_owned_source']['media_source_id'] == series.opened[-1]['media_source_id'] == 'm' + entry
    expected = owned_playback.next_selection_identity(selected)
    for step in (-1, 1):
        other = series.resolve(selected, step).candidate
        assert other['tv_data']['episode'] == 2 + step
        other.update(_continuation_owned_identity=expected, _continuation_owned_return=True)
        restored = series.resolve(other, -step, pick=lambda _: pytest.fail('unnecessary version prompt'))
        assert owned_playback.next_selection_identity(restored.candidate) == expected
        assert series.opened[-1]['item_id'] == entry


@pytest.mark.parametrize('issue', ['wrong_series', 'changed_media', 'placeholder', 'other_group',
                                   'missing_pair', 'duplicate_pair'])
def test_emby_alias_must_be_a_confirmed_unique_pair(series, issue):
    a, b = emby_editions(series)
    data = series.current(2, 1)
    data['_owned_next']['episode_end'] = 1
    if issue == 'wrong_series':
        b['SeriesId'] = 'other'
    elif issue == 'changed_media':
        b['MediaSources'][1]['Size'] = 99
    elif issue == 'placeholder':
        b['MediaSources'][1]['Type'] = 'Placeholder'
    elif issue == 'other_group':
        b['MediaSources'][0]['ItemId'] = 'unrelated'
    elif issue == 'missing_pair':
        a['MediaSources'][0].pop('ItemId')
    else:
        a['MediaSources'][0]['ItemId'] = 'B'
    assert series.resolve(data, pick=lambda _: 1).outcome != 'candidate'
    assert not series.opened


@pytest.mark.parametrize('start', [0, 1])
@pytest.mark.parametrize('direction', [-1, 1])
def test_osd_version_then_round_trip_returns_to_the_selected_emby_item(series, tmp_path, start, direction):
    from bobbi_platform.osd_versions import prepare_version
    detail = emby_editions(series)[start]
    original = series.current()
    chosen = detail['MediaSources'][start]
    original['_owned_source'].update(item_id=detail['Id'], media_source_id=chosen['Id'])
    original['_owned_next'] = owned_playback.episode_spec(tmp_path, detail, chosen)
    original['_osd'] = dict(versions=2)
    host = SimpleNamespace(root=tmp_path, dispatch=lambda action, body: series.gateway(action, body, 24),
                           source_streams=None)
    switched = prepare_version(host, original, 0, SimpleNamespace(select=lambda *_: 0), lambda: True)
    expected = detail['MediaSources'][1 - start]
    assert original['_owned_source']['item_id'] == detail['Id']
    assert series.opened[0]['item_id'] == switched['_owned_source']['item_id'] == expected['ItemId']
    assert switched['_owned_source']['media_source_id'] == expected['Id']
    other = series.resolve(switched, direction).candidate
    other.update(_continuation_owned_identity=owned_playback.next_selection_identity(switched),
                 _continuation_owned_return=True)
    restored = series.resolve(other, -direction, pick=lambda _: pytest.fail('known cut'))
    assert restored.candidate['_owned_source']['item_id'] == expected['ItemId']
    assert restored.candidate['_owned_source']['media_source_id'] == expected['Id']
    assert len(series.opened) == 3


def test_autoplay_matches_current_height_and_codec_before_server_order(series):
    data = series.current()
    data['_owned_next'].update(height=1080, codec='hevc')
    row = series.rows[2][-1] = episode(2, 3, 'large', 'h264', 'match')
    for media, height, codec in zip(row['MediaSources'], (2160, 1080, 1080), ('hevc','h264','hevc')):
        media['MediaStreams'] = [dict(Type='Video', Height=height, Codec=codec)]
    result = series.resolve(data, None)
    assert result.candidate['_owned_source']['media_source_id'] == 'match'
    assert result.candidate['_owned_next']['codec'] == 'hevc'


@pytest.mark.parametrize('series', ['emby','jellyfin'],indirect=True)
@pytest.mark.parametrize('movie',[True,False])
def test_split_movies_and_episodes_use_authenticated_additional_items(series, movie):
    from bobbi_core.next_episode_summary import checked, project, media, same_series
    first = series.rows[2][1]
    first.update(PartCount=2)
    if movie:
        first.update(Type='Movie')
    data = series.current()
    spec = owned_playback.episode_spec(data['_owned_next']['profile_root'], first, first['MediaSources'][0])
    data.update(_owned_next=spec, _emby_season_ref=owned_playback.episode_group('a'*32,spec),
                tv_data=dict(season=spec['season'],episode=spec['episode']))
    second = dict(first, Id='part2', PartCount=1, MediaSources=[dict(Id='file2', Protocol='File')])
    original = series.client._item
    series.client._item = lambda item: second if item == 'part2' else original(item)
    series.client.additional_parts = lambda item: [item['Id'],'part2']
    pre = series.resolve(data, None, final=False)
    assert not series.opened and pre.candidate['_owned_next']['part_number'] == 2
    assert same_series(media(data), media(pre.candidate))
    assert checked(project(data, pre.candidate))['next_media_ref'].endswith(':p2')
    nxt = series.resolve(data, None)
    assert nxt.candidate['_owned_source']['item_id'] == 'part2' and series.opened[0]['media_source_id'] == 'file2'
    back = series.resolve(nxt.candidate, -1)
    assert back.candidate['_owned_source']['item_id'] == first['Id']
    final = series.resolve(nxt.candidate, None)
    if movie:
        assert final.outcome == 'confirmed_end'
    else:
        assert final.candidate['_owned_source']['item_id'] == 's2e3'
